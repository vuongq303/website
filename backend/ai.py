"""Local speech, language, and voice synthesis adapters."""

from __future__ import annotations

import bisect
import importlib.util
import json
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

from .system import (
    CREATE_NO_WINDOW, MODELS, cuda_device_count, executable, model_reference,
    ollama_opener, ollama_url, prepare_cuda_dlls, resolve_local_path, stop_subprocess,
)


class AIError(RuntimeError):
    """An actionable problem with a local AI engine."""


class _RetryOnCPU(AIError):
    pass


Progress = Callable[[float], None]
Check = Callable[[], None]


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
    ("vi_VN-vais1000-medium", "VAIS 1000", "unknown", "Việt Nam"),
    ("vi_VN-25hours_single-low", "25hours Single", "unknown", "Việt Nam"),
    ("vi_VN-vivos-x_low", "VIVOS", "unknown", "Việt Nam"),
)

_ESPEAK_VOICES = (
    ("espeak-vi-north-female", "Bắc · Nữ", "female", "Miền Bắc", "vi+f3"),
    ("espeak-vi-north-male", "Bắc · Nam", "male", "Miền Bắc", "vi+m3"),
    ("espeak-vi-central-female", "Trung · Nữ", "female", "Miền Trung", "vi-vn-x-central+f3"),
    ("espeak-vi-central-male", "Trung · Nam", "male", "Miền Trung", "vi-vn-x-central+m3"),
    ("espeak-vi-south-female", "Nam · Nữ", "female", "Miền Nam", "vi-vn-x-south+f3"),
    ("espeak-vi-south-male", "Nam · Nam", "male", "Miền Nam", "vi-vn-x-south+m3"),
)


