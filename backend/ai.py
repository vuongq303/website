"""Local speech, language, and voice synthesis adapters."""

from __future__ import annotations

import bisect
import importlib.util
import json
import math
import os
import shutil
import subprocess
import tempfile
import wave
from pathlib import Path
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


class AIError(RuntimeError):
    """An actionable problem with a local AI engine."""


class _RetryOnCPU(AIError):
    pass


Progress = Callable[[float], None]
PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _cuda_available() -> bool:
    try:
        import ctranslate2

        return bool(ctranslate2.get_supported_compute_types("cuda"))
    except (ImportError, OSError, RuntimeError, ValueError):
        return False


class Transcriber:
    def __init__(self, model: str | None = None, device: str | None = None):
        self.model_name = model or os.getenv("WHISPER_MODEL", "small")
        self.requested_device = device or os.getenv("WHISPER_DEVICE", "auto")
        if self.requested_device not in {"auto", "cpu", "cuda"}:
            raise AIError("Thiết bị Whisper phải là auto, cpu hoặc cuda.")
        self.device: str | None = None
        self._whisper = None
        self._speaker_pipeline = None

    def _load_whisper(self, device: str):
        try:
            from faster_whisper import WhisperModel
        except (ImportError, OSError) as error:
            raise AIError("Hãy cài faster-whisper trong môi trường Python của ứng dụng.") from error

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
                device = "cuda" if _cuda_available() else "cpu"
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
        try:
            import torch
            from faster_whisper.audio import decode_audio
            from pyannote.audio import Pipeline
            from pyannote.audio.telemetry import set_telemetry_metrics
        except (ImportError, OSError) as error:
            raise AIError("Hãy cài gói tùy chọn pyannote.audio 4.x và PyTorch để phân biệt người nói.") from error

        model = os.getenv("PYANNOTE_MODEL", "pyannote/speaker-diarization-community-1")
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
                    self._speaker_pipeline.to(torch.device("cuda"))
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
            output = self._speaker_pipeline({"waveform": waveform, "sample_rate": 16000})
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


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class OllamaClient:
    def __init__(self, url: str | None = None, model: str | None = None, *, timeout: float = 300):
        configured_url = url or os.getenv("OLLAMA_URL")
        self.url = (configured_url or "http://127.0.0.1:11434").rstrip("/")
        try:
            endpoint = urlsplit(self.url)
            port = endpoint.port
        except ValueError as error:
            raise AIError("OLLAMA_URL không hợp lệ.") from error
        if (
            endpoint.scheme != "http"
            or endpoint.hostname not in {"127.0.0.1", "::1", "localhost"}
            or port == 0
            or endpoint.username is not None
            or endpoint.path
            or endpoint.query
            or endpoint.fragment
        ):
            raise AIError("OLLAMA_URL phải là địa chỉ HTTP cục bộ, ví dụ http://127.0.0.1:11434.")
        self.model = model or os.getenv("OLLAMA_MODEL", "qwen2.5:7b")
        if self.model.endswith((":cloud", "-cloud")):
            raise AIError("Hãy chọn một mô hình Ollama đã được tải xuống máy.")
        self.timeout = timeout
        self._opener = build_opener(ProxyHandler({}), _NoRedirect())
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
        directory = voice_dir or os.getenv("PIPER_VOICE_DIR") or PROJECT_ROOT / "models" / "piper"
        self.voice_dir = Path(directory).expanduser()
        if not self.voice_dir.is_absolute():
            self.voice_dir = PROJECT_ROOT / self.voice_dir
        self._piper_models = {}

    def _piper_installed(self, voice: str) -> bool:
        return (
            (self.voice_dir / f"{voice}.onnx").is_file()
            and (self.voice_dir / f"{voice}.onnx.json").is_file()
            and importlib.util.find_spec("piper_tts") is not None
        )

    @staticmethod
    def _espeak_binary() -> str | None:
        return shutil.which(os.getenv("ESPEAK_NG", "espeak-ng"))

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
    ) -> None:
        if not text.strip():
            raise AIError("Cần có văn bản để tạo giọng nói.")
        if not 0.5 <= rate <= 2.0 or not -12.0 <= pitch <= 12.0:
            raise AIError("Tốc độ từ 0,5 đến 2 lần và cao độ từ -12 đến 12 bán cung.")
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
                self._synthesize_espeak(text, espeak_voice, original, rate)

            try:
                with wave.open(str(original), "rb") as audio:
                    sample_rate = audio.getframerate()
                    if not audio.getnframes():
                        raise wave.Error("Tệp WAV không có mẫu âm thanh.")
            except (OSError, EOFError, wave.Error) as error:
                raise AIError("Bộ tổng hợp giọng nói tạo tệp WAV không hợp lệ.") from error

            if not math.isclose(pitch, 0.0, abs_tol=0.0001):
                shifted = Path(directory) / "shifted.wav"
                self._shift_pitch(original, shifted, sample_rate, pitch)
                original = shifted
            original.replace(target)

    def _synthesize_piper(self, text: str, voice: str, output: Path, rate: float) -> None:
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

    def _synthesize_espeak(self, text: str, voice: str, output: Path, rate: float) -> None:
        binary = self._espeak_binary()
        if not binary:
            raise AIError("Hãy cài eSpeak NG hoặc chọn giọng Piper đã tải xuống.")
        command = [binary, "-b", "1", "-v", voice, "-s", str(round(175 * rate)), "-w", str(output), "--stdin"]
        self._run(command, "eSpeak NG", input_bytes=text.encode("utf-8"))

    def _shift_pitch(self, source: Path, output: Path, sample_rate: int, pitch: float) -> None:
        tuned_rate = round(sample_rate * 2 ** (pitch / 12))
        filters = f"asetrate={tuned_rate},aresample={sample_rate},atempo={sample_rate / tuned_rate:.8f}"
        ffmpeg = os.getenv("FFMPEG_PATH", "ffmpeg")
        command = [
            ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-i", str(source), "-af", filters, str(output)
        ]
        self._run(command, "FFmpeg")

    @staticmethod
    def _run(command: list[str], engine: str, *, input_bytes: bytes | None = None) -> None:
        try:
            subprocess.run(command, input=input_bytes, capture_output=True, check=True, timeout=120)
        except subprocess.CalledProcessError as error:
            detail = error.stderr.decode("utf-8", errors="replace").strip()
            raise AIError(f"{engine} không thể tạo âm thanh: {detail}") from error
        except (OSError, subprocess.TimeoutExpired) as error:
            raise AIError(f"Không thể chạy {engine}: {error}") from error
