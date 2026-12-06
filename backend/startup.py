"""Dependency status for a web process that can serve diagnostics while offline."""

from __future__ import annotations

import asyncio
import logging
import shutil
import subprocess
import time
from functools import lru_cache
from tempfile import TemporaryFile

from starlette.concurrency import run_in_threadpool

from .auth import InvalidAccount
from .database_status import check_database
from .system import CREATE_NO_WINDOW, ORIGINALS, OUTPUT, UPLOADS, WORK, ensure_storage, executable


LOGGER = logging.getLogger(__name__)


def component(status, message, hint=""):
    return {"status": status, "message": message, "hint": hint}


def database_check_failed():
    return {
        **component("failed", "Không thể kiểm tra MySQL.",
                    "Chạy check_system.bat rồi kiểm tra cấu hình MySQL trong .env."),
        "code": "mysql_unreachable",
    }


def check_storage_paths():
    try:
        ensure_storage()
        for directory in (ORIGINALS, WORK, OUTPUT, UPLOADS):
            with TemporaryFile(dir=directory) as probe:
                probe.write(b"VietDub")
                probe.seek(0)
                if probe.read() != b"VietDub":
                    raise OSError("Storage probe did not read the bytes it wrote.")
    except OSError:
        return component("failed", "Không thể đọc và ghi thư mục làm việc.",
                         "Kiểm tra VIDEO_TRANSLATOR_DATA, VIDEO_TRANSLATOR_LOGS và quyền của tài khoản Windows.")
    return component("ready", "Đã kiểm tra quyền đọc và ghi thư mục làm việc.")


@lru_cache(maxsize=1)
def _media_status(_interval):
    tools = {}
    for key, label in (("ffmpeg", "FFmpeg"), ("ffprobe", "FFprobe")):
        path = shutil.which(executable(f"{key.upper()}_PATH", key))
        hint = f"Cài {label} rồi kiểm tra đường dẫn {key.upper()}_PATH trong .env hoặc PATH của Windows."
        if path is None:
            tools[key] = component("failed", f"Chưa tìm thấy {label}.", hint)
            continue
        try:
            result = subprocess.run(
                [path, "-version"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=3, check=False, creationflags=CREATE_NO_WINDOW,
            )
            if result.returncode != 0:
                raise OSError("Version command failed.")
        except (OSError, subprocess.TimeoutExpired):
            tools[key] = component("failed", f"{label} có trong PATH nhưng không chạy được.", hint)
        else:
            tools[key] = component("ready", f"{label} trả lời lệnh kiểm tra phiên bản.")
    return tools


def media_status():
    return _media_status(int(time.monotonic()) // 10)


class StartupStatus:
    def __init__(self, store, auth):
        self.store = store
        self.auth = auth
        self.reset()

    def reset(self):
        self.database = {**component("warning", "Đang kiểm tra MySQL."), "code": "checking"}
        self.storage = component("warning", "Đang kiểm tra thư mục làm việc.")
        self.media = {key: component("warning", "Đang kiểm tra công cụ video.") for key in ("ffmpeg", "ffprobe")}
        self.admin = None

    async def monitor(self):
        initialized = False
        while True:
            self.storage = await run_in_threadpool(check_storage_paths)
            self.media = await run_in_threadpool(media_status)
            try:
                result = await run_in_threadpool(check_database, self.store, initialize=not initialized)
            except Exception as error:
                # Startup diagnostics may include a DSN or SQL parameters in an exception.
                LOGGER.error("Không thể lấy trạng thái MySQL (%s).", type(error).__name__)
                result = database_check_failed()
            ready = result["status"] == "ready"
            if ready and not initialized:
                try:
                    await run_in_threadpool(self.auth.bootstrap_admin)
                except InvalidAccount as error:
                    self.admin = component("warning", str(error),
                                           "Kiểm tra ADMIN_EMAIL và ADMIN_PASSWORD trong .env.")
                except Exception as error:
                    LOGGER.error("Không thể khởi tạo tài khoản quản trị (%s).", type(error).__name__)
                    self.admin = component("warning", "Không thể tạo tài khoản quản trị.",
                                           "Kiểm tra quyền ghi MySQL và nhật ký khởi động.")
                else:
                    self.admin = None
            initialized = ready
            if self.database["code"] != result["code"]:
                LOGGER.log(logging.INFO if ready else logging.WARNING, "MySQL %s: %s",
                           result["code"], result["message"])
            self.database = result
            await asyncio.sleep(12 if ready else 4)

    def readiness(self):
        worker_can_start = (
            self.database["status"] == "ready"
            and self.storage["status"] == "ready"
            and all(item["status"] == "ready" for item in self.media.values())
        )
        return {
            "status": "ready" if worker_can_start else "limited",
            "database": self.database,
            "storage": self.storage,
            "media": self.media,
            "worker_can_start": worker_can_start,
        }
