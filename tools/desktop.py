"""Run the VietDub web server and its supervised worker in one console."""

from __future__ import annotations

import argparse
import errno
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import platform
import re
import signal
import shutil
import socket
import subprocess
import sys
import tarfile
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4

from dotenv import load_dotenv
import psutil
from backend.runtime_logs import SUCCESS, configure_log, redact, service_logger, stream_process_log, write_terminal
from backend.web_address import DEFAULT_HOST, configured_host, configured_port, http_url, local_probe_host


ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / ".runtime"
STATE = RUNTIME / "instance.json"
load_dotenv(ROOT / ".env", encoding="utf-8-sig")
LOCAL_HTTP = build_opener(ProxyHandler({}))
LOGGER = logging.getLogger(__name__)


class OperationBusy(RuntimeError):
    pass


def settings_path(name: str, default: str) -> Path:
    path = Path(os.getenv(name, default)).expanduser()
    return (ROOT / path).resolve()


def startup_message(message: str, *, error: bool = False) -> None:
    level = logging.ERROR if error else logging.WARNING if "WARNING:" in message else logging.INFO
    service_logger("startup").log(level, "%s", message)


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
            response = LOCAL_HTTP.open(Request(url, headers={"User-Agent": "VietDub-Supervisor"}), timeout=2)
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
        if "tools.desktop" not in arguments or not (
            (state.get("foreground") is True and {"start", "backup"}.intersection(arguments))
            or ("serve" in arguments and token in arguments)
        ):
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
    level = SUCCESS if status["status"] == "ready" else logging.WARNING
    service_logger("startup").log(level, "%s", status["message"], extra={"component": "MySQL"})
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


def child_options(*, isolated: bool = False) -> dict:
    if os.name == "nt":
        flags = subprocess.CREATE_NO_WINDOW
        if isolated:
            flags |= subprocess.CREATE_NEW_PROCESS_GROUP
        info = subprocess.STARTUPINFO()
        info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        info.wShowWindow = subprocess.SW_HIDE
        return {"creationflags": flags, "startupinfo": info}
    return {"start_new_session": isolated}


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
        service_logger("ollama").warning("Chưa có Ollama. Các tác vụ dịch cần Ollama và mô hình Qwen.")
        yield configured
        return
    env = {**os.environ, "OLLAMA_HOST": address.netloc, "OLLAMA_NO_CLOUD": "1"}
    process = subprocess.Popen([command, "serve"], cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **child_options(isolated=True))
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


def health(url: str) -> dict | None:
    body = local_json(url + "/health")
    return body if body and body.get("status") == "ok" and body.get("service") == "vietdub" else None


def check_web_assets(url: str) -> None:
    request = Request(url + "/static/style.css", method="HEAD", headers={"User-Agent": "VietDub-Supervisor"})
    with LOCAL_HTTP.open(request, timeout=3) as response:
        if response.status != 200 or response.headers.get_content_type() != "text/css":
            raise RuntimeError("Máy chủ đang chạy nhưng chưa phục vụ được tài nguyên của giao diện web.")


def readiness(url: str) -> dict:
    return local_json(url + "/ready", include_error=True) or {}


def listen_on(host: str, port: int) -> socket.socket:
    try:
        answers = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as error:
        raise RuntimeError(f"Không phân giải được host {host}. Kiểm tra VIDEO_TRANSLATOR_HOST hoặc dùng 127.0.0.1.") from error
    family, kind, proto, _, address = next((answer for answer in answers if answer[0] == socket.AF_INET), answers[0])
    listener = socket.socket(family, kind, proto)
    try:
        if os.name == "nt":
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if family == socket.AF_INET6:
            listener.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        listener.bind(address)
        listener.listen(128)
    except OSError as error:
        listener.close()
        if error.errno in {errno.EADDRINUSE, 10048} or getattr(error, "winerror", None) == 10048:
            raise RuntimeError(
                f"Cổng {port} tại {host} đang được sử dụng. Đặt VIDEO_TRANSLATOR_PORT trong .env hoặc dùng --port khác."
            ) from error
        if os.name == "nt" and (error.errno == 10013 or getattr(error, "winerror", None) == 10013):
            raise RuntimeError(
                f"Windows từ chối cổng {port} tại {host}. Cổng có thể đang được giữ riêng. Dùng --port khác trong start.bat."
            ) from error
        raise RuntimeError(f"Không thể lắng nghe tại {http_url(host, port)}. Kiểm tra host, cổng và quyền truy cập.") from error
    return listener


