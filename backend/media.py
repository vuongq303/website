"""Streaming media operations and the BandIt v2 inference adapter."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import suppress
from functools import lru_cache
import hashlib
from io import BytesIO
import json
import logging
import math
import os
from pickle import UnpicklingError
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unicodedata
from pathlib import Path
from typing import Callable, Iterable

from .runtime_logs import redact
from .system import (
    CREATE_NO_WINDOW, ROOT, bandit_assets, bandit_status, executable,
    prepare_child_python, prepare_cuda_dlls, stop_subprocess,
)

Check = Callable[[], None]
Progress = Callable[[float], None]

RATE = 48000
CHANNELS = 2
STEMS = ("dialogue", "music", "effects")
SPEECH_TIMING_REVISION = "speech-stretch-fade-v1"
_SPEECH_FADE_SAMPLES = round(0.008 * RATE)
_SPEECH_TAIL_FLOOR = 0.0001  # −80 dBFS
_IN_MEMORY_SPEECH_SECONDS = 15
BANDIT_CONFIG = "configs/models/bandit-mus64.yaml"
_BANDIT_RUNTIME_REVISION = "mus64-48000-stereo-batch-8s-1s-overlap-v2"
_BANDIT_STEMS = {"dialogue": "speech", "music": "music", "effects": "sfx"}
_FORMATS = "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,wav,mp3"
_LOGGER = logging.getLogger(__name__)


class MediaError(RuntimeError):
    """FFmpeg or the separator could not process the source."""


def _ffmpeg_input(path: Path) -> list[str]:
    return ["-protocol_whitelist", "file,pipe", "-format_whitelist", _FORMATS, "-i", str(path.resolve())]


def _working(path: Path) -> Path:
    return path.with_name(f"{path.stem}.working{path.suffix}")


def _run(
    command: list[str],
    check: Check | None = None,
    progress: Progress | None = None,
    cwd: Path | None = None,
) -> None:
    if check:
        check()
    command, environment = prepare_child_python(command)
    messages: queue.Queue[str | None] = queue.Queue(maxsize=256)
    diagnostics: list[str] = []
    program = Path(command[0]).name
    _LOGGER.debug("Khởi chạy tiến trình xử lý %s.", program)
    try:
        proc = subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace",
            cwd=cwd, env=environment, creationflags=CREATE_NO_WINDOW,
        )
    except OSError as exc:
        detail = redact(exc)
        _LOGGER.warning("Không thể khởi động %s: %s", program, detail)
        raise MediaError(f"Không thể khởi động {program}: {detail}") from exc

    finished = threading.Event()

    def read_output() -> None:
        assert proc.stdout is not None
        with proc.stdout:
            for line in proc.stdout:
                while not finished.is_set():
                    try:
                        messages.put(line.strip(), timeout=0.1)
                        break
                    except queue.Full:
                        continue
        while not finished.is_set():
            try:
                messages.put(None, timeout=0.1)
                break
            except queue.Full:
                continue

    reader = threading.Thread(target=read_output, daemon=True)
    reader.start()
    try:
        while True:
            if check:
                check()
            try:
                line = messages.get(timeout=0.2)
            except queue.Empty:
                continue
            if line is None:
                break
            if line.startswith("out_time_us="):
                try:
                    seconds = max(0.0, int(line.partition("=")[2]) / 1_000_000)
                except ValueError:
                    continue
                if progress:
                    progress(seconds)
            elif line.startswith("bandit_status="):
                message = line.partition("=")[2]
                _LOGGER.log(logging.WARNING if "chuyển sang CPU" in message else logging.INFO, "%s", message)
            elif not line.startswith(("frame=", "fps=", "stream_", "bitrate=", "total_size=",
                                      "out_time_ms=", "out_time=", "dup_frames=", "drop_frames=",
                                      "speed=", "progress=")) and line:
                diagnostics.append(line)
                del diagnostics[:-25]
        if proc.wait() != 0:
            detail = redact("\n".join(diagnostics))[-4500:] or f"mã thoát {proc.returncode}"
            _LOGGER.warning("%s kết thúc với mã %s: %s", program, proc.returncode, detail)
            raise MediaError(f"{program}: {detail}")
    finally:
        finished.set()
        stop_subprocess(proc)
        reader.join(timeout=1)


def _ffmpeg(
    args: list[str],
    check: Check | None = None,
    progress: Progress | None = None,
    cwd: Path | None = None,
) -> None:
    _run(
        [executable("FFMPEG_PATH", "ffmpeg"), "-nostdin", "-hide_banner", "-loglevel", "warning", "-y",
         "-progress", "pipe:1", "-nostats", *args],
        check, progress, cwd,
    )


def _probe(path: Path) -> dict:
    try:
        result = subprocess.run(
            [executable("FFPROBE_PATH", "ffprobe"), "-v", "error", "-show_streams", "-show_format",
             "-of", "json", *_ffmpeg_input(path)],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=60, creationflags=CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        detail = redact(exc)
        _LOGGER.warning("Không thể chạy FFprobe: %s", detail)
        raise MediaError(f"Không thể chạy FFprobe: {detail}") from exc
    if result.returncode:
        detail = redact(result.stderr.strip())[-2000:]
        _LOGGER.warning("FFprobe không thể đọc tệp (mã %s): %s", result.returncode, detail)
        raise MediaError(f"FFprobe không thể đọc tệp: {detail}")
    return json.loads(result.stdout)


def _time(value: str | float | None) -> float:
    if value is None:
        return 0.0
    try:
        seconds = 0.0
        for part in str(value).split(":"):
            seconds = seconds * 60 + float(part)
        return max(0.0, seconds) if math.isfinite(seconds) else 0.0
    except ValueError:
        return 0.0


def _stream_length(stream: dict, container: dict) -> float:
    tags = {key.lower(): value for key, value in stream.get("tags", {}).items()}
    return (_time(stream.get("duration")) or _time(tags.get("duration"))
            or _time(container.get("duration")))


def _track_role(title: str, disposition: dict) -> str | None:
    normalized = unicodedata.normalize("NFKD", title.casefold()).replace("đ", "d")
    normalized = "".join(char for char in normalized if not unicodedata.combining(char))
    normalized = " ".join(re.findall(r"[a-z0-9]+", normalized))
    if any(disposition.get(flag) for flag in ("comment", "visual_impaired", "hearing_impaired")):
        return None
    if re.search(r"\b(?:music and effects|m e|background mix|original mix|full mix)\b", normalized):
        return None
    aliases = {
        "dialogue": r"dialog(?:ue)?|speech|voices?|vocals?|dx|loi thoai(?: goc)?|giong noi",
        "music": r"music(?: only)?|score|soundtrack|mx|nhac(?: nen)?",
        "effects": r"effects?(?: only)?|sfx|fx|ambience|ambience only|hieu ung|am thanh moi truong",
    }
    for role, pattern in aliases.items():
        if re.fullmatch(fr"(?:{pattern})(?: (?:stem|only|track))?", normalized):
            return role
    return None


def probe(path: Path) -> dict:
    data = _probe(Path(path))
    streams = data.get("streams", [])
    container = data.get("format", {})
    video = next((
        item for item in streams
        if item.get("codec_type") == "video" and not item.get("disposition", {}).get("attached_pic")
    ), None)
    if not video:
        raise MediaError("Tệp không có đường hình ảnh video.")
    tracks = []
    for stream in streams:
        if stream.get("codec_type") != "audio":
            continue
        tags = {key.lower(): value for key, value in stream.get("tags", {}).items()}
        title = tags.get("title", tags.get("handler_name", ""))
        disposition = stream.get("disposition", {})
        tracks.append({
            "index": stream["index"],
            "language": tags.get("language", "und"),
            "title": title,
            "channels": stream.get("channels"),
            "codec": stream.get("codec_name"),
            "role": _track_role(title, disposition),
            "default": bool(disposition.get("default")),
            "commentary": bool(disposition.get("comment") or disposition.get("visual_impaired")),
        })
    frame_rate = video.get("avg_frame_rate", "0/0")
    if frame_rate == "0/0":
        frame_rate = video.get("r_frame_rate", "0/0")
    numerator, _, denominator = frame_rate.partition("/")
    fps = _time(numerator) / (_time(denominator) or 1)
    length = _stream_length(video, container)
    if length <= 0:
        raise MediaError("FFprobe không xác định được thời lượng video.")
    return {
        "duration": length,
        "width": video.get("width"),
        "height": video.get("height"),
        "fps": fps,
        "fps_rational": frame_rate,
        "video_codec": video.get("codec_name"),
        "audio_tracks": tracks,
    }


def duration(path: Path) -> float:
    path = Path(path)
    if path.suffix.lower() == ".wav":
        try:
            import soundfile as sf

            info = sf.info(path)
            if info.format in {"WAV", "WAVEX", "RF64"} and info.frames and info.samplerate:
                # Preserve the precision of existing FFprobe-derived checkpoints.
                return round(info.frames / info.samplerate, 6)
        except (ImportError, OSError, RuntimeError):
            pass
    data = _probe(path)
    stream = next(iter(data.get("streams", [])), {})
    return _stream_length(stream, data.get("format", {}))


def _wav_options(rate: int = RATE, channels: int = CHANNELS) -> list[str]:
    return ["-ar", str(rate), "-ac", str(channels), "-c:a", "pcm_s16le", "-rf64", "auto"]


def extract_audio(video, dst, stream=None, check=None, progress=None, total_duration=None) -> None:
    dst = Path(dst)
    working = _working(dst)
    audio_map = f"0:{int(stream)}" if stream is not None else "0:a:0"
    filters = "aresample=async=1:first_pts=0"
    if total_duration is not None:
        filters += f",apad=whole_dur={total_duration:.6f},atrim=duration={total_duration:.6f}"
    try:
        _ffmpeg(
            [*_ffmpeg_input(Path(video)), "-map", audio_map, "-vn", "-af", filters,
             *_wav_options(), str(working)],
            check, progress,
        )
        working.replace(dst)
    finally:
        working.unlink(missing_ok=True)


def extract_window(source, dst, start, length, check=None) -> None:
    dst = Path(dst)
    working = _working(dst)
    try:
        _ffmpeg(
            ["-ss", f"{start:.6f}", *_ffmpeg_input(Path(source)), "-map", "0:a:0",
             "-t", f"{length:.6f}", *_wav_options(16000, 1), str(working)],
            check,
        )
        working.replace(dst)
    finally:
        working.unlink(missing_ok=True)


def _silent_track(dst: Path, length: float, check: Check | None, progress: Progress | None = None) -> None:
    working = _working(dst)
    try:
        _ffmpeg(
            ["-f", "lavfi", "-i", f"anullsrc=r={RATE}:cl=stereo", "-t", f"{length:.6f}",
             *_wav_options(), str(working)],
            check, progress,
        )
        working.replace(dst)
    finally:
        working.unlink(missing_ok=True)


def select_audio_track(tracks: list[dict], requested: int | None) -> dict:
    if not tracks:
        raise MediaError("Video không có đường âm thanh.")
    if requested is not None:
        for track in tracks:
            if track["index"] == requested:
                return track
        raise MediaError(f"Không tìm thấy đường âm thanh số {requested}.")
    return max(tracks, key=lambda track: (
        not track.get("commentary"),
        track.get("role") not in ("music", "effects"),
        track.get("default", False),
        track.get("role") is None,
    ))


def _named_stems(tracks: list[dict], selected: dict, overrides: dict | None) -> dict[str, int]:
    separated = dict(overrides or {})
    available = {track["index"] for track in tracks}
    if not set(separated) <= set(STEMS) or not set(separated.values()) <= available:
        raise MediaError("Chọn các đường âm thanh có trong video.")
    if len(set(separated.values())) != len(separated):
        raise MediaError("Chọn một đường âm thanh riêng cho mỗi stem.")
    language = selected.get("language", "und")
    for stem in STEMS:
        if stem in separated:
            continue
        candidates = [
            track for track in tracks
            if track["role"] == stem and track["index"] not in separated.values()
        ]
        if stem == "dialogue":
            if selected in candidates:
                candidates = [selected]
            elif language != "und":
                candidates = [track for track in candidates if track["language"] == language]
        if len(candidates) == 1:
            separated[stem] = candidates[0]["index"]
    return separated


def existing_stem_tracks(tracks: list[dict], selected: dict, *, mode: str,
                         stem_streams: dict | None = None) -> dict[str, int] | None:
    """Return a complete labeled-track plan without extracting source audio."""
    if mode == "none":
        return None
    named = _named_stems(tracks, selected, stem_streams)
    return named if mode != "bandit" and len(named) == len(STEMS) else None


def _bandit_assets() -> tuple[Path, Path]:
    source, model = bandit_assets()
    status = bandit_status()
    if not status["source_ready"] or not status["checkpoint_ready"]:
        raise MediaError(
            "Mã nguồn hoặc checkpoint-multi chính thức của BandIt v2 chưa được xác minh. "
            "Cài BandIt trong ứng dụng hoặc chạy download_models.bat."
        )
    if missing := status["missing_packages"]:
        raise MediaError("Thiếu thư viện BandIt: " + ", ".join(missing) + ". Chạy install.bat.")
    if incompatible := status["incompatible_packages"]:
        raise MediaError("Phiên bản thư viện BandIt chưa khớp: " + ", ".join(incompatible) + ". Chạy install.bat.")
    return source, model


def separation_cache_identity(info, stream=None, mode="auto", stem_streams=None) -> str | None:
    """Identify the model only for routes that actually invoke BandIt."""
    if mode in {"none", "tracks"}:
        return None
    tracks = info["audio_tracks"]
    if mode != "bandit" and existing_stem_tracks(
        tracks, select_audio_track(tracks, stream), mode=mode, stem_streams=stem_streams,
    ):
        return None
    from .bandit_download import BANDIT_CHECKPOINT_MD5, BANDIT_SOURCE_REVISION

    return f"{BANDIT_SOURCE_REVISION}/{BANDIT_CHECKPOINT_MD5}/{_BANDIT_RUNTIME_REVISION}"


def _separation_cache(job_dir: Path, video: Path, stream: int, source: Path, model: Path) -> Path:
    video_stat, model_stat = video.stat(), model.stat()
    config = (source / BANDIT_CONFIG).read_bytes()
    key = repr((
        _BANDIT_RUNTIME_REVISION, video_stat.st_size, video_stat.st_mtime_ns, stream,
        str(source), str(model), model_stat.st_size, model_stat.st_mtime_ns, config,
    )).encode()
    path = job_dir / "cache" / ("bandit-" + hashlib.sha256(key).hexdigest()[:24])
    path.mkdir(parents=True, exist_ok=True)
    return path


def _duplicate_audio(source: Path, destination: Path, check: Check | None) -> None:
    working = _working(destination)
    try:
        try:
            os.link(source, working)
        except OSError:
            with source.open("rb") as input_file, working.open("wb") as output_file:
                while chunk := input_file.read(1024 * 1024):
                    if check:
                        check()
                    output_file.write(chunk)
        if check:
            check()
        working.replace(destination)
    finally:
        working.unlink(missing_ok=True)


def separate(
    video, job_dir, info, stream=None, device="cpu", mode="auto", check=None,
    progress=None, stem_streams=None, prepared_mix=None,
) -> dict[str, Path]:
    job_dir = Path(job_dir).resolve()
    job_dir.mkdir(parents=True, exist_ok=True)
    outputs = {stem: job_dir / f"{stem}.wav" for stem in STEMS}
    tracks = info["audio_tracks"]
    selected = select_audio_track(tracks, stream)
    length = info["duration"]
    if mode == "none":
        _LOGGER.info("Dùng bản phối gốc cho video dài %.2f giây.", length)
        if prepared_mix is not None:
            _duplicate_audio(Path(prepared_mix), outputs["dialogue"], check)
        else:
            extract_audio(video, outputs["dialogue"], selected["index"], check, None, length)
        _silent_track(outputs["music"], length, check)
        _silent_track(outputs["effects"], length, check, progress)
        return outputs

    named = existing_stem_tracks(tracks, selected, mode=mode, stem_streams=stem_streams)
    if named:
        _LOGGER.info("Tách các đường thoại, nhạc và hiệu ứng đã có cho video dài %.2f giây.", length)
        for position, (stem, output) in enumerate(outputs.items()):
            def report(value: float, offset: int = position) -> None:
                if progress:
                    progress((offset * length + min(value, length)) / len(STEMS))

            extract_audio(video, output, named[stem], check, report, length)
        return outputs
    if mode == "tracks":
        raise MediaError(
            "Không tìm thấy đủ ba đường lời thoại, nhạc và hiệu ứng có nhãn riêng. "
            "Hãy chọn thủ công ba đường hoặc dùng BandIt."
        )
    source, model = _bandit_assets()
    _LOGGER.info("Bắt đầu tách thoại, nhạc và hiệu ứng bằng BandIt cho video dài %.2f giây.", length)
    cache = _separation_cache(job_dir, Path(video), selected["index"], source, model)
    mixed = Path(prepared_mix).resolve() if prepared_mix is not None else cache / "source_audio.wav"
    if not mixed.is_file():
        extract_audio(video, mixed, selected["index"], check, total_duration=length)
    try:
        _run(
            [sys.executable, "-X", "utf8", "-m", "backend.media", "--bandit", str(source), str(model),
             str(mixed), str(job_dir), str(cache), str(device)],
            check, progress, ROOT,
        )
    finally:
        for path in outputs.values():
            _working(path).unlink(missing_ok=True)
    shutil.rmtree(cache, ignore_errors=True)
    _LOGGER.info("BandIt đã xuất đủ ba đường âm thanh.")
    return outputs


def _bandit_cuda_available() -> bool:
    """Probe the PyTorch CUDA runtime used by BandIt in a separate process."""
    try:
        prepare_cuda_dlls()
        import torch

        if not torch.cuda.is_available():
            return False
        torch.zeros(1, device="cuda").cpu()
        return True
    except (ImportError, RuntimeError, OSError, ValueError):
        return False


def validate_bandit_runtime(source: Path | None = None, *, allow_cuda: bool = True) -> dict:
    """Test native imports and the audio stack without loading a checkpoint."""
    try:
        prepare_cuda_dlls()
        import librosa
        import pytorch_lightning
        import soundfile
        import torch
        import torchaudio
        import yaml

        if torch.__version__.split("+")[0] != "2.8.0" or torch.__version__ != torchaudio.__version__:
            raise MediaError("BandIt cần PyTorch và TorchAudio 2.8.0 cùng biến thể CPU hoặc CUDA.")
        if "RF64" not in soundfile.available_formats() or abs(float(librosa.hz_to_midi(440)) - 69) > 0.01:
            raise MediaError("Thư viện âm thanh chưa hỗ trợ đúng RF64 hoặc xử lý dải tần BandIt.")
        if source is not None:
            metadata = yaml.safe_load((source / BANDIT_CONFIG).read_text(encoding="utf-8"))
            if metadata.get("cls") != "Bandit" or metadata["kwargs"].get("n_bands") != 64:
                raise MediaError("Cấu hình BandIt musical-64 chính thức không hợp lệ.")
            sys.path.insert(0, str(source))
            from src.models.bandit.bandit import Bandit

            if not issubclass(Bandit, pytorch_lightning.LightningModule):
                raise MediaError("Không nhận diện được lớp BandIt chính thức.")
    except MediaError:
        raise
    except Exception as error:
        raise MediaError(
            f"Không kiểm tra được thư viện BandIt ({type(error).__name__}). "
            "Chạy trình cài BandIt hoặc check_system.bat để kiểm tra môi trường."
        ) from error
    return {"torch": str(torch.__version__), "torchaudio": str(torchaudio.__version__),
            "device": "cuda" if allow_cuda and _bandit_cuda_available() else "cpu"}


def _load_bandit(source: Path, checkpoint: Path, device: str):
    prepare_cuda_dlls()
    import torch
    import yaml
    from torch.torch_version import TorchVersion

    if str(source) not in sys.path:
        sys.path.insert(0, str(source))
    from src.models.bandit.bandit import Bandit

    config = yaml.safe_load((source / BANDIT_CONFIG).read_text(encoding="utf-8"))
    model = Bandit(fs=RATE, stems=list(_BANDIT_STEMS.values()), **config["kwargs"])
    try:
        with torch.serialization.safe_globals([TorchVersion]):
            checkpoint_data = torch.load(checkpoint, map_location="cpu", weights_only=True)
    except UnpicklingError as error:
        raise MediaError("Không đọc được tensor an toàn từ checkpoint-multi.ckpt chính thức.") from error
    if not isinstance(checkpoint_data, Mapping):
        raise MediaError("Checkpoint-multi không chứa cấu trúc tensor BandIt.")
    state = checkpoint_data.get("state_dict", checkpoint_data)
    if not isinstance(state, Mapping):
        raise MediaError("Checkpoint-multi không chứa state_dict của mô hình BandIt.")
    weights = {key.removeprefix("model."): value for key, value in state.items()
               if isinstance(key, str) and key.startswith("model.")}
    try:
        model.load_state_dict(weights or state, strict=True)
    except (TypeError, RuntimeError) as error:
        raise MediaError("Tensor trong checkpoint-multi không khớp với cấu hình BandIt musical-64.") from error
    return model.eval().to(device)


def _bandit_inference(
    source: Path, checkpoint: Path, mixture: Path, job_dir: Path, cache: Path, device: str,
) -> str:
    from .bandit_download import check_assets

    verified = check_assets(source, checkpoint, verify=True)
    if not verified["ready"]:
        raise MediaError("Không xác minh được mã nguồn hoặc MD5 của checkpoint-multi BandIt.")
    runtime = validate_bandit_runtime(source, allow_cuda=device != "cpu")
    import torch

    actual_device = runtime["device"]
    outputs = {stem: _working(job_dir / f"{stem}.wav") for stem in STEMS}
    try:
        for inference_device in (("cuda", "cpu") if actual_device == "cuda" else ("cpu",)):
            if inference_device == "cpu":
                torch.set_num_threads(min(4, os.cpu_count() or 1))
            print(f"bandit_status=BandIt đang dùng {inference_device.upper()}.", flush=True)
            try:
                _write_bandit_stems(source, checkpoint, mixture, outputs, cache, inference_device)
                break
            except (torch.cuda.OutOfMemoryError, RuntimeError, OSError) as exc:
                if inference_device != "cuda" or not (
                    isinstance(exc, torch.cuda.OutOfMemoryError)
                    or any(word in str(exc).lower() for word in (
                        "cuda", "cudnn", "cublas", "out of memory", "no kernel image",
                    ))
                ):
                    raise
                print("bandit_status=BandIt chuyển sang CPU vì GPU không chạy được mô hình.", flush=True)
            finally:
                if inference_device == "cuda":
                    with suppress(RuntimeError, OSError):
                        torch.cuda.empty_cache()
        for stem, path in outputs.items():
            path.replace(job_dir / f"{stem}.wav")
        return inference_device
    finally:
        for path in outputs.values():
            path.unlink(missing_ok=True)


def _write_bandit_stems(source, checkpoint, mixture, outputs, cache, device) -> None:
    import contextlib

    import numpy as np
    import soundfile as sf
    import torch

    network = None
    window = 8 * RATE
    overlap = RATE
    hop = window - overlap
    ramp = (0.5 - 0.5 * np.cos(np.linspace(0, math.pi, overlap, dtype=np.float32)))[:, None]
    previous = None
    with sf.SoundFile(mixture) as audio, contextlib.ExitStack() as stack, torch.inference_mode():
        if audio.samplerate != RATE or audio.channels != CHANNELS or len(audio) == 0:
            raise MediaError("BandIt cần đầu vào WAV stereo 48 kHz đã trích xuất từ video.")
        output_format = "RF64" if len(audio) * CHANNELS * 2 + 1024 >= 2 ** 32 else "WAV"
        writers = {
            stem: stack.enter_context(sf.SoundFile(
                path, mode="w", samplerate=RATE, channels=CHANNELS, format=output_format, subtype="PCM_16"
            ))
            for stem, path in outputs.items()
        }
        for offset in range(0, len(audio), hop):
            actual_frames = min(window, len(audio) - offset)
            last = offset + actual_frames >= len(audio)
            cached = cache / f"chunk-{offset // hop:08d}.npy"
            expected_shape = (len(STEMS), actual_frames, CHANNELS)
            prediction = None
            if cached.is_file():
                try:
                    saved = np.load(cached, allow_pickle=False)
                    if saved.shape == expected_shape and np.isfinite(saved).all():
                        prediction = saved
                except (OSError, ValueError, EOFError):
                    pass
            if prediction is None:
                if network is None:
                    network = _load_bandit(source, checkpoint, device)
                audio.seek(offset)
                chunk = audio.read(window, dtype="float32", always_2d=True)
                if actual_frames < window:
                    chunk = np.pad(chunk, ((0, window - actual_frames), (0, 0)))
                # BandIt uses a mono input. Treat the stereo channels as independent batch items.
                tensor = torch.from_numpy(chunk.T.copy()).unsqueeze(1).to(device)
                estimates = network({"mixture": {"audio": tensor}})["estimates"]
                prediction = np.stack([
                    estimates[_BANDIT_STEMS[stem]]["audio"].squeeze(1).transpose(0, 1).cpu().numpy()[:actual_frames]
                    for stem in STEMS
                ])
                del estimates, tensor
                if prediction.shape != expected_shape or not np.isfinite(prediction).all():
                    raise RuntimeError(f"BandIt trên {device.upper()} trả về đoạn âm thanh không hợp lệ.")
                temporary = _working(cached)
                np.save(temporary, prediction, allow_pickle=False)
                temporary.replace(cached)
            current = dict(zip(STEMS, prediction, strict=True))
            for stem, samples in current.items():
                boundary = actual_frames if last else hop
                if previous is not None:
                    shared = min(overlap, actual_frames)
                    samples[:shared] = previous[stem][:shared] * (1 - ramp[:shared]) + samples[:shared] * ramp[:shared]
                writers[stem].write(np.clip(samples[:boundary], -1, 1))
            if last:
                print(f"out_time_us={round(len(audio) * 1_000_000 / RATE)}", flush=True)
                break
            previous = {stem: samples[hop:].copy() for stem, samples in current.items()}
            print(f"out_time_us={round((offset + hop) * 1_000_000 / RATE)}", flush=True)


@lru_cache(maxsize=4)
def _has_rubberband(ffmpeg: str) -> bool:
    try:
        result = subprocess.run(
            [ffmpeg, "-hide_banner", "-h", "filter=rubberband"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=5, creationflags=CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and any(
        line.strip() == "Filter rubberband" for line in (result.stdout + result.stderr).splitlines()
    )


def speech_timing_identity() -> str:
    engine = "rubberband" if _has_rubberband(executable("FFMPEG_PATH", "ffmpeg")) else "atempo"
    return f"{SPEECH_TIMING_REVISION}/{engine}"


def _speech_filters(tempo: float, pitch: float, use_rubberband: bool) -> list[str]:
    filters = [f"aresample={RATE}"]
    if abs(tempo - 1) <= 1e-5 and abs(pitch) <= 1e-5:
        return filters

    # Let the stretcher flush its final analysis window past the last phoneme.
    # Only the added quiet tail is removed after inspecting the rendered samples.
    filters.append("apad=pad_dur=0.16")
    ratio = 2 ** (pitch / 12)
    if use_rubberband:
        return [
            *filters,
            f"rubberband=tempo={tempo:.8f}:pitch={ratio:.8f}:transients=mixed:"
            "formant=preserved:pitchq=quality:channels=together",
        ]

    pitch_rate = round(RATE * ratio)
    remaining = tempo / (pitch_rate / RATE)
    if pitch_rate != RATE:
        filters.extend([f"asetrate={pitch_rate}", f"aresample={RATE}"])
    while remaining > 2:
        filters.append("atempo=2")
        remaining /= 2
    while remaining < 0.5:
        filters.append("atempo=0.5")
        remaining *= 2
    if abs(remaining - 1) > 1e-5:
        filters.append(f"atempo={remaining:.8f}")
    return filters


def _resample_speech_in_memory(source: Path) -> BytesIO | None:
    """Use FFmpeg's resampler via PyAV for short PCM16 speech without a subprocess or scratch file."""
    try:
        import av
    except (ImportError, OSError):
        return None
    import soundfile as sf

    output = BytesIO()
    try:
        resampler = av.AudioResampler(format="flt", layout="stereo", rate=RATE)
        with av.open(str(source), format="wav") as container, sf.SoundFile(
            output, "w", RATE, CHANNELS, subtype="FLOAT", format="WAV",
        ) as writer:
            for frame in container.decode(audio=0):
                estimated = writer.tell() + math.ceil(frame.samples * RATE / frame.sample_rate)
                if estimated > RATE * (_IN_MEMORY_SPEECH_SECONDS + 1):
                    return None
                for converted in resampler.resample(frame):
                    writer.write(converted.to_ndarray().reshape(-1, CHANNELS))
            for converted in resampler.resample(None):
                writer.write(converted.to_ndarray().reshape(-1, CHANNELS))
            if not writer.tell():
                return None
    except (av.FFmpegError, OSError, RuntimeError, ValueError):
        return None
    output.seek(0)
    return output


