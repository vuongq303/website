"""Local speech, language, and voice synthesis adapters."""

from __future__ import annotations

import bisect
import hashlib
import importlib.util
import json
import logging
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.request import Request

from .model_manager import TTS_MODELS, asset_stamp, inference_threads, performance_mode
from .system import (
    CREATE_NO_WINDOW, MODELS, ROOT, cuda_device_count, executable, model_reference,
    ollama_opener, ollama_url, prepare_child_python, prepare_cuda_dlls, resolve_local_path, stop_subprocess,
)
from .tts_models import (
    VIENEU_EMOTIONS, VIENEU_SAMPLE_RATE, VIENEU_VERSION, VieNeuError, VieNeuPresets, measure_tts_phase,
    spoken_text, vieneu_available, vieneu_files, vieneu_streaming_files, vieneu_voices,
)


class AIError(RuntimeError):
    """An actionable problem with a local AI engine."""


class _RetryOnCPU(AIError):
    pass


Progress = Callable[[float], None]
Check = Callable[[], None]
_LOGGER = logging.getLogger(__name__)


def _free_torch_cache() -> None:
    torch = sys.modules.get("torch")
    if torch is not None and torch.cuda.is_initialized():
        try:
            torch.cuda.empty_cache()
        except (OSError, RuntimeError):
            pass


