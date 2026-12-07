"""Single local BandIt provisioning job shared by the browser and CLI."""

from __future__ import annotations

import errno
import json
import logging
import os
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from uuid import uuid4

import psutil

from .bandit_download import check_assets, install_assets
from .bandit_runtime import ensure_dependencies, missing_dependencies, verify_separation
from .runtime_logs import redact, service_logger, stream_process_log
from .system import CREATE_NO_WINDOW, MODELS, ROOT, bandit_assets, prepare_child_python, stop_subprocess


STATE_DIR = MODELS / "bandit-v2"
STATE = STATE_DIR / "install-state.json"
ACTIVE = {"checking", "downloading", "installing", "verifying"}
UPDATE_INTERVAL = 0.4


class BanditInstallError(RuntimeError):
    pass


@contextmanager
def _lock(*, wait=False):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + 10
    with (STATE_DIR / "install.lock").open("a+b") as handle:
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        acquired = False
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except OSError as error:
                if error.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                    raise
                if wait and time.monotonic() < deadline:
                    time.sleep(0.15)
                    continue
            break
        try:
            yield acquired
        finally:
            if acquired:
                if os.name == "nt":
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _load():
    try:
        data = json.loads(STATE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(data):
    temporary = STATE.with_name(f".state-{uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        for attempt in range(6):
            try:
                temporary.replace(STATE)
                break
            except PermissionError as error:
                if getattr(error, "winerror", None) not in {5, 32, 33} or attempt == 5:
                    raise
                time.sleep(0.04)
    finally:
        temporary.unlink(missing_ok=True)


def _running(data):
    if data.get("state") not in ACTIVE:
        return False
    try:
        process = psutil.Process(int(data["pid"]))
        return (
            abs(process.create_time() - float(data["created_at"])) < 0.1
            and process.status() != psutil.STATUS_ZOMBIE
        )
    except (KeyError, TypeError, ValueError, psutil.Error):
        return False


def _identity(pid):
    try:
        return {"pid": pid, "created_at": psutil.Process(pid).create_time()}
    except psutil.NoSuchProcess:
        return {}


def _public(data, *, can_install):
    keys = ("state", "phase", "asset", "message", "bytes_downloaded", "total_bytes",
            "speed_bytes_per_second", "eta_seconds", "percent", "error", "device")
    result = {key: data.get(key) for key in keys}
    result["can_install"] = can_install
    return result


def status(*, can_install=False):
    current = _load()
    if _running(current):
        return _public(current, can_install=can_install)
    try:
        source, checkpoint = bandit_assets()
        assets = check_assets(source, checkpoint)
        missing = missing_dependencies()
        part = checkpoint.with_name(checkpoint.name + ".part")
        offset = part.stat().st_size if part.is_file() else 0
    except (OSError, ValueError, RuntimeError):
        return _public({
            "state": "failed", "phase": "checking",
            "message": "Không kiểm tra được thư mục mô hình BandIt. Kiểm tra đường dẫn và quyền truy cập.",
        }, can_install=can_install)
    if current.get("state") == "ready" and current.get("sample_verified") and assets["ready"] and not missing:
        return _public(current, can_install=can_install)
    if current.get("state") in ACTIVE or current.get("state") == "failed":
        interrupted = current.get("state") in ACTIVE
        return _public({
            **current, "state": "failed", "bytes_downloaded": offset,
            "speed_bytes_per_second": None, "eta_seconds": None,
            "message": (
                "Đã gián đoạn quá trình cài BandIt. Bấm thử lại để dùng phần đã tải."
                if interrupted else current.get("message")
            ),
        }, can_install=can_install)

    message = (
        "Mã nguồn và checkpoint đã được xác minh. Bấm cài để kiểm tra các dependency và mô hình."
        if assets["ready"] else
        "BandIt v2 cần mã nguồn chính thức và checkpoint đa ngôn ngữ. Bấm tải xuống để cài tự động."
    )
    return _public({
        "state": "missing", "phase": "checking", "message": message, "asset": "checkpoint",
        "bytes_downloaded": offset,
    }, can_install=can_install)


def _pending():
    return {
        "state": "checking", "phase": "checking", "asset": None,
        "message": "Đang kiểm tra mã nguồn và checkpoint BandIt hiện có.",
        "bytes_downloaded": 0, "total_bytes": None, "speed_bytes_per_second": None,
        "eta_seconds": None, "percent": None, "error": None,
    }


def _capture_output(process, logger):
    try:
        if process.stdout is not None:
            with process.stdout as output:
                stream_process_log(output, logger, level=logging.WARNING)
    except OSError:
        logger.warning("Không đọc được đầu ra của trình cài BandIt.")
    finally:
        if code := process.wait():
            logger.warning("Tiến trình cài BandIt kết thúc với mã %s.", code)


def start():
    with _lock() as acquired:
        current = status(can_install=True)
        if not acquired or current["state"] == "ready" or current["state"] in ACTIVE:
            return current
        logger = service_logger("bandit-install")
        flags = CREATE_NO_WINDOW | (subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0)
        command, environment = prepare_child_python(
            [sys.executable, "-m", "backend.bandit_install", "--background"],
            {**os.environ, "PYTHONUTF8": "1", "PYTHONUNBUFFERED": "1", "VIDEO_LOG_RELAY": "1"},
        )
        process = subprocess.Popen(
            command,
            cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            env=environment,
            encoding="utf-8", errors="replace", creationflags=flags, start_new_session=os.name != "nt",
        )
        threading.Thread(target=_capture_output, args=(process, logger), name="bandit-log", daemon=True).start()
        state = {**_pending(), **_identity(process.pid)}
        try:
            _save(state)
        except OSError:
            stop_subprocess(process)
            raise
        return _public(state, can_install=True)


def verify_existing():
    """Check manually deployed assets at web startup without starting a download."""
    try:
        source, checkpoint = bandit_assets()
        if not source.is_dir() or not checkpoint.is_file():
            return
        with _lock() as acquired:
            if acquired and not _running(_load()):
                check_assets(source, checkpoint, record_verification=True)
    except (OSError, ValueError, RuntimeError):
        # The system page reports missing or unreadable assets; the web server still starts.
        return


def _download_event(payload):
    phase = payload.get("phase", "checking")
    if phase not in {"checking", "downloading", "verifying"}:
        phase = "checking"
    asset = payload.get("asset")
    count = payload.get("downloaded_bytes") or 0
    total = payload.get("total_bytes")
    size = total if isinstance(total, int) and total > 0 else None
    name = "mã nguồn" if asset == "source" else "checkpoint đa ngôn ngữ"
    verifying = phase == "verifying"
    return {
        "state": phase, "phase": phase, "asset": asset,
        "message": payload.get("message") or f"Đang {'tải' if phase == 'downloading' else 'kiểm tra'} {name}.",
        "bytes_downloaded": size if verifying and size else count, "total_bytes": size,
        "speed_bytes_per_second": payload.get("bytes_per_second") if phase == "downloading" else None,
        "eta_seconds": payload.get("eta_seconds") if phase == "downloading" else None,
        "percent": min(100.0, 100 * count / size) if size else None,
    }


def install(*, background=False):
    logger = service_logger("bandit-install")
    with _lock(wait=background) as acquired:
        current = _load()
        if not acquired or (_running(current) and current.get("pid") != os.getpid()):
            raise BanditInstallError("BandIt đang được cài ở một tiến trình khác.")
        if not background and (verified := status(can_install=True))["state"] == "ready":
            print(verified["message"], flush=True)
            return verified
        state = {**_pending(), **_identity(os.getpid())}
        last_update = 0.0
        last_key = None

        def publish(event):
            nonlocal last_update, last_key
            state.update(event)
            state["message"] = redact(state["message"])
            if state["error"]:
                state["error"] = redact(state["error"])
            now = time.monotonic()
            key = (state["state"], state["asset"], state["message"])
            if last_key != key or now - last_update >= UPDATE_INTERVAL:
                _save(state)
                if last_key != key:
                    level = logging.ERROR if state["state"] == "failed" else logging.INFO
                    logger.log(level, "%s", state["message"])
                if not background:
                    if state["percent"] is not None and state["state"] == "downloading":
                        print(f"{state['message']} {state['percent']:.1f}%", flush=True)
                    elif last_key != key:
                        print(state["message"], flush=True)
                last_update, last_key = now, key

        publish(state)
        try:
            source, checkpoint = bandit_assets()
            if STATE_DIR.is_relative_to(source):
                raise BanditInstallError("Đặt mã nguồn BandIt trong thư mục riêng, ví dụ bandit-v2/source.")
            install_assets(source, checkpoint, report=lambda value: publish(_download_event(value)))
            device = ensure_dependencies(lambda message: publish({
                "state": "installing", "phase": "dependencies", "message": message,
                "speed_bytes_per_second": None, "eta_seconds": None,
            }))
            publish({
                "state": "verifying", "phase": "runtime", "message": "Đang thử tách ba đường của âm thanh mẫu.",
            })
            device = verify_separation(source, checkpoint, device)
            publish({
                "state": "ready", "phase": "ready", "message": f"BandIt v2 đa ngôn ngữ sẵn sàng ({device.upper()}).",
                "device": device, "sample_verified": True, "percent": 100,
                "speed_bytes_per_second": None, "eta_seconds": None,
            })
        except (OSError, ValueError, RuntimeError) as error:
            details = str(error) or type(error).__name__
            for path, display in ((MODELS, "<models>"), (ROOT, "<VietDub>")):
                details = details.replace(str(path), display)
            details = redact(details)
            publish({
                "state": "failed", "message": details, "error": details,
                "speed_bytes_per_second": None, "eta_seconds": None,
            })
            raise BanditInstallError(details) from error
        return _public(state, can_install=True)


def main():
    background = "--background" in sys.argv[1:]
    try:
        install(background=background)
    except (BanditInstallError, OSError) as error:
        if background:
            service_logger("bandit-install").error("Trình cài BandIt gặp lỗi: %s", redact(error))
        else:
            print(f"BandIt: {redact(error)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
