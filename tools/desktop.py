"""Run and stop the native desktop web server and its independent worker."""

from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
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
import traceback
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlsplit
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
    path = settings_path("VIDEO_TRANSLATOR_LOGS", "logs")
    path.mkdir(parents=True, exist_ok=True)
    return path


def redact(message: str) -> str:
    secrets = {os.getenv(key) for key in ("DATABASE_URL", "MYSQL_PASSWORD", "ADMIN_PASSWORD", "HF_TOKEN")}
    try:
        password = urlsplit(os.getenv("DATABASE_URL", "")).password
        if password:
            secrets.update((password, unquote(password)))
    except ValueError:
        pass
    for secret in sorted(filter(None, secrets), key=len, reverse=True):
        message = message.replace(secret, "[đã ẩn]")
    return message


def startup_message(message: str, *, error: bool = False) -> None:
    safe_message = redact(message)
    with (log_directory() / "startup.log").open("a", encoding="utf-8") as log:
        log.write(f"{datetime.now(timezone.utc).isoformat()} {safe_message}\n")
    print(safe_message, file=sys.stderr if error else sys.stdout, flush=True)


def show_recent_log(path: Path, offset: int) -> None:
    if path.is_file():
        with path.open("rb") as log:
            log.seek(offset)
            if details := log.read().decode("utf-8", errors="replace").strip():
                print(redact(details), file=sys.stderr, flush=True)


class RedactingStream:
    def __init__(self, output):
        self.output = output

    def write(self, message):
        return self.output.write(redact(message))

    def __getattr__(self, name):
        return getattr(self.output, name)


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

    status = check_database(Store(), initialize=False)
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
        return {"creationflags": flags}
    return {"start_new_session": detached}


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
    with (log_directory() / "ollama.stdout.log").open("ab") as output:
        process = subprocess.Popen([command, "serve"], cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                                   stdout=output, stderr=subprocess.STDOUT, **child_options())
    try:
        if wait:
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


def copy_worker_log(process: subprocess.Popen) -> None:
    with process.stdout as lines, (log_directory() / "worker.log").open("a", encoding="utf-8", buffering=1) as log:
        for line in lines:
            log.write(redact(line))


def serve(token: str, port: int) -> None:
    import uvicorn

    if not re.fullmatch(r"[0-9a-f]{32}", token):
        raise RuntimeError("Mã khởi động không hợp lệ.")
    with process_lock("instance.lock"):
        os.environ["VIDEO_TRANSLATOR_PORT"] = str(port)
        worker_stop = RUNTIME / f"worker-{token}.stop"
        app_stop = RUNTIME / f"app-{token}.stop"
        temporary_state = RUNTIME / f"{token}.json"
        process = psutil.Process()
        state = {"pid": process.pid, "created": process.create_time(), "token": token, "port": port,
                 "web_online": False, "worker_status": "waiting"}

        def publish(worker_status):
            state["worker_status"] = worker_status
            temporary_state.write_text(json.dumps(state), encoding="utf-8")
            temporary_state.replace(STATE)

        publish("waiting")
        config = uvicorn.Config("backend.main:app", host="127.0.0.1", port=port,
                                timeout_graceful_shutdown=15, access_log=False)
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, name="uvicorn-desktop", daemon=True)
        worker = None
        log_reader = None
        status_store = None
        retry_at = 0.0
        web_verified = False
        try:
            thread.start()
            with ExitStack() as services:
                try:
                    while not app_stop.is_file() and thread.is_alive():
                        if not web_verified:
                            web_verified = server.started and bool(health(port))
                            if not web_verified:
                                time.sleep(0.25)
                                continue
                            state["web_online"] = True
                            publish("waiting")
                            try:
                                services.enter_context(local_ollama(wait=False))
                            except (OSError, ValueError, RuntimeError) as error:
                                print(f"Ollama WARNING: {error}", flush=True)
                        if worker is not None and worker.poll() is not None:
                            if log_reader is not None:
                                log_reader.join()
                            print(f"Worker dừng với mã {worker.returncode}. Xem worker.log.", flush=True)
                            worker = None
                            retry_at = time.monotonic() + 30
                            publish("failed")
                        if worker is None and time.monotonic() >= retry_at and readiness(port).get("worker_can_start") is True:
                            environment = {**os.environ, "VIDEO_WORKER_STOP_FILE": str(worker_stop),
                                           "PYTHONUTF8": "1", "PYTHONUNBUFFERED": "1"}
                            try:
                                worker = subprocess.Popen([sys.executable, "-m", "backend.worker"], cwd=ROOT,
                                                          env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                                          stderr=subprocess.STDOUT, encoding="utf-8", errors="replace",
                                                          **child_options())
                            except OSError:
                                traceback.print_exc()
                                retry_at = time.monotonic() + 30
                                publish("failed")
                            else:
                                log_reader = threading.Thread(target=copy_worker_log, args=(worker,), daemon=True)
                                log_reader.start()
                                publish("starting")
                        if worker is not None and state["worker_status"] == "starting":
                            from backend.store import Store

                            if status_store is None:
                                status_store = Store()
                            try:
                                online = any(item["pid"] == worker.pid and item["status"] == "online"
                                             for item in status_store.list_workers(max_age=15))
                                if online:
                                    publish("online")
                            except Exception:
                                # The worker may still be starting while MySQL recovers.
                                pass
                        time.sleep(0.5 if worker is not None else 1)
                    if not app_stop.is_file():
                        raise RuntimeError("Web server đã dừng bất ngờ. Xem server.log để biết chi tiết.")
                finally:
                    server.should_exit = True
                    if worker is not None:
                        worker_stop.touch()
                        worker.wait()
                    if log_reader is not None:
                        log_reader.join()
                    thread.join()
        finally:
            for path in (STATE, app_stop, worker_stop, temporary_state):
                path.unlink(missing_ok=True)