class Transcriber:
    def __init__(self, model: str | None = None, device: str | None = None):
        self.model_name = model or model_reference("WHISPER_MODEL", "small")
        self.requested_device = device or os.getenv("WHISPER_DEVICE", "auto")
        if self.requested_device not in {"auto", "cpu", "cuda"}:
            raise AIError("Thiết bị Whisper phải là auto, cpu hoặc cuda.")
        self.device: str | None = None
        self._whisper = None
        self._speaker_pipeline = None
        self._speaker_device = "cpu"

    def _load_whisper(self, device: str):
        prepare_cuda_dlls()
        try:
            from faster_whisper import WhisperModel
        except (ImportError, OSError) as error:
            raise AIError("Hãy cài faster-whisper trong môi trường Python của ứng dụng.") from error

        if Path(self.model_name).is_absolute() and not Path(self.model_name).is_dir():
            raise AIError("Thiếu mô hình Faster-Whisper cục bộ. Hãy chạy download_models.bat.")
        try:
            self._whisper = WhisperModel(
                self.model_name,
                device=device,
                compute_type="int8" if device == "cpu" else "float16",
            )
        except Exception as error:
            if self.requested_device == "auto" and device == "cuda" and self._is_cuda_error(error):
                return self._load_whisper("cpu")
            raise AIError(
                f"Faster-Whisper chưa tải được mô hình {self.model_name} trên {device}: {error}"
            ) from error
        self.device = device
        return self._whisper

    @staticmethod
    def _is_cuda_error(error: Exception) -> bool:
        message = str(error).lower()
        return any(word in message for word in ("cuda", "cudnn", "cublas", "gpu", "float16", "out of memory"))

    def _transcription_events(self, path: str | Path, language: str):
        try:
            source_language = None if language == "auto" else language
            stream, info = self._whisper.transcribe(str(path), language=source_language, vad_filter=True, beam_size=5)
            yield info
            yield from stream
        except Exception as error:
            if self.requested_device == "auto" and self.device == "cuda" and self._is_cuda_error(error):
                raise _RetryOnCPU from error
            raise AIError(f"Faster-Whisper không thể nhận dạng tệp âm thanh: {error}") from error

    def transcribe(
        self,
        path: str | Path,
        language: str = "auto",
        diarize: bool = False,
        *,
        progress: Progress | None = None,
    ) -> dict:
        if self._whisper is None:
            device = self.requested_device
            if device == "auto":
                device = "cuda" if cuda_device_count() else "cpu"
            self._load_whisper(device)

        if progress:
            progress(0.0)
        transcription_share = 0.8 if diarize else 1.0
        segments = []
        while True:
            events = self._transcription_events(path, language)
            try:
                info = next(events)
                duration = float(info.duration)
                for segment in events:
                    text = segment.text.strip()
                    if text:
                        segments.append(
                            {"start": float(segment.start), "end": float(segment.end), "text": text, "speaker": None}
                        )
                    if progress and duration > 0:
                        progress(transcription_share * min(1.0, segment.end / duration))
                break
            except _RetryOnCPU:
                self._whisper = None
                segments.clear()
                self._load_whisper("cpu")

        if diarize and segments:
            if progress:
                progress(transcription_share)
            segments = self.diarize(path, segments)
        if progress:
            progress(1.0)
        return {"language": info.language, "duration": duration, "segments": segments}

    def diarize(self, path: str | Path, segments: list[dict], *, progress: Progress | None = None) -> list[dict]:
        if not segments:
            if progress:
                progress(1.0)
            return []
        if progress:
            progress(0.0)
        prepare_cuda_dlls()
        try:
            import torch
            from faster_whisper.audio import decode_audio
            from pyannote.audio import Pipeline
            from pyannote.audio.telemetry import set_telemetry_metrics
        except (ImportError, OSError) as error:
            raise AIError("Hãy cài gói tùy chọn pyannote.audio 4.x và PyTorch để phân biệt người nói.") from error

        model = model_reference("PYANNOTE_MODEL", "pyannote/speaker-diarization-community-1")
        if self._speaker_pipeline is None:
            try:
                set_telemetry_metrics(False)
                local_path = Path(model).expanduser()
                if local_path.exists():
                    self._speaker_pipeline = Pipeline.from_pretrained(local_path)
                else:
                    self._speaker_pipeline = Pipeline.from_pretrained(model, token=os.getenv("HF_TOKEN"))
                if self._speaker_pipeline is None:
                    raise RuntimeError("Không tìm thấy mô hình.")
                use_cuda = self.requested_device == "cuda"
                if self.requested_device == "auto" and self.device != "cpu":
                    use_cuda = torch.cuda.is_available()
                if use_cuda:
                    try:
                        self._speaker_pipeline.to(torch.device("cuda"))
                        self._speaker_device = "cuda"
                    except Exception as error:
                        if self.requested_device != "auto" or not self._is_cuda_error(error):
                            raise
                        self._speaker_pipeline.to(torch.device("cpu"))
                        _free_torch_cache()
            except Exception as error:
                self._speaker_pipeline = None
                raise AIError(
                    "Không tải được pyannote. Hãy trỏ PYANNOTE_MODEL tới thư mục mô hình đã tải, "
                    "hoặc chấp nhận điều khoản mô hình trên Hugging Face và thiết lập HF_TOKEN."
                ) from error

        try:
            # Decode through PyAV so TorchCodec's platform-specific FFmpeg setup is not required.
            signal = decode_audio(str(path), sampling_rate=16000)
            waveform = torch.from_numpy(signal).unsqueeze(0)
            inputs = {"waveform": waveform, "sample_rate": 16000}
            try:
                output = self._speaker_pipeline(inputs)
            except Exception as error:
                if self.requested_device != "auto" or self._speaker_device != "cuda" or not self._is_cuda_error(error):
                    raise
                self._speaker_pipeline.to(torch.device("cpu"))
                self._speaker_device = "cpu"
                _free_torch_cache()
                output = self._speaker_pipeline(inputs)
            annotation = output.exclusive_speaker_diarization
            turns = sorted(
                (float(turn.start), float(turn.end), label)
                for turn, _, label in annotation.itertracks(yield_label=True)
            )
        except Exception as error:
            raise AIError(f"pyannote không thể phân biệt người nói: {error}") from error

        ends = [end for _, end, _ in turns]
        annotated = []
        for segment in segments:
            speaker = None
            start, end = segment["start"], segment["end"]
            best_overlap = 0.0
            index = bisect.bisect_right(ends, start)
            while index < len(turns) and turns[index][0] < end:
                turn_start, turn_end, label = turns[index]
                overlap = min(end, turn_end) - max(start, turn_start)
                if overlap > best_overlap:
                    best_overlap, speaker = overlap, label
                index += 1
            annotated.append({**segment, "speaker": speaker})
        if progress:
            progress(1.0)
        return annotated

    def close(self) -> None:
        self._whisper = None
        self._speaker_pipeline = None
        self.device = None
        self._speaker_device = "cpu"
        _free_torch_cache()


