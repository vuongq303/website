"""Check the native VietDub installation without starting the server or loading AI models."""

from __future__ import annotations

import argparse
import importlib.metadata
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parent
VENV = ROOT / ".venv"
ENV_FILE = ROOT / ".env"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
MODELS = {
    "separation": ("Mô hình tách âm thanh", "Tải checkpoint BandIt được hỗ trợ bằng download_models.bat hoặc chọn các đường âm thanh có sẵn."),
    "asr": ("Mô hình nhận diện lời thoại", "Chạy download_models.bat và kiểm tra WHISPER_MODEL trong .env."),
    "translation": ("Mô hình dịch", "Khởi động Ollama và chạy download_models.bat để tải mô hình cục bộ."),
    "tts": ("Mô hình lồng tiếng", "Chạy download_models.bat -TtsOnly để chuẩn bị VieNeu-TTS hoặc Piper VAIS 1000 medium."),
    "diarization": ("Mô hình phân biệt người nói", "Xem README.md về PYANNOTE_MODEL và quyền tải mô hình tùy chọn."),
}


class Report:
    def __init__(self) -> None:
        self.counts = {"PASS": 0, "WARNING": 0, "FAILED": 0}

    def show(self, status: str, item: str, message: str, hint: str = "") -> None:
        self.counts[status] += 1
        print(f"[{status}] {item} · {message}", flush=True)
        if hint:
            print(f"  Cách xử lý · {hint}", flush=True)

    def finish(self) -> int:
        print("\n" + " · ".join(f"{key}: {value}" for key, value in self.counts.items()))
        return int(self.counts["FAILED"] > 0)


def run(command: list[str], timeout: int) -> subprocess.CompletedProcess:
    environment = None
    flags = CREATE_NO_WINDOW
    if os.name == "nt" and command[0] == sys.executable:
        try:
            from backend.system import prepare_child_python
        except ImportError:
            # Bootstrap diagnostics also run before the project dependencies exist.
            flags = 0
        else:
            command, environment = prepare_child_python(command)
    return subprocess.run(
        command, cwd=ROOT, stdin=subprocess.DEVNULL, capture_output=True,
        text=True, encoding="utf-8", errors="replace", timeout=timeout,
        env=environment, creationflags=flags,
    )


def using_project_venv() -> bool:
    return Path(sys.prefix).resolve() == VENV.resolve() and sys.prefix != sys.base_prefix


def python_checks(report: Report, venv_error: bool) -> None:
    version = ".".join(map(str, sys.version_info[:3]))
    bits = struct.calcsize("P") * 8
    if sys.version_info[:2] == (3, 11) and bits == 64:
        report.show("PASS", "Python", f"Đang chạy Python {version}, {bits}-bit.")
    else:
        status = "FAILED" if os.name == "nt" or sys.version_info < (3, 11) or bits != 64 else "WARNING"
        report.show(status, "Python", f"Đang chạy Python {version}, {bits}-bit. Bản cài Windows dùng Python 3.11 x64.",
                    "Cài Python 3.11 x64 rồi chạy install.bat để tạo môi trường được hỗ trợ.")
    if using_project_venv() and (VENV / "pyvenv.cfg").is_file():
        report.show("PASS", "Môi trường venv", "Đang dùng trình thông dịch trong .venv của dự án.")
    else:
        detail = "Không chạy được Python trong .venv." if venv_error else "Không dùng được .venv của dự án."
        report.show("FAILED", "Môi trường venv", detail, "Chạy install.bat từ thư mục dự án.")


def env_check(report: Report) -> None:
    if not ENV_FILE.is_file():
        external = bool(os.getenv("DATABASE_URL") or os.getenv("MYSQL_USER"))
        report.show(
            "WARNING" if external else "FAILED", "Tệp .env", "Chưa có .env trong thư mục dự án.",
            "Chép .env.example thành .env rồi nhập tài khoản và mật khẩu MySQL của bạn.",
        )
        return
    try:
        from dotenv import load_dotenv

        with ENV_FILE.open("rb") as file:
            file.read(1)
        load_dotenv(ENV_FILE, override=False, encoding="utf-8-sig")
    except (ImportError, OSError, ValueError) as error:
        report.show("FAILED", "Tệp .env", f"Không thể nạp cấu hình ({type(error).__name__}).",
                    "Kiểm tra quyền đọc, mã hóa UTF-8 và cài python-dotenv qua install.bat.")
        return
    report.show("PASS", "Tệp .env", "Tệp cấu hình tồn tại và đã được đọc.")


