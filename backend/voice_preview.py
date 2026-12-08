"""Validated, content-addressed WAV output for independent preview jobs."""

from __future__ import annotations

from contextlib import contextmanager
import errno
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import tempfile
import time
import wave

from .system import WORK


LOGGER = logging.getLogger(__name__)
CACHE = WORK / "preview-cache"
_CACHE_NAME = re.compile(r"[0-9a-f]{64}\.wav")
_CACHE_MAX_BYTES = 256 * 1024**2
_CACHE_MAX_AGE = 24 * 60 * 60


def playable_audio(path: Path) -> bool:
    """Check the actual PCM container and final frame, including truncated output."""
    if path.is_symlink() or not path.is_file():
        return False
    try:
        with wave.open(str(path), "rb") as audio:
            frames = audio.getnframes()
            width, channels = audio.getsampwidth(), audio.getnchannels()
            if not (frames > 0 and width == 2 and channels in {1, 2} and 8_000 <= audio.getframerate() <= 192_000):
                return False
            audio.setpos(frames - 1)
            return len(audio.readframes(1)) == width * channels
    except (OSError, EOFError, ValueError, wave.Error):
        return False


def preview_details(directory: Path) -> dict:
    try:
        value = json.loads((directory / "request.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict):
        raise ValueError("Thiết lập của yêu cầu nghe thử không hợp lệ.")
    return value


def _volume(details: dict) -> float:
    volume = details.get("volume")
    return 1.0 if volume is None else float(volume)


def _fingerprint(item: dict, details: dict, model: str | None) -> str:
    content = [
        "preview-pcm16-1", str(item["owner_id"]), "vi", item["text"], item["voice"], model,
        float(item["rate"]), float(item["pitch"]) or 0.0, _volume(details) or 0.0,
        details.get("emotion") or "neutral",
    ]
    return hashlib.sha256(json.dumps(content, ensure_ascii=False, allow_nan=False).encode("utf-8")).hexdigest()


def preview_request_key(item: dict, details: dict) -> str:
    # Use the same id before and during a model download or replacement.
    return _fingerprint(item, details, None)


def preview_cache_path(tts, item: dict, details: dict) -> Path:
    return CACHE / f"{_fingerprint(item, details, tts.cache_key(item['voice']))}.wav"


def publish_cached_preview(source: Path, output: Path, check) -> bool:
    if not playable_audio(source):
        return False
    with tempfile.TemporaryDirectory(prefix=".preview-", dir=output.parent) as folder:
        copy = Path(folder) / "cached.wav"
        try:
            shutil.copyfile(source, copy)
        except FileNotFoundError:
            return False
        if not playable_audio(copy):
            return False
        check()
        copy.replace(output)
    try:
        os.utime(source, None)
    except FileNotFoundError:
        pass  # The newly published output is independent of the pruned cache entry.
    except OSError:
        LOGGER.debug("Không cập nhật được thời gian sử dụng cache nghe thử.", exc_info=True)
    return True


def reuse_cached_preview(item: dict, details: dict, output: Path, check) -> bool:
    """Fast path for the supervising worker. It does not load or download a model."""
    if details.get("action", "preview") != "preview" or not CACHE.is_dir():
        return False
    from .ai import VietnameseTTS

    tts = VietnameseTTS()
    if not any(voice["id"] == item["voice"] and voice["available"] for voice in tts.voices()):
        return False
    return publish_cached_preview(preview_cache_path(tts, item, details), output, check)


@contextmanager
def _cache_lock(cache_path: Path, check):
    # A small set of file locks prevents concurrent requests from synthesizing the same WAV twice.
    slot = cache_path.stem[:2]
    with (CACHE / f"{slot}.lock").open("a+b") as handle:
        if handle.seek(0, os.SEEK_END) == 0:
            handle.write(b"\0")
            handle.flush()
        if os.name == "nt":
            import msvcrt

            def acquire():
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)

            def release():
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            def acquire():
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

            def release():
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

        while True:
            check()
            try:
                acquire()
                break
            except OSError as error:
                if (getattr(error, "winerror", None) in {5, 6}
                        or error.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}):
                    raise
                time.sleep(0.10)
        try:
            yield
        finally:
            release()


def synthesize_preview(tts, item: dict, details: dict, output: Path, check) -> bool:
    """Generate one preview or copy an existing one. Return whether it used the disk cache."""
    from .pipeline import write_speech_preview

    CACHE.mkdir(parents=True, exist_ok=True)
    path = preview_cache_path(tts, item, details)
    with _cache_lock(path, check):
        if publish_cached_preview(path, output, check):
            return True

        with tempfile.TemporaryDirectory(prefix=".preview-", dir=output.parent) as folder:
            temporary = Path(folder)
            raw = temporary / "raw.wav"
            tts.synthesize(item["text"], item["voice"], raw, rate=item["rate"], pitch=item["pitch"],
                           emotion=details.get("emotion"), check=check)
            check()
            source, gain = raw, _volume(details)
            if gain != 1.0:
                source = temporary / "gain.wav"
                write_speech_preview(raw, source, gain, check)
            if not playable_audio(source):
                raise RuntimeError("TTS đã tạo tệp WAV rỗng hoặc hỏng. Hãy thử lại hoặc chọn giọng khác.")
            check()
            source.replace(output)

        try:
            with tempfile.TemporaryDirectory(prefix=".entry-", dir=output.parent) as folder:
                staged = Path(folder) / "audio.wav"
                shutil.copyfile(output, staged)
                check()
                staged.replace(path)
        except OSError:
            LOGGER.warning("Đã tạo WAV nghe thử nhưng không thể lưu cache.", exc_info=True)
        return False


def prune_preview_cache() -> int:
    if not CACHE.is_dir():
        return 0
    entries = []
    for path in CACHE.iterdir():
        if _CACHE_NAME.fullmatch(path.name) and path.is_file() and not path.is_symlink():
            try:
                state = path.stat()
                entries.append((state.st_mtime, state.st_size, path))
            except FileNotFoundError:
                continue
    total = sum(size for _, size, _ in entries)
    cutoff = time.time() - _CACHE_MAX_AGE
    removed = 0
    for modified, size, path in sorted(entries):
        if modified >= cutoff and total <= _CACHE_MAX_BYTES:
            break
        try:
            path.unlink()
        except (FileNotFoundError, PermissionError):
            continue  # A worker on Windows may currently be reading this disposable cache entry.
        total -= size
        removed += 1
    return removed
