"""Server filesystem layout, model readiness, and hardware telemetry."""

from __future__ import annotations

import csv
import importlib.util
import json
import os
import shutil
import site
import subprocess
import sys
import time
from functools import lru_cache
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parent.parent


def resolve_local_path(value: str | Path) -> Path:
    path = Path(os.path.expandvars(str(value))).expanduser()
    return (ROOT / path).resolve()


def _env_path(name: str, default: Path) -> Path:
    return resolve_local_path(os.getenv(name) or default)


def executable(name: str, default: str) -> str:
    """Resolve a configured executable, with relative paths based at the project root."""
    value = os.path.expandvars(os.getenv(name) or default).strip()
    if Path(value).parent != Path(".") or value.startswith((".", "~")):
        try:
            return str(resolve_local_path(value))
        except (OSError, RuntimeError, ValueError):
            return value
    if found := shutil.which(value):
        return found
    if os.name == "nt":
        filename = value if value.lower().endswith(".exe") else value + ".exe"
        for key, suffix in (
            ("LOCALAPPDATA", Path("Microsoft/WinGet/Links")),
            ("ProgramFiles", Path("WinGet/Links")),
        ):
            if base := os.getenv(key):
                candidate = Path(base) / suffix / filename
                if candidate.is_file():
                    return str(candidate)
    return value


DATA = _env_path("VIDEO_TRANSLATOR_DATA", ROOT / "data")
MODELS = _env_path("VIDEO_TRANSLATOR_MODELS", ROOT / "models")
LOGS = _env_path("VIDEO_TRANSLATOR_LOGS", ROOT / "logs")
ORIGINALS = DATA / "originals"
WORK = DATA / "work"
OUTPUT = DATA / "output"
UPLOADS = DATA / "uploads"
FFMPEG = executable("FFMPEG_PATH", "ffmpeg")
FFPROBE = executable("FFPROBE_PATH", "ffprobe")
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
CORE_PROCESSING = ("faster-whisper", "ctranslate2", "numpy", "soundfile")
BANDIT_PACKAGES = ("torch", "torchaudio", "pytorch-lightning", "librosa", "numpy", "PyYAML", "soundfile")
_STORAGE_LOCATIONS = {
    "originals": ORIGINALS,
    "work": WORK,
    "output": OUTPUT,
    "uploads": UPLOADS,
    "models": MODELS,
    "logs": LOGS,
}
_dll_directory_handles = []


def prepare_child_python(
    command: list[str], env: dict[str, str] | None = None,
) -> tuple[list[str], dict[str, str] | None]:
    """Bypass the Windows venv redirector so subprocess creation flags reach Python."""
    if os.name != "nt" or not command or os.path.normcase(command[0]) != os.path.normcase(sys.executable):
        return command, env
    base = getattr(sys, "_base_executable", None)
    if not base or os.path.normcase(base) == os.path.normcase(sys.executable):
        return command, env
    # The standard multiprocessing launcher uses this marker to keep the
    # venv's package paths when starting its base interpreter directly.
    child_env = dict(os.environ if env is None else env)
    child_env["__PYVENV_LAUNCHER__"] = sys.executable
    return [base, *command[1:]], child_env


def ensure_storage() -> None:
    for location in (ORIGINALS, WORK, OUTPUT, UPLOADS, LOGS):
        location.mkdir(parents=True, exist_ok=True)