def requirements(path: Path) -> list[tuple[str, str]]:
    found = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.partition("#")[0].strip()
        match = re.fullmatch(r"([A-Za-z0-9_.-]+)(?:\[[^\]]+\])?==([^\s;]+)", line)
        if match:
            found.append(match.groups())
    return found


def package_group(report: Report, title: str, filename: str, failure: str) -> None:
    try:
        expected = requirements(ROOT / filename)
    except OSError:
        expected = []
    if not expected:
        report.show(failure, title, f"Không đọc được các phiên bản cố định trong {filename}.",
                    "Khôi phục tệp requirements của dự án rồi chạy install.bat.")
        return
    errors = []
    for name, expected_version in expected:
        try:
            actual = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            errors.append(f"{name} thiếu")
            continue
        if actual.split("+", 1)[0] != expected_version:
            errors.append(f"{name} {actual} (cần {expected_version})")
    if errors:
        report.show(failure, title, ", ".join(errors) + ".", "Chạy install.bat trong dự án để đồng bộ thư viện.")
    else:
        report.show("PASS", title, f"Khớp phiên bản của {len(expected)} gói trong {filename}.")


def package_checks(report: Report) -> None:
    package_group(report, "Thư viện web và dữ liệu", "requirements-core.txt", "FAILED")
    package_group(report, "Thư viện xử lý AI", "requirements.txt", "WARNING")
    try:
        result = run([sys.executable, "-m", "pip", "check"], timeout=25)
    except (OSError, subprocess.TimeoutExpired):
        report.show("WARNING", "Xung đột phụ thuộc", "Không chạy được pip check.",
                    "Chạy install.bat để kiểm tra pip và cài lại các gói cần thiết.")
        return
    if result.returncode == 0:
        report.show("PASS", "Xung đột phụ thuộc", "pip check không phát hiện xung đột.")
    else:
        report.show("WARNING", "Xung đột phụ thuộc", "pip check báo thiếu gói hoặc có phiên bản phụ thuộc xung đột.",
                    r"Chạy .venv\Scripts\python.exe -m pip check để xem chi tiết, sau đó chạy install.bat.")