class VietnameseTTS:
    def __init__(self, voice_dir: str | Path | None = None):
        directory = voice_dir or os.getenv("PIPER_VOICE_DIR") or MODELS / "piper"
        try:
            self.voice_dir = resolve_local_path(directory)
        except (OSError, RuntimeError, ValueError):
            self.voice_dir = None
        self._piper_models = {}

    def _piper_installed(self, voice: str) -> bool:
        return (
            self.voice_dir is not None
            and (self.voice_dir / f"{voice}.onnx").is_file()
            and (self.voice_dir / f"{voice}.onnx.json").is_file()
            and importlib.util.find_spec("piper_tts") is not None
        )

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

    def voices(self) -> list[dict]:
        espeak_available = self._espeak_binary() is not None
        piper_voices = [
            {
                "id": voice, "name": name, "gender": gender, "region": region,
                "engine": "piper", "available": self._piper_installed(voice),
            }
            for voice, name, gender, region in _PIPER_VOICES
        ]
        espeak_voices = [
            {
                "id": voice, "name": name, "gender": gender, "region": region,
                "engine": "espeak-ng", "available": espeak_available,
            }
            for voice, name, gender, region, _ in _ESPEAK_VOICES
        ]
        return sorted(piper_voices + espeak_voices, key=lambda voice: not voice["available"])

    def synthesize(
        self,
        text: str,
        voice: str,
        output_path: str | Path,
        *,
        rate: float = 1.0,
        pitch: float = 0.0,
        check: Check | None = None,
    ) -> None:
        if not text.strip():
            raise AIError("Cần có văn bản để tạo giọng nói.")
        if not 0.5 <= rate <= 2.0 or not -12.0 <= pitch <= 12.0:
            raise AIError("Tốc độ từ 0,5 đến 2 lần và cao độ từ -12 đến 12 bán cung.")
        if check:
            check()
        target = Path(output_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=target.parent) as directory:
            original = Path(directory) / "speech.wav"
            if any(preset[0] == voice for preset in _PIPER_VOICES):
                self._synthesize_piper(text, voice, original, rate)
            else:
                espeak_voice = next((preset[4] for preset in _ESPEAK_VOICES if preset[0] == voice), None)
                if espeak_voice is None:
                    raise AIError(f"Giọng tiếng Việt không hợp lệ: {voice}.")
                self._synthesize_espeak(text, espeak_voice, original, rate, check)
            if check:
                check()

            try:
                with wave.open(str(original), "rb") as audio:
                    sample_rate = audio.getframerate()
                    if not audio.getnframes():
                        raise wave.Error("Tệp WAV không có mẫu âm thanh.")
            except (OSError, EOFError, wave.Error) as error:
                raise AIError("Bộ tổng hợp giọng nói tạo tệp WAV không hợp lệ.") from error

            if not math.isclose(pitch, 0.0, abs_tol=0.0001):
                shifted = Path(directory) / "shifted.wav"
                self._shift_pitch(original, shifted, sample_rate, pitch, check)
                original = shifted
            if check:
                check()
            original.replace(target)

    def _synthesize_piper(self, text: str, voice: str, output: Path, rate: float) -> None:
        if self.voice_dir is None:
            raise AIError("PIPER_VOICE_DIR không hợp lệ. Sửa đường dẫn trong .env.")
        if not self._piper_installed(voice):
            raise AIError(f"Hãy cài Piper và tải giọng {voice} vào {self.voice_dir}.")
        try:
            from piper_tts import PiperVoice, SynthesisConfig

            if voice not in self._piper_models:
                self._piper_models[voice] = PiperVoice.load(self.voice_dir / f"{voice}.onnx")
            config = SynthesisConfig(length_scale=1.0 / rate)
            with wave.open(str(output), "wb") as wav_file:
                self._piper_models[voice].synthesize_wav(text, wav_file, syn_config=config)
        except Exception as error:
            raise AIError(f"Piper không thể tạo giọng {voice}: {error}") from error

    def _synthesize_espeak(self, text: str, voice: str, output: Path, rate: float, check: Check | None) -> None:
        binary = self._espeak_binary()
        if not binary:
            raise AIError("Hãy cài eSpeak NG hoặc chọn giọng Piper đã tải xuống.")
        command = [binary, "-b", "1", "-v", voice, "-s", str(round(175 * rate)), "-w", str(output), "--stdin"]
        self._run(command, "eSpeak NG", check=check, input_bytes=text.encode("utf-8"))

    def _shift_pitch(self, source: Path, output: Path, sample_rate: int, pitch: float, check: Check | None) -> None:
        tuned_rate = round(sample_rate * 2 ** (pitch / 12))
        filters = f"asetrate={tuned_rate},aresample={sample_rate},atempo={sample_rate / tuned_rate:.8f}"
        command = [
            executable("FFMPEG_PATH", "ffmpeg"), "-nostdin", "-hide_banner", "-loglevel", "error",
            "-i", str(source), "-af", filters, str(output)
        ]
        self._run(command, "FFmpeg", check=check)

    @staticmethod
    def _run(
        command: list[str], engine: str, *, check: Check | None = None, input_bytes: bytes | None = None,
    ) -> None:
        if check:
            check()
        deadline = time.monotonic() + 120
        try:
            process = subprocess.Popen(
                command, stdin=subprocess.PIPE if input_bytes is not None else subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, creationflags=CREATE_NO_WINDOW,
            )
        except OSError as error:
            raise AIError(f"Không thể chạy {engine}: {error}") from error
        try:
            while True:
                if check:
                    check()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AIError(f"{engine} vượt thời hạn tạo âm thanh.")
                try:
                    _, stderr = process.communicate(input_bytes, timeout=min(0.2, remaining))
                    break
                except subprocess.TimeoutExpired:
                    input_bytes = None
            if process.returncode:
                detail = stderr.decode("utf-8", errors="replace").strip()[-2000:]
                raise AIError(f"{engine} không thể tạo âm thanh: {detail}")
        finally:
            stop_subprocess(process)
            if process.stderr is not None:
                process.stderr.close()
            if process.stdin is not None:
                process.stdin.close()
