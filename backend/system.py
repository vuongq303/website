"""Server filesystem layout, model readiness, and hardware telemetry."""

from __future__ import annotations

import csv
import json
import os
import shutil
import subprocess
import sys
import time
from functools import lru_cache
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parent.parent
DATA = Path(os.getenv("VIDEO_TRANSLATOR_DATA", ROOT / "data")).expanduser().resolve()
MODELS = Path(os.getenv("VIDEO_TRANSLATOR_MODELS", ROOT / "models")).expanduser().resolve()
ORIGINALS = DATA / "originals"
WORK = DATA / "work"
OUTPUT = DATA / "output"
UPLOADS = DATA / "uploads"
FFMPEG = os.getenv("FFMPEG_PATH", "ffmpeg")
FFPROBE = os.getenv("FFPROBE_PATH", "ffprobe")
CORE_PROCESSING = ("faster-whisper", "ctranslate2", "numpy", "soundfile")
_STORAGE_LOCATIONS = {
    "originals": ORIGINALS,
    "work": WORK,
    "output": OUTPUT,
    "uploads": UPLOADS,
    "models": MODELS,
}


def ensure_storage() -> None:
    for location in (ORIGINALS, WORK, OUTPUT, UPLOADS):
        location.mkdir(parents=True, exist_ok=True)


def processing_packages() -> dict:
    installed = {}
    for package in (*CORE_PROCESSING, "piper-tts", "pyannote.audio", "torch", "torchaudio", "pytorch-lightning"):
        try:
            installed[package] = version(package)
        except PackageNotFoundError:
            installed[package] = None
    return installed


def _number(text: str, factor: int = 1) -> float | int | None:
    try:
        value = float(text)
    except ValueError:
        return None
    if not 0 <= value < float("inf"):
        return None
    return round(value * factor) if factor > 1 else value


