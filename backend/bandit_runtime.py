"""Install and check the local dependencies used by the official BandIt adapter."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from tempfile import TemporaryDirectory

from .system import CREATE_NO_WINDOW, ROOT, executable, nvidia_smi, prepare_child_python


TORCH = ("torch==2.8.0", "torchaudio==2.8.0")
PYTHON_PACKAGES = (
    "numpy==2.2.6",
    "soundfile==0.13.1",
    "PyYAML==6.0.4",
    "librosa==0.11.0",
    "pytorch-lightning==2.5.6",
)


class BanditRuntimeError(RuntimeError):
    pass


def _version(package):
    try:
        return version(package)
    except PackageNotFoundError:
        return None


def _missing_packages(requirements):
    missing = []
    for requirement in requirements:
        package, expected = requirement.split("==", 1)
        installed = _version(package)
        if installed is None or installed.split("+", 1)[0] != expected:
            missing.append(requirement)
    return missing


def _torch_missing():
    installed = [(_version(spec.split("==")[0]) or "").partition("+")[2] for spec in TORCH]
    return _missing_packages(TORCH) or (list(TORCH) if installed[0] != installed[1] else [])


def ffmpeg_commands():
    return {
        name: shutil.which(executable(f"{name.upper()}_PATH", name))
        for name in ("ffmpeg", "ffprobe")
    }


def missing_dependencies():
    return _torch_missing() + _missing_packages(PYTHON_PACKAGES) + [
        name for name, path in ffmpeg_commands().items() if not path
    ]


def _command(command, *, timeout, label):
    command, environment = prepare_child_python(command)
    try:
        result = subprocess.run(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", cwd=ROOT,
            timeout=timeout, env=environment, creationflags=CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise BanditRuntimeError(f"Không chạy được {label} ({type(error).__name__}).") from error
    return result


def _install_ffmpeg(notify):
    if all(ffmpeg_commands().values()):
        return
    winget = shutil.which("winget") if os.name == "nt" else None
    if not winget:
        raise BanditRuntimeError(
            "Chưa tìm thấy FFmpeg và FFprobe. Trên Windows, cài App Installer để bật WinGet "
            "hoặc chạy install.bat, rồi thử lại."
        )
    notify("Đang cài FFmpeg và FFprobe từ WinGet.")
    result = _command(
        [winget, "install", "--id", "Gyan.FFmpeg", "--exact", "--source", "winget",
         "--accept-package-agreements", "--accept-source-agreements", "--silent"],
        timeout=900, label="WinGet",
    )
    if not all(ffmpeg_commands().values()):
        raise BanditRuntimeError(
            f"Chưa tìm thấy FFmpeg/FFprobe sau khi chạy WinGet (mã {result.returncode}). "
            "Kiểm tra quyền cài đặt và cấu hình FFMPEG_PATH/FFPROBE_PATH."
        )


def _compatible_driver():
    if not (command := nvidia_smi()):
        return False
    try:
        result = _command(
            [command, "--query-gpu=driver_version", "--format=csv,noheader"],
            timeout=5, label="nvidia-smi",
        )
        drivers = result.stdout.strip().splitlines()
        return result.returncode == 0 and any(int(driver.split(".")[0]) >= 560 for driver in drivers)
    except (BanditRuntimeError, ValueError):
        return False


def _pip_install(requirements, *, index=None):
    command = [sys.executable, "-m", "pip", "--disable-pip-version-check", "--no-input",
               "install", "--no-cache-dir"]
    if index:
        command.extend(("--index-url", index))
    result = _command([*command, *requirements], timeout=1800, label="pip")
    if result.returncode:
        names = ", ".join(requirements)
        raise BanditRuntimeError(
            f"pip không cài được {names} (mã thoát {result.returncode}). "
            "Kiểm tra kết nối kho gói, dung lượng đĩa và quyền ghi vào .venv."
        )


def ensure_dependencies(notify):
    _install_ffmpeg(notify)
    for name, path in ffmpeg_commands().items():
        if not path or _command([path, "-version"], timeout=10, label=name).returncode:
            raise BanditRuntimeError(f"{name} không chạy được. Kiểm tra đường dẫn và phiên bản của công cụ.")
    torch_missing = _torch_missing()
    python_missing = _missing_packages(PYTHON_PACKAGES)
    if torch_missing or python_missing:
        if sys.prefix == sys.base_prefix:
            raise BanditRuntimeError("Cần chạy trình cài BandIt trong .venv để cài các thư viện còn thiếu.")
        if torch_missing:
            flavor = "cu126" if _compatible_driver() else "cpu"
            notify(f"Đang cài PyTorch và TorchAudio ({'CUDA 12.6' if flavor == 'cu126' else 'CPU'}).")
            try:
                _pip_install(tuple(f"{spec}+{flavor}" for spec in TORCH),
                             index=f"https://download.pytorch.org/whl/{flavor}")
            except BanditRuntimeError:
                if flavor != "cu126":
                    raise
                notify("Cài gói CUDA thất bại. Đang cài PyTorch và TorchAudio cho CPU.")
                _pip_install(tuple(f"{spec}+cpu" for spec in TORCH),
                             index="https://download.pytorch.org/whl/cpu")
        if python_missing:
            notify("Đang cài các thư viện xử lý âm thanh cần thiết cho BandIt.")
            _pip_install(python_missing)
    notify("Đang kiểm tra thư viện và thiết bị xử lý BandIt.")
    code = (
        "from backend.media import validate_bandit_runtime; "
        "print('BANDIT_DEVICE=' + validate_bandit_runtime()['device'])"
    )
    result = _command([sys.executable, "-X", "utf8", "-c", code], timeout=90, label="kiểm tra thư viện BandIt")
    if result.returncode:
        raise BanditRuntimeError(
            "Không nạp được thư viện BandIt. Kiểm tra các phiên bản PyTorch, TorchAudio và thư viện âm thanh "
            "trong .venv bằng check_system.bat."
        )
    return "cuda" if "BANDIT_DEVICE=cuda" in result.stdout.splitlines() else "cpu"


def _smoke(source, checkpoint, device):
    import numpy as np
    import soundfile as sf

    from .media import RATE, STEMS, _bandit_inference

    with TemporaryDirectory(prefix="vietdub-bandit-check-") as temporary:
        folder = Path(temporary)
        sample = folder / "sample.wav"
        cache = folder / "cache"
        cache.mkdir()
        timeline = np.arange(RATE * 2) / RATE
        left = 0.18 * np.sin(2 * np.pi * 220 * timeline) + 0.09 * np.sin(2 * np.pi * 550 * timeline)
        right = 0.18 * np.sin(2 * np.pi * 330 * timeline) + 0.09 * np.sin(2 * np.pi * 660 * timeline)
        sf.write(sample, np.column_stack((left, right)), RATE, subtype="PCM_16")
        chosen = _bandit_inference(source, checkpoint, sample, folder, cache, device)
        tracks = [sf.read(folder / f"{name}.wav", dtype="float32", always_2d=True) for name in STEMS]
        if any(rate != RATE or waveform.shape != (RATE * 2, 2) or not np.isfinite(waveform).all()
               for waveform, rate in tracks):
            raise BanditRuntimeError("BandIt đã tạo đường âm thanh sai định dạng hoặc thời lượng.")
        if len({waveform.tobytes() for waveform, _ in tracks}) == 1:
            raise BanditRuntimeError("Ba đường kiểm tra của BandIt có cùng tín hiệu.")
    print("BANDIT_DEVICE=" + chosen)


def verify_separation(source: Path, checkpoint: Path, device: str):
    result = _command(
        [sys.executable, "-X", "utf8", "-m", "backend.bandit_runtime", "--smoke",
         str(source), str(checkpoint), device],
        timeout=600, label="thử tách âm thanh BandIt",
    )
    if result.returncode:
        detail = result.stdout.strip().splitlines()[-1:] or ["không có chi tiết"]
        raise BanditRuntimeError(f"Không tách được âm thanh mẫu bằng checkpoint BandIt. {detail[0][:400]}")
    for line in reversed(result.stdout.splitlines()):
        if line in {"BANDIT_DEVICE=cpu", "BANDIT_DEVICE=cuda"}:
            return line.split("=", 1)[1]
    raise BanditRuntimeError("Chưa xác nhận được kết quả tách ba đường âm thanh.")


if __name__ == "__main__" and len(sys.argv) == 5 and sys.argv[1] == "--smoke":
    _smoke(Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4])
