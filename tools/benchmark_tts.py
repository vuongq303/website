"""Measure locally installed voices without downloading or persisting synthesis outputs."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from importlib.metadata import PackageNotFoundError, version
import json
import logging
import os
from pathlib import Path
import platform
from statistics import median
import tempfile
from time import perf_counter

import numpy as np
import psutil
import soundfile as sf

from backend.ai import VietnameseTTS
from backend.media import speech_timing_identity, transform_speech
from backend.model_manager import inference_threads
from backend.system import nvidia_metrics
from backend.tts_models import vieneu_streaming_files

CASES = {
    "short": "Chào bạn.",
    "long": (
        "Sáng nay, cả nhóm gặp nhau ở thư viện để chuẩn bị cho buổi thuyết trình. "
        "Mai mang theo những tấm ảnh chụp bên bờ sông, còn Quang cẩn thận ghi lại từng ý kiến. "
        "Sau khi thảo luận, họ thống nhất sẽ dành thêm một buổi chọn nhạc và kiểm tra lời dẫn."
    ),
    "question_exclamation": "Bạn có nghe rõ mình nói không? Ôi, tuyệt quá!",
    "dialogue_punctuation": "Khoan đã… Nghe này: mình chỉ có một cơ hội, đúng không? Vậy thì bắt đầu thôi!",
    "numbers_dates_names": "Ngày 12/11/2025, Nguyễn Thu Hà đi từ Huế tới Đà Nẵng lúc 08:30, nhiệt độ 27°C.",
    "emotive_text": "Trời ơi, thật vui khi được gặp lại cậu! Mình đã mong chờ ngày này lâu lắm rồi.",
}
SYNC_CASE = "question_exclamation"
SYNC_TEMPO = 1.1
PROCESS = psutil.Process()
WARM_TEXT = "Chiều nay trời đẹp, mình cùng đi dạo nhé."


class PhonemeWarnings(logging.Handler):
    def __init__(self):
        super().__init__(logging.WARNING)
        self.count = 0

    def emit(self, record):
        if "Missing phoneme from id map" in record.getMessage():
            self.count += 1


@contextmanager
def phoneme_warnings():
    logger = logging.getLogger("piper_tts")
    observer = PhonemeWarnings()
    propagate = logger.propagate
    logger.propagate = False
    logger.addHandler(observer)
    try:
        yield observer
    finally:
        logger.removeHandler(observer)
        logger.propagate = propagate


def rss_mib() -> float:
    return PROCESS.memory_info().rss / 1024**2


def dbfs(value: float) -> float:
    return 20 * float(np.log10(max(value, 1e-8)))


def audio_stats(path: Path) -> dict:
    signal, rate = sf.read(path, dtype="float32")
    if not signal.size or not np.isfinite(signal).all():
        raise ValueError("Empty or non-finite output")
    if signal.ndim == 2:
        signal = signal[:, 0]
    peak = float(np.max(np.abs(signal)))
    if peak < 0.002:
        raise ValueError("Output below measurable speech level")
    width = max(1, round(rate * 0.02))
    chunks = signal[:len(signal) // width * width].reshape(-1, width)
    silence = float(np.mean(np.sqrt(np.mean(chunks**2, axis=1)) < 0.0031623)) if len(chunks) else None
    return {
        "seconds": len(signal) / rate, "sample_rate": rate, "peak_dbfs": dbfs(peak),
        "rms_dbfs": dbfs(float(np.sqrt(np.mean(signal**2)))), "silence_fraction": silence,
    }


def bench_voice(tts, voice: dict, directory: Path, observer) -> dict:
    raw, adjusted = (directory / name for name in ("raw.wav", "adjusted.wav"))
    cases = []
    for name, text in CASES.items():
        warnings = observer.count
        start = perf_counter()
        try:
            tts.synthesize(text, voice["id"], raw)
            elapsed = perf_counter() - start
            observation = {
                "case": name, "elapsed_seconds": elapsed, "phoneme_warnings": observer.count - warnings,
                **audio_stats(raw),
            }
        except (OSError, RuntimeError, ValueError) as error:
            observation = {"case": name, "error": f"{type(error).__name__}: {error}"}
        cases.append(observation)
        if name == SYNC_CASE and "error" not in observation:
            try:
                transform_speech(raw, adjusted, tempo=SYNC_TEMPO)
                timed = audio_stats(adjusted)
                observation["timed"] = timed
                observation["timing_error_ms"] = 1_000 * (timed["seconds"] - observation["seconds"] / SYNC_TEMPO)
            except (OSError, RuntimeError, ValueError) as error:
                observation["timing_error"] = str(error)
    return {
        "id": voice["id"], "engine": voice["engine"], "gender": voice.get("gender"),
        "region": voice.get("region"), "cases": cases, "rss_mib": rss_mib(),
    }


def bench_switch(make_tts, ids: list[str], directory: Path, *, new_adapters=False):
    tts = make_tts()
    seconds = []
    for voice in ids:
        if new_adapters:
            tts = make_tts()
        started = perf_counter()
        tts.synthesize(CASES["short"], voice, directory / "switch.wav")
        seconds.append(perf_counter() - started)
    return {
        "voice_ids": ids, "seconds": seconds, "median_seconds": median(seconds), "rss_mib": rss_mib(),
    }


def sample_memory() -> dict:
    process = PROCESS.memory_info()
    status = {"rss_bytes": process.rss, "available_ram_bytes": psutil.virtual_memory().available}
    if os.name == "nt":
        status["page_faults"] = getattr(process, "num_page_faults", None)
        status["peak_working_set_bytes"] = getattr(process, "peak_wset", None)
        try:
            paging = psutil.swap_memory()
            status.update(pagefile_used_bytes=paging.used, pagefile_total_bytes=paging.total)
        except (OSError, psutil.Error):
            pass
    return status


def warm_sample(tts: VietnameseTTS, voice: str, text: str, wav: Path) -> dict:
    before = tts.performance()
    memory_before = sample_memory()
    cpu_before = sum(PROCESS.cpu_times()[:2])
    started = perf_counter()
    tts.synthesize(text, voice, wav)
    elapsed = perf_counter() - started
    cpu_seconds = sum(PROCESS.cpu_times()[:2]) - cpu_before
    memory_after = sample_memory()
    after = tts.performance()
    audio = audio_stats(wav)
    return {
        "elapsed_seconds": elapsed, "cpu_seconds": cpu_seconds, "rtf": elapsed / audio["seconds"],
        "audio": audio, "device": after["device"],
        "model_loads": after["model_loads"] - before["model_loads"],
        "model_load_seconds": after["model_load_seconds"] - before["model_load_seconds"],
        "model_cache_hits": after["model_cache_hits"] - before["model_cache_hits"],
        "phases_seconds": after["last_phase_seconds"],
        "memory_before": memory_before, "memory_after": memory_after,
    }


def bench_warm(args, voice: dict, tts: VietnameseTTS) -> dict:
    packages = {}
    for package in ("vieneu", "onnxruntime", "onnxruntime-gpu", "numpy"):
        try:
            packages[package] = version(package)
        except PackageNotFoundError:
            packages[package] = None
    settings = {
        "performance_mode": tts.performance()["mode"], "default_onnx_threads": inference_threads(),
        "vieneu_cpu_threads": os.getenv("VIENEU_CPU_THREADS") or None,
        "vieneu_streaming_files_present": bool(vieneu_streaming_files(tts.vieneu_dir)),
    }
    samples = []
    try:
        with tempfile.TemporaryDirectory(prefix="vietdub-warm-tts-") as folder:
            target = Path(folder)
            print(f"Đang nạp giọng {voice['id']} và tạo mẫu đầu tiên…", flush=True)
            cold = warm_sample(tts, voice["id"], args.text, target / "cold.wav")
            for index in range(args.repeats):
                sample = warm_sample(tts, voice["id"], args.text, target / f"warm-{index + 1}.wav")
                if sample["model_loads"] != 0 or sample["model_cache_hits"] != 1:
                    raise RuntimeError(f"Lượt {index + 1} không dùng đúng một lần mô hình đã nạp.")
                samples.append(sample)
                print(f"Lượt {index + 1}/{args.repeats} · WAV {sample['audio']['seconds']:.3f} s · "
                      f"tạo {sample['elapsed_seconds']:.3f} s · RTF {sample['rtf']:.3f}", flush=True)
    finally:
        tts.close()
    return {
        "revision": args.revision, "voice": voice, "text": args.text, "settings": settings, "packages": packages,
        "host": {"system": platform.system(), "release": platform.release(), "machine": platform.machine(),
                 "processor": platform.processor(), "python": platform.python_version(),
                 "logical_cpus": os.cpu_count(), "nvidia": nvidia_metrics()},
        "cold": cold, "warm": samples, "warm_median_seconds": median(sample["elapsed_seconds"] for sample in samples),
        "warm_median_rtf": median(sample["rtf"] for sample in samples),
        "warm_within_2_5_to_3_5_seconds_audio": sum(2.5 <= sample["audio"]["seconds"] <= 3.5 for sample in samples),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--piper", type=Path, help="Piper model directory (required for the full voice suite).")
    parser.add_argument("--vieneu", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--legacy", action="store_true", help="Include installed eSpeak compatibility profiles.")
    parser.add_argument("--warm-voice", help="One installed neural voice to benchmark after loading its model.")
    parser.add_argument("--repeats", type=int, default=5, help="Number of warm samples for --warm-voice.")
    parser.add_argument("--text", default=WARM_TEXT, help="Sentence for --warm-voice.")
    args = parser.parse_args()

    def make_tts():
        return VietnameseTTS(args.piper, vieneu_dir=args.vieneu)

    if args.warm_voice:
        if not 1 <= args.repeats <= 30 or not 1 <= len(args.text.strip()) <= 500:
            parser.error("Cần 1–30 lượt đo và văn bản dài 1–500 ký tự.")
        os.environ["HF_HUB_OFFLINE"] = "1"
        tts = make_tts()
        voice = next((voice for voice in tts.voices() if voice["id"] == args.warm_voice and voice["quality"] == "neural"), None)
        if voice is None:
            parser.error(f"Giọng {args.warm_voice!r} chưa có đủ SDK và mô hình cục bộ.")
        report = bench_warm(args, voice, tts)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"Trung vị khi đã nạp mô hình {report['warm_median_seconds']:.3f} s · báo cáo {args.output.name}")
        return
    if args.piper is None:
        parser.error("Cần --piper khi đo toàn bộ thư viện giọng.")

    # Measure the SDK session construction on versions that use its loader.
    original_load = None
    try:
        from piper_tts import PiperVoice

        original_load = PiperVoice.load
    except ImportError:
        pass
    load_seconds = []
    if original_load:
        def measured_load(*params, **kwargs):
            started = perf_counter()
            result = original_load(*params, **kwargs)
            load_seconds.append((Path(params[0]).name, perf_counter() - started))
            return result

        PiperVoice.load = staticmethod(measured_load)

    tts = make_tts()
    voices = [voice for voice in tts.voices() if args.legacy or voice.get("quality") != "legacy"]
    start = perf_counter()
    initial_rss = rss_mib()
    initial_cpu = sum(PROCESS.cpu_times()[:2])
    with tempfile.TemporaryDirectory(prefix="vietdub-voice-bench-", dir=args.output.parent) as temp, phoneme_warnings() as observer:
        directory = Path(temp)
        results = [bench_voice(tts, voice, directory, observer) for voice in voices]
        voice_wall = perf_counter() - start
        voice_cpu = sum(PROCESS.cpu_times()[:2]) - initial_cpu
        ids = [voice["id"] for voice in voices if voice["id"] in {"vi_VN-vais1000-medium", "vi_VN-vivos-x_low"}]
        switching = bench_switch(make_tts, ids * 3, directory) if len(ids) == 2 else None
        separate_clients = bench_switch(make_tts, [ids[0]] * 3, directory, new_adapters=True) if ids else None
    manager = tts.performance() if hasattr(tts, "performance") else None
    report = {
        "revision": args.revision,
        "host": {"system": platform.system(), "machine": platform.machine(), "python": platform.python_version(),
                 "logical_cpus": len(PROCESS.cpu_affinity()) if hasattr(PROCESS, "cpu_affinity") else psutil.cpu_count()},
        "timing_backend": speech_timing_identity(), "initial_rss_mib": initial_rss,
        "voices_wall_seconds": voice_wall, "voices_cpu_seconds": voice_cpu,
        "peak_sampled_rss_mib": max((voice["rss_mib"] for voice in results), default=initial_rss),
        "sdk_model_loads": load_seconds, "same_client_switching": switching, "fresh_client_switching": separate_clients,
        "manager": manager, "voices": results,
    }
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"{args.revision}: {len(results)} voices in {voice_wall:.2f} sec; results {args.output.name}")


if __name__ == "__main__":
    main()