def _gpu_metrics() -> list[dict]:
    command = shutil.which("nvidia-smi")
    if not command:
        return []
    try:
        result = subprocess.run(
            [
                command,
                "--query-gpu=index,name,utilization.gpu,memory.total,memory.used,temperature.gpu,driver_version",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True, text=True, timeout=3, check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return []
    metrics = []
    for row in csv.reader(result.stdout.splitlines(), skipinitialspace=True):
        if len(row) != 7:
            continue
        index, name, usage, memory_total, memory_used, temperature, driver = (item.strip() for item in row)
        if not index.isdecimal():
            continue
        metrics.append({
            "index": int(index),
            "name": name,
            "usage_percent": _number(usage),
            "memory_total_bytes": _number(memory_total, 1024 ** 2),
            "memory_used_bytes": _number(memory_used, 1024 ** 2),
            "temperature_c": _number(temperature),
            "driver_version": driver or None,
        })
    return metrics


@lru_cache(maxsize=1)
def _cuda_device_count() -> int:
    # FastAPI and Celery's parent process must not create a CUDA context.
    # Isolate the device check in a process that exits before either can fork.
    script = (
        "import ctranslate2; "
        "count = ctranslate2.get_cuda_device_count(); "
        "print(count if count and ctranslate2.get_supported_compute_types('cuda') else 0)"
    )
    try:
        output = subprocess.check_output(
            [sys.executable, "-c", script], stderr=subprocess.DEVNULL, text=True, timeout=3,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return int(output.strip())
    except (OSError, subprocess.SubprocessError, ValueError):
        return 0


def gpu_status(devices: list[dict] | None = None) -> dict:
    devices = _gpu_metrics() if devices is None else devices
    names = [item["name"] for item in devices]
    cuda_devices = _cuda_device_count() if names else 0
    if cuda_devices:
        detail = "CUDA khả dụng cho Faster-Whisper."
    elif names:
        detail = "Đã phát hiện GPU NVIDIA. Faster-Whisper đang dùng CPU."
    else:
        detail = "Xử lý bằng CPU."
    return {
        "available": cuda_devices > 0,
        "name": names[0] if names else None,
        "devices": names,
        "detail": detail,
    }


def ollama_url(url: str | None = None) -> str:
    """Return a configured backend origin. Only explicitly trusted hosts may receive prompts."""
    url = (url or os.getenv("OLLAMA_URL", "http://127.0.0.1:11434")).rstrip("/")
    if any(ord(character) < 33 for character in url):
        raise ValueError("OLLAMA_URL chứa ký tự không hợp lệ.")
    endpoint = urlsplit(url)
    configured_hosts = {
        host.strip().lower() for host in os.getenv("OLLAMA_ALLOWED_HOSTS", "").split(",") if host.strip()
    }
    allowed = {"127.0.0.1", "::1", "localhost", "ollama", *configured_hosts}
    if (
        endpoint.scheme not in {"http", "https"}
        or endpoint.hostname not in allowed
        or endpoint.path or endpoint.query or endpoint.fragment
        or endpoint.username is not None or endpoint.password is not None
    ):
        raise ValueError("OLLAMA_URL phải trỏ tới dịch vụ Ollama nội bộ đã được cấu hình.")
    # Evaluate the validated port property to reject a malformed/out-of-range port.
    if endpoint.port == 0:
        raise ValueError("Cổng Ollama không hợp lệ.")
    return url


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def ollama_opener():
    return build_opener(ProxyHandler({}), _NoRedirect())


def ollama_status() -> dict:
    model = os.getenv("OLLAMA_MODEL", "qwen2.5:7b")
    result = {"available": False, "model": model, "installed": False}
    try:
        # Use the internal service directly and never follow an unexpected redirect.
        with ollama_opener().open(ollama_url() + "/api/tags", timeout=2) as response:
            body = json.load(response)
        names = {item.get("name") for item in body.get("models", [])}
        result.update(available=True, installed=(model in names or model + ":latest" in names))
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return result


def _existing_ancestor(path: Path) -> Path:
    while not path.exists() and path != path.parent:
        path = path.parent
    return path


def _disk(path: Path) -> dict:
    usage = shutil.disk_usage(_existing_ancestor(path))
    return {
        "total_bytes": usage.total,
        "used_bytes": usage.used,
        "free_bytes": usage.free,
        "usage_percent": round(100 * usage.used / usage.total, 1) if usage.total else None,
    }


def storage_status() -> dict:
    return _disk(DATA)


def check_storage(source: Path, seconds: float) -> None:
    # The uploaded source is already stored. Budget separately for transient WAV
    # data and final media so deployment on two volumes is checked accurately.
    work = max(384 * 1024**2, int(seconds * 2_700_000))
    output = max(128 * 1024**2, source.stat().st_size * 2 + int(seconds * 97_000))
    work_volume = _existing_ancestor(WORK)
    output_volume = _existing_ancestor(OUTPUT)
    if work_volume.stat().st_dev == output_volume.stat().st_dev:
        checks = [(work_volume, work + output, "xử lý và xuất video")]
    else:
        checks = [(work_volume, work, "xử lý"), (output_volume, output, "xuất video")]
    for location, required, purpose in checks:
        if _disk(location)["free_bytes"] < required:
            raise RuntimeError(f"Ổ đĩa {purpose} cần ít nhất {required / 1024**3:.1f} GiB dung lượng trống.")


def _cgroup_dir() -> Path:
    root = Path("/sys/fs/cgroup")
    try:
        with Path("/proc/self/cgroup").open(encoding="ascii") as membership:
            for entry in membership:
                if entry.startswith("0::"):
                    group = root / entry.partition("0::")[2].strip().lstrip("/")
                    if group.resolve().is_relative_to(root) and group.is_dir():
                        return group
    except OSError:
        pass
    return root


def _cgroup_file(group: Path, name: str) -> str:
    try:
        return (group / name).read_text(encoding="ascii").strip()
    except OSError:
        return ""


def _cgroup_cpu_time(group: Path) -> int | None:
    for line in _cgroup_file(group, "cpu.stat").splitlines():
        label, _, value = line.partition(" ")
        if label == "usage_usec" and value.isdecimal():
            return int(value)
    return None


def _cpu_metrics(group: Path) -> tuple[dict, dict | None]:
    host_cores = os.cpu_count() or 1
    start = _cgroup_cpu_time(group)
    clock = time.monotonic()
    try:
        import psutil

        host_percent = psutil.cpu_percent(interval=0.12)
    except (ImportError, OSError):
        host_percent = None
        if start is not None:
            time.sleep(0.12)
    host = {"usage_percent": host_percent, "logical_cores": host_cores, "scope": "host"}
    end = _cgroup_cpu_time(group)
    elapsed = time.monotonic() - clock
    if start is None or end is None or end < start or elapsed <= 0:
        return host, None

    affinity = getattr(os, "sched_getaffinity", None)
    try:
        cores = len(affinity(0)) if affinity else host_cores
    except OSError:
        cores = host_cores
    limit = _cgroup_file(group, "cpu.max").split()
    if len(limit) == 2:
        quota, period = limit
        if quota.isdecimal() and period.isdecimal() and int(period) > 0:
            cores = min(cores, int(quota) / int(period))
    if cores <= 0:
        return host, None
    percent = round(min(100, (end - start) / (elapsed * 1_000_000 * cores) * 100), 1)
    return host, {"usage_percent": percent, "logical_cores": cores, "scope": "cgroup"}


def _memory_metrics(group: Path) -> tuple[dict, dict | None]:
    maximum = _cgroup_file(group, "memory.max")
    current = _cgroup_file(group, "memory.current")
    try:
        import psutil

        available = psutil.virtual_memory()
    except (ImportError, OSError):
        available = None
    host = {
        "total_bytes": available.total if available else None,
        "used_bytes": available.total - available.available if available else None,
        "available_bytes": available.available if available else None,
        "usage_percent": available.percent if available else None,
        "scope": "host",
    }
    if not current.isdecimal():
        return host, None
    total = int(maximum) if maximum.isdecimal() and int(maximum) > 0 else None
    used = int(current)
    return host, {
        "total_bytes": total,
        "used_bytes": used,
        "available_bytes": max(0, total - used) if total else None,
        "usage_percent": round(min(100, 100 * used / total), 1) if total else None,
        "scope": "cgroup",
    }


def bandit_assets() -> tuple[Path, Path]:
    root = MODELS / "bandit-v2"
    return (
        Path(os.getenv("VIDEO_TRANSLATOR_BANDIT_SOURCE", root / "source")).expanduser().resolve(),
        Path(os.getenv("VIDEO_TRANSLATOR_BANDIT_CHECKPOINT", root / "model.ckpt")).expanduser().resolve(),
    )


def _bandit_installed(packages: dict) -> bool:
    source, checkpoint = bandit_assets()
    return (
        (source / "configs/models/bandit-mus64.yaml").is_file()
        and checkpoint.is_file()
        and all(packages.get(package) for package in ("torch", "torchaudio", "pytorch-lightning", "soundfile"))
    )


def _cache_has_files(repository: str, filenames: tuple[str, ...]) -> bool:
    try:
        from huggingface_hub import try_to_load_from_cache

        return all(isinstance(try_to_load_from_cache(repository, name), str) for name in filenames)
    except (ImportError, OSError, ValueError):
        return False


def _model_label(location: str) -> str:
    path = Path(location).expanduser()
    if path.is_absolute() or path.exists():
        return path.name
    return location


def model_status() -> dict:
    from .ai import VietnameseTTS

    packages = processing_packages()
    translation = ollama_status()
    asr_name = os.getenv("WHISPER_MODEL", "small")
    diarization_name = os.getenv("PYANNOTE_MODEL", "pyannote/speaker-diarization-community-1")
    asr_ready = False
    if packages.get("faster-whisper"):
        asr_path = Path(asr_name).expanduser()
        if asr_path.is_dir():
            asr_ready = all((asr_path / name).is_file() for name in ("config.json", "model.bin"))
        else:
            try:
                from faster_whisper.utils import _MODELS as whisper_models

                repository = whisper_models.get(asr_name, asr_name)
                asr_ready = "/" in repository and _cache_has_files(repository, ("config.json", "model.bin"))
            except ImportError:
                pass

    diarization_runtime = bool(packages.get("pyannote.audio") and packages.get("torch"))
    diarization_path = Path(diarization_name).expanduser()
    diarization_ready = diarization_runtime and (
        (diarization_path.is_dir() and (diarization_path / "config.yaml").is_file())
        or (diarization_path.is_file() and diarization_path.suffix in {".yaml", ".yml"})
        or ("/" in diarization_name and _cache_has_files(diarization_name, ("config.yaml",)))
    )
    voices = VietnameseTTS().voices()
    available_voices = [voice["id"] for voice in voices if voice.get("available", True)]
    bandit_ready = _bandit_installed(packages)

    def entry(name: str, installed: bool) -> dict:
        return {"name": name, "installed": installed, "status": "ready" if installed else "missing"}

    return {
        "asr": entry(_model_label(asr_name), asr_ready),
        "translation": {
            **entry(translation["model"], translation["installed"]),
            "available": translation["available"],
            "status": "unavailable" if not translation["available"] else (
                "ready" if translation["installed"] else "missing"
            ),
        },
        "tts": {**entry("Piper / eSpeak NG", bool(available_voices)), "voices": available_voices},
        "diarization": entry(_model_label(diarization_name), diarization_ready),
        "separation": entry("BandIt v2", bandit_ready),
    }


def resource_status() -> dict:
    group = _cgroup_dir()
    devices = _gpu_metrics()
    cpu, container_cpu = _cpu_metrics(group)
    memory, container_memory = _memory_metrics(group)
    return {
        "cpu": cpu,
        "memory": memory,
        "container": {"cpu": container_cpu, "memory": container_memory},
        "gpu": {
            **gpu_status(devices),
            "device_count": len(devices),
            "devices": devices,
        },
        "disk": {
            **storage_status(),
            "volumes": {name: _disk(path) for name, path in _STORAGE_LOCATIONS.items()},
        },
        "models": model_status(),
    }


def health() -> dict:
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
        "separation": _bandit_installed(packages),
    }
