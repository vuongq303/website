"""Windowless preview-only subprocess with a resident Vietnamese TTS adapter."""

from __future__ import annotations

import json
import logging
import os
from queue import Queue
import subprocess
import sys
from threading import Event, Lock, Thread
import time

import psutil

from .runtime_logs import service_logger, stream_process_log
from .system import CREATE_NO_WINDOW, ROOT, prepare_child_python, stop_subprocess


LOGGER = logging.getLogger(__name__)
MESSAGE_BYTES = 4096
_STATUS_FRAME = b"VIETDUB_TTS_STATUS "


def _send(writer, message: dict) -> None:
    data = json.dumps(message, separators=(",", ":"), allow_nan=False).encode() + b"\n"
    if writer.closed or len(data) > MESSAGE_BYTES or writer.write(data) != len(data):
        raise OSError("Không gửi được đầy đủ thông điệp TTS.")


def _receive(fd: int):
    # A raw fd avoids Python buffered-reader locks during forced interpreter exit.
    pending = bytearray()
    while read := os.read(fd, MESSAGE_BYTES):
        pending.extend(read)
        while (split := pending.find(b"\n")) >= 0:
            if split >= MESSAGE_BYTES:
                raise ValueError("Thông điệp TTS vượt giới hạn.")
            message = json.loads(pending[:split])
            del pending[:split + 1]
            if not isinstance(message, dict):
                raise ValueError("Thông điệp TTS không hợp lệ.")
            yield message
        if len(pending) >= MESSAGE_BYTES:
            raise ValueError("Thông điệp TTS vượt giới hạn.")


class ResidentPreview:
    def __init__(self, parent_created: float, performance_mode: str):
        self.process = None
        self.reader = None
        self.boot_profile = {}
        self.waiting = None
        self.finished = Event()
        self.broken = Event()
        self.result = None
        self.last_used = time.monotonic()
        self.parent_created = parent_created
        self.performance_mode = performance_mode

    def _relay(self, process):
        logger = service_logger("worker-task")
        try:
            for line in process.stdout:
                if not line.startswith(_STATUS_FRAME):
                    stream_process_log([line], logger)
                    continue
                status = json.loads(line[len(_STATUS_FRAME):])
                if status["kind"] == "boot":
                    self.boot_profile.update(status["profile"], child_ready=time.monotonic() - self.started)
                elif status["kind"] == "done" and status["claim_id"] == self.waiting:
                    self.result = status.get("profile") or {}
                    self.finished.set()
        except (OSError, ValueError, KeyError):
            LOGGER.debug("Kênh kết quả TTS đã đóng.", exc_info=True)
        finally:
            if self.process is process:
                self.broken.set()

    def _start(self) -> None:
        self.boot_profile.clear()
        self.broken.clear()
        self.started = time.monotonic()
        command, environment = prepare_child_python([sys.executable, "-u", "-m", "backend.worker", "--tts"])
        self.process = subprocess.Popen(
            command, cwd=ROOT, env=environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, bufsize=0, creationflags=CREATE_NO_WINDOW,
        )
        self.boot_profile["process_spawn"] = time.monotonic() - self.started
        self.reader = Thread(target=self._relay, args=(self.process,), name="tts-log-relay", daemon=True)
        self.reader.start()
        _send(self.process.stdin, {
            "op": "boot", "parent_pid": os.getpid(), "parent_created": self.parent_created,
            "performance_mode": self.performance_mode,
        })

    def submit(self, preview_id: str, claim_id: str) -> bool:
        cold = (self.process is None or self.process.poll() is not None
                or self.process.stdin.closed or self.broken.is_set())
        self.waiting = claim_id
        self.result = None
        self.finished.clear()
        if cold:
            try:
                self.close()
            except subprocess.TimeoutExpired as error:
                raise OSError("Tiến trình TTS cũ chưa dừng.") from error
            self._start()
        _send(self.process.stdin, {"op": "run", "id": preview_id, "claim_id": claim_id})
        return cold

    def cancel(self, claim_id: str) -> None:
        if self.process is not None and self.process.poll() is None:
            _send(self.process.stdin, {"op": "cancel", "claim_id": claim_id})

    def is_done(self) -> bool:
        return self.finished.is_set() or self.broken.is_set()

    def close(self, *, force: bool = False) -> None:
        process = self.process
        if process is None:
            return
        try:
            try:
                process.stdin.close()
            except OSError:
                LOGGER.debug("Kênh gửi TTS đã đóng.", exc_info=True)
            if force:
                stop_subprocess(process)
            else:
                try:
                    process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    stop_subprocess(process)
        finally:
            if self.reader is not None and self.reader.ident is not None:
                self.reader.join(timeout=1)
            process.stdout.close()
            self.reader = None
            if process.poll() is not None:
                self.process = None