def start(*, browser: bool = True, port: int = 8000) -> None:
    with process_lock("operation.lock"):
        worker_log = log_directory() / "worker.log"
        worker_log_offset = worker_log.stat().st_size if worker_log.is_file() else 0
        state = current_instance()
        if state:
            port = state["port"]
            if not health(port):
                raise RuntimeError("Máy chủ đang khởi động hoặc đang dừng. Kiểm tra lại sau vài giây.")
        else:
            database_preflight()
            ensure_port(port)
            token = uuid4().hex
            server_log = log_directory() / "server.log"
            offset = server_log.stat().st_size if server_log.is_file() else 0
            with server_log.open("ab") as output:
                child = subprocess.Popen([sys.executable, "-m", "tools.desktop", "serve", token, "--port", str(port)],
                                         cwd=ROOT, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                                         **child_options(detached=True))
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline and child.poll() is None:
                instance = current_instance() or {}
                if instance.get("token") == token and instance.get("web_online") and health(port):
                    break
                time.sleep(0.25)
            else:
                if child.poll() is None:
                    (RUNTIME / f"app-{token}.stop").touch()
                show_recent_log(server_log, offset)
                raise RuntimeError(f"Web chưa phản hồi /health. Xem {server_log}.")

        url = f"http://127.0.0.1:{port}"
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
            startup_message(f"Worker FAILED: tiến trình đã lỗi. Xem {worker_log}.", error=True)
            show_recent_log(worker_log, worker_log_offset)
        else:
            startup_message("Worker WARNING: đang chờ MySQL, FFmpeg/FFprobe hoặc thư mục lưu trữ. Xem /system.")
            reasons = [status.get("database"), status.get("storage"), *status.get("media", {}).values()]
            for item in reasons:
                if item and item.get("status") != "ready" and item.get("message"):
                    startup_message(str(item["message"]))
    if browser:
        webbrowser.open(url)
    if worker_status == "failed":
        raise RuntimeError("Web vẫn đang chạy, nhưng tiến trình worker chưa khởi động được.")


def stop_instance() -> int | None:
    state = current_instance()
    if not state:
        print("Chưa có phiên VietDub Studio do start.bat khởi động.")
        return None
    (RUNTIME / f"app-{state['token']}.stop").touch()
    deadline = time.monotonic() + float(os.getenv("VIDEO_WORKER_STOP_TIMEOUT", "30")) + 30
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
    try:
        with process_lock("operation.lock"):
            if not current_instance() and health(int(os.getenv("VIDEO_TRANSLATOR_PORT", "8000"))):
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
    if args.command == "serve":
        with (log_directory() / "server.log").open("a", encoding="utf-8", buffering=1) as log:
            stream = RedactingStream(log)
            with redirect_stdout(stream), redirect_stderr(stream):
                try:
                    serve(args.token or "", args.port)
                    return 0
                except Exception:
                    traceback.print_exc()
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
