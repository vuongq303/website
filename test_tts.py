"""Generate and verify one local VieNeu TTS sample without starting VietDub services."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import cProfile
import faulthandler
from importlib.metadata import PackageNotFoundError, distribution, version
import json
import logging
import os
from pathlib import Path
import platform
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from time import perf_counter
import wave


ROOT = Path(__file__).resolve().parent
TEXT = "Xin chào, hôm nay là một ngày tuyệt vời."
NANO_FILES = (
    "text_encoder.onnx", "duration_predictor.onnx", "vector_estimator.onnx",
    "codec_decoder.onnx", "config.json", "constants.npz",
)
PACKAGES = (
    "vieneu", "onnxruntime", "onnxruntime-gpu", "numpy", "sea-g2p", "tokenizers", "soundfile",
    "threadpoolctl", "psutil",
)
_WORKER_IMPORT_PROBE = """\
import faulthandler
from importlib import import_module
import os
import sys
from threading import Event, Thread
from time import perf_counter

faulthandler.enable()
timeout = float(sys.argv[1])
faulthandler.dump_traceback_later(timeout, exit=True)
print(f'Python executable={sys.executable!r} prefix={sys.prefix!r} base_prefix={sys.base_prefix!r}', flush=True)

print('Start import backend.worker', flush=True)
started = perf_counter()
import_module('backend.worker')
print(f'End import backend.worker: {perf_counter() - started:.3f} s, '
      f'preloaded numpy={"numpy" in sys.modules}, onnxruntime={"onnxruntime" in sys.modules}', flush=True)

reading = Event()

def read_control_pipe():
    reading.set()
    os.read(sys.stdin.fileno(), 4096)

reader = Thread(target=read_control_pipe, name='tts-probe-control', daemon=True)
reader.start()
if not reading.wait(timeout):
    raise RuntimeError('Control reader failed to start')

for name in sys.argv[2:]:
    cached = name in sys.modules
    print(f'Start import {name} (already loaded: {cached})', flush=True)
    started = perf_counter()
    module = import_module(name)
    print(f'End import {name} {module.__version__}: {perf_counter() - started:.3f} s, origin={module.__file__!r}', flush=True)
    if name == 'onnxruntime':
        module.disable_telemetry_events()

if not reader.is_alive():
    raise RuntimeError('Control pipe did not remain open during the probe')