def copy_process_log(process: subprocess.Popen, service: str) -> None:
    if process.stdout is not None:
        with process.stdout as lines:
            stream_process_log(lines, service_logger(service))


def owned_children(parent: psutil.Process) -> list[psutil.Process]:
    try:
        return parent.children(recursive=True)
    except psutil.Error:
        return []


def stop_owned(processes: list[psutil.Process]) -> None:
    candidates = list(dict.fromkeys(processes))
    signaled = []
    for child in reversed(candidates):
        try:
            if child.is_running() and child.status() != psutil.STATUS_ZOMBIE:
                child.terminate()
                signaled.append(child)
        except psutil.NoSuchProcess:
            continue
        except psutil.Error as error:
            LOGGER.warning("Không thể dừng tiến trình thuộc VietDub %s (%s).", child.pid, type(error).__name__)
    _, remaining = psutil.wait_procs(signaled, timeout=3)
    for child in remaining:
        try:
            if child.is_running():
                child.kill()
        except psutil.NoSuchProcess:
            continue
        except psutil.Error as error:
            LOGGER.warning("Không thể kết thúc tiến trình thuộc VietDub %s (%s).", child.pid, type(error).__name__)
    psutil.wait_procs(remaining, timeout=2)


@contextmanager
def shutdown_signal(event: threading.Event):
    signals = [signal.SIGINT, signal.SIGTERM]
    if hasattr(signal, "SIGBREAK"):
        signals.append(signal.SIGBREAK)
    previous = {kind: signal.signal(kind, lambda *_args: event.set()) for kind in signals}
    try:
        yield
    finally:
        for kind, handler in previous.items():
            signal.signal(kind, handler)


class StartupReport:
    def show(self, status, item, message, hint=""):
        level = {"PASS": SUCCESS, "WARNING": logging.WARNING, "FAILED": logging.ERROR}[status]
        logger = service_logger("startup")
        logger.log(level, "%s", message, extra={"component": item})
        if hint:
            logger.log(level, "%s", hint, extra={"component": item})


def runtime_diagnostics(report: StartupReport, stopping: threading.Event) -> None:
    from check_system import ffmpeg_checks, hardware_checks, model_checks, storage_checks
    from backend.ai import VietnameseTTS

    try:
        for diagnostic in (
            lambda: ffmpeg_checks(report, stopping=stopping.is_set),
            lambda: storage_checks(report), lambda: model_checks(report),
            lambda: hardware_checks(report, deep=False, stopping=stopping.is_set),
        ):
            if stopping.is_set():
                return
            diagnostic()
        if stopping.is_set():
            return
        installed = len([voice for voice in VietnameseTTS().voices() if voice.get("quality") == "neural"])
        report.show("PASS" if installed else "WARNING", "TTS",
                    f"{installed} giọng neural có tệp cục bộ. Kết quả kiểm thử từng giọng nằm trong báo cáo benchmark.")
    except Exception:
        if not stopping.is_set():
            LOGGER.exception("Không thể hoàn tất chẩn đoán khởi động.")


def report_listening(bound_ip, port, url, elapsed):
    message = f"Web Server đã phản hồi HTTP. IP {bound_ip} · cổng {port} · URL {url} · {elapsed:.2f} giây."
    logger = service_logger("startup")
    if logger.isEnabledFor(SUCCESS):
        logger.log(SUCCESS, "%s", message, extra={"component": "Web Server"})
    else:
        write_terminal({"timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"), "level": "SUCCESS",
                        "service": "startup", "component": "Web Server", "message": message})


