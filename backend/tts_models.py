"""Vietnamese pronunciation preparation and the offline VieNeu preset engine."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date
from functools import lru_cache
from importlib.metadata import version
import importlib.util
import json
import logging
import os
from pathlib import Path
import re
import sys
from time import perf_counter
import unicodedata

VIENEU_VERSION = "3.8.7"
VIENEU_MODEL_REPO = "pnnbao-ump/VieNeu-TTS-v3-Turbo"
VIENEU_CODEC_REPO = "OpenMOSS-Team/MOSS-Audio-Tokenizer-Nano-ONNX"
VIENEU_GRAPH_FILES = (
    "vieneu_prefill.onnx", "vieneu_decode_step.onnx", "vieneu_acoustic_cached.onnx",
    "vieneu_backbone_shared.data", "vieneu_v3_heads.npz", "config.json", "tokenizer.json",
)
VIENEU_CODEC_FILES = (
    "moss_audio_tokenizer_decode_full.onnx", "moss_audio_tokenizer_decode_shared.data",
)
VIENEU_CODEC_STREAM_FILES = ("moss_audio_tokenizer_decode_step.onnx", "codec_browser_onnx_meta.json")
VIENEU_SAMPLE_RATE = 48_000
LOGGER = logging.getLogger(__name__)
_FRAME_LOG_SECONDS = 10.0


class VieNeuError(RuntimeError):
    """An error from the native models while generating audio."""


class _VieNeuInterruption(Exception):
    """Distinguish the caller's cancellation from an SDK failure."""


def _diagnostic_level() -> int:
    enabled = os.getenv("VIDEO_TTS_DIAGNOSTICS", "").strip().lower() in {"1", "true", "yes", "on"}
    return logging.INFO if enabled else logging.DEBUG


@contextmanager
def measure_tts_phase(phases: dict[str, float], name: str, *, label: str | None = None):
    level = _diagnostic_level() if label else logging.DEBUG
    if label:
        LOGGER.log(level, "VieNeu · bắt đầu %s.", label)
    started = perf_counter()
    failure = None
    try:
        yield
    except BaseException as error:
        failure = type(error).__name__
        raise
    finally:
        elapsed = perf_counter() - started
        phases[name] = phases.get(name, 0.0) + elapsed
        if label:
            if failure:
                LOGGER.log(level, "VieNeu · dừng %s sau %.3f giây (%s).", label, elapsed, failure)
            else:
                LOGGER.log(level, "VieNeu · hoàn tất %s sau %.3f giây.", label, elapsed)