print('Control pipe was held open throughout imports', flush=True)
faulthandler.cancel_dump_traceback_later()
"""


@contextmanager
def phase(label: str, timeout: float | None = None):
    logging.info("Bắt đầu %s", label)
    started = perf_counter()
    if timeout:
        faulthandler.dump_traceback_later(timeout, exit=True)
    try:
        yield
    except BaseException:
        logging.error("Dừng khi %s sau %.3f giây", label, perf_counter() - started)
        raise
    else:
        logging.info("Hoàn thành %s sau %.3f giây", label, perf_counter() - started)
    finally:
        if timeout:
            faulthandler.cancel_dump_traceback_later()


def check_environment() -> None:
    if Path(sys.prefix).resolve() != (ROOT / ".venv").resolve() or sys.prefix == sys.base_prefix:
        raise RuntimeError(r"Chạy trình kiểm tra bằng .venv\Scripts\python.exe test_tts.py trên Windows.")
    if os.name == "nt" and (sys.version_info[:2] != (3, 11) or sys.maxsize <= 2**32):
        raise RuntimeError("Bản cài Windows của dự án dùng Python 3.11 x64.")
    logging.info("Python %s · %s %s · %s", platform.python_version(), platform.system(),
                 platform.release(), platform.machine())
    for name in PACKAGES:
        try:
            installed = version(name)
        except PackageNotFoundError:
            installed = "chưa cài"
        logging.info("Thư viện %s %s", name, installed)


def check_worker_runtime(timeout: float) -> int:
    from backend.runtime_logs import stream_process_log
    from backend.system import CREATE_NO_WINDOW, prepare_child_python

    logger = logging.getLogger("tts-worker-probe")
    logging.info("So sánh hai tiến trình Python mới · giữ pipe điều khiển mở · giới hạn %.1f giây mỗi lượt", timeout)
    worker_env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}
    codes = []
    for modules in (("numpy", "onnxruntime"), ("onnxruntime", "numpy")):
        label = " → ".join(modules)
        logging.info("Bắt đầu lượt %s", label)
        command, environment = prepare_child_python(
            [sys.executable, "-u", "-c", _WORKER_IMPORT_PROBE, str(timeout), *modules], worker_env,
        )
        process = subprocess.Popen(
            command, cwd=ROOT, env=environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, bufsize=0, creationflags=CREATE_NO_WINDOW,
        )
        relay = Thread(target=stream_process_log, args=(process.stdout, logger), daemon=True)
        code = 1
        try:
            relay.start()
            # Keep stdin open so the child's reader can wait like a resident worker.
            code = process.wait(timeout=timeout + 3)
        except subprocess.TimeoutExpired:
            logging.error("Tiến trình kiểm tra %s vượt giới hạn giám sát", label)
        finally:
            try:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)
                if relay.ident is not None:
                    relay.join(timeout=3)
            finally:
                process.stdin.close()
                process.stdout.close()
        codes.append(code)
        logging.log(logging.INFO if code == 0 else logging.ERROR, "Lượt %s · mã thoát %d", label, code)
    return int(any(codes))


def check_payload(mode: str, directory: Path, sdk_version: str, files: tuple[Path, ...]) -> dict:
    missing = []
    for path in files:
        if not path.is_file() or path.stat().st_size <= 0:
            missing.append(str(path.relative_to(directory)))
    try:
        sdk = distribution("vieneu")
    except PackageNotFoundError:
        sdk = None
    problems = []
    if sdk is None or sdk.version != sdk_version:
        problems.append(f"Cần SDK VieNeu-TTS {sdk_version} trong .venv.")
    if missing:
        problems.append(f"Thiếu tệp mô hình tại {directory}: {', '.join(missing)}.")
    if problems:
        raise RuntimeError(" ".join(problems))

    voice = "Hải Đăng" if mode == "turbo" else "Ái Hân"
    preset_file = sdk.locate_file(f"vieneu/assets/voices_v3_{mode}.json")
    presets = json.loads(preset_file.read_text(encoding="utf-8"))["presets"]
    if voice not in presets:
        raise RuntimeError(f"SDK cục bộ thiếu giọng có sẵn {voice}.")
    logging.info("Đủ %d tệp mô hình cục bộ · %d giọng có sẵn trong SDK · giọng thử %s", len(files), len(presets), voice)
    return presets[voice]


def cpu_settings(requested: str) -> int:
    import onnxruntime
    import psutil
    from numpy._core import _multiarray_umath

    count = psutil.cpu_count(logical=False)
    logical = os.cpu_count() or 1
    if requested == "physical" and count is None:
        raise RuntimeError("Không đo được số nhân vật lý. Chọn --threads 1, 2 hoặc 4.")
    threads = min(count if requested == "physical" else int(requested), logical, 8)
    flags = getattr(_multiarray_umath, "__cpu_features__", {})

    def available(feature):
        state = flags.get(feature)
        return "có" if state else "không" if state is not None else "chưa xác định"

    onnxruntime.disable_telemetry_events()
    logging.info("CPU %s · %s nhân vật lý · %d CPU logic · %d luồng ONNX", platform.processor() or platform.machine(),
                 count or "chưa đo được", logical, threads)
    logging.info("CPU/OS qua NumPy · SSE4.2 %s · AVX %s · AVX2 %s · AVX-512 VNNI %s · AVX-VNNI %s",
                 *(available(name) for name in ("SSE42", "AVX", "AVX2", "AVX512VNNI", "AVXVNNI")))
    memory = psutil.virtual_memory()
    logging.info("RAM khả dụng %.2f / %.2f GiB", memory.available / 1024**3, memory.total / 1024**3)
    if "CPUExecutionProvider" not in onnxruntime.get_available_providers():
        raise RuntimeError("ONNX Runtime không công bố CPUExecutionProvider trên máy này.")
    return threads


def validate_wav(path: Path, sample_rate: int) -> None:
    with wave.open(str(path), "rb") as audio:
        frames = audio.getnframes()
        if ((audio.getnchannels(), audio.getsampwidth(), audio.getframerate(), audio.getcomptype())
                != (1, 2, sample_rate, "NONE") or frames < 1 or len(audio.readframes(frames)) != frames * 2):
            raise RuntimeError(f"WAV cần đủ mẫu PCM16 mono, {sample_rate} Hz: {path.name}.")


def run_turbo(args, tts, output: Path, sample_rate: int) -> None:
    from tools.benchmark_tts import warm_sample

    warm = []
    try:
        with TemporaryDirectory(prefix=".test-tts-", dir=output.parent) as folder:
            candidate = Path(folder) / output.name
            for index in range(args.repeats + 1):
                label = f"lượt đã nạp {index}/{args.repeats}" if index else "lượt đầu nạp Turbo FP32"
                with phase(label, args.timeout):
                    sample = warm_sample(tts, "vieneu-hai-dang", TEXT, candidate)
                    validate_wav(candidate, sample_rate)
                if sample["device"] != "cpu" or sample["model_loads"] != int(index == 0):
                    raise RuntimeError(f"{label}: thiết bị hoặc số lần nạp không khớp phép đo.")
                if index and sample["model_cache_hits"] != 1:
                    raise RuntimeError(f"{label}: chưa thực sự dùng phiên ONNX đã nạp.")
                logging.info("%s · WAV %.3f giây · tổng hợp %.3f giây · RTF %.3f · nạp mô hình %d lần trong %.3f giây",
                             label, sample["audio"]["seconds"], sample["elapsed_seconds"], sample["rtf"],
                             sample["model_loads"], sample["model_load_seconds"])
                logging.info("Thời gian từng công đoạn (giây, có số đo bao gồm công đoạn con) %s",
                             json.dumps({key: round(value, 4) for key, value in sample["phases_seconds"].items()}))
                logging.info("Bộ nhớ trước và sau (byte, số lỗi trang nếu Windows cung cấp) %s",
                             json.dumps({"before": sample["memory_before"], "after": sample["memory_after"]}))
                if index:
                    warm.append(sample)
                else:
                    candidate.replace(output)
                    logging.info("Đã lưu WAV đầu tiên đã xác minh %s", output)
    finally:
        tts.close()
    logging.info("Trung vị %d lượt đã nạp %.3f giây · RTF %.3f", len(warm),
                 median(sample["elapsed_seconds"] for sample in warm), median(sample["rtf"] for sample in warm))


def run_nano(args, directory: Path, threads: int, output: Path) -> None:
    import numpy as np
    from tools.benchmark_tts import audio_stats
    from vieneu.v3nano import V3NanoVieNeuTTS

    class LocalNano(V3NanoVieNeuTTS):
        def _init_watermarker(self):
            pass  # The optional PyTorch watermark model is outside this diagnostic.

    with phase("nạp trọng số và dựng các phiên ONNX Nano", args.timeout):
        tts = LocalNano(onnx_dir=str(directory), threads=threads)
    try:
        if "Ái Hân" not in {voice for _, voice in tts.list_preset_voices()}:
            raise RuntimeError("SDK Nano không cung cấp giọng có sẵn Ái Hân.")
        with TemporaryDirectory(prefix=".test-tts-", dir=output.parent) as folder:
            for steps, target in ((8, output), (16, output.with_stem(output.stem + "_16"))):
                candidate = Path(folder) / target.name
                started = perf_counter()
                with phase(f"suy luận và giải mã Nano {steps} bước", args.timeout):
                    waveform = tts.infer(TEXT, voice="Ái Hân", steps=steps, sway=-1, seed=42, apply_watermark=False)
                inference_seconds = perf_counter() - started
                if waveform.ndim != 1 or not waveform.size or not np.isfinite(waveform).all():
                    raise RuntimeError("Nano trả tín hiệu không hợp lệ.")
                with phase("ghi WAV Nano"):
                    tts.save(waveform, candidate)
                with phase("xác minh WAV Nano"):
                    validate_wav(candidate, tts.sample_rate)
                    duration = audio_stats(candidate)["seconds"]
                candidate.replace(target)
                logging.info("Nano %d bước · WAV %.3f giây · RTF %.3f · tệp %s", steps, duration,
                             inference_seconds / duration, target)
    finally:
        tts.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Kiểm tra VieNeu TTS trực tiếp từ trọng số trên đĩa.")
    parser.add_argument("--engine", choices=("turbo", "nano"), default="turbo")
    parser.add_argument("--model-dir", type=Path, help="Ghi đè thư mục mô hình cục bộ.")
    parser.add_argument("--threads", choices=(*map(str, range(1, 9)), "physical"), default="4")
    parser.add_argument("--repeats", type=int, default=1, help="Số lượt Turbo sau lần nạp đầu tiên.")
    parser.add_argument("--timeout", type=float,
                        help="Giây trước khi ghi stack và thoát. Mặc định 30 khi kiểm tra worker, 180 khi tạo WAV.")
    parser.add_argument("--output", type=Path, help="Tệp WAV đầu ra.")
    parser.add_argument("--profile", type=Path, help="Lưu hồ sơ cProfile nếu lệnh trả quyền điều khiển cho Python.")
    checks = parser.add_mutually_exclusive_group()
    checks.add_argument("--check-only", action="store_true", help="Chỉ kiểm tra môi trường, preset và các tệp mô hình.")
    checks.add_argument("--check-worker-runtime", action="store_true",
                        help="So sánh thứ tự import NumPy và ONNX trong hai tiến trình ẩn như worker.")
    args = parser.parse_args()
    if args.timeout is None:
        args.timeout = 30 if args.check_worker_runtime else 180
    if not 1 <= args.repeats <= 30 or not 1 <= args.timeout <= 3600:
        parser.error("Cần 1–30 lượt đã nạp và timeout 1–3600 giây.")
    output = (args.output or Path("test_output.wav" if args.engine == "turbo" else "test_nano.wav")).resolve()
    if output.suffix.lower() != ".wav":
        parser.error("Tệp đầu ra cần có đuôi .wav.")

    logging.basicConfig(level=logging.INFO, stream=sys.stdout, format="%(asctime)s %(levelname)s %(message)s")
    faulthandler.enable()
    os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1",
                      VIDEO_TTS_DIAGNOSTICS="1")
    profiler = cProfile.Profile() if args.profile else None
    try:
        check_environment()
        if profiler:
            profiler.enable()
        if args.check_worker_runtime:
            return check_worker_runtime(args.timeout)
        from backend.system import MODELS
        from backend.tts_models import VIENEU_SAMPLE_RATE, VIENEU_VERSION, vieneu_files

        turbo = args.engine == "turbo"
        if turbo:
            from backend.ai import VietnameseTTS

            tts = VietnameseTTS(vieneu_dir=args.model_dir)
            directory = tts.vieneu_dir
        else:
            directory = (args.model_dir or MODELS / "vieneu-v3-nano").resolve()
        if directory is None:
            raise RuntimeError("Đường dẫn mô hình không hợp lệ.")
        files = vieneu_files(directory) if turbo else tuple(directory / name for name in NANO_FILES)
        model_error = None
        try:
            with phase("kiểm tra tệp mô hình và hồ sơ giọng", args.timeout):
                preset = check_payload(args.engine, directory, VIENEU_VERSION, files)
        except RuntimeError as error:
            model_error = error
        with phase("kiểm tra ONNX Runtime và tập lệnh CPU", args.timeout):
            threads = cpu_settings(args.threads)
        if model_error:
            raise model_error
        import numpy as np

        embedding = np.asarray(preset["speaker_emb"], dtype=np.float32)
        if embedding.shape != (192,) or not np.isfinite(embedding).all() or not embedding.any():
            raise RuntimeError("Embedding của giọng có sẵn không hợp lệ.")
        if args.check_only:
            logging.info("Kiểm tra tệp và CPU hoàn tất. Chế độ kiểm tra chưa tạo WAV.")
            return 0
        output.parent.mkdir(parents=True, exist_ok=True)
        logging.info("Câu kiểm thử %s", TEXT)
        if turbo:
            os.environ["VIENEU_CPU_THREADS"] = str(threads)
            run_turbo(args, tts, output, VIENEU_SAMPLE_RATE)
        else:
            run_nano(args, directory, threads, output)
        return 0
    except (ImportError, OSError, RuntimeError, ValueError, KeyError, wave.Error, EOFError):
        logging.exception("Kiểm thử TTS thất bại.")
        return 1
    finally:
        if profiler:
            profiler.disable()
            profiler.dump_stats(str(args.profile))


if __name__ == "__main__":
    raise SystemExit(main())