def stop_subprocess(process: subprocess.Popen) -> None:
    """Stop an owned child and its observed descendants before cleaning outputs."""
    if process.poll() is not None:
        process.wait(timeout=5)
        return

    descendants = []
    try:
        import psutil
    except ImportError:
        psutil = None
    if psutil is not None:
        try:
            root = psutil.Process(process.pid)
            if root.ppid() == os.getpid() and process.poll() is None:
                # psutil retains PID and creation time together and checks
                # them again before signalling a descendant.
                descendants = root.children(recursive=True)
        except psutil.Error:
            pass

    deadline = time.monotonic() + 5
    try:
        if process.poll() is None:
            try:
                process.kill()
            except OSError:
                if process.poll() is None:
                    raise
    finally:
        # Capture first, then stop the parent so it cannot start a new tool
        # while the already observed children are being stopped.
        for child in reversed(descendants):
            try:
                child.kill()
            except psutil.Error:
                continue
    process.wait(timeout=5)

    while descendants and time.monotonic() < deadline:
        alive = []
        for child in descendants:
            try:
                if child.is_running() and child.status() != psutil.STATUS_ZOMBIE:
                    alive.append(child)
            except psutil.Error:
                continue
        descendants = alive
        if descendants:
            time.sleep(min(0.03, max(0, deadline - time.monotonic())))


def nvidia_smi() -> str | None:
    command = shutil.which("nvidia-smi")
    if command or os.name != "nt":
        return command
    for parent, suffix in (
        ("SystemRoot", Path("System32/nvidia-smi.exe")),
        ("ProgramFiles", Path("NVIDIA Corporation/NVSMI/nvidia-smi.exe")),
    ):
        if base := os.getenv(parent):
            candidate = Path(base) / suffix
            if candidate.is_file():
                return str(candidate)
    return None


@lru_cache(maxsize=1)
def prepare_cuda_dlls() -> tuple[str, ...]:
    """Make Windows CUDA 12/cuDNN 9 DLLs visible to the venv's native extensions."""
    if os.name != "nt":
        return ()
    candidates = []
    for part in os.getenv("CUDA_DLL_DIRS", "").split(os.pathsep):
        if part.strip():
            try:
                candidates.append(resolve_local_path(part.strip()))
            except (OSError, RuntimeError, ValueError):
                continue
    specification = importlib.util.find_spec("torch")
    if specification and specification.submodule_search_locations:
        candidates.extend(Path(package) / "lib" for package in specification.submodule_search_locations)
    for location in site.getsitepackages():
        root = Path(location) / "nvidia"
        for package in ("cublas", "cudnn", "cuda_runtime"):
            candidates.extend((root / package / "bin", root / package / "lib"))
    if toolkit := os.getenv("CUDA_PATH"):
        try:
            candidates.append(resolve_local_path(toolkit) / "bin")
        except (OSError, RuntimeError, ValueError):
            pass

    added = []
    for directory in dict.fromkeys(candidates):
        if directory.is_dir():
            try:
                _dll_directory_handles.append(os.add_dll_directory(str(directory)))
            except OSError:
                continue
            added.append(str(directory))
    if added:
        # Some native libraries discover dependencies using the process PATH.
        os.environ["PATH"] = os.pathsep.join([*added, os.environ.get("PATH", "")])
    return tuple(added)


def cuda_device_count() -> int:
    """Return GPUs usable by the Faster-Whisper runtime in this process."""
    try:
        prepare_cuda_dlls()
        import ctranslate2

        count = ctranslate2.get_cuda_device_count()
        if not count or not ctranslate2.get_supported_compute_types("cuda"):
            return 0
        if os.name == "nt":
            from ctypes import WinDLL

            # CTranslate2 loads these lazily on some builds. Detect missing DLLs
            # before choosing CUDA or presenting it as available in the interface.
            WinDLL("cublas64_12.dll")
            WinDLL("cudnn64_9.dll")
        return count
    except (ImportError, OSError, RuntimeError, ValueError):
        return 0


def processing_packages() -> dict:
    installed = {}
    for package in dict.fromkeys((*CORE_PROCESSING, "piper-tts", "pyannote.audio", *BANDIT_PACKAGES)):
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


def nvidia_metrics() -> list[dict]:
    command = nvidia_smi()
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
            creationflags=CREATE_NO_WINDOW,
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
    # Keep CUDA contexts and loaded libraries out of the web process.
    script = "from backend.system import cuda_device_count; print(cuda_device_count())"
    command, environment = prepare_child_python([sys.executable, "-c", script])
    try:
        output = subprocess.check_output(
            command, stderr=subprocess.DEVNULL, text=True, timeout=6,
            cwd=ROOT, env=environment, creationflags=CREATE_NO_WINDOW,
        )
        return int(output.strip())
    except (OSError, subprocess.SubprocessError, ValueError):
        return 0