class OllamaClient:
    def __init__(self, url: str | None = None, model: str | None = None, *, timeout: float = 300):
        try:
            self.url = ollama_url(url)
        except ValueError as error:
            raise AIError(str(error)) from error
        self.model = model or os.getenv("OLLAMA_MODEL", "qwen2.5:7b")
        if self.model.endswith((":cloud", "-cloud")):
            raise AIError("Hãy chọn một mô hình Ollama đã được tải xuống máy.")
        self.timeout = timeout
        self._opener = ollama_opener()
        self._used = False

    def _post(self, route: str, payload: dict, timeout: float) -> dict:
        request = Request(
            self.url + route,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with self._opener.open(request, timeout=timeout) as response:
            return json.load(response)

    def chat(self, messages: list[dict], *, json_output: bool | dict = False) -> str:
        keep_alive = os.getenv("OLLAMA_KEEP_ALIVE", "5m")
        payload = {
            "model": self.model,
            "messages": messages,
            "stream": False,
            "keep_alive": 0 if keep_alive == "0" else keep_alive,
        }
        if json_output:
            payload["format"] = json_output if isinstance(json_output, dict) else "json"
            payload["options"] = {"temperature": 0.1}

        try:
            self._used = True
            result = self._post("/api/chat", payload, self.timeout)
            content = result["message"]["content"]
            if not isinstance(content, str) or not content.strip():
                raise ValueError("Phản hồi không có nội dung.")
            return content.strip()
        except HTTPError as error:
            if error.code == 404:
                raise AIError(
                    f"Ollama chưa có mô hình {self.model}. Hãy chạy ollama pull {self.model}."
                ) from error
            raise AIError(f"Ollama trả về mã HTTP {error.code} cho mô hình {self.model}.") from error
        except (URLError, TimeoutError, OSError) as error:
            raise AIError(f"Không kết nối được với Ollama tại {self.url}.") from error
        except (ValueError, KeyError, TypeError) as error:
            raise AIError("Ollama trả về phản hồi không hợp lệ hoặc để trống nội dung.") from error

    def close(self) -> None:
        if self._used:
            self._used = False
            try:
                self._post("/api/generate", {"model": self.model, "keep_alive": 0, "stream": False}, timeout=3)
            except (OSError, ValueError):
                pass


_PIPER_VOICES = (
    ("vi_VN-vais1000-medium", "VAIS 1000", True, 22_050, "CC BY 4.0"),
    ("vi_VN-25hours_single-low", "25hours Single", False, 16_000, None),
    ("vi_VN-vivos-x_low", "VIVOS", False, 16_000, "CC BY-NC-SA 4.0"),
)
_VIVOS = "vi_VN-vivos-x_low"
_DOWNLOADABLE_PIPER = {"vi_VN-vais1000-medium", _VIVOS}

_ESPEAK_VOICES = (
    ("espeak-vi-north-female", "Bắc · Nữ", "female", "Miền Bắc", "vi+f3"),
    ("espeak-vi-north-male", "Bắc · Nam", "male", "Miền Bắc", "vi+m3"),
    ("espeak-vi-central-female", "Trung · Nữ", "female", "Miền Trung", "vi-vn-x-central+f3"),
    ("espeak-vi-central-male", "Trung · Nam", "male", "Miền Trung", "vi-vn-x-central+m3"),
    ("espeak-vi-south-female", "Nam · Nữ", "female", "Miền Nam", "vi-vn-x-south+f3"),
    ("espeak-vi-south-male", "Nam · Nam", "male", "Miền Nam", "vi-vn-x-south+m3"),
)


class VietnameseTTS:
    def __init__(self, voice_dir: str | Path | None = None, *, vieneu_dir: str | Path | None = None):
        self.voice_dir = self._voice_directory(voice_dir or os.getenv("PIPER_VOICE_DIR") or MODELS / "piper")
        self.vieneu_dir = self._voice_directory(
            vieneu_dir or os.getenv("VIENEU_MODEL_DIR") or MODELS / "vieneu-v3-turbo"
        )
        self._models = TTS_MODELS
        self._loaded_keys = set()
        self._cache_keys = {}
        self._last_phase_seconds: dict[str, float] = {}

    @staticmethod
    def _voice_directory(path):
        try:
            return resolve_local_path(path)
        except (OSError, RuntimeError, ValueError):
            return None

    def _piper_files(self, voice: str) -> tuple[Path, ...]:
        if self.voice_dir is None:
            return ()
        return self.voice_dir / f"{voice}.onnx", self.voice_dir / f"{voice}.onnx.json"

    def _piper_installed(self, voice: str) -> bool:
        files = self._piper_files(voice)
        try:
            return (
                bool(files) and all(path.is_file() and path.stat().st_size > 0 for path in files)
                and importlib.util.find_spec("piper_tts") is not None
            )
        except OSError:
            return False

    def _piper_sample_rate(self, voice: str) -> int | None:
        audio = self._piper_config(voice).get("audio", {})
        try:
            return int(audio["sample_rate"])
        except (KeyError, ValueError, TypeError):
            return None

    def _piper_config(self, voice: str) -> dict:
        files = self._piper_files(voice)
        try:
            if files:
                with files[1].open(encoding="utf-8") as handle:
                    config = json.load(handle)
                    if isinstance(config, dict):
                        return config
        except (OSError, ValueError, TypeError):
            pass
        return {}

    @staticmethod
    def _piper_selection(voice: str) -> tuple[str, int | None] | None:
        if voice == _VIVOS:
            return _VIVOS, 0
        if voice.startswith(f"{_VIVOS}--"):
            index = voice.removeprefix(f"{_VIVOS}--")
            if index.isascii() and index.isdecimal() and 1 <= len(index) <= 2:
                speaker = int(index)
                if 1 <= speaker <= 64 and str(speaker) == index:
                    return _VIVOS, speaker
        if any(voice == item[0] for item in _PIPER_VOICES):
            return voice, None
        return None

    @staticmethod
    def _espeak_binary() -> str | None:
        configured = executable("ESPEAK_NG", "espeak-ng")
        command = shutil.which(configured)
        if command or os.name != "nt" or configured.lower() not in {"espeak-ng", "espeak-ng.exe"}:
            return command
        for parent in ("ProgramFiles", "ProgramFiles(x86)"):
            if base := os.getenv(parent):
                candidate = Path(base) / "eSpeak NG" / "espeak-ng.exe"
                if candidate.is_file():
                    return str(candidate)
        return None

    def _piper_voices(self, include_downloadable: bool) -> list[dict]:
        has_runtime = self.voice_dir is not None and importlib.util.find_spec("piper_tts") is not None
        voices = []
        for model, name, automatic, nominal_rate, license_name in _PIPER_VOICES:
            installed = self._piper_installed(model)
            if not installed and not (include_downloadable and has_runtime and model in _DOWNLOADABLE_PIPER):
                continue
            base = {
                "id": model, "name": name, "model_id": model, "language": "vi", "gender": "unknown",
                "region": "Việt Nam", "style": None, "age": None, "timbre": None, "engine": "piper",
                "quality": "neural", "automatic": automatic, "available": installed,
                "availability": "installed" if installed else "downloadable",
                "sample_rate": self._piper_sample_rate(model) or nominal_rate,
                "emotion_cues": False, "emotion_options": [], "data_license": license_name,
            }
            if model != _VIVOS:
                voices.append(base)
                continue
            if not installed:
                voices.append({**base, "description": "65 giọng từ dữ liệu VIVOS (phi thương mại)."})
                continue
            config = self._piper_config(model)
            count, speakers = config.get("num_speakers"), config.get("speaker_id_map")
            if type(count) is not int or count < 1 or not isinstance(speakers, dict):
                voices.append(base)
                continue
            ids = {index: label for label, index in speakers.items() if type(index) is int and 0 <= index < min(65, count)}
            if not ids:
                voices.append(base)
            for speaker, label in sorted(ids.items()):
                voices.append({
                    **base, "id": f"{model}--{speaker}" if speaker else model, "name": f"VIVOS · {label}",
                    "speaker_id": speaker, "description": "Giọng VIVOS từ dữ liệu phi thương mại.",
                })
        return voices

    def voices(self, *, include_downloadable: bool = False) -> list[dict]:
        legacy = [
            {
                "id": voice, "name": f"{name} (eSpeak NG)", "language": "vi", "gender": gender, "region": region,
                "style": None, "age": None, "timbre": None, "description": "Giọng cổ điển cho dự án tương thích.",
                "engine": "espeak-ng", "quality": "legacy", "automatic": False, "available": True,
                "availability": "installed", "sample_rate": None, "emotion_cues": False, "emotion_options": [],
            }
            for voice, name, gender, region, _ in _ESPEAK_VOICES
        ] if self._espeak_binary() else []
        return sorted(
            vieneu_voices(self.vieneu_dir, include_downloadable=include_downloadable)
            + self._piper_voices(include_downloadable) + legacy,
            key=lambda voice: (not voice["available"], not voice["automatic"], voice["quality"] != "neural"),
        )

    def cache_key(self, voice: str, *, revision: str = "tts-4") -> str:
        key = (voice, revision)
        if voice.startswith("vieneu-"):
            files, engine = vieneu_files(self.vieneu_dir), f"vieneu-v3turbo-{VIENEU_VERSION}"
            if revision != "tts-3":
                files += vieneu_streaming_files(self.vieneu_dir)
        elif voice.startswith("espeak-"):
            binary = self._espeak_binary()
            files, engine = (Path(binary),) if binary else (), "espeak-ng"
        else:
            selected = self._piper_selection(voice)
            files, engine = self._piper_files(selected[0]) if selected else (), "piper-1.9"
        stamps = []
        for path in files:
            try:
                info = path.stat()
                stamps.append((str(path), info.st_size, info.st_mtime_ns))
            except OSError:
                stamps.append((str(path), None, None))
        cached = self._cache_keys.get(key)
        if cached is None or cached[0] != stamps:
            from .media import speech_timing_identity

            payload = json.dumps([revision, engine, voice, stamps, speech_timing_identity()], ensure_ascii=False)
            cached = self._cache_keys[key] = stamps, hashlib.sha256(payload.encode("utf-8")).hexdigest()
        return cached[1]

    def ensure_voice(self, voice: str, *, progress: Callable[[str], None] | None = None, check: Check | None = None) -> dict:
        catalog = {item["id"]: item for item in self.voices(include_downloadable=True)}
        selected = self._piper_selection(voice)
        profile = catalog.get(voice)
        if profile is None and selected and selected[0] == _VIVOS:
            base = catalog.get(_VIVOS)
            if base is not None and not base["available"]:
                profile = base
        if profile is None:
            raise AIError("Giọng đã chọn chưa có mô hình tương thích. Hãy chọn một giọng trong danh mục.")
        if profile["available"]:
            return profile

        if check:
            check()
        if progress:
            progress(f"Đang tải mô hình giọng {profile['name']}.")
        _LOGGER.info("Bắt đầu tải mô hình giọng %s (%s)", voice, profile["engine"])
        try:
            if selected:
                from tools.models_setup import install_piper_voice

                install_piper_voice(selected[0], self.voice_dir, check=check)
            else:
                self._install_vieneu(check)
        except (OSError, RuntimeError, ValueError) as error:
            from tools.desktop import redact

            _LOGGER.warning("Tải mô hình giọng %s thất bại (%s)", voice, type(error).__name__)
            raise AIError(f"Không tải được mô hình giọng {profile['name']}: {redact(str(error))}") from error
        importlib.invalidate_caches()
        self._cache_keys.clear()
        ready = next((item for item in self.voices() if item["id"] == voice), None)
        if ready is None:
            raise AIError("Mô hình đã tải nhưng giọng đã chọn chưa sẵn sàng. Kiểm tra tệp và phiên bản thư viện.")
        if progress:
            progress(f"Đã tải và xác minh mô hình giọng {ready['name']}.")
        _LOGGER.info("Đã xác minh mô hình giọng %s (%s)", voice, ready["engine"])
        return ready

    def _install_vieneu(self, check: Check | None) -> None:
        if getattr(sys, "frozen", False):
            from tools.models_setup import install_vieneu

            # Frozen workers already contain the SDK and cannot launch pip.
            previous = os.environ.get("HF_HUB_OFFLINE")
            os.environ["HF_HUB_OFFLINE"] = "0"
            try:
                install_vieneu(MODELS, target=self.vieneu_dir)
            finally:
                if previous is None:
                    os.environ.pop("HF_HUB_OFFLINE", None)
                else:
                    os.environ["HF_HUB_OFFLINE"] = previous
            return
        self._run(
            [sys.executable, "-m", "tools.models_setup", "--vieneu-only"], "VieNeu-TTS", check=check,
            cwd=ROOT, environment={**os.environ, "VIENEU_MODEL_DIR": str(self.vieneu_dir)}, timeout=7_200,
            operation="tải mô hình",
        )

    def synthesize(
        self,
        text: str,
        voice: str,
        output_path: str | Path,
        *,
        rate: float = 1.0,
        pitch: float = 0.0,
        emotion: str | None = None,
        check: Check | None = None,
    ) -> None:
        started = time.perf_counter()
        phases = self._last_phase_seconds = {}
        use_vieneu = voice.startswith("vieneu-")
        with measure_tts_phase(phases, "text_prepare"):
            text = spoken_text(text, support_cues=use_vieneu)
        if not text:
            raise AIError("Cần có văn bản để tạo giọng nói.")
        if emotion not in {None, "", "neutral"}:
            if not use_vieneu or emotion not in VIENEU_EMOTIONS:
                raise AIError("Giọng đã chọn không hỗ trợ hiệu ứng cảm xúc này.")
            cue = f"[{VIENEU_EMOTIONS[emotion].lower()}]"
            if cue not in text:
                if text.endswith(".") and not text.endswith("..."):
                    text = text[:-1]
                text += f" {cue}."
        if not 0.5 <= rate <= 2.0 or not -12.0 <= pitch <= 12.0:
            raise AIError("Tốc độ từ 0,5 đến 2 lần và cao độ từ -12 đến 12 bán cung.")
        if check:
            check()
        target = Path(output_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        selected = self._piper_selection(voice)
        with tempfile.TemporaryDirectory(dir=target.parent) as directory:
            original = Path(directory) / "speech.wav"
            espeak_voice = next((preset[4] for preset in _ESPEAK_VOICES if preset[0] == voice), None)
            if not (use_vieneu or selected or espeak_voice):
                raise AIError("Giọng tiếng Việt đã chọn không hợp lệ.")
            provider = "vieneu" if use_vieneu else "piper" if selected else "espeak-ng"
            _LOGGER.debug("Bắt đầu tổng hợp giọng %s (%s)", voice, provider)
            try:
                if use_vieneu:
                    self._synthesize_vieneu(text, voice, original, check, phases)
                elif selected:
                    with measure_tts_phase(phases, "synthesis"):
                        self._synthesize_piper(text, *selected, original, rate, check)
                else:
                    with measure_tts_phase(phases, "synthesis"):
                        self._synthesize_espeak(text, espeak_voice, original, rate, check)
                if check:
                    check()
                sample_rate, frames = self._wave_info(original)
                adjusted_rate = rate if use_vieneu else 1.0
                if not math.isclose(pitch, 0.0, abs_tol=0.0001) or not math.isclose(adjusted_rate, 1.0):
                    shifted = Path(directory) / "shifted.wav"
                    with measure_tts_phase(phases, "ffmpeg"):
                        self._adjust_voice(original, shifted, sample_rate, pitch, adjusted_rate, check)
                    sample_rate, frames = self._wave_info(shifted)
                    original = shifted
                if check:
                    check()
                original.replace(target)
            except (AIError, OSError) as error:
                self._models.record(voice, time.perf_counter() - started, None)
                _LOGGER.warning("Tổng hợp giọng %s (%s) thất bại (%s)", voice, provider, type(error).__name__)
                raise
            finally:
                phases["total"] = time.perf_counter() - started
        elapsed = time.perf_counter() - started
        self._models.record(voice, elapsed, frames / sample_rate)
        _LOGGER.debug("Tổng hợp giọng %s (%s) hoàn tất sau %.2f giây", voice, provider, elapsed)

    @staticmethod
    def _wave_info(path: Path) -> tuple[int, int]:
        try:
            with wave.open(str(path), "rb") as audio:
                if not audio.getnframes() or audio.getnchannels() != 1 or audio.getsampwidth() != 2:
                    raise wave.Error("Giọng đọc phải là WAV PCM16 mono có mẫu âm thanh.")
                return audio.getframerate(), audio.getnframes()
        except (OSError, EOFError, wave.Error) as error:
            raise AIError("Bộ tổng hợp giọng nói tạo tệp WAV không hợp lệ.") from error

    def _synthesize_piper(self, text: str, voice: str, speaker: int | None, output: Path, rate: float,
                          check: Check | None = None) -> None:
        if self.voice_dir is None:
            raise AIError("PIPER_VOICE_DIR không hợp lệ. Sửa đường dẫn trong .env.")
        if not self._piper_installed(voice):
            raise AIError(f"Hãy cài Piper và tải giọng {voice} vào {self.voice_dir}.")
        interrupted = None

        def check_request():
            nonlocal interrupted
            if check is not None:
                try:
                    check()
                except Exception as error:
                    interrupted = error
                    raise

        try:
            import onnxruntime as ort
            from piper_tts import PiperVoice, SynthesisConfig
            from piper_tts.config import PiperConfig

            paths = self._piper_files(voice)
            stamps = asset_stamp(paths)
            threads = inference_threads()
            key = ("piper", stamps, performance_mode(), threads)
            estimated = 2 * sum(item[1] for item in stamps) + 64 * 1024**2
            self._loaded_keys.add(key)

            def load(want_cuda):
                want_cuda = want_cuda and self._models.allow_cuda()
                options = ort.SessionOptions()
                options.intra_op_num_threads = threads
                options.inter_op_num_threads = 1
                options.add_session_config_entry("session.intra_op.allow_spinning", "0")
                options.add_session_config_entry("session.inter_op.allow_spinning", "0")
                providers = ["CPUExecutionProvider"]
                if want_cuda:
                    prepare_cuda_dlls()
                    if hasattr(ort, "preload_dlls"):
                        ort.preload_dlls()
                    providers.insert(0, ("CUDAExecutionProvider", {"cudnn_conv_algo_search": "HEURISTIC"}))
                ort.disable_telemetry_events()
                with paths[1].open(encoding="utf-8") as handle:
                    config = PiperConfig.from_dict(json.load(handle))
                session = ort.InferenceSession(str(paths[0]), sess_options=options, providers=providers)
                device = "cuda" if "CUDAExecutionProvider" in session.get_providers() else "cpu"
                if want_cuda and device == "cpu":
                    self._models.disable_cuda()
                    _LOGGER.warning("CUDA Piper không khởi tạo được. Dùng cùng mô hình trên CPU.")
                return PiperVoice(session=session, config=config), device

            while True:
                want_cuda = self._models.allow_cuda() and "CUDAExecutionProvider" in ort.get_available_providers()
                loaded = None
                try:
                    with self._models.use(key, voice, estimated, lambda: load(want_cuda)) as loaded:
                        check_request()
                        config = SynthesisConfig(
                            speaker_id=speaker, length_scale=loaded.value.config.length_scale / rate,
                            sentence_silence=0.14, volume=0.90,
                        )
                        with wave.open(str(output), "wb") as wav_file:
                            if check is not None:
                                write_frames = wav_file.writeframes

                                def checked_frames(data):
                                    check_request()
                                    write_frames(data)

                                # Keep the SDK's exact audio and silence handling.
                                wav_file.writeframes = checked_frames
                            loaded.value.synthesize_wav(text, wav_file, syn_config=config)
                    return
                except Exception as error:
                    if (error is interrupted or not want_cuda or (loaded is not None and loaded.device != "cuda")
                            or not Transcriber._is_cuda_error(error)):
                        raise
                    self._models.disable_cuda(key)
                    loaded = None
                    _LOGGER.warning("CUDA Piper gặp lỗi (%s). Thử lại cùng trọng số trên CPU.", type(error).__name__)
        except Exception as error:
            if error is interrupted:
                raise
            raise AIError(f"Piper không thể tạo giọng {voice}: {error}") from error

    def _synthesize_vieneu(self, text: str, voice: str, output: Path, check: Check | None,
                          phases: dict[str, float]) -> None:
        threads = inference_threads()
        if configured := os.getenv("VIENEU_CPU_THREADS", "").strip():
            try:
                threads = int(configured)
            except ValueError:
                threads = 0
            if not 1 <= threads <= 8:
                raise AIError("VIENEU_CPU_THREADS phải là số nguyên từ 1 đến 8.")
            threads = min(threads, os.cpu_count() or 1)

        def load():
            try:
                model = VieNeuPresets(self.vieneu_dir, threads=threads, phases=phases)
            except VieNeuError as error:
                raise AIError(str(error)) from error
            except Exception as error:
                raise AIError("Không thể nạp mô hình VieNeu và bộ giải mã cục bộ. Kiểm tra phiên bản và tệp mô hình.") from error
            _LOGGER.info("VieNeu ONNX fp32 · CPU %s luồng · giải mã %s.", threads,
                         "theo khối" if model.streaming_codec else "toàn đoạn")
            return model, "cpu"

        try:
            with measure_tts_phase(phases, "model_check", label="kiểm tra tệp mô hình cục bộ"):
                if not vieneu_available(self.vieneu_dir):
                    raise AIError("Thiếu VieNeu v3 Turbo cục bộ. Hãy tải mô hình và bộ giải mã từ download_models.bat.")
                required = vieneu_files(self.vieneu_dir)
                streaming = vieneu_streaming_files(self.vieneu_dir)
                stamps = asset_stamp(required + streaming)
            key = ("vieneu", stamps, threads)
            self._loaded_keys.add(key)
            estimated = 3 * sum(item[1] for item in stamps) + 128 * 1024**2
            model_started = time.perf_counter()
            with self._models.use(key, "VieNeu v3 Turbo", estimated, load) as loaded:
                phases["model_get"] = time.perf_counter() - model_started
                if voice not in loaded.value.presets:
                    raise AIError(f"Không tìm thấy giọng VieNeu đã chọn: {voice}.")
                try:
                    # The cold loader imports ONNX Runtime before requesting NumPy directly.
                    import numpy as np

                    audio = np.asarray(loaded.value.generate(text, voice, check, phases=phases), dtype=np.float32)
                except VieNeuError as error:
                    raise AIError(str(error)) from error
            if audio.ndim != 1 or not audio.size or not np.isfinite(audio).all():
                raise ValueError("VieNeu tạo tín hiệu âm thanh không hợp lệ.")
            peak = float(np.max(np.abs(audio)))
            if peak <= 0:
                raise ValueError("VieNeu tạo âm thanh im lặng.")
            audio = audio * min(1.0, 0.90 / peak)
            with measure_tts_phase(phases, "wav_write", label="ghi WAV PCM16"):
                with wave.open(str(output), "wb") as wav_file:
                    wav_file.setparams((1, 2, VIENEU_SAMPLE_RATE, 0, "NONE", "not compressed"))
                    wav_file.writeframes((audio * 32767.0).astype("<i2").tobytes())
        except (OSError, ValueError, wave.Error) as error:
            raise AIError(f"VieNeu không thể ghi lời thoại: {error}") from error

    def _synthesize_espeak(self, text: str, voice: str, output: Path, rate: float, check: Check | None) -> None:
        binary = self._espeak_binary()
        if not binary:
            raise AIError("Hãy cài eSpeak NG hoặc chọn giọng Piper đã tải xuống.")
        command = [binary, "-b", "1", "-v", voice, "-s", str(round(175 * rate)), "-w", str(output), "--stdin"]
        self._run(command, "eSpeak NG", check=check, input_bytes=text.encode("utf-8"))

    def _adjust_voice(
        self, source: Path, output: Path, sample_rate: int, pitch: float, rate: float, check: Check | None,
    ) -> None:
        from .media import MediaError, transform_speech

        adjusted = output.with_name("adjusted-float.wav")
        try:
            transform_speech(source, adjusted, tempo=rate, pitch=pitch, check=check)
        except MediaError as error:
            raise AIError(f"Không thể điều chỉnh nhịp hoặc cao độ: {error}") from error
        # The timing renderer upmixes mono to two channels at -3 dB per side.
        filters = (
            f"pan=mono|c0=0.70710678*c0+0.70710678*c1,aresample={sample_rate},"
            "alimiter=limit=0.90:level=false:latency=true"
        )
        command = [
            executable("FFMPEG_PATH", "ffmpeg"), "-nostdin", "-hide_banner", "-loglevel", "error",
            "-i", str(adjusted), "-af", filters,
            "-ac", "1", "-ar", str(sample_rate), "-c:a", "pcm_s16le", str(output),
        ]
        self._run(command, "FFmpeg", check=check)

    def close(self) -> None:
        for key in self._loaded_keys:
            self._models.discard(key)
        self._loaded_keys.clear()
        self._cache_keys.clear()

    def performance(self) -> dict:
        return {**self._models.snapshot(), "last_phase_seconds": self._last_phase_seconds.copy()}

    @staticmethod
    def _run(
        command: list[str], engine: str, *, check: Check | None = None, input_bytes: bytes | None = None,
        cwd: Path | None = None, environment: dict[str, str] | None = None, timeout: float = 120,
        operation: str = "tạo âm thanh",
    ) -> None:
        if check:
            check()
        command, environment = prepare_child_python(command, environment)
        deadline = time.monotonic() + timeout
        try:
            process = subprocess.Popen(
                command, stdin=subprocess.PIPE if input_bytes is not None else subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, creationflags=CREATE_NO_WINDOW,
                cwd=cwd, env=environment,
            )
        except OSError as error:
            raise AIError(f"Không thể chạy {engine}: {error}") from error
        try:
            while True:
                if check:
                    check()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AIError(f"{engine} vượt thời hạn {operation}.")
                try:
                    _, stderr = process.communicate(input_bytes, timeout=min(0.2, remaining))
                    break
                except subprocess.TimeoutExpired:
                    input_bytes = None
            if process.returncode:
                detail = stderr.decode("utf-8", errors="replace").strip()[-2000:]
                raise AIError(f"{engine} không thể {operation}: {detail}")
        finally:
            stop_subprocess(process)
            if process.stderr is not None:
                process.stderr.close()
            if process.stdin is not None:
                process.stdin.close()
