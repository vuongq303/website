"""Run and stop the native desktop web server and its independent worker."""

from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import json
import logging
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
import traceback
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, build_opener
from uuid import uuid4
import webbrowser

from dotenv import load_dotenv
import psutil
from backend.runtime_logs import configure_log, redact, service_logger, stream_process_log
from .app_window import AppWindow, browser_executable, owned_children, stop_owned


ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / ".runtime"
STATE = RUNTIME / "instance.json"
load_dotenv(ROOT / ".env")
LOCAL_HTTP = build_opener(ProxyHandler({}))
LOGGER = logging.getLogger(__name__)


class OperationBusy(RuntimeError):
    pass


def settings_path(name: str, default: str) -> Path:
    path = Path(os.getenv(name, default)).expanduser()
    return (ROOT / path).resolve()


def log_directory() -> Path:
    path = settings_path("VIDEO_TRANSLATOR_LOGS", "logs")
    path.mkdir(parents=True, exist_ok=True)
    return path


def startup_message(message: str, *, error: bool = False) -> None:
    safe_message = redact(message)
    severity = logging.ERROR if error else logging.WARNING if "WARNING:" in safe_message else logging.INFO
    service_logger("startup").log(severity, "%s", safe_message)
    print(safe_message, file=sys.stderr if error else sys.stdout, flush=True)


def show_recent_log(path: Path) -> None:
    if path.is_file():
        with path.open("rb") as log:
            log.seek(max(0, path.stat().st_size - 40_000))
            for raw in log:
                try:
                    record = json.loads(raw)
                except (ValueError, UnicodeDecodeError):
                    continue
                if record.get("level") in {"WARNING", "ERROR", "CRITICAL"} and record.get("message"):
                    print(redact(record["message"]), file=sys.stderr, flush=True)


class LoggingStream:
    encoding = "utf-8"

    def __init__(self, service, level):
        self.logger = service_logger(service)
        self.level = level

    def write(self, message):
        stream_process_log(message.splitlines(), self.logger, self.level)
        return len(message)

    def flush(self):
        pass

    def isatty(self):
        return False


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
            raise OperationBusy("Đã có một lệnh khởi động hoặc dừng đang chạy.") from error
        yield


def local_json(url: str, *, include_error: bool = False) -> dict | None:
    try:
        try:
            response = LOCAL_HTTP.open(url, timeout=2)
        except HTTPError as error:
            if not include_error:
                error.close()
                return None
            response = error
        with response as result:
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


def database_preflight() -> None:
    from backend.database_status import check_database
    from backend.store import Store

    store = Store()
    try:
        status = check_database(store, initialize=False)
    finally:
        store.close()
    level = "PASS" if status["status"] == "ready" else "WARNING"
    startup_message(f"MySQL {level}: {status['message']}")
    if status.get("hint") and status["status"] != "ready":
        startup_message(str(status["hint"]))


def executable(setting: str, default: str) -> str | None:
    value = os.getenv(setting, default)
    return shutil.which(value) or (str(Path(value).resolve()) if Path(value).is_file() else None)


def check_prerequisites() -> None:
    database_preflight()
    for setting, default in (("FFMPEG_PATH", "ffmpeg"), ("FFPROBE_PATH", "ffprobe")):
        if executable(setting, default):
            startup_message(f"{default} PASS: tìm thấy chương trình.")
        else:
            startup_message(f"{default} WARNING: thiếu chương trình. Hãy cài FFmpeg hoặc đặt {setting} trong .env.")


def child_options(*, detached: bool = False) -> dict:
    if os.name == "nt":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP if detached else subprocess.CREATE_NO_WINDOW
        info = subprocess.STARTUPINFO()
        info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        info.wShowWindow = subprocess.SW_HIDE
        return {"creationflags": flags, "startupinfo": info}
    return {"start_new_session": detached}


def worker_interpreter() -> str:
    # Start the worker's console interpreter hidden so its multiprocessing
    # executable (pythonw.exe) is distinct from sys.executable on Windows.
    # This prevents spawn from substituting the venv's base interpreter.
    console_python = Path(sys.executable).with_name("python.exe")
    return str(console_python) if os.name == "nt" and console_python.is_file() else sys.executable


