"""Local capability detection and storage requirements."""

import importlib.util
import json
import os
import shutil
import subprocess
from functools import lru_cache
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from urllib.error import URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parent.parent
DATA = Path(os.getenv("VIDEO_TRANSLATOR_DATA", ROOT / "data")).expanduser().resolve()
FFMPEG = os.getenv("FFMPEG_PATH", "ffmpeg")
FFPROBE = os.getenv("FFPROBE_PATH", "ffprobe")
CORE_PROCESSING = ("faster-whisper", "ctranslate2", "numpy", "soundfile")


def processing_packages():
    installed = {}
    for package in (*CORE_PROCESSING, "piper-tts", "pyannote.audio", "torch"):
        try:
            installed[package] = version(package)
        except PackageNotFoundError:
            installed[package] = None
    return installed


@lru_cache(maxsize=1)
def gpu_status():
    names = []
    command = shutil.which("nvidia-smi")
    if command:
        try:
            result = subprocess.run(
                [command, "--query-gpu=name", "--format=csv,noheader"],
                capture_output=True, text=True, timeout=4, check=True,
            )
            names = [line.strip() for line in result.stdout.splitlines() if line.strip()]
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        import ctranslate2
        cuda_devices = ctranslate2.get_cuda_device_count()
        if cuda_devices:
            # Querying compute types initializes the relevant CTranslate2 CUDA backend.
            ctranslate2.get_supported_compute_types("cuda")
        available = cuda_devices > 0
        detail = "CUDA khả dụng." if available else "Xử lý bằng CPU."
    except (ImportError, OSError, RuntimeError) as exc:
        available = False
        detail = f"CUDA không khả dụng, dùng CPU. {exc}" if names else "Xử lý bằng CPU."
    return {"available": available, "name": names[0] if names else None, "devices": names, "detail": detail}


def ollama_status():
    url = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
    model = os.getenv("OLLAMA_MODEL", "qwen2.5:7b")
    result = {"available": False, "model": model, "installed": False}
    try:
        endpoint = urlsplit(url)
        if endpoint.scheme != "http" or endpoint.hostname not in {"127.0.0.1", "::1", "localhost"} or (
            endpoint.path or endpoint.query or endpoint.fragment or endpoint.username is not None
        ):
            return result

        class NoRedirect(HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                return None

        # Ollama is a local service. Ignore inherited Internet proxy configuration.
        opener = build_opener(ProxyHandler({}), NoRedirect())
        with opener.open(url + "/api/tags", timeout=2) as response:
            body = json.load(response)
        names = {item.get("name") for item in body.get("models", [])}
        result.update(available=True, installed=(model in names or model + ":latest" in names))
    except (OSError, URLError, ValueError):
        pass
    return result


def storage_status():
    usage = shutil.disk_usage(DATA)
    return {"free_bytes": usage.free, "total_bytes": usage.total}


def check_storage(source: Path, seconds: float):
    # Account for the output video, several 48 kHz stereo working tracks, and margin
    # for transient files. The uploaded source is already present on disk.
    required = max(512 * 1024**2, source.stat().st_size * 2 + int(seconds * 2_700_000))
    if storage_status()["free_bytes"] < required:
        raise RuntimeError(f"Ổ đĩa cần thêm ít nhất {required / 1024**3:.1f} GiB dung lượng trống để xử lý.")


def health():
    bandit_root = ROOT / "models" / "bandit-v2"
    bandit_source = Path(os.getenv("VIDEO_TRANSLATOR_BANDIT_SOURCE", bandit_root / "source"))
    bandit_checkpoint = Path(os.getenv("VIDEO_TRANSLATOR_BANDIT_CHECKPOINT", bandit_root / "model.ckpt"))
    packages = processing_packages()
    return {
        "status": "ok",
        "ffmpeg": bool(shutil.which(FFMPEG)),
        "ffprobe": bool(shutil.which(FFPROBE)),
        "gpu": gpu_status(),
        "packages": packages,
        "disk": storage_status(),
        "ollama": ollama_status(),
        "diarization": packages["pyannote.audio"] is not None and packages["torch"] is not None,
        "separation": (
            (bandit_source / "configs" / "models" / "bandit-mus64.yaml").is_file()
            and bandit_checkpoint.is_file()
            and importlib.util.find_spec("torch") is not None
            and importlib.util.find_spec("soundfile") is not None
        ),
    }