def gpu_status(devices: list[dict] | None = None) -> dict:
    devices = nvidia_metrics() if devices is None else devices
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
    allowed = {"127.0.0.1", "::1", "localhost", *configured_hosts}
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


def ollama_status(model: str | None = None) -> dict:
    model = model or os.getenv("OLLAMA_MODEL", "qwen2.5:7b")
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


def _cpu_metrics() -> dict:
    try:
        import psutil

        host_percent = psutil.cpu_percent(interval=0.12)
    except (ImportError, OSError):
        host_percent = None
    return {"usage_percent": host_percent, "logical_cores": os.cpu_count() or 1, "scope": "host"}


def _memory_metrics() -> dict:
    try:
        import psutil

        available = psutil.virtual_memory()
    except (ImportError, OSError):
        available = None
    return {
        "total_bytes": available.total if available else None,
        "used_bytes": available.total - available.available if available else None,
        "available_bytes": available.available if available else None,
        "usage_percent": available.percent if available else None,
        "scope": "host",
    }


def bandit_assets() -> tuple[Path, Path]:
    root = MODELS / "bandit-v2"
    return (
        _env_path("VIDEO_TRANSLATOR_BANDIT_SOURCE", root / "source"),
        _env_path("VIDEO_TRANSLATOR_BANDIT_CHECKPOINT", root / "checkpoint-multi.ckpt"),
    )


def bandit_status(packages: dict | None = None) -> dict:
    """Check verified assets and installed packages without importing ML runtimes."""
    from .bandit_download import check_assets
    from .bandit_runtime import PYTHON_PACKAGES, TORCH

    if packages is None:
        packages = processing_packages()
    missing = [name for name in BANDIT_PACKAGES if not packages.get(name)]
    installed = {name: package for name, package in packages.items() if package}
    incompatible = []
    for requirement in (*TORCH, *PYTHON_PACKAGES):
        name, expected = requirement.split("==", 1)
        if name in installed and installed[name].partition("+")[0] != expected:
            incompatible.append(name)
    if installed.get("torch") and installed.get("torchaudio") and installed["torch"] != installed["torchaudio"]:
        incompatible = list(dict.fromkeys((*incompatible, "torch", "torchaudio")))
    try:
        assets = check_assets(*bandit_assets())
    except (OSError, RuntimeError, ValueError):
        assets = {"source_ready": False, "checkpoint_ready": False, "checkpoint_state": "invalid", "ready": False}
    return {
        "source_ready": assets["source_ready"],
        "checkpoint_ready": assets["checkpoint_ready"],
        "checkpoint_state": assets["checkpoint_state"],
        "missing_packages": missing,
        "incompatible_packages": incompatible,
        "ready": assets["ready"] and not missing and not incompatible,
    }


def _cache_has_files(repository: str, filenames: tuple[str, ...]) -> bool:
    try:
        from huggingface_hub import try_to_load_from_cache

        return all(isinstance(try_to_load_from_cache(repository, name), str) for name in filenames)
    except (ImportError, OSError, RuntimeError, ValueError):
        return False


def _model_label(location: str) -> str:
    path = Path(location)
    if path.is_absolute() or path.exists():
        return path.name
    return location


def model_reference(name: str, default: str, *, selected: str | None = None) -> str:
    """Interpret local file paths the same way for the API, setup, and worker."""
    value = selected or os.getenv(name) or default
    try:
        path = resolve_local_path(value)
        if name == "WHISPER_MODEL" and Path(value).name == value:
            provisioned = MODELS / "whisper" / value
            if (provisioned / "model.bin").is_file():
                return str(provisioned)
        if path.exists() or path.is_relative_to(MODELS) or Path(value).is_absolute() or value.startswith((".", "~")):
            return str(path)
    except (OSError, RuntimeError, ValueError):
        pass
    return value