@contextmanager
def local_ollama(*, required: bool = False, wait: bool = True):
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
    process = subprocess.Popen([command, "serve"], cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **child_options())
    reader = threading.Thread(target=copy_process_log, args=(process, "ollama"), daemon=True)
    reader.start()
    try:
        identity = psutil.Process(process.pid)
    except psutil.NoSuchProcess:
        identity = None
    try:
        if wait:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and process.poll() is None:
                if isinstance((local_json(configured + "/api/tags") or {}).get("models"), list):
                    break
                time.sleep(0.3)
            else:
                if required:
                    raise RuntimeError("Ollama chưa sẵn sàng. Xem nhật ký Ollama trong thư mục logs.")
                LOGGER.warning("Ollama chưa sẵn sàng. Xem nhật ký Ollama trong thư mục logs.")
        yield configured
    finally:
        if identity is not None:
            stop_owned([identity, *owned_children(identity)])
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            service_logger("ollama").warning("Ollama của phiên này chưa kết thúc trong thời gian chờ.")
        reader.join(timeout=2)


def health(port: int) -> dict | None:
    body = local_json(f"http://127.0.0.1:{port}/health")
    return body if body and body.get("status") == "ok" and body.get("service") == "vietdub" else None


def readiness(port: int) -> dict:
    return local_json(f"http://127.0.0.1:{port}/ready", include_error=True) or {}


def ensure_port(port: int) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        if sock.connect_ex(("127.0.0.1", port)) == 0:
            raise RuntimeError(f"Cổng {port} đang được sử dụng. Hãy kiểm tra tiến trình đang lắng nghe.")


def copy_process_log(process: subprocess.Popen, service: str) -> None:
    with process.stdout as lines:
        stream_process_log(lines, service_logger(service))


def serve(token: str, port: int) -> None:
    import uvicorn

    if not re.fullmatch(r"[0-9a-f]{32}", token):
        raise RuntimeError("Mã khởi động không hợp lệ.")
    with process_lock("instance.lock"):
        os.environ["VIDEO_TRANSLATOR_PORT"] = str(port)
        worker_stop = RUNTIME / f"worker-{token}.stop"
        app_stop = RUNTIME / f"app-{token}.stop"
        window_open = RUNTIME / f"app-{token}.open"
        temporary_state = RUNTIME / f"{token}.json"
        process = psutil.Process()
        state = {"pid": process.pid, "created": process.create_time(), "token": token, "port": port,
                 "web_online": False, "worker_status": "waiting", "window_status": "idle"}

        def publish(**updates):
            state.update(updates)
            temporary_state.write_text(json.dumps(state), encoding="utf-8")
            for attempt in range(5):
                try:
                    temporary_state.replace(STATE)
                    return
                except PermissionError:
                    if attempt == 4:
                        raise
                    time.sleep(0.02)

        publish()
        config = uvicorn.Config("backend.main:app", host="127.0.0.1", port=port,
                                timeout_graceful_shutdown=15, access_log=False, log_config=None)
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, name="uvicorn-desktop", daemon=True)
        worker = None
        browser = None
        log_reader = None
        status_store = None
        retry_at = 0.0
        web_verified = False
        known_children = set()
        try:
            thread.start()
            with ExitStack() as services:
                try:
                    while not app_stop.is_file() and thread.is_alive():
                        known_children = {child for child in known_children if child.is_running()}
                        known_children.update(owned_children(process))
                        if not web_verified:
                            web_verified = server.started and bool(health(port))
                            if not web_verified:
                                time.sleep(0.25)
                                continue
                            publish(web_online=True)
                            try:
                                services.enter_context(local_ollama(wait=False))
                            except (OSError, ValueError, RuntimeError) as error:
                                print(f"Ollama WARNING: {error}", flush=True)
                        if os.name == "nt" and window_open.is_file():
                            if browser is None:
                                publish(window_status="opening")
                                window_open.unlink(missing_ok=True)
                                try:
                                    browser = AppWindow(f"http://127.0.0.1:{port}", RUNTIME / "browser-profile")
                                except (OSError, ValueError, RuntimeError, psutil.Error):
                                    traceback.print_exc()
                                    publish(window_status="failed")
                            else:
                                window_open.unlink(missing_ok=True)
                        if browser is not None:
                            window_status = browser.state()
                            if window_status != state["window_status"]:
                                publish(window_status=window_status)
                            if window_status == "closed":
                                LOGGER.info("Cửa sổ VietDub đã đóng. Đang dừng các tiến trình của phiên này.")
                                app_stop.touch()
                                break
                            if window_status == "failed":
                                LOGGER.error("Trình duyệt không mở được cửa sổ VietDub.")
                                browser.close()
                                browser = None
                        if worker is not None and worker.poll() is not None:
                            if log_reader is not None:
                                log_reader.join(timeout=1)
                            LOGGER.warning("Worker dừng với mã %s. Xem nhật ký worker.", worker.returncode)
                            worker = None
                            retry_at = time.monotonic() + 30
                            publish(worker_status="failed")
                        if worker is None and time.monotonic() >= retry_at and readiness(port).get("worker_can_start") is True:
                            environment = {**os.environ, "VIDEO_WORKER_STOP_FILE": str(worker_stop),
                                           "PYTHONUTF8": "1", "PYTHONUNBUFFERED": "1"}
                            try:
                                worker = subprocess.Popen([worker_interpreter(), "-m", "backend.worker"], cwd=ROOT,
                                                          env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                                          stderr=subprocess.STDOUT, encoding="utf-8", errors="replace",
                                                          **child_options())
                            except OSError:
                                traceback.print_exc()
                                retry_at = time.monotonic() + 30
                                publish(worker_status="failed")
                            else:
                                log_reader = threading.Thread(target=copy_process_log, args=(worker, "worker"), daemon=True)
                                log_reader.start()
                                publish(worker_status="starting")
                        if worker is not None and state["worker_status"] == "starting":
                            from backend.store import Store

                            if status_store is None:
                                status_store = Store()
                            try:
                                online = any(item["pid"] == worker.pid and item["status"] == "online"
                                             for item in status_store.list_workers(max_age=15))
                                if online:
                                    publish(worker_status="online")
                            except Exception:
                                # The worker may still be starting while MySQL recovers.
                                pass
                        time.sleep(0.5 if worker is not None else 1)
                    if not app_stop.is_file():
                        raise RuntimeError("Web server đã dừng bất ngờ. Xem nhật ký server để biết chi tiết.")
                finally:
                    known_children.update(owned_children(process))
                    server.should_exit = True
                    if worker is not None:
                        worker_stop.touch()
                        try:
                            worker.wait(timeout=float(os.getenv("VIDEO_WORKER_STOP_TIMEOUT", "30")) + 8)
                        except subprocess.TimeoutExpired:
                            LOGGER.warning("Worker không phản hồi yêu cầu lưu checkpoint trong thời gian chờ.")
                    if browser is not None:
                        browser.close()
                    thread.join(timeout=25)
        finally:
            try:
                # Includes outstanding installer and encoding helpers spawned by this server.
                stop_owned([*known_children, *owned_children(process)])
                if log_reader is not None:
                    log_reader.join(timeout=3)
                if status_store is not None:
                    status_store.close()
            finally:
                for path in (STATE, app_stop, worker_stop, window_open, temporary_state):
                    path.unlink(missing_ok=True)