class InferenceResources:
    """Coordinate one live preview model and heavy stages across scheduler slots."""

    def __init__(self, parent_created: float, performance_mode: str, idle_seconds: int):
        self.preview = ResidentPreview(parent_created, performance_mode)
        self.lock = Lock()
        self.idle_seconds = idle_seconds
        self.preview_active = False
        self.waiting_previews = 0
        self.stages = 0
        self.rendering_speech = False

    def set_preview_waiting(self, waiting: bool) -> None:
        with self.lock:
            self.waiting_previews += 1 if waiting else -1

    def reserve(self, kind: str) -> bool:
        with self.lock:
            if self.preview_active:
                return False
            if kind == "preview":
                if self.stages:
                    return False
                self.preview_active = True
            else:
                if self.waiting_previews or (kind == "speech" and self.rendering_speech):
                    return False
                if not self._unload("chuyển sang công đoạn AI"):
                    return False
                self.stages += 1
                self.rendering_speech |= kind == "speech"
            return True

    def release(self, kind: str) -> None:
        with self.lock:
            if kind == "preview":
                self.preview_active = False
                self.preview.last_used = time.monotonic()
            else:
                self.stages -= 1
                if kind == "speech":
                    self.rendering_speech = False

    def _unload(self, reason: str) -> bool:
        if self.preview.process is not None:
            LOGGER.info("Giải phóng tiến trình TTS nghe thử %s (%s).", self.preview.process.pid, reason)
            try:
                self.preview.close()
            except (OSError, subprocess.TimeoutExpired):
                LOGGER.exception("Không thể xác nhận tiến trình TTS nghe thử đã dừng.")
                return False
        return True

    def reclaim_idle(self, available_ram: int | None = None) -> None:
        with self.lock:
            if self.preview_active or self.preview.process is None:
                return
            if available_ram is not None and available_ram < 1024**3:
                self._unload("RAM khả dụng thấp")
            elif time.monotonic() - self.preview.last_used >= self.idle_seconds:
                self._unload("không có yêu cầu nghe thử")

    def close(self) -> None:
        with self.lock:
            self._unload("worker dừng")


def serve(*, verify_parent, execute, kill_descendants, import_seconds: float) -> None:
    """Serve one command at a time with a thread-local cancellation Event."""
    from .ai import VietnameseTTS
    from .runtime_logs import configure_log

    configure_log("worker-task")
    commands = _receive(sys.stdin.fileno())
    boot = next(commands)
    if boot["op"] != "boot":
        raise ValueError("Khởi tạo tiến trình TTS không hợp lệ.")
    parent = verify_parent(boot)
    os.environ["VIDEO_PERFORMANCE_MODE"] = boot["performance_mode"]

    pending = Queue(maxsize=1)
    lock, done, closing = Lock(), Event(), Event()
    active = None

    def control():
        nonlocal active
        try:
            for command in commands:
                with lock:
                    if command["op"] == "run" and active is None:
                        active = command["claim_id"], Event()
                        pending.put_nowait((command, active[1]))
                    elif command["op"] == "cancel" and active and command["claim_id"] == active[0]:
                        active[1].set()
                    elif command["op"] != "cancel":
                        raise ValueError("Lệnh điều khiển TTS không hợp lệ.")
        except (OSError, KeyError, ValueError):
            LOGGER.debug("Kênh điều khiển TTS đã đóng.", exc_info=True)
        finally:
            closing.set()
            with lock:
                if active:
                    active[1].set()
                else:
                    pending.put_nowait(None)
            while not done.is_set():
                try:
                    alive = parent.is_running() and parent.status() != psutil.STATUS_ZOMBIE
                except psutil.NoSuchProcess:
                    alive = False
                except psutil.AccessDenied:
                    alive = True
                if not alive:
                    kill_descendants(os.getpid())
                    os._exit(1)
                done.wait(0.25)

    def status(data):
        sys.stdout.buffer.write(_STATUS_FRAME + json.dumps(data, allow_nan=False).encode() + b"\n")
        sys.stdout.buffer.flush()

    Thread(target=control, name="tts-control", daemon=True).start()
    status({"kind": "boot", "profile": {"worker_import": import_seconds}})
    tts = None
    try:
        while not closing.is_set() and (task := pending.get()) is not None:
            request, stop = task
            if tts is None:
                tts = VietnameseTTS()
            profile = execute(request, stop, tts)
            with lock:
                active = None
            status({"kind": "done", "claim_id": request["claim_id"], "profile": profile})
    finally:
        try:
            if tts is not None:
                tts.close()
        finally:
            done.set()