def _whisper_repository(name: str) -> str:
    # Match the aliases in the pinned Faster-Whisper package without importing
    # its native inference library on startup just to inspect cached files.
    if name == "large":
        name = "large-v3"
    if name in {"turbo", "large-v3-turbo"}:
        return "mobiuslabsgmbh/faster-whisper-large-v3-turbo"
    if name == "distil-large-v3.5":
        return "distil-whisper/distil-large-v3.5-ct2"
    if name in {"distil-large-v2", "distil-large-v3", "distil-medium.en", "distil-small.en"}:
        return "Systran/faster-distil-whisper-" + name.removeprefix("distil-")
    if name in {"tiny", "tiny.en", "base", "base.en", "small", "small.en", "medium", "medium.en",
                "large-v1", "large-v2", "large-v3"}:
        return f"Systran/faster-whisper-{name}"
    return name


def _selected_models() -> dict:
    from .model_settings import snapshot

    try:
        return snapshot()
    except (AttributeError, OSError, TypeError, ValueError):
        return {}


def local_pyannote_available() -> bool:
    from importlib.util import find_spec

    if not find_spec("pyannote") or not find_spec("pyannote.audio") or not find_spec("torch"):
        return False
    reference = model_reference("PYANNOTE_MODEL", "pyannote/speaker-diarization-community-1")
    path = Path(reference)
    return bool(
        (path.is_dir() and (path / "config.yaml").is_file())
        or (path.is_file() and path.suffix in {".yaml", ".yml"})
        or ("/" in reference and _cache_has_files(reference, ("config.yaml",)))
    )


def model_status() -> dict:
    from .ai import VietnameseTTS
    from .speakers import speaker_embedding_available

    packages = processing_packages()
    selected = _selected_models()
    translation = ollama_status(selected.get("OLLAMA_MODEL"))
    asr_name = model_reference("WHISPER_MODEL", "small", selected=selected.get("WHISPER_MODEL"))
    asr_ready = False
    if packages.get("faster-whisper") and packages.get("ctranslate2"):
        asr_path = Path(asr_name)
        if asr_path.is_dir():
            asr_ready = all((asr_path / name).is_file() for name in ("config.json", "model.bin"))
        elif not asr_path.is_absolute() and not asr_name.startswith(("~", ".")):
            repository = _whisper_repository(asr_name)
            asr_ready = "/" in repository and _cache_has_files(repository, ("config.json", "model.bin"))

    diarization_ready = local_pyannote_available() or speaker_embedding_available()
    voices = VietnameseTTS().voices()
    available_voices = [voice["id"] for voice in voices if voice.get("available", True)
                        and voice.get("quality") == "neural" and voice.get("automatic", True)]
    bandit = bandit_status(packages)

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
        "tts": {**entry("VieNeu-TTS / Piper medium", bool(available_voices)), "voices": available_voices},
        "diarization": entry("WeSpeaker / pyannote Community-1", diarization_ready),
        "separation": {**entry("BandIt v2 · checkpoint-multi", bandit["ready"]), **bandit},
    }


def resource_status() -> dict:
    devices = nvidia_metrics()
    return {
        "cpu": _cpu_metrics(),
        "memory": _memory_metrics(),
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
    from .speakers import speaker_embedding_available

    packages = processing_packages()
    return {
        "status": "ok",
        "ffmpeg": bool(shutil.which(executable("FFMPEG_PATH", "ffmpeg"))),
        "ffprobe": bool(shutil.which(executable("FFPROBE_PATH", "ffprobe"))),
        "gpu": gpu_status(),
        "packages": packages,
        "disk": storage_status(),
        "ollama": ollama_status(_selected_models().get("OLLAMA_MODEL")),
        "diarization": local_pyannote_available() or speaker_embedding_available(),
        "separation": bandit_status(packages)["ready"],
    }