def open_app_window(token: str) -> None:
    if (current_instance() or {}).get("window_status") == "open":
        return
    (RUNTIME / f"app-{token}.open").touch()
    deadline = time.monotonic() + 35
    while time.monotonic() < deadline:
        instance = current_instance() or {}
        if instance.get("token") != token:
            break
        if instance.get("window_status") == "open":
            return
        if instance.get("window_status") == "failed" and not (RUNTIME / f"app-{token}.open").exists():
            break
        time.sleep(0.2)
    raise RuntimeError("Không mở được cửa sổ VietDub. Xem nhật ký khởi động và kiểm tra Microsoft Edge hoặc Google Chrome.")


def start(*, browser: bool = True, port: int = 8000) -> None:
    use_window = browser and os.name == "nt"
    if use_window:
        browser_executable()
    with process_lock("operation.lock"):
        state = current_instance()
        if state and (RUNTIME / f"app-{state['token']}.stop").is_file():
            stop_instance()
            state = current_instance()
        if state:
            port = state["port"]
            token = state["token"]
            if not health(port):
                raise RuntimeError("Máy chủ đang khởi động hoặc đang dừng. Kiểm tra lại sau vài giây.")
        else:
            database_preflight()
            ensure_port(port)
            token = uuid4().hex
            child = subprocess.Popen([sys.executable, "-m", "tools.desktop", "serve", token, "--port", str(port)],
                                     cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, **child_options(detached=True))
            server_log = log_directory() / f"server-{child.pid}.log"
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline and child.poll() is None:
                instance = current_instance() or {}
                if instance.get("token") == token and instance.get("web_online") and health(port):
                    break
                time.sleep(0.25)
            else:
                if child.poll() is None:
                    (RUNTIME / f"app-{token}.stop").touch()
                show_recent_log(server_log)
                show_recent_log(log_directory() / f"web-{child.pid}.log")
                raise RuntimeError(f"Web chưa phản hồi /health. Xem {server_log}.")

        url = f"http://127.0.0.1:{port}"
        if use_window:
            try:
                open_app_window(token)
            except RuntimeError:
                if state is None:
                    (RUNTIME / f"app-{token}.stop").touch()
                raise
        status = readiness(port)
        deadline = time.monotonic() + 6
        while status.get("database", {}).get("code") == "checking" and time.monotonic() < deadline:
            time.sleep(0.25)
            status = readiness(port)
        mode = "sẵn sàng" if status.get("status") == "ready" else "giới hạn"
        startup_message(f"Web Server PASS: /health đã phản hồi tại {url} (chế độ {mode}).")
        if status.get("worker_can_start") is True:
            deadline = time.monotonic() + 6
            while time.monotonic() < deadline and (current_instance() or {}).get("worker_status") not in {"online", "failed"}:
                time.sleep(0.25)
        worker_status = (current_instance() or {}).get("worker_status")
        if worker_status == "online":
            startup_message("Worker PASS: MySQL đã nhận heartbeat của tiến trình worker.")
        elif worker_status == "starting":
            startup_message("Worker WARNING: tiến trình đã khởi động, đang chờ heartbeat.")
        elif worker_status == "failed":
            startup_message("Worker FAILED: tiến trình đã lỗi. Xem nhật ký worker.", error=True)
            if running := current_instance():
                show_recent_log(log_directory() / f"worker-{running['pid']}.log")
        else:
            startup_message("Worker WARNING: đang chờ MySQL, FFmpeg/FFprobe hoặc thư mục lưu trữ. Xem /system.")
            reasons = [status.get("database"), status.get("storage"), *status.get("media", {}).values()]
            for item in reasons:
                if item and item.get("status") != "ready" and item.get("message"):
                    startup_message(str(item["message"]))
    if browser and not use_window:
        webbrowser.open(url)
    if worker_status == "failed" and not use_window:
        raise RuntimeError("Web vẫn đang chạy, nhưng tiến trình worker chưa khởi động được.")