def run_server(host: str, port: int, listener: socket.socket, stopping: threading.Event, started_at: float) -> None:
    import uvicorn
    from backend.store import Store
    from backend.system import prepare_child_python

    process = psutil.Process()
    bound_ip = listener.getsockname()[0]
    local_url = http_url(local_probe_host(bound_ip), port)
    url = http_url(host, port) if host not in {bound_ip, "0.0.0.0", "::"} else local_url
    os.environ["VIDEO_TRANSLATOR_HOST"] = host
    os.environ["VIDEO_TRANSLATOR_BOUND_IP"] = bound_ip
    os.environ["VIDEO_TRANSLATOR_PORT"] = str(port)
    token = uuid4().hex
    app_stop = RUNTIME / f"app-{token}.stop"
    worker_stop = RUNTIME / f"worker-{token}.stop"
    temporary = RUNTIME / f"{token}.json"
    state = {"pid": process.pid, "created": process.create_time(), "token": token, "foreground": True,
             "host": host, "port": port, "url": url, "performance": os.getenv("VIDEO_PERFORMANCE_MODE"),
             "web_online": False, "worker_status": "waiting"}

    def publish(**updates):
        state.update(updates)
        temporary.write_text(json.dumps(state), encoding="utf-8")
        for attempt in range(5):
            try:
                temporary.replace(STATE)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.03)

    config = uvicorn.Config("backend.main:app", host=bound_ip, port=port, log_config=None, access_log=False,
                            proxy_headers=False, timeout_graceful_shutdown=12)
    server = uvicorn.Server(config)
    web_failure = []

    def run_web():
        try:
            server.run(sockets=[listener])
        except (Exception, SystemExit) as error:
            web_failure.append(error)

    web = threading.Thread(target=run_web, name="vietdub-web", daemon=True)
    worker = None
    reader = None
    diagnostics = None
    status_store = Store()
    seen_children = set()
    launch_deadline = time.monotonic() + 45
    retry_at = 0.0
    next_poll = 0.0
    publish()
    try:
        web.start()
        with ExitStack() as services:
            try:
                while not stopping.is_set() and not app_stop.is_file():
                    if not web.is_alive():
                        if web_failure:
                            raise RuntimeError("Web Server không khởi động được.") from web_failure[0]
                        raise RuntimeError("Web Server đã dừng bất ngờ.")
                    seen_children = {child for child in seen_children if child.is_running()}
                    seen_children.update(owned_children(process))
                    now = time.monotonic()
                    if not state["web_online"]:
                        if server.started and health(local_url):
                            check_web_assets(local_url)
                            publish(web_online=True)
                            service_logger("startup").log(SUCCESS, "Backend FastAPI và tài nguyên giao diện web đã phản hồi.",
                                                           extra={"component": "Ứng dụng"})
                            report_listening(bound_ip, port, url, time.monotonic() - started_at)
                            if url != local_url:
                                service_logger("startup").info("Địa chỉ truy cập trực tiếp: %s", local_url,
                                                               extra={"component": "Web Server"})
                            try:
                                services.enter_context(local_ollama(wait=False))
                            except (OSError, ValueError, RuntimeError):
                                service_logger("ollama").exception("Không khởi động được dịch vụ Ollama.")
                            diagnostics = threading.Thread(
                                target=runtime_diagnostics, args=(StartupReport(), stopping),
                                name="vietdub-diagnostics", daemon=True,
                            )
                            diagnostics.start()
                        elif now >= launch_deadline:
                            raise RuntimeError("Web Server không phản hồi /health trong 45 giây. Xem lỗi khởi động ở trên.")
                    elif now >= next_poll:
                        next_poll = now + 1.5
                        if worker is not None and (code := worker.poll()) is not None:
                            service_logger("worker").error("Worker thoát với mã %s. Sẽ thử lại sau 30 giây.", code)
                            if reader is not None:
                                reader.join(timeout=1)
                            worker = reader = None
                            retry_at = now + 30
                            publish(worker_status="failed")
                        if worker is None and now >= retry_at and readiness(local_url).get("worker_can_start") is True:
                            env = {**os.environ, "VIDEO_WORKER_STOP_FILE": str(worker_stop), "VIDEO_LOG_RELAY": "1",
                                   "PYTHONUTF8": "1", "PYTHONUNBUFFERED": "1"}
                            try:
                                command, env = prepare_child_python([worker_interpreter(), "-m", "backend.worker"], env)
                                worker = subprocess.Popen(command, cwd=ROOT,
                                                          env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                                          stderr=subprocess.STDOUT, **child_options(isolated=True))
                            except OSError:
                                service_logger("worker").exception("Không thể tạo tiến trình worker.")
                                retry_at = now + 30
                                publish(worker_status="failed")
                            else:
                                reader = threading.Thread(target=copy_process_log, args=(worker, "worker"), daemon=True)
                                reader.start()
                                publish(worker_status="starting")
                        if worker is not None and state["worker_status"] == "starting":
                            try:
                                # Windows venv python.exe may delegate to its base interpreter.
                                pids = {worker.pid}
                                if os.name == "nt":
                                    pids.update(child.pid for child in owned_children(psutil.Process(worker.pid)))
                                if any(row["pid"] in pids and row["status"] == "online"
                                       for row in status_store.list_workers(max_age=15)):
                                    publish(worker_status="online")
                                    service_logger("worker").log(SUCCESS, "Worker đã gửi heartbeat vào MySQL.")
                            except Exception as error:
                                LOGGER.debug("Đang chờ trạng thái worker (%s).", type(error).__name__)
                    stopping.wait(0.25)
            finally:
                stopping.set()
                LOGGER.info("Đang dừng Web Server và lưu checkpoint của worker.")
                seen_children.update(owned_children(process))
                server.should_exit = True
                if worker is not None:
                    worker_stop.touch()
                    try:
                        worker.wait(timeout=_stop_timeout() + 6)
                    except subprocess.TimeoutExpired:
                        LOGGER.warning("Worker vượt thời gian lưu checkpoint, sẽ dừng tiến trình của phiên này.")
                web.join(timeout=15)
                if web.is_alive():
                    server.force_exit = True
                    web.join(timeout=2)
    finally:
        try:
            stop_owned([*seen_children, *owned_children(process)])
            if reader is not None:
                reader.join(timeout=2)
            if diagnostics is not None:
                diagnostics.join(timeout=2)
                stop_owned(owned_children(process))
            status_store.close()
        finally:
            for path in (STATE, app_stop, worker_stop, temporary):
                path.unlink(missing_ok=True)