_VOICE_DATA = Path("assets") / "voices_v3_turbo.json"
# Published voice descriptors from the pinned SDK's voices_v3_turbo.json.
_OFFICIAL_PRESETS = (
    ("Hải Đăng", "male", "Bắc", "tu_nhien"),
    ("Adam bựa", "male", "Bắc", "tu_nhien"),
    ("Trúc Ly", "female", "Bắc", "tu_nhien"),
    ("Thiện Minh", "male", "Bắc", "doc_truyen"),
    ("Mai Anh", "female", "Bắc", "tin_tuc"),
    ("Thùy Dung", "female", "Nam", "tin_tuc"),
    ("Thiền Tâm Đức", "male", "Bắc", "doc_truyen"),
    ("Ngọc Huyền", "female", "Bắc", "tu_nhien"),
    ("Quang Sơn", "male", "Trung", "tu_nhien"),
    ("Ngọc Trân", "female", "Trung", "tu_nhien"),
    ("Minh Đức", "male", "Bắc", "tin_tuc"),
    ("Phạm Tuyên", "male", "Bắc", "tu_nhien"),
    ("Thái Sơn", "male", "Nam", "doc_truyen"),
    ("Xuân Vĩnh", "male", "Bắc", "tu_nhien"),
    ("Thanh Bình", "male", "Bắc", "doc_truyen"),
    ("Ngọc Linh", "female", "Bắc", "doc_truyen"),
    ("Đoan Trang", "female", "Bắc", "tu_nhien"),
    ("Thục Đoan", "female", "Nam", "doc_truyen"),
    ("Minh Triết", "male", "Nam", "tin_tuc"),
    ("Mỹ Duyên", "female", "Nam", "doc_truyen"),
    ("Quỳnh Anh", "female", "Bắc", "doc_truyen"),
    ("Đức Trí", "male", "Nam", "doc_truyen"),
    ("Kim Thanh", "female", "Nam", "doc_truyen"),
    ("Adam", "male", "Nam", "tu_nhien"),
    ("Quốc Tuấn", "male", "Bắc", "tu_nhien"),
)
_REGIONS = {"Bắc": "Miền Bắc", "Trung": "Miền Trung", "Nam": "Miền Nam"}
_STYLES = {"tu_nhien": "Tự nhiên", "doc_truyen": "Kể chuyện", "tin_tuc": "Tin tức"}
VIENEU_EMOTIONS = {"laugh": "Cười", "sigh": "Thở dài", "throat-clear": "Hắng giọng"}
_CUES = re.compile(r"\[(cười|thở dài|hắng giọng)\]", re.IGNORECASE)
_SUBTITLE_TAGS = re.compile(r"</?(?:i|b|u)>", re.IGNORECASE)
_CONTROLS = str.maketrans({"\u200b": None, "\u2060": None, "\ufeff": None, "\u00a0": " "})
_DIGITS = ("không", "một", "hai", "ba", "bốn", "năm", "sáu", "bảy", "tám", "chín")
_CLOCK = re.compile(r"(?<![\w:/])([01]?[0-9]|2[0-3]):([0-5][0-9])(?![\w:/])")
_DATE = re.compile(r"\b(ngày)[ \t]+([0-9]{1,2})/([0-9]{1,2})/([0-9]{4})(?![\w/])", re.IGNORECASE)
_DEGREES = re.compile(
    r"(?<![\w.,+−-])([+−-]?)([0-9]{1,3})(?:[.,]([0-9]{1,2}))?[ \t]*°[ \t]*([CF])\b", re.IGNORECASE,
)


def _small_number(value: int, *, pad_hundreds: bool = False) -> str:
    hundreds, rest = divmod(value, 100)
    tens, units = divmod(rest, 10)
    words = []
    if hundreds or pad_hundreds:
        words.extend((_DIGITS[hundreds], "trăm"))
    if tens == 1:
        words.append("mười")
    elif tens > 1:
        words.extend((_DIGITS[tens], "mươi"))
    elif (hundreds or pad_hundreds) and units:
        words.append("lẻ")
    if units or not words:
        if tens > 1 and units == 1:
            words.append("mốt")
        elif tens and units == 5:
            words.append("lăm")
        else:
            words.append(_DIGITS[units])
    return " ".join(words)


def _speak_date(match: re.Match) -> str:
    day, month, year = map(int, match.groups()[1:])
    try:
        date(year, month, day)
    except ValueError:
        return match[0]
    thousands, rest = divmod(year, 1_000)
    spoken_year = f"{_DIGITS[thousands]} nghìn" if thousands else ""
    if rest:
        spoken_year = f"{spoken_year} {_small_number(rest, pad_hundreds=bool(thousands))}".strip()
    return f"{match[1]} {_small_number(day)} tháng {_small_number(month)} năm {spoken_year}"


def normalize_spoken_dates(text: str) -> str:
    """Expand contextual day/month/year dates for synthesis and cache identity."""
    return _DATE.sub(_speak_date, text)


def spoken_date_identity(text: str) -> str | None:
    text = _SUBTITLE_TAGS.sub("", unicodedata.normalize("NFC", text).translate(_CONTROLS))
    spoken = normalize_spoken_dates(text)
    return spoken if spoken != text else None


def _speak_clock(match: re.Match) -> str:
    hour, minute = map(int, match.groups())
    text = f"{_small_number(hour)} giờ"
    if minute:
        text += f" {_small_number(minute)} phút"
    return text


def _speak_degrees(match: re.Match) -> str:
    sign, whole, decimals, unit = match.groups()
    prefix = {"-": "âm ", "−": "âm ", "+": "dương "}.get(sign, "")
    number = _small_number(int(whole))
    if decimals:
        number += " phẩy " + " ".join(_DIGITS[int(digit)] for digit in decimals)
    return f"{prefix}{number} độ {'xê' if unit.upper() == 'C' else 'ép'}"