def stop_instance() -> int | None:
    state = current_instance()
    if not state:
        print("Chưa có phiên VietDub Studio đang được quản lý.")
        return None
    (RUNTIME / f"app-{state['token']}.stop").touch()
    deadline = time.monotonic() + float(os.getenv("VIDEO_WORKER_STOP_TIMEOUT", "30")) + 55
    while time.monotonic() < deadline:
        if not current_instance():
            startup_message("Phiên VietDub đã dừng.")
            return state["port"]
        time.sleep(0.25)
    raise RuntimeError("Worker đang lưu checkpoint. Yêu cầu dừng đã được ghi nhận. Hãy kiểm tra nhật ký.")


def stop() -> int | None:
    with process_lock("operation.lock"):
        return stop_instance()


def backup() -> None:
    from backend.store import Store

    connection = Store().engine.url
    executable_dump = executable("MYSQLDUMP_PATH", "mysqldump")
    if not connection.database or not connection.username or not executable_dump:
        raise RuntimeError("Cần cấu hình MySQL và mysqldump từ MySQL Client. Có thể đặt MYSQLDUMP_PATH trong .env.")
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    name = f"vietdub-{timestamp}-{uuid4().hex[:8]}"
    directory = ROOT / "backups" / f"{name}.partial"
    current_port = None
    reopen_window = False
    try:
        with process_lock("operation.lock"):
            if not current_instance() and health(int(os.getenv("VIDEO_TRANSLATOR_PORT", "8000"))):
                raise RuntimeError("Dừng Uvicorn đang chạy trực tiếp trước khi sao lưu.")
            reopen_window = (current_instance() or {}).get("window_status") in {"open", "opening"}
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
                subprocess.run(command, env=environment, stdout=output, check=True, **child_options())
            with tarfile.open(directory / "media.tar.gz", mode="x:gz") as archive:
                archive.add(data, arcname="data")
            directory.rename(directory.with_name(name))
            print(f"Đã sao lưu vào backups/{name}.")
    finally:
        if current_port is not None:
            start(browser=reopen_window, port=current_port)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("check", "start", "serve", "stop", "backup"))
    parser.add_argument("token", nargs="?")
    parser.add_argument("--port", type=int, default=int(os.getenv("VIDEO_TRANSLATOR_PORT", "8000")))
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    os.chdir(ROOT)
    if args.command == "serve":
        configure_log("server")
        with redirect_stdout(LoggingStream("server", logging.INFO)), redirect_stderr(LoggingStream("server", logging.ERROR)):
            try:
                serve(args.token or "", args.port)
                return 0
            except Exception:
                LOGGER.exception("Không thể duy trì phiên VietDub.")
                return 1
    try:
        if args.command == "check":
            check_prerequisites()
        elif args.command == "start":
            start(browser=not args.no_browser, port=args.port)
        elif args.command == "stop":
            stop()
        else:
            backup()
    except Exception:
        details = redact(traceback.format_exc())
        try:
            startup_message(details, error=True)
        except OSError:
            print(details, file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