def _stop_timeout() -> int:
    try:
        return min(300, max(1, int(os.getenv("VIDEO_WORKER_STOP_TIMEOUT", "30"))))
    except ValueError:
        return 30


def start(*, host: str | None = None, port: int | None = None, performance: str | None = None) -> None:
    from backend import __version__
    from check_system import env_check, package_group, python_checks

    host, port = configured_host(host), configured_port(port)
    mode = (performance or os.getenv("VIDEO_PERFORMANCE_MODE") or "balanced").strip().lower()
    if mode == "saver":
        mode = "economy"
    if mode not in {"economy", "balanced", "high"}:
        raise ValueError("VIDEO_PERFORMANCE_MODE phải là economy, balanced hoặc high.")
    os.environ["VIDEO_PERFORMANCE_MODE"] = mode
    os.environ["VIDEO_LOG_CONSOLE"] = "1"
    os.environ.pop("VIDEO_LOG_RELAY", None)
    configure_log("startup", console=True)
    started_at = time.monotonic()
    stopping = threading.Event()
    try:
        with process_lock("instance.lock"), shutdown_signal(stopping):
            if running := current_instance():
                raise RuntimeError(f"VietDub đang chạy tại {running.get('url') or http_url(DEFAULT_HOST, running['port'])}.")
            with listen_on(host, port) as listener:
                startup_message(f"VietDub {__version__} · Python {platform.python_version()} · "
                                f"{platform.system()} {platform.machine()} · chế độ {mode}.")
                report = StartupReport()
                python_checks(report, False)
                env_check(report)
                package_group(report, "Thư viện web và dữ liệu", "requirements-core.txt", "FAILED")
                package_group(report, "Thư viện xử lý AI", "requirements.txt", "WARNING")
                if not (ROOT / "backend/templates/base.html").is_file() or not (ROOT / "backend/static/style.css").is_file():
                    raise RuntimeError("Thiếu template hoặc tài nguyên tĩnh của giao diện. Khôi phục mã nguồn VietDub.")
                service_logger("startup").info("Đang kiểm tra kết nối và schema trước khi khởi động worker.",
                                              extra={"component": "MySQL"})
                if not stopping.is_set():
                    run_server(host, port, listener, stopping, started_at)
            service_logger("startup").log(SUCCESS, "VietDub đã dừng. Cổng %d đã được trả lại.", port)
    except OperationBusy as error:
        running = current_instance() or {}
        address = running.get("url") or (http_url(DEFAULT_HOST, running["port"]) if running else None)
        detail = f"VietDub đã có một phiên đang chạy tại {address}." if address else "VietDub đang khởi động hoặc đang dừng."
        raise RuntimeError(detail) from error