def application_check(report: Report) -> None:
    required = (
        "backend/templates/base.html", "backend/templates/dashboard.html", "backend/static/vendor/htmx.min.js",
    )
    if any(not (ROOT / path).is_file() for path in required):
        report.show("FAILED", "FastAPI, Uvicorn và Jinja2", "Thiếu template hoặc tài nguyên tĩnh.",
                    "Khôi phục thư mục backend/templates và backend/static từ dự án.")
        return
    script = (
        "import uvicorn; from jinja2 import Environment; "
        "from backend.main import app; import backend.worker; "
        "assert app.routes and Environment"
    )
    try:
        outcome = run([sys.executable, "-c", script], timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        outcome = None
    if outcome is not None and outcome.returncode == 0:
        report.show("PASS", "FastAPI, Uvicorn và Jinja2", "Import web/worker thành công, tìm thấy template và tệp static.")
    else:
        detail = "Không import được web hoặc worker."
        if outcome is not None:
            missing = re.search(r"ModuleNotFoundError: No module named ['\"]([A-Za-z0-9_.]+)['\"]", outcome.stderr)
            if missing:
                detail = f"Thiếu module Python {missing[1]} khi import web hoặc worker."
        report.show("FAILED", "FastAPI, Uvicorn và Jinja2", detail,
                    "Chạy install.bat rồi khởi động bằng start.bat để xem lỗi chi tiết trong logs/startup.log.")


def database_check(report: Report) -> None:
    try:
        from backend.database_status import check_database
        from backend.store import Store

        store = Store()
        try:
            state = check_database(store)
        finally:
            store.close()
    except (ImportError, OSError, ValueError, RuntimeError) as error:
        report.show("FAILED", "MySQL và schema", f"Không chạy được kiểm tra cơ sở dữ liệu ({type(error).__name__}).",
                    "Cài thư viện qua install.bat rồi kiểm tra thông tin MySQL trong .env.")
        return
    ready = state["status"] == "ready"
    level = "PASS" if ready else "FAILED"
    report.show(level, "MySQL và schema", state["message"], "" if ready else state.get("hint", ""))
    for detail in (state.get("details") or ())[:12]:
        print(f"  · {detail}")


def configured_executable(setting: str, default: str) -> str | None:
    value = os.path.expandvars(os.getenv(setting) or default)
    try:
        path = (ROOT / Path(value).expanduser()).resolve()
        if path.is_file() and (Path(value).parent != Path(".") or value.startswith((".", "~"))):
            return str(path)
        return shutil.which(value)
    except (OSError, RuntimeError, ValueError):
        return None


def ffmpeg_checks(report: Report, *, stopping=lambda: False) -> None:
    for label in ("FFmpeg", "FFprobe"):
        if stopping():
            return
        setting = label.upper() + "_PATH"
        binary = configured_executable(setting, label.lower())
        hint = f"Cài FFmpeg đầy đủ hoặc đặt {setting} trong .env, sau đó mở lại CMD."
        try:
            result = run([binary, "-version"], timeout=8) if binary else None
        except (OSError, subprocess.TimeoutExpired):
            result = None
        match = re.match(rf"{label.lower()} version ([^\s]+)", result.stdout) if result and result.returncode == 0 else None
        if not match:
            report.show("WARNING", label, f"Không chạy được lệnh {label.lower()} -version.", hint)
            continue
        if label == "FFmpeg":
            try:
                if stopping():
                    return
                filters = run([binary, "-hide_banner", "-filters"], timeout=8)
                if stopping():
                    return
                codecs = run([binary, "-hide_banner", "-encoders"], timeout=8)
                available = filters.returncode == 0 and codecs.returncode == 0 and all(
                    re.search(rf"\b{option}\b", filters.stdout) for option in ("alimiter", "atempo", "subtitles")
                ) and bool(re.search(r"\blibx264\b", codecs.stdout))
            except (OSError, subprocess.TimeoutExpired):
                available = False
            if not available:
                report.show("WARNING", label, "Chạy được nhưng thiếu bộ lọc âm thanh, phụ đề hoặc bộ mã hóa libx264.", hint)
                continue
        report.show("PASS", label, f"Chạy được phiên bản {match[1]}.")


def model_checks(report: Report) -> None:
    try:
        from backend.system import model_status

        models = model_status()
    except (ImportError, OSError, RuntimeError, ValueError):
        models = {}
    if models.get("translation", {}).get("available"):
        report.show("PASS", "Ollama", "Dịch vụ cục bộ phản hồi yêu cầu danh sách mô hình.")
    else:
        report.show("WARNING", "Ollama", "Dịch vụ Ollama chưa phản hồi hoặc địa chỉ chưa hợp lệ.",
                    "Khởi động Ollama và kiểm tra OLLAMA_URL trong .env.")
    for key, (label, hint) in MODELS.items():
        model = models.get(key, {})
        if model.get("installed"):
            detail = "Đã tìm thấy tệp hoặc giọng nói đã cấu hình. Mô hình sẽ được nạp trong tác vụ."
            report.show("PASS", label, detail)
        else:
            report.show("WARNING", label, "Chưa xác minh được mô hình hoặc phần phụ thuộc cho công đoạn này.", hint)


def gib(value: int) -> str:
    return f"{value / (1024 ** 3):.1f} GiB"


def hardware_checks(report: Report, *, deep: bool = True, stopping=lambda: False) -> None:
    try:
        from backend.system import nvidia_metrics

        devices = nvidia_metrics()
    except (ImportError, OSError, RuntimeError, ValueError):
        devices = []
    if devices:
        cards = []
        for device in devices:
            name = device["name"]
            total = device.get("memory_total_bytes")
            used = device.get("memory_used_bytes")
            if total is None:
                cards.append(f"{name}, VRAM chưa đọc được")
            else:
                cards.append(f"{name}, {gib(total)} VRAM" + (f", đang dùng {gib(used)}" if used is not None else ""))
        report.show("PASS", "GPU và VRAM", ". ".join(cards) + ".")
    else:
        report.show("WARNING", "GPU và VRAM", "Không đọc được GPU NVIDIA bằng nvidia-smi.",
                    "Ứng dụng có thể dùng CPU. Nếu máy có GPU NVIDIA, cài driver phù hợp và chạy lại kiểm tra.")

    script = """
import json
from backend.system import prepare_cuda_dlls, cuda_device_count
result = {}
try:
    prepare_cuda_dlls()
    import torch
    assert torch.tensor([1, 2]).sum().item() == 3
    result['torch'] = str(torch.__version__)
    result['build'] = torch.version.cuda
    result['torch_cuda'] = torch.cuda.is_available()
except Exception as exc:
    result['error'] = type(exc).__name__
result['whisper_cuda'] = cuda_device_count()
print('VIETDUB_PROBE=' + json.dumps(result))
"""
    if devices or deep:
        if stopping():
            return
        try:
            outcome = run([sys.executable, "-c", script], timeout=30)
            line = next(line for line in outcome.stdout.splitlines() if line.startswith("VIETDUB_PROBE="))
            result = json.loads(line.partition("=")[2])
        except (OSError, subprocess.TimeoutExpired, ValueError, StopIteration):
            result = {}
        if result.get("torch"):
            report.show("PASS", "PyTorch", f"PyTorch {result['torch']} đã import và thực hiện phép tính tensor trên CPU.")
        else:
            report.show("WARNING", "PyTorch", "Không import hoặc chạy được PyTorch trong venv.",
                        "Chạy install.bat. Trên Windows kiểm tra bản x64 và Microsoft Visual C++ Redistributable.")
        if result.get("torch_cuda") and result.get("whisper_cuda"):
            report.show("PASS", "CUDA", f"PyTorch CUDA {result['build']} và CTranslate2 nhận thiết bị CUDA.")
        else:
            report.show("WARNING", "CUDA", "Cả PyTorch và CTranslate2 chưa cùng xác nhận CUDA hoạt động.",
                        "Dùng CPU hoặc kiểm tra driver, bản PyTorch CUDA và CUDA_DLL_DIRS trong .env.")
    else:
        report.show("WARNING", "CUDA", "Không phát hiện thiết bị NVIDIA. Dùng chế độ CPU.")

    try:
        import psutil

        memory = psutil.virtual_memory()
    except (ImportError, OSError):
        report.show("WARNING", "RAM", "Không đọc được dung lượng RAM.",
                    "Kiểm tra psutil bằng install.bat.")
    else:
        low = memory.available < 4 * 1024 ** 3
        report.show(
            "WARNING" if low else "PASS", "RAM", f"Còn {gib(memory.available)} trên {gib(memory.total)}.",
            "Đóng ứng dụng đang dùng RAM hoặc chọn mô hình AI nhẹ hơn." if low else "",
        )


def directory_ancestor(path: Path) -> Path:
    while not path.exists() and path != path.parent:
        path = path.parent
    if not path.is_dir():
        raise NotADirectoryError
    return path


def writable_directory(path: Path) -> Path:
    existing = directory_ancestor(path)
    with tempfile.NamedTemporaryFile(dir=existing, prefix=".vietdub-check-") as file:
        file.write(b"VietDub")
        file.flush()
        file.seek(0)
        if file.read(7) != b"VietDub":
            raise OSError("Không đọc lại được dữ liệu đã ghi.")
    next(existing.iterdir(), None)
    return existing


def storage_checks(report: Report) -> None:
    try:
        from backend.system import DATA, LOGS, MODELS as model_directory, ORIGINALS, OUTPUT, UPLOADS, WORK

        mutable = {"Dữ liệu": DATA, "Video nguồn": ORIGINALS, "Tệp tạm": WORK, "Kết quả": OUTPUT,
                   "Tải lên": UPLOADS, "Nhật ký": LOGS, "Trạng thái tiến trình": ROOT / ".runtime"}
    except (ImportError, OSError, RuntimeError, ValueError):
        report.show("FAILED", "Thư mục lưu trữ", "Không đọc được cấu hình đường dẫn.",
                    "Kiểm tra VIDEO_TRANSLATOR_DATA, VIDEO_TRANSLATOR_LOGS và VIDEO_TRANSLATOR_MODELS trong .env.")
        report.show("WARNING", "Dung lượng ổ cứng", "Không xác định được ổ chứa dữ liệu.",
                    "Cấu hình lại đường dẫn lưu trữ trong .env.")
        return

    for name, destination in mutable.items():
        try:
            existing = writable_directory(destination)
        except (OSError, ValueError):
            report.show("FAILED", f"Quyền đọc ghi · {name}", "Không đọc hoặc tạo được tệp kiểm tra.",
                        "Cấp quyền cho tài khoản chạy ứng dụng hoặc chọn thư mục khác trong .env.")
        else:
            detail = "Đọc ghi được." if destination == existing else "Đọc ghi thư mục cha được, sẽ tạo thư mục khi cần."
            report.show("PASS", f"Quyền đọc ghi · {name}", detail)
    try:
        if not model_directory.is_dir():
            raise NotADirectoryError
        next(model_directory.iterdir(), None)
    except OSError:
        report.show("WARNING", "Thư mục mô hình", "Chưa có thư mục mô hình hoặc không có quyền đọc.",
                    "Kiểm tra VIDEO_TRANSLATOR_MODELS và chạy download_models.bat.")
    else:
        report.show("PASS", "Thư mục mô hình", "Có quyền đọc thư mục mô hình hiện tại.")

    try:
        media_drive = shutil.disk_usage(directory_ancestor(DATA))
        logs_drive = shutil.disk_usage(directory_ancestor(LOGS))
    except OSError:
        report.show("WARNING", "Dung lượng ổ cứng", "Không đọc được dung lượng ổ chứa dữ liệu hoặc nhật ký.",
                    "Kiểm tra ổ đĩa và quyền truy cập trong .env.")
    else:
        low = media_drive.free < 2 * 1024 ** 3
        report.show(
            "WARNING" if low else "PASS", "Dung lượng ổ cứng",
            f"Ổ dữ liệu còn {gib(media_drive.free)} trên {gib(media_drive.total)}. "
            f"Ổ nhật ký còn {gib(logs_drive.free)}.",
            "Giải phóng dung lượng trước khi xử lý video." if low else "",
        )


def port_check(report: Report, port: int | None, host: str | None = None) -> None:
    try:
        from backend.web_address import configured_host, configured_port
        from tools.desktop import current_instance, listen_on

        host, port = configured_host(host), configured_port(port)
    except (ImportError, OSError, ValueError) as error:
        report.show("FAILED", "Cổng Web Server", f"Không đọc được host và cổng ({type(error).__name__}).",
                    "Kiểm tra VIDEO_TRANSLATOR_HOST và VIDEO_TRANSLATOR_PORT trong .env.")
        return
    label = f"Cổng {port}"
    try:
        with listen_on(host, port):
            pass
    except (OSError, RuntimeError):
        try:
            local = current_instance()
        except (ImportError, OSError, RuntimeError, ValueError):
            local = None
        if local and local.get("port") == port and local.get("host", "127.0.0.1") == host:
            report.show("WARNING", label, "Cổng đang được phiên VietDub hiện tại sử dụng.",
                        "Mở website đang chạy hoặc dùng stop.bat trước khi mở phiên mới.")
        else:
            report.show("FAILED", label, f"Không thể lắng nghe tại {host}. Cổng đang bận hoặc địa chỉ chưa hợp lệ.",
                        "Đặt host hoặc cổng khác trong .env rồi thử lại.")
    else:
        report.show("PASS", label, f"Có thể lắng nghe tại {host}.")


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    command = argparse.ArgumentParser(description="Kiểm tra cài đặt VietDub và hiển thị PASS, WARNING hoặc FAILED.")
    command.add_argument("--host", help="Địa chỉ Web Server cần kiểm tra.")
    command.add_argument("--port", type=int, help="Cổng Web Server cần kiểm tra.")
    command.add_argument("--no-pause", action="store_true", help="Cho phép tệp BAT thoát ngay khi kiểm tra xong.")
    command.add_argument("--current-python", action="store_true", help=argparse.SUPPRESS)
    args = command.parse_args()
    if args.port is not None and not 1 <= args.port <= 65535:
        command.error("Cổng phải nằm trong khoảng 1–65535.")

    venv_error = False
    interpreter = VENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if not args.current_python and not using_project_venv() and interpreter.is_file():
        try:
            result = subprocess.run(
                [str(interpreter), str(Path(__file__).resolve()), *sys.argv[1:], "--current-python"],
                cwd=ROOT,
            )
            return result.returncode
        except OSError:
            venv_error = True

    report = Report()
    python_checks(report, venv_error)
    env_check(report)
    package_checks(report)
    application_check(report)
    database_check(report)
    ffmpeg_checks(report)
    model_checks(report)
    hardware_checks(report)
    storage_checks(report)
    port_check(report, args.port, args.host)
    return report.finish()


if __name__ == "__main__":
    raise SystemExit(main())