def spoken_text(value: str, *, support_cues: bool = False) -> str:
    """Keep sentence boundaries and punctuation while removing subtitle formatting."""
    text = unicodedata.normalize("NFC", value).translate(_CONTROLS)
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("…", "...")
    text = _SUBTITLE_TAGS.sub("", text)
    if support_cues:
        text = _CUES.sub(lambda match: f"[{match[1].lower()}]", text)
    else:
        text = _CUES.sub("", text)
    text = _CLOCK.sub(_speak_clock, normalize_spoken_dates(text))
    text = _DEGREES.sub(_speak_degrees, text.replace("℃", "°C").replace("℉", "°F"))
    text = re.sub(r"[\t ]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = re.sub(r" +([,.!?;:])", r"\1", text).strip()
    text = re.sub(r"([!?])\1+", r"\1", text)
    if not text or not any(char.isalnum() for char in text):
        return ""
    if not re.search(r"[.!?][”’\"')\]]*$", text):
        text += "."
    return text


def _presets_file() -> Path | None:
    package = importlib.util.find_spec("vieneu")
    if package is None or not package.submodule_search_locations:
        return None
    return Path(next(iter(package.submodule_search_locations))) / _VOICE_DATA


@lru_cache(maxsize=4)
def _read_presets(path: Path, stamp: int) -> tuple[dict, str | None]:
    with path.open(encoding="utf-8") as handle:
        data = json.load(handle)
    return data["presets"], data.get("default_voice")


def _presets() -> tuple[dict, str | None]:
    try:
        path = _presets_file()
        if path is not None:
            return _read_presets(path, path.stat().st_mtime_ns)
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return {}, None


def _preset_id(name: str) -> str:
    ascii_name = unicodedata.normalize("NFD", name.casefold().replace("đ", "d")).encode("ascii", "ignore").decode()
    return "vieneu-" + re.sub(r"[^a-z0-9]+", "-", ascii_name).strip("-")


def vieneu_files(directory: Path | None) -> tuple[Path, ...]:
    if directory is None:
        return ()
    return tuple(directory / "onnx_update" / file for file in VIENEU_GRAPH_FILES) + tuple(
        directory / "codec" / file for file in VIENEU_CODEC_FILES
    )


def vieneu_streaming_files(directory: Path | None) -> tuple[Path, ...]:
    if directory is None:
        return ()
    files = tuple(directory / "codec" / file for file in VIENEU_CODEC_STREAM_FILES)
    try:
        return files if all(path.is_file() and path.stat().st_size > 0 for path in files) else ()
    except OSError:
        return ()


def vieneu_available(directory: Path | None) -> bool:
    files = vieneu_files(directory)
    try:
        return bool(files) and all(path.is_file() and path.stat().st_size > 0 for path in files) and bool(_presets()[0])
    except OSError:
        return False


def vieneu_voices(directory: Path | None, *, include_downloadable: bool = False) -> list[dict]:
    presets, _ = _presets()
    assets_ready = vieneu_available(directory)
    can_download = directory is not None and (bool(presets) or (not getattr(sys, "frozen", False) and sys.prefix != sys.base_prefix))
    voices = []
    for name, gender, region, style in _OFFICIAL_PRESETS:
        installed = assets_ready and name in presets
        if not installed and not (include_downloadable and can_download):
            continue
        voices.append({
            "id": _preset_id(name),
            "name": name,
            "language": "vi",
            "gender": gender,
            "region": _REGIONS[region],
            "style": _STYLES[style],
            "age": None,
            "timbre": None,
            "description": presets.get(name, {}).get("description") or _STYLES[style],
            "engine": "vieneu",
            "quality": "neural",
            "automatic": True,
            "available": installed,
            "availability": "installed" if installed else "downloadable",
            "sample_rate": VIENEU_SAMPLE_RATE,
            "emotion_cues": True,
            "emotion_options": [{"id": key, "label": label} for key, label in VIENEU_EMOTIONS.items()],
        })
    return voices


class VieNeuPresets:
    """The pinned SDK's ONNX engine with explicit local graph and codec paths."""

    def __init__(self, directory: Path, *, threads: int = 0, phases: dict[str, float] | None = None):
        phases = {} if phases is None else phases
        with measure_tts_phase(phases, "sdk_import", label="kiểm tra và import SDK ONNX"):
            if version("vieneu") != VIENEU_VERSION:
                raise VieNeuError(f"VieNeu-TTS cần SDK {VIENEU_VERSION}. Hãy chạy download_models.bat -TtsOnly.")
            # Match test_tts.py's CPU preflight, including native DLL load order.
            with measure_tts_phase(phases, "onnx_runtime_import", label="nạp ONNX Runtime và các thư viện phụ thuộc"):
                import onnxruntime as ort

            with measure_tts_phase(phases, "numpy_import", label="nạp thư viện NumPy"):
                import numpy as np

            from threadpoolctl import ThreadpoolController
            from vieneu._v3_turbo_engine.onnx_runtime_lite import OnnxV3LiteEngine
            from vieneu_utils.core_utils import gaps_to_silence, join_audio_chunks, strip_encoder_pad_frame
            from vieneu_utils.phonemize_text import normalize_to_chunks_v3_with_gaps, phonemize_text_with_emotions

        class OfflinePresetEngine(OnnxV3LiteEngine):
            _request_check = None
            _request_phases = None
            _next_check = 0.0
            _next_frame_log = None
            _generated_frames = 0
            _last_eos = None
            _decode_attempt = 0

            # Preset voices need no enrollment graphs or repository lookups.
            def _load_denoiser(self):
                return None

            @staticmethod
            def _fetch(*_args, **_kwargs):
                raise VieNeuError("VieNeu cần đủ tệp ONNX cục bộ để tạo giọng.")

            def _check_request(self):
                if self._request_check is not None and (now := perf_counter()) >= self._next_check:
                    self._next_check = now + 0.15
                    try:
                        self._request_check()
                    except Exception as error:
                        raise _VieNeuInterruption from error

            def _acoustic_frame(self, *args, **kwargs):
                self._check_request()
                result = super()._acoustic_frame(*args, **kwargs)
                self._last_eos = bool(result[1])
                if self._next_frame_log is not None:
                    self._generated_frames += 1
                    now = perf_counter()
                    if now >= self._next_frame_log:
                        self._next_frame_log = now + _FRAME_LOG_SECONDS
                        LOGGER.log(_diagnostic_level(), "VieNeu · đã sinh %s frame trong đoạn đang xử lý.",
                                   self._generated_frames)
                return result

            def _stream_decode(self, *args, **kwargs):
                self._check_request()
                return super()._stream_decode(*args, **kwargs)

            def _decode_codes(self, codes):
                self._check_request()
                if self._request_phases is None:
                    return super()._decode_codes(codes)
                # The SDK also calls this method for each babble-guard retry.
                self._decode_attempt += 1
                streaming = self.sess_codec_step is not None and self._codec_stream_spec is not None and len(codes) > 0
                mode = "theo khối" if streaming else "toàn đoạn"
                eos = {True: "có", False: "chưa nhận"}.get(self._last_eos, "chưa xác định")
                label = f"giải mã MOSS {mode}, lần {self._decode_attempt}, {len(codes)} frame, EOS {eos}"
                with measure_tts_phase(self._request_phases, "codec_decode", label=label):
                    return super()._decode_codes(codes)

        with measure_tts_phase(phases, "onnx_setup", label="nạp trọng số và khởi tạo các phiên ONNX CPU"):
            ort.disable_telemetry_events()
            self.engine = OfflinePresetEngine(
                checkpoint_path=str(directory),
                onnx_dir=str(directory / "onnx_update"),
                codec_dir=str(directory / "codec"),
                threads=threads,
            )
        source, _ = _presets()
        self.presets = {_preset_id(name): source[name] for name, *_ in _OFFICIAL_PRESETS if name in source}
        self.streaming_codec = self.engine.sess_codec_step is not None and bool(self.engine._codec_stream_spec)
        self._references = {}
        self._numpy = np
        self._strip_pad_frame = strip_encoder_pad_frame
        self._normalize = normalize_to_chunks_v3_with_gaps
        self._phonemize = phonemize_text_with_emotions
        self._join = join_audio_chunks
        self._silences = gaps_to_silence
        self._blas = ThreadpoolController()
        limits = [pool["num_threads"] for pool in self._blas.info()
                  if pool["user_api"] == "blas" and (pool["num_threads"] or 0) > 0]
        self._blas_threads = min(2, self.engine.ort_intra_op_threads, *limits)

    def generate(self, text, voice, check=None, *, phases: dict[str, float] | None = None):
        phases = {} if phases is None else phases
        with measure_tts_phase(phases, "voice_reference", label="chuẩn bị hồ sơ giọng có sẵn"):
            if voice not in self._references:
                preset = self.presets[voice]
                embedding = self._numpy.asarray(preset["speaker_emb"], dtype=self._numpy.float32)
                if self.engine.use_speaker_embedding and (
                    embedding.size != self.engine.speaker_embedding_dim or not self._numpy.isfinite(embedding).all()
                    or not embedding.any()
                ):
                    raise VieNeuError("Dữ liệu nhận dạng giọng có sẵn của VieNeu không hợp lệ.")
                codes = preset.get("codes")
                if codes is not None:
                    codes = self._numpy.asarray(codes, dtype=self._numpy.int64)
                    if codes.ndim != 2 or codes.shape[1] != self.engine.n_vq:
                        raise VieNeuError("Mã âm thanh tham chiếu của giọng VieNeu không hợp lệ.")
                    codes = self._strip_pad_frame(codes)
                    codes.setflags(write=False)
                embedding.setflags(write=False)
                self._references[voice] = embedding, codes
            embedding, codes = self._references[voice]
        with measure_tts_phase(phases, "text_prepare", label="chuẩn hóa văn bản"):
            chunks, gaps = self._normalize(text, max_chars=240)
            if not chunks:
                raise VieNeuError("VieNeu không nhận được đoạn thoại hợp lệ sau khi chuẩn hóa.")
        audio = []
        self.engine._request_check = check
        self.engine._request_phases = phases
        self.engine._next_check = 0.0
        try:
            # ORT has its own thread budget. Keep NumPy's small output-head
            # matrix-vector products from competing with that pool.
            with self._blas.limit(limits=self._blas_threads, user_api="blas"):
                for index, chunk in enumerate(chunks, 1):
                    if check:
                        check()
                    segment = f"đoạn {index}/{len(chunks)}"
                    with measure_tts_phase(phases, "text_prepare", label=f"phiên âm {segment}"):
                        phonemes = self._phonemize(chunk)
                        if not phonemes.strip():
                            raise VieNeuError("VieNeu không nhận được âm vị sau khi phiên âm văn bản.")
                    self.engine._decode_attempt = 0
                    self.engine._last_eos = None
                    self.engine._generated_frames = 0
                    self.engine._next_frame_log = (perf_counter() + _FRAME_LOG_SECONDS
                                                   if LOGGER.isEnabledFor(_diagnostic_level()) else None)
                    with measure_tts_phase(phases, "inference", label=f"suy luận {segment}"):
                        try:
                            audio.append(self.engine.infer(phonemes=phonemes, speaker_emb=embedding, ref_codes=codes))
                        except _VieNeuInterruption:
                            raise
                        except Exception as error:
                            raise VieNeuError("Lỗi suy luận từ mô hình VieNeu cục bộ.") from error
        except _VieNeuInterruption as error:
            raise error.__cause__ from None
        finally:
            self.engine._request_check = None
            self.engine._request_phases = None
            self.engine._next_frame_log = None
            if "inference" in phases:
                phases["inference_without_codec"] = max(0.0, phases["inference"] - phases.get("codec_decode", 0.0))
        if not audio:
            return self._numpy.empty(0, dtype=self._numpy.float32)
        with measure_tts_phase(phases, "audio_join", label="ghép các đoạn âm thanh"):
            return self._join(audio, VIENEU_SAMPLE_RATE, silence_ps=self._silences(gaps))