def stop_instance() -> int | None:
    state = current_instance()
    if not state:
        print("Chưa có phiên VietDub Studio đang được quản lý.")
        return None
    (RUNTIME / f"app-{state['token']}.stop").touch()
    deadline = time.monotonic() + _stop_timeout() + 55
    while time.monotonic() < deadline:
        if not current_instance():
            startup_message("Phiên VietDub đã dừng.")
            return state["port"]
        time.sleep(0.25)
    raise RuntimeError("Worker đang lưu checkpoint. Yêu cầu dừng đã được ghi nhận. Hãy kiểm tra nhật ký.")


def stop() -> int | None:
    with process_lock("operation.lock"):
        return stop_instance()


def clean_project_cache(job_id: str | None) -> None:
    from backend.worker import STORE, prune_project_speech_cache

    if not job_id or not re.fullmatch(r"[0-9a-f]{32}", job_id):
        raise ValueError("Dùng clean-cache --job cùng mã dự án hiển thị trong URL.")
    try:
        result = prune_project_speech_cache(job_id)
    finally:
        STORE.close()
    if result is None:
        raise RuntimeError("Không tìm thấy dự án hoặc cache đang được một tác vụ sử dụng.")
    service_logger("startup").log(SUCCESS, "Đã dọn %d tệp cache mồ côi · %.2f MiB.",
                                   result["removed"], result["bytes"] / 1024**2,
                                   extra={"component": "Cache"})


def backup() -> bool:
    from backend.store import Store

    store = Store()
    try:
        connection = store.engine.url
    finally:
        store.close()
    executable_dump = executable("MYSQLDUMP_PATH", "mysqldump")
    if not connection.database or not connection.username or not executable_dump:
        raise RuntimeError("Cần cấu hình MySQL và mysqldump từ MySQL Client. Có thể đặt MYSQLDUMP_PATH trong .env.")
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    name = f"vietdub-{timestamp}-{uuid4().hex[:8]}"
    directory = ROOT / "backups" / f"{name}.partial"
    current_port = None
    previous_host = configured_host()
    previous_mode = None
    success = True
    try:
        with process_lock("operation.lock"):
            running = current_instance()
            if not running and health(http_url(local_probe_host(previous_host), configured_port())):
                raise RuntimeError("Dừng Uvicorn đang chạy trực tiếp trước khi sao lưu.")
            if running:
                previous_host = running.get("host") or DEFAULT_HOST
                previous_mode = running.get("performance")
            current_port = stop_instance()
            try:
                workers = store.list_workers()
            finally:
                store.close()
            if any(worker["status"] == "online" for worker in workers):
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
            service_logger("startup").log(SUCCESS, "Đã sao lưu vào backups/%s.", name, extra={"component": "Sao lưu"})
    except Exception:
        service_logger("startup").exception("Sao lưu VietDub thất bại.")
        success = False
    finally:
        if current_port is not None:
            start(host=previous_host, port=current_port, performance=previous_mode)
    return success


def main() -> int:
    parser = argparse.ArgumentParser(description="Khởi động VietDub bằng một Console.")
    parser.add_argument("command", choices=("check", "start", "stop", "backup", "clean-cache"))
    parser.add_argument("--host", "-Host")
    parser.add_argument("--port", "-Port")
    parser.add_argument("--performance", "-Performance")
    parser.add_argument("--job", help="Mã dự án cho lệnh clean-cache.")
    parser.add_argument("--no-browser", "-NoBrowser", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    os.chdir(ROOT)
    os.environ["VIDEO_LOG_CONSOLE"] = "1"
    os.environ.pop("VIDEO_LOG_RELAY", None)
    configure_log("startup", console=True)
    try:
        if args.command == "check":
            check_prerequisites()
        elif args.command == "start":
            start(host=args.host, port=args.port, performance=args.performance)
        elif args.command == "stop":
            stop()
        elif args.command == "clean-cache":
            clean_project_cache(args.job)
        else:
            return 0 if backup() else 1
    except (OSError, RuntimeError, ValueError) as error:
        service_logger("startup").error("%s", error, exc_info=error.__cause__ is not None)
        return 1
    except Exception:
        service_logger("startup").exception("VietDub không thể hoàn tất lệnh %s.", args.command)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
