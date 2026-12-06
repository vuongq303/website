"""Run and stop the native desktop web server and its independent worker."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import threading
import time
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, build_opener
from uuid import uuid4
import webbrowser

from dotenv import load_dotenv
import psutil


ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / ".runtime"
STATE = RUNTIME / "instance.json"
load_dotenv(ROOT / ".env")
LOCAL_HTTP = build_opener(ProxyHandler({}))


def settings_path(name: str, default: str) -> Path:
    path = Path(os.getenv(name, default)).expanduser()
    return (ROOT / path).resolve()


def log_directory() -> Path:
    default = settings_path("VIDEO_TRANSLATOR_DATA", "data") / "logs"
    path = settings_path("VIDEO_TRANSLATOR_LOGS", str(default))
    path.mkdir(parents=True, exist_ok=True)
    return path


@contextmanager
def process_lock(name: str):
    RUNTIME.mkdir(parents=True, exist_ok=True)
    with (RUNTIME / name).open("a+b") as lock:
        lock.seek(0, os.SEEK_END)
        if lock.tell() == 0:
            lock.write(b"\0")
            lock.flush()
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise RuntimeError("Đã có một lệnh khởi động hoặc dừng đang chạy.") from error
        yield


def local_json(url: str) -> dict | None:
    try:
        with LOCAL_HTTP.open(url, timeout=2) as result:
            body = json.load(result)
        return body if isinstance(body, dict) else None
    except (URLError, OSError, ValueError):
        return None


def current_instance() -> dict | None:
    try:
        state = json.loads(STATE.read_text(encoding="utf-8"))
        token = state["token"]
        if not re.fullmatch(r"[0-9a-f]{32}", token):
            return None
        process = psutil.Process(state["pid"])
        if abs(process.create_time() - state["created"]) > 0.05 or process.status() == psutil.STATUS_ZOMBIE:
            return None
        arguments = process.cmdline()
        if "tools.desktop" not in arguments or token not in arguments:
            return None
        return state
    except (OSError, ValueError, KeyError, TypeError, psutil.Error):
        return None


def check_database(*, initialize: bool = False) -> str:
    if not (ROOT / ".env").is_file() and not os.getenv("DATABASE_URL"):
        raise RuntimeError("Tạo .env theo .env.example và cấu hình MySQL trước khi khởi động.")
    from backend.store import Store

    store = Store()
    with store.connect() as connection:
        version = str(connection.execute("SELECT VERSION() AS version").fetchone()["version"])
    match = re.match(r"(\d+)\.(\d+)\.(\d+)", version)
    if not match or "mariadb" in version.lower() or tuple(map(int, match.groups())) < (8, 0, 16):
        raise RuntimeError(f"Cần MySQL từ 8.0.16, máy chủ đang trả về phiên bản {version}.")
    if initialize:
        store.initialize()
    return version


def executable(setting: str, default: str) -> str | None:
    value = os.getenv(setting, default)
    return shutil.which(value) or (str(Path(value).resolve()) if Path(value).is_file() else None)


def check_prerequisites(*, initialize: bool = False) -> None:
    for setting, default in (("FFMPEG_PATH", "ffmpeg"), ("FFPROBE_PATH", "ffprobe")):
        if not executable(setting, default):
            raise RuntimeError(f"Thiếu {default}. Chạy install.bat hoặc cấu hình {setting} trong .env.")
    print(f"MySQL {check_database(initialize=initialize)} kết nối thành công.", flush=True)


def child_options(*, detached: bool = False) -> dict:
    if os.name == "nt":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP if detached else subprocess.CREATE_NO_WINDOW
        return {"creationflags": flags}
    return {"start_new_session": detached}


@contextmanager
def local_ollama(*, required: bool = False):
    configured = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
    address = urlsplit(configured)
    if address.scheme != "http" or address.hostname not in {"127.0.0.1", "localhost", "::1"} or (
        address.username or address.path or address.query or address.fragment
    ):
        raise RuntimeError("OLLAMA_URL cần là địa chỉ HTTP cục bộ của Ollama.")
    if isinstance((local_json(configured + "/api/tags") or {}).get("models"), list):
        yield configured
        return
    command = executable("OLLAMA_PATH", "ollama")
    if command is None:
        if required:
            raise RuntimeError("Thiếu Ollama. Chạy install.bat hoặc khai báo OLLAMA_PATH.")
        print("Chưa có Ollama. Các tác vụ dịch cần Ollama và mô hình Qwen.", flush=True)
        yield configured
        return
    env = {**os.environ, "OLLAMA_HOST": address.netloc, "OLLAMA_NO_CLOUD": "1"}
    with (log_directory() / "ollama.stdout.log").open("ab") as output:
        process = subprocess.Popen([command, "serve"], cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                                   stdout=output, stderr=subprocess.STDOUT, **child_options())
    try:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and process.poll() is None:
            if isinstance((local_json(configured + "/api/tags") or {}).get("models"), list):
                break
            time.sleep(0.3)
        else:
            if required:
                raise RuntimeError("Ollama chưa sẵn sàng. Xem ollama.stdout.log.")
            print("Ollama chưa sẵn sàng. Xem ollama.stdout.log.", flush=True)
        yield configured
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait()


def ready(port: int) -> bool:
    return (local_json(f"http://127.0.0.1:{port}/api/ready") or {}).get("status") == "ok"


def ensure_port(port: int) -> None:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            if os.name == "nt":
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            sock.bind(("127.0.0.1", port))
    except OSError as error:
        raise RuntimeError(f"Cổng {port} đang được sử dụng. Hãy kiểm tra tiến trình đang lắng nghe.") from error


def serve(token: str, port: int) -> None:
    import uvicorn

    if not re.fullmatch(r"[0-9a-f]{32}", token):
        raise RuntimeError("Mã khởi động không hợp lệ.")
    with process_lock("instance.lock"):
        check_prerequisites(initialize=True)
        worker_stop = RUNTIME / f"worker-{token}.stop"
        app_stop = RUNTIME / f"app-{token}.stop"
        temporary_state = RUNTIME / f"{token}.json"
        process = psutil.Process()
        state = {"pid": process.pid, "created": process.create_time(), "token": token, "port": port}
        temporary_state.write_text(json.dumps(state), encoding="utf-8")
        temporary_state.replace(STATE)
        try:
            with local_ollama():
                config = uvicorn.Config("backend.main:app", host="127.0.0.1", port=port, timeout_graceful_shutdown=15,
                                        access_log=False)
                server = uvicorn.Server(config)
                thread = threading.Thread(target=server.run, name="uvicorn-desktop", daemon=True)
                environment = {**os.environ, "VIDEO_WORKER_STOP_FILE": str(worker_stop)}
                with (log_directory() / "worker.stdout.log").open("ab") as output:
                    worker = subprocess.Popen([sys.executable, "-m", "backend.worker"], cwd=ROOT, env=environment,
                                              stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                                              **child_options())
                try:
                    thread.start()
                    while not app_stop.is_file() and thread.is_alive() and worker.poll() is None:
                        time.sleep(0.25)
                    if not app_stop.is_file():
                        raise RuntimeError("Web hoặc worker đã dừng bất ngờ. Xem nhật ký để biết chi tiết.")
                finally:
                    worker_stop.touch()
                    server.should_exit = True
                    worker.wait()
                    if thread.ident is not None:
                        thread.join()
        finally:
            for path in (STATE, app_stop, worker_stop, temporary_state):
                path.unlink(missing_ok=True)


def start(*, browser: bool = True, port: int = 8000) -> None:
    with process_lock("operation.lock"):
        state = current_instance()
        if state:
            port = state["port"]
            if not ready(port):
                raise RuntimeError("Máy chủ đang khởi động hoặc đang dừng. Kiểm tra lại sau vài giây.")
        else:
            check_prerequisites()
            ensure_port(port)
            token = uuid4().hex
            with (log_directory() / "web.stdout.log").open("ab") as output:
                child = subprocess.Popen([sys.executable, "-m", "tools.desktop", "serve", token, "--port", str(port)],
                                         cwd=ROOT, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                                         **child_options(detached=True))
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline and child.poll() is None:
                if ready(port) and (current_instance() or {}).get("token") == token:
                    break
                time.sleep(0.25)
            else:
                if child.poll() is None:
                    (RUNTIME / f"app-{token}.stop").touch()
                raise RuntimeError(f"Web hoặc worker không sẵn sàng. Xem {log_directory() / 'web.stdout.log'}.")
    url = f"http://localhost:{port}"
    print(url)
    if browser:
        webbrowser.open(url)


def stop_instance() -> int | None:
    state = current_instance()
    if not state:
        print("Chưa có phiên VietDub Studio do start.bat khởi động.")
        return None
    (RUNTIME / f"app-{state['token']}.stop").touch()
    deadline = time.monotonic() + float(os.getenv("VIDEO_WORKER_STOP_TIMEOUT", "30")) + 30
    while time.monotonic() < deadline:
        if not current_instance():
            print("Web và worker đã dừng.")
            return state["port"]
        time.sleep(0.25)
    raise RuntimeError("Worker đang lưu checkpoint. Yêu cầu dừng đã được ghi nhận. Hãy kiểm tra nhật ký.")


def stop() -> int | None:
    with process_lock("operation.lock"):
        return stop_instance()


def backup() -> None:
    from sqlalchemy.engine import make_url
    from backend.store import Store

    connection = make_url(os.environ["DATABASE_URL"])
    executable_dump = executable("MYSQLDUMP_PATH", "mysqldump")
    if not connection.database or not connection.username or not executable_dump:
        raise RuntimeError("Cần DATABASE_URL và mysqldump từ MySQL Client. Có thể đặt MYSQLDUMP_PATH trong .env.")
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    name = f"vietdub-{timestamp}-{uuid4().hex[:8]}"
    directory = ROOT / "backups" / f"{name}.partial"
    current_port = None
    try:
        with process_lock("operation.lock"):
            if not current_instance() and ready(int(os.getenv("VIDEO_TRANSLATOR_PORT", "8000"))):
                raise RuntimeError("Dừng Uvicorn đang chạy trực tiếp trước khi sao lưu.")
            current_port = stop_instance()
            if any(worker["status"] == "online" for worker in Store().list_workers()):
                raise RuntimeError("Dừng các worker đang chạy trực tiếp trước khi sao lưu.")
            data = settings_path("VIDEO_TRANSLATOR_DATA", "data")
            if not data.is_dir():
                raise RuntimeError(f"Không tìm thấy thư mục dữ liệu {data}.")
            directory.mkdir(parents=True)
            environment = {**os.environ, "MYSQL_PWD": connection.password or ""}
            command = [executable_dump, "--single-transaction", "--quick", "--skip-lock-tables", "--no-tablespaces",
                       "--set-gtid-purged=OFF", "--host", connection.host or "127.0.0.1", "--port",
                       str(connection.port or 3306), "--user", connection.username, "--databases", connection.database]
            with (directory / "database.sql").open("xb") as output:
                subprocess.run(command, env=environment, stdout=output, check=True)
            with tarfile.open(directory / "media.tar.gz", mode="x:gz") as archive:
                archive.add(data, arcname="data")
            directory.rename(directory.with_name(name))
            print(f"Đã sao lưu vào backups/{name}.")
    finally:
        if current_port is not None:
            start(browser=False, port=current_port)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("check", "start", "serve", "stop", "backup"))
    parser.add_argument("token", nargs="?")
    parser.add_argument("--port", type=int, default=int(os.getenv("VIDEO_TRANSLATOR_PORT", "8000")))
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    os.chdir(ROOT)
    try:
        if args.command == "check":
            check_prerequisites()
        elif args.command == "start":
            start(browser=not args.no_browser, port=args.port)
        elif args.command == "serve":
            serve(args.token or "", args.port)
        elif args.command == "stop":
            stop()
        else:
            backup()
    except Exception as error:
        message = str(error)
        for variable in ("DATABASE_URL", "MYSQL_PASSWORD", "ADMIN_PASSWORD", "HF_TOKEN"):
            if value := os.getenv(variable):
                message = message.replace(value, "[đã ẩn]")
        print(f"VietDub Studio: {message}", file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