def _finish_speech_clip(raw: Path | BytesIO, output: Path, nominal_frames: int, check: Check | None) -> int:
    import numpy as np
    import soundfile as sf

    block_size = RATE * 4
    with sf.SoundFile(raw) as reader:
        rendered_frames = len(reader)
        if not rendered_frames:
            raise MediaError("FFmpeg đã tạo giọng đọc rỗng.")
        end = nominal_frames
        reader.seek(min(nominal_frames, rendered_frames))
        # Scan only the added tail. A low threshold keeps quiet fricatives and
        # breath instead of clipping to an estimated end time.
        while reader.tell() < rendered_frames:
            if check:
                check()
            offset = reader.tell()
            block = reader.read(block_size, dtype="float32", always_2d=True)
            if len(block) == 0:
                break
            positions = np.flatnonzero(np.any(np.abs(block) > _SPEECH_TAIL_FLOOR, axis=1))
            if positions.size:
                end = max(end, offset + int(positions[-1]) + 1 + _SPEECH_FADE_SAMPLES)
        fade = min(_SPEECH_FADE_SAMPLES, end // 4)
        ramp = np.sin(np.linspace(0.0, math.pi / 2, fade, dtype=np.float32)) ** 2
        output_format = "RF64" if end * CHANNELS * 4 + 1024 >= 2 ** 32 else "WAV"
        reader.seek(0)
        with sf.SoundFile(output, "w", RATE, CHANNELS, subtype="FLOAT", format=output_format) as writer:
            for offset in range(0, end, block_size):
                if check:
                    check()
                count = min(block_size, end - offset)
                block = reader.read(count, dtype="float32", always_2d=True)
                if len(block) != count:
                    block = np.pad(block, ((0, count - len(block)), (0, 0)))
                if offset < fade:
                    first = min(count, fade - offset)
                    block[:first] *= ramp[offset:offset + first, None]
                if offset + count > end - fade:
                    first = max(0, end - fade - offset)
                    ramp_start = offset + first - (end - fade)
                    block[first:] *= ramp[::-1][ramp_start:ramp_start + count - first, None]
                writer.write(block)
    return end


def transform_speech(source, destination, *, tempo=1.0, pitch=0.0, check=None) -> float:
    """Retime speech without changing its pitch by default, and report the actual length."""
    import soundfile as sf

    if not 0.25 <= tempo <= 4 or not -12 <= pitch <= 12:
        raise MediaError("Tốc độ hoặc cao độ giọng nằm ngoài phạm vi hỗ trợ.")
    source, destination = Path(source), Path(destination).resolve()
    info = sf.info(source)
    if not info.frames or not info.samplerate:
        raise MediaError("Giọng đọc nguồn không có mẫu âm thanh.")
    nominal = max(1, round(info.frames * RATE / (info.samplerate * tempo)))
    if check:
        check()
    adjusted = abs(tempo - 1) > 1e-5 or abs(pitch) > 1e-5
    use_rubberband = adjusted and _has_rubberband(executable("FFMPEG_PATH", "ffmpeg"))
    with tempfile.TemporaryDirectory(prefix="retime-", dir=destination.parent) as directory:
        completed = Path(directory) / "speech.wav"
        raw = None
        if (
            not adjusted and info.format == "WAV" and info.subtype == "PCM_16" and info.channels == 1
            and info.frames <= info.samplerate * _IN_MEMORY_SPEECH_SECONDS
        ):
            raw = _resample_speech_in_memory(source)
        if raw is None:
            raw = Path(directory) / "stretched.wav"
            output_args = ["-ar", str(RATE), "-ac", str(CHANNELS), "-c:a", "pcm_f32le", "-rf64", "auto", str(raw)]
            input_args = [*_ffmpeg_input(source), "-map", "0:a:0", "-af"]
            try:
                _ffmpeg([*input_args, ",".join(_speech_filters(tempo, pitch, use_rubberband)), *output_args], check)
            except MediaError as error:
                if not use_rubberband or "rubberband" not in str(error).lower():
                    raise
                _LOGGER.warning("Rubber Band gặp lỗi khi đổi tốc độ. Dùng bộ lọc atempo.")
                _ffmpeg([*input_args, ",".join(_speech_filters(tempo, pitch, False)), *output_args], check)
        frames = _finish_speech_clip(raw, completed, nominal, check)
        if check:
            check()
        completed.replace(destination)
    return frames / RATE


def build_dialogue(clips, dst, total_duration, check=None, progress=None) -> None:
    """Render time-adjusted speech clips and mix coincident dialogue with bounded memory."""
    import numpy as np
    import soundfile as sf

    dst = Path(dst).resolve()
    working = _working(dst)
    count = max(1, round(total_duration * RATE))
    block_size = 4 * RATE
    output_format = "RF64" if count * CHANNELS * 4 + 1024 >= 2 ** 32 else "WAV"
    try:
        with tempfile.TemporaryDirectory(prefix="dub-", dir=dst.parent) as workspace:
            prepared = []
            for number, clip in enumerate(clips):
                start = max(0, round(float(clip["start"]) * RATE))
                volume = float(clip.get("volume", 1.0))
                if not 0 <= volume <= 2:
                    raise MediaError("Âm lượng đoạn thoại phải từ 0 đến 200%.")
                if clip.get("prepared"):
                    rendered = Path(clip["path"])
                else:
                    rendered = Path(workspace) / f"{number}.wav"
                    transform_speech(
                        clip["path"], rendered, tempo=float(clip.get("tempo", 1)),
                        pitch=float(clip.get("pitch", 0)), check=check,
                    )
                info = sf.info(rendered)
                if info.samplerate != RATE or info.channels != CHANNELS or not info.frames:
                    raise MediaError("Đoạn thoại đã xử lý phải là WAV stereo 48 kHz.")
                if start + info.frames > count + 1:
                    raise MediaError("Đoạn thoại vượt cuối video. Dời hoặc rút gọn câu để giữ trọn lời.")
                # An exact time on the timeline can round up by one sample.
                start = max(0, min(start, count - info.frames))
                prepared.append((start, start + info.frames, rendered, volume))
            prepared.sort(key=lambda clip: clip[0])

            with sf.SoundFile(
                working, mode="w", samplerate=RATE, channels=CHANNELS, format=output_format, subtype="FLOAT",
            ) as writer:
                active = []
                index = 0
                for offset in range(0, count, block_size):
                    if check:
                        check()
                    stop = min(offset + block_size, count)
                    combined = np.zeros((stop - offset, CHANNELS), dtype=np.float32)
                    active = [clip for clip in active if clip[1] > offset]
                    while index < len(prepared) and prepared[index][0] < stop:
                        active.append(prepared[index])
                        index += 1
                    for start, end, rendered, volume in active:
                        first = max(start, offset)
                        last = min(end, stop)
                        if last <= first:
                            continue
                        with sf.SoundFile(rendered) as clip_file:
                            clip_file.seek(first - start)
                            combined[first - offset:last - offset] += clip_file.read(
                                last - first, dtype="float32", always_2d=True,
                            ) * volume
                    writer.write(combined)
                    if progress:
                        progress(stop / RATE)
        working.replace(dst)
    finally:
        working.unlink(missing_ok=True)


def mix_audio(stems, dst, levels, total_duration, check=None, progress=None) -> None:
    dst = Path(dst).resolve()
    working = _working(dst)
    if not stems:
        raise MediaError("Không có đường âm thanh để trộn.")
    args = []
    filters = []
    for name, source in stems.items():
        gain = float(levels.get(name, 0 if name == "dialogue" else 100))
        if not 0 <= gain <= 150:
            raise MediaError("Âm lượng phải trong khoảng 0–150%.")
        input_index = len(filters)
        args.extend(_ffmpeg_input(Path(source)))
        filters.append(
            f"[{input_index}:a:0]aresample={RATE},aformat=channel_layouts=stereo,volume={gain / 100:.6f}[a{input_index}]"
        )
    labels = "".join(f"[a{index}]" for index in range(len(filters)))
    filters.append(
        f"{labels}amix=inputs={len(filters)}:normalize=0:duration=longest:dropout_transition=0,"
        f"alimiter=limit=0.84:attack=5:release=75:level=0:latency=1,apad=whole_dur={total_duration:.6f},"
        f"atrim=duration={total_duration:.6f}[mix]"
    )
    try:
        _ffmpeg(
            [*args, "-filter_complex", ";".join(filters), "-map", "[mix]", *_wav_options(), str(working)],
            check, progress,
        )
        working.replace(dst)
        _LOGGER.info("Đã hòa âm %s đường cho %.2f giây video.", len(stems), total_duration)
    finally:
        working.unlink(missing_ok=True)


def _timestamp(seconds: float, fmt: str) -> str:
    resolution = 100 if fmt == "ass" else 1000
    value = max(0, round(seconds * resolution))
    span, fraction = divmod(value, resolution)
    hh, rest = divmod(span, 3600)
    mm, ss = divmod(rest, 60)
    if fmt == "ass":
        return f"{hh}:{mm:02}:{ss:02}.{fraction:02}"
    separator = "," if fmt == "srt" else "."
    return f"{hh:02}:{mm:02}:{ss:02}{separator}{fraction:03}"


_ASS_HEADER = """[Script Info]
ScriptType: v4.00+
PlayResX: 1920
PlayResY: 1080
WrapStyle: 0

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,54,&H00FFFFFF,&H000000FF,&H00000000,&H68000000,-1,0,0,0,100,100,0,0,1,3,1,2,64,64,60,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def write_subtitles(segments: Iterable[dict], directory: Path) -> dict[str, Path]:
    from html import escape

    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    files = {fmt: directory / f"subtitles.{fmt}" for fmt in ("srt", "vtt", "ass")}
    segments = sorted(
        (item for item in segments if (item.get("translation") or "").strip()),
        key=lambda item: item["start"],
    )
    for fmt, path in files.items():
        working = _working(path)
        with working.open("w", encoding="utf-8", newline="\n") as subtitles:
            if fmt == "vtt":
                subtitles.write("WEBVTT\n\n")
            elif fmt == "ass":
                subtitles.write(_ASS_HEADER)
            for number, item in enumerate(segments, start=1):
                start = float(item["start"])
                end = max(start + (0.010 if fmt == "ass" else 0.001), float(item["end"]))
                a, b = _timestamp(start, fmt), _timestamp(end, fmt)
                lines = [line.strip() for line in item["translation"].splitlines() if line.strip()]
                if fmt == "ass":
                    safe_lines = [line.translate(str.maketrans({"\\": "＼", "{": "｛", "}": "｝"})) for line in lines]
                    ass_text = r"\N".join(safe_lines)
                    subtitles.write(f"Dialogue: 0,{a},{b},Default,,0,0,0,,{ass_text}\n")
                else:
                    text = "\n".join(escape(line, quote=False) for line in lines)
                    prefix = f"{number}\n" if fmt == "srt" else ""
                    subtitles.write(f"{prefix}{a} --> {b}\n{text}\n\n")
        working.replace(path)
    return files


def export_video(
    video, mixed, dst, subtitles=None, subtitle_mode="none", keep_original=False,
    original_stream=None, total_duration=None, check=None, progress=None,
) -> str:
    video, dst = Path(video).resolve(), Path(dst).resolve()
    working = _working(dst)
    is_mp4 = dst.suffix.lower() == ".mp4"
    if not is_mp4 and dst.suffix.lower() != ".mkv":
        raise MediaError("Định dạng xuất phải là MP4 hoặc MKV.")
    info = probe(video)
    args = [*_ffmpeg_input(video), *_ffmpeg_input(Path(mixed))]
    mapping = ["-map", "0:V:0", "-map", "1:a:0"]
    metadata = ["-metadata:s:a:0", "language=vie", "-metadata:s:a:0", "title=Tiếng Việt"]
    metadata += ["-disposition:a:0", "default"]
    if keep_original:
        track = select_audio_track(info["audio_tracks"], original_stream)
        mapping += ["-map", f"0:{track['index']}"]
        metadata += [
            "-metadata:s:a:1", f"language={track['language']}",
            "-metadata:s:a:1", "title=Âm thanh gốc", "-disposition:a:1", "0",
        ]
        length = info["duration"] if total_duration is None else total_duration
        metadata += ["-filter:a:1", f"apad=whole_dur={length:.6f},atrim=duration={length:.6f}"]
    if subtitle_mode == "soft":
        fmt = "srt" if is_mp4 else "ass"
        if not subtitles or fmt not in subtitles:
            raise MediaError("Thiếu tệp phụ đề đã tạo.")
        args += [
            "-protocol_whitelist", "file,pipe", "-i", str(Path(subtitles[fmt]).resolve()),
        ]
        mapping += ["-map", "2:s:0"]
        metadata += ["-c:s", "mov_text" if is_mp4 else "ass", "-metadata:s:s:0", "language=vie"]
    audio = ["-c:a", "aac", "-b:a", "192k"]
    container = ["-movflags", "+faststart"] if is_mp4 else []
    width, height = info["width"] or 0, info["height"] or 0
    pixel_format = "yuv444p" if (width % 2 or height % 2) else "yuv420p"
    encoding = [
        "-c:v", "libx264", "-preset", "fast", "-crf", "18", "-pix_fmt", pixel_format,
        "-fps_mode", "passthrough",
    ]
    try:
        if subtitle_mode == "burn":
            if not subtitles or "ass" not in subtitles:
                raise MediaError("Thiếu tệp ASS để chèn phụ đề vào hình ảnh.")
            with tempfile.TemporaryDirectory(prefix="subtitles-", dir=dst.parent) as workspace:
                shutil.copyfile(subtitles["ass"], Path(workspace) / "burn.ass")
                _ffmpeg(
                    [*args, *mapping, *metadata, *audio, "-vf", "subtitles=filename=burn.ass",
                     *encoding, *container, str(working)], check, progress, Path(workspace),
                )
            result = "encode"
        else:
            try:
                _ffmpeg(
                    [*args, *mapping, *metadata, *audio, "-c:v", "copy", *container, str(working)],
                    check, progress,
                )
                result = "copy"
            except MediaError as exc:
                reason = str(exc).lower()
                if not any(message in reason for message in (
                    "not currently supported in container", "not supported in the official specification",
                    "could not find tag for codec",
                    "codec not supported",
                )):
                    raise
                _ffmpeg(
                    [*args, *mapping, *metadata, *audio, *encoding, *container, str(working)],
                    check, progress,
                )
                result = "encode"
        working.replace(dst)
        _LOGGER.info("Đã xuất %s với hình ảnh %s và phụ đề %s.",
                     dst.suffix.lstrip(".").upper(), result, subtitle_mode)
        return result
    finally:
        working.unlink(missing_ok=True)


if __name__ == "__main__" and len(sys.argv) == 8 and sys.argv[1] == "--bandit":
    _bandit_inference(*(Path(argument) for argument in sys.argv[2:7]), sys.argv[7])
