"""Independent MySQL-backed video worker with isolated stage processes."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import logging
import multiprocessing
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import sys
from threading import Event, Thread
import time
from uuid import uuid4

import psutil
import pymysql
from sqlalchemy.exc import SQLAlchemyError

from .pipeline import execute, following_stage, write_json
from .store import Store
from .system import DATA, MODELS, ORIGINALS, OUTPUT, WORK, ensure_storage, resource_status


LOGGER = logging.getLogger(__name__)
STORE = Store()
DB_ERRORS = (pymysql.MySQLError, SQLAlchemyError)
LEASE_SECONDS = 120
HEARTBEAT_SECONDS = 10
ID_PATTERN = re.compile(r"[0-9a-f]{32}")
SOURCE_PATTERN = re.compile(r"source\.(mp4|mkv|avi|mov|webm)")


def _integer_env(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.environ.get(name, default))
    except ValueError:
        value = default
    return max(minimum, min(maximum, value))


def _stage_slots(resources: dict) -> int:
    limit = _integer_env("VIDEO_WORKER_SLOTS", 1, 1, 64)
    ram = psutil.virtual_memory().total
    bytes_per_stage = _integer_env("VIDEO_WORKER_GIB_PER_STAGE", 6, 1, 256) * 1024**3
    if resources.get("gpu", {}).get("devices"):
        # All processes on this installation share the same GPU and local LLM.
        return 1
    return min(limit, max(1, ram // bytes_per_stage))


def _lock_name(connection, scope: str, identifier: str | int) -> str:
    database = connection.execute("SELECT DATABASE() AS name").fetchone()["name"]
    text = f"video-translator/{database}/{scope}/{identifier}"
    return hashlib.sha256(text.encode()).hexdigest()


@contextmanager
def _named_lock(connection, scope: str, identifier: str | int):
    name = _lock_name(connection, scope, identifier)
    with connection.advisory_lock(name) as acquired:
        connection.commit()
        yield acquired


@contextmanager
def _resource_slot(slots: int):
    with STORE.connect() as connection:
        for index in range(slots):
            with _named_lock(connection, "slot", index) as acquired:
                if acquired:
                    yield connection
                    return
        yield None


def _error_text(error: Exception) -> str:
    detail = str(error).strip() or type(error).__name__
    for value in (str(DATA), str(MODELS), os.getenv("DATABASE_URL"), os.getenv("MYSQL_PASSWORD"), os.getenv("HF_TOKEN")):
        if value:
            detail = detail.replace(value, "[ẩn]")
    return re.sub(r"(?i)\b(https?://[^\s?]+)\?[^\s]+", r"\1?[ẩn]", detail)[-3500:]


def _kill_descendants(parent_pid: int) -> None:
    try:
        children = psutil.Process(parent_pid).children(recursive=True)
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return
    for child in reversed(children):
        try:
            child.kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass


def _watch_parent(exit_event: Event) -> None:
    parent = multiprocessing.parent_process()
    if parent is None:
        return
    while not exit_event.wait(1.0):
        if not parent.is_alive():
            _kill_descendants(os.getpid())
            os._exit(1)


class StageInterrupted(Exception):
    """A safe checkpoint accepted a stop, cancellation, or loss of lease."""


class StageControl:
    def __init__(self, job_id: str, stage: str, generation: str, claim_id: str, stop):
        self.job_id = job_id
        self.stage = stage
        self.generation = generation
        self.claim_id = claim_id
        self.stop = stop
        self.last_check = 0.0
        self.last_report = 0.0
        self.last_message = None

    def check(self, *, force=False):
        if self.stop.is_set():
            raise StageInterrupted("Đã nhận yêu cầu dừng worker.")
        now = time.monotonic()
        if force or now - self.last_check >= 0.5:
            current = STORE.get(self.job_id)
            if not current or current["state"] != "running" or current["stage"] != self.stage or current.get("control"):
                raise StageInterrupted("Đã nhận yêu cầu tạm dừng hoặc hủy tác vụ.")
            self.last_check = now

    def report(self, stage, fraction, message, processed_seconds=None):
        self.check()
        now = time.monotonic()
        change = (stage, message)
        if change != self.last_message or now - self.last_report >= 0.5 or fraction >= 1:
            if not STORE.report(
                self.job_id, stage, max(0.0, min(100.0, 100 * fraction)), message, processed_seconds,
                generation=self.generation, claim_id=self.claim_id,
            ):
                raise StageInterrupted("Quyền xử lý của worker đã hết hạn.")
            self.last_message = change
            self.last_report = now


def _execute_stage(job: dict, claim_id: str, stop) -> None:
    job_id, stage, generation = job["id"], job["stage"], job["generation"]
    control = StageControl(job_id, stage, generation, claim_id, stop)
    try:
        ensure_storage()
        if not ID_PATTERN.fullmatch(job_id) or not SOURCE_PATTERN.fullmatch(job["source_name"]):
            raise ValueError("Đường dẫn video nguồn không hợp lệ.")
        for key in ("WHISPER_MODEL", "OLLAMA_MODEL"):
            value = job["options"].get("_models", {}).get(key)
            if isinstance(value, str) and value:
                os.environ[key] = value
        work = WORK / job_id
        if stage == "synthesize":
            timeline = STORE.load_timeline(job_id)
            if timeline is not None:
                work.mkdir(parents=True, exist_ok=True)
                write_json(work / "timeline.json", timeline)
        result = execute(
            stage, ORIGINALS / job_id / job["source_name"], work, OUTPUT / job_id,
            job["options"], job["metadata"], control.report, control.check,
        )
        control.check(force=True)
    except StageInterrupted as error:
        if not stop.is_set():
            STORE.finish_stage(job_id, stage, generation, claim_id, state="queued", message=str(error))
        return
    except DB_ERRORS:
        raise
    except Exception as error:
        if stop.is_set():
            return
        detail = _error_text(error)
        LOGGER.exception("Video stage %s failed for job %s", stage, job_id)
        STORE.finish_stage(
            job_id, stage, generation, claim_id, state="failed", error=detail,
            message=f"Lỗi xử lý: {detail}",
        )
        return

    next_stage = None if result.state else following_stage(stage, job["options"])
    STORE.finish_stage(
        job_id, stage, generation, claim_id, next_stage=next_stage, state=result.state,
        message=result.message, result=result.result, metadata=result.metadata,
        timeline=result.timeline, files=result.files,
    )


def _execute_preview(item: dict, claim_id: str, stop) -> None:
    from .ai import VietnameseTTS

    preview_id = item["id"]
    if not ID_PATTERN.fullmatch(preview_id):
        return
    directory = WORK / "previews" / preview_id
    output, failure = directory / "preview.wav", directory / "error.json"

    def check():
        if stop.is_set():
            raise StageInterrupted("Đã nhận yêu cầu dừng worker.")

    def progress(message):
        check()
        write_json(directory / "progress.json", {"message": _error_text(RuntimeError(message))})

    try:
        check()
        marker = directory / "owner"
        if not marker.is_file() or marker.read_text(encoding="ascii").strip() != str(item["owner_id"]):
            raise RuntimeError("Phiên nghe thử đã hết hạn.")
        details = _preview_details(directory)
        action = details.get("action", "preview")
        if not output.is_file():
            LOGGER.info("Bắt đầu tác vụ giọng đọc %s (%s).", preview_id, action)
            if action == "regenerate":
                _regenerate_preview(item, details, output, check, progress)
            else:
                tts = VietnameseTTS()
                tts.ensure_voice(item["voice"], progress=progress, check=check)
                check()
                if action == "install":
                    (directory / "installed").touch()
                else:
                    progress("Đang tạo bản nghe thử giọng đọc.")
                    _synthesize_preview(tts, item, details, output, check)
        check()
        failure.unlink(missing_ok=True)
    except StageInterrupted:
        return
    except Exception as error:
        if stop.is_set():
            return
        detail = _error_text(error)
        LOGGER.error("Tác vụ giọng đọc %s thất bại: %s", preview_id, detail)
        if directory.is_dir():
            write_json(failure, {"error": detail})
        STORE.finish_preview(preview_id, claim_id, "failed", error=detail)
        return
    STORE.finish_preview(preview_id, claim_id, "ready")
    LOGGER.info("Tác vụ giọng đọc %s đã sẵn sàng.", preview_id)


def _preview_details(directory):
    try:
        data = json.loads((directory / "request.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}


def _synthesize_preview(tts, item, details, output, check):
    from .pipeline import write_speech_preview

    volume = details.get("volume")
    gain = 1.0 if volume is None else float(volume)
    raw = output.with_name("preview-source.wav")
    try:
        tts.synthesize(item["text"], item["voice"], raw, rate=item["rate"], pitch=item["pitch"],
                       emotion=details.get("emotion"), check=check)
        check()
        if gain == 1.0:
            raw.replace(output)
            return
        write_speech_preview(raw, output, gain, check)
    finally:
        raw.unlink(missing_ok=True)


def _regenerate_preview(item, details, output, check, progress):
    from .pipeline import JobFiles, remake_segment_voice

    job_id = details.get("job_id")
    if not isinstance(job_id, str) or not ID_PATTERN.fullmatch(job_id):
        raise RuntimeError("Không tìm thấy dự án của đoạn giọng đọc.")
    with STORE.connect() as connection, _named_lock(connection, "job", job_id) as acquired:
        job = STORE.get(job_id, owner_id=item["owner_id"], db=connection) if acquired else None
        if not acquired or not job or job["state"] not in {"review", "completed"}:
            raise RuntimeError("Dự án đang được xử lý. Hãy đợi hoàn tất trước khi tạo lại giọng.")
        if not SOURCE_PATTERN.fullmatch(job["source_name"]):
            raise RuntimeError("Đường dẫn video nguồn không hợp lệ.")
        work = WORK / job_id
        timeline = STORE.load_timeline(job_id, owner_id=item["owner_id"], db=connection)
        if timeline is None:
            timeline = json.loads((work / "timeline.json").read_text(encoding="utf-8"))
        files = JobFiles(ORIGINALS / job_id / job["source_name"], work, OUTPUT / job_id,
                         job["options"], job["metadata"])
        remake_segment_voice(files, timeline, str(details["segment_id"]), output, check, progress=progress)


def _child_main(kind: str, item: dict, claim_id: str, stop) -> None:
    from .runtime_logs import configure_log

    configure_log("worker-task")
    done = Event()
    watcher = Thread(target=_watch_parent, args=(done,), name="worker-parent", daemon=True)
    watcher.start()
    try:
        if kind == "preview":
            _execute_preview(item, claim_id, stop)
        else:
            _execute_stage(item, claim_id, stop)
    finally:
        done.set()
        STORE.close()


def _cleanup_temporary_files() -> None:
    now = time.time()
    previews = WORK / "previews"
    preview_age = _integer_env("VIDEO_PREVIEW_TTL_MINUTES", 60, 5, 1440) * 60
    if previews.is_dir():
        for path in previews.iterdir():
            if not ID_PATTERN.fullmatch(path.name) or not path.is_dir() or path.is_symlink():
                continue
            try:
                if now - path.stat().st_mtime <= preview_age:
                    continue
            except FileNotFoundError:
                continue
            with STORE.connect() as connection, _named_lock(connection, "preview", path.name) as acquired:
                if acquired and (STORE.delete_preview(path.name) or STORE.get_preview(path.name) is None):
                    shutil.rmtree(path, ignore_errors=True)

    cache_age = _integer_env("VIDEO_WORK_CACHE_TTL_HOURS", 72, 1, 720) * 3600
    for path in WORK.iterdir():
        cache = path / "cache"
        if not ID_PATTERN.fullmatch(path.name) or not cache.is_dir() or path.is_symlink() or cache.is_symlink():
            continue
        try:
            expired = now - cache.stat().st_mtime > cache_age
        except FileNotFoundError:
            continue
        if not expired:
            continue
        with STORE.connect() as connection, _named_lock(connection, "job", path.name) as acquired:
            if not acquired:
                continue
            job = STORE.get(path.name)
            if not job or job["state"] != "completed":
                continue
            updated = datetime.fromisoformat(job["updated_at"])
            if updated.tzinfo is None:
                updated = updated.replace(tzinfo=timezone.utc)
            if now - updated.timestamp() > cache_age:
                shutil.rmtree(cache, ignore_errors=True)


def _maintenance(stop: Event) -> None:
    cleanup_at = 0.0
    while not stop.is_set():
        try:
            STORE.recover_stages()
            STORE.recover_previews()
            now = time.monotonic()
            if now >= cleanup_at:
                cleanup_at = now + 300
                from .uploads import cleanup as cleanup_uploads
                cleanup_uploads(STORE)
                _cleanup_temporary_files()
        except (OSError, *DB_ERRORS) as error:
            LOGGER.warning("Maintenance deferred: %s", type(error).__name__)
        stop.wait(15)


class Worker:
    def __init__(self):
        self.id = uuid4().hex
        self.hostname = socket.gethostname()
        self.stop = Event()
        marker = os.environ.get("VIDEO_WORKER_STOP_FILE")
        self.marker = Path(marker).expanduser().resolve() if marker else None
        self.context = multiprocessing.get_context("spawn")
        self.stage_timeout = _integer_env("VIDEO_WORKER_STAGE_TIMEOUT", 43200, 5, 604800)
        self.preview_timeout = _integer_env("VIDEO_WORKER_PREVIEW_TIMEOUT", 180, 5, 3600)
        self.voice_download_timeout = _integer_env("VIDEO_VOICE_DOWNLOAD_TIMEOUT", 1800, 60, 7200)
        self.stop_timeout = _integer_env("VIDEO_WORKER_STOP_TIMEOUT", 30, 1, 300)
        self.max_attempts = _integer_env("VIDEO_WORKER_MAX_ATTEMPTS", 3, 1, 10)
        self.resources = {"server_slots": 1}
        self.next_metrics = 0.0
        self.preferred_job = None
        self.last_kind = None

    def request_stop(self, *_args):
        self.stop.set()

    def shutdown_requested(self) -> bool:
        if self.marker and self.marker.is_file():
            self.stop.set()
        return self.stop.is_set()

    def heartbeat(self, state, kind=None, item=None):
        now = time.monotonic()
        if now >= self.next_metrics:
            self.next_metrics = now + 30
            try:
                resources = resource_status()
                resources["server_slots"] = _stage_slots(resources)
                self.resources = resources
            except Exception as error:
                detail = _error_text(error)
                self.resources = {**self.resources, "metrics_error": detail}
                LOGGER.warning("Chưa thể cập nhật số liệu tài nguyên worker: %s", detail)
        STORE.heartbeat_worker(
            self.id, hostname=self.hostname, pid=os.getpid(), state=state,
            active_job_id=item["id"] if kind == "stage" else None,
            stage=item["stage"] if kind == "stage" else kind, resources=self.resources,
        )

    def claim(self):
        claim_id = uuid4().hex
        if self.last_kind != "preview":
            preview = STORE.claim_preview(claim_id, lease_seconds=LEASE_SECONDS)
            if preview:
                return "preview", preview, claim_id
        job = STORE.claim_next_stage(
            self.id, claim_id, lease_seconds=LEASE_SECONDS, preferred_job_id=self.preferred_job,
        )
        if job:
            return "stage", job, claim_id
        if self.last_kind == "preview":
            preview = STORE.claim_preview(claim_id, lease_seconds=LEASE_SECONDS)
            if preview:
                return "preview", preview, claim_id
        return None

    def renew_claim(self, kind, item, claim_id) -> bool:
        if kind == "preview":
            return STORE.heartbeat_preview(item["id"], claim_id, lease_seconds=LEASE_SECONDS)
        return STORE.heartbeat_stage(
            item["id"], item["stage"], item["generation"], claim_id, lease_seconds=LEASE_SECONDS,
        )

    def settle_exit(self, kind, item, claim_id, reason):
        attempt = item["attempt"]
        retry = reason == "shutdown" or attempt < self.max_attempts
        messages = {
            "shutdown": "Đã lưu tiến độ để tiếp tục sau khi worker khởi động lại.",
            "timeout": "Công đoạn vượt quá thời gian xử lý được cấu hình.",
            "crash": "Tiến trình xử lý đóng đột ngột.",
            "locked": "Công đoạn đang chờ tài nguyên được giải phóng.",
        }
        message = messages[reason]
        delay = (min(60, 2 ** min(attempt, 6)) if retry else 0) if reason != "shutdown" else 0
        state = "queued" if retry else "failed"
        if kind == "preview":
            committed = STORE.finish_preview(
                item["id"], claim_id, state, error=None if retry else message, retry_delay=delay,
            )
            if committed and not retry:
                directory = WORK / "previews" / item["id"]
                if directory.is_dir():
                    write_json(directory / "error.json", {"error": message})
            return
        STORE.finish_stage(
            item["id"], item["stage"], item["generation"], claim_id, state=state, message=message,
            error=None if retry else message, retry_delay=delay,
        )

    def watch(self, connection, kind, item, claim_id):
        stop_child = self.context.Event()
        process = self.context.Process(target=_child_main, args=(kind, item, claim_id, stop_child))
        try:
            process.start()
        except OSError:
            self.settle_exit(kind, item, claim_id, "crash")
            return
        start = time.monotonic()
        last_renewed = start
        next_heartbeat = start
        stopping_at = None
        reason = None
        limit = self.preview_timeout if kind == "preview" else self.stage_timeout
        if kind == "preview":
            try:
                if _preview_details(WORK / "previews" / item["id"]).get("download"):
                    limit = max(limit, self.voice_download_timeout)
            except (OSError, ValueError):
                pass
        try:
            while process.is_alive():
                now = time.monotonic()
                if reason is None:
                    if self.shutdown_requested():
                        reason = "shutdown"
                    elif now - start >= limit:
                        reason = "timeout"
                    if reason:
                        stopping_at = now + self.stop_timeout
                        stop_child.set()

                if now >= next_heartbeat:
                    next_heartbeat = now + HEARTBEAT_SECONDS
                    try:
                        # Keep the connection holding execution locks live during long stages.
                        connection.execute("SELECT 1").fetchone()
                        connection.commit()
                        if not self.renew_claim(kind, item, claim_id):
                            process.join(timeout=0.5)
                            break
                        last_renewed = now
                        self.heartbeat("stopping" if reason == "shutdown" else "running", kind, item)
                    except DB_ERRORS:
                        if now - last_renewed >= LEASE_SECONDS - HEARTBEAT_SECONDS:
                            break

                if stopping_at is not None and now >= stopping_at:
                    break
                process.join(timeout=0.2)
        finally:
            if process.is_alive():
                stop_child.set()
                _kill_descendants(process.pid)
                process.kill()
            process.join(timeout=5)
            exit_code = process.exitcode
            process.close()
        if reason is not None or exit_code != 0:
            self.settle_exit(kind, item, claim_id, reason or "crash")

    def run(self):
        from .database_status import check_database

        ensure_storage()
        database = check_database(STORE, initialize=False)
        if database["status"] != "ready":
            raise RuntimeError(f"{database['message']} {database.get('hint', '')}".strip())
        self.heartbeat("idle")
        maintainer = Thread(target=_maintenance, args=(self.stop,), name="worker-maintenance", daemon=True)
        maintainer.start()
        last_idle = time.monotonic()
        LOGGER.info("Worker %s đã khởi động.", self.id)
        try:
            while not self.shutdown_requested():
                try:
                    with _resource_slot(self.resources["server_slots"]) as connection:
                        assignment = self.claim() if connection is not None else None
                        if assignment is not None:
                            kind, item, claim_id = assignment
                            self.last_kind = kind
                            if kind == "stage":
                                self.preferred_job = item["id"]
                            scope = "job" if kind == "stage" else "preview"
                            with _named_lock(connection, scope, item["id"]) as acquired:
                                if not acquired:
                                    self.settle_exit(kind, item, claim_id, "locked")
                                else:
                                    self.watch(connection, kind, item, claim_id)
                            self.heartbeat("idle")
                            last_idle = time.monotonic()
                            continue
                    if time.monotonic() - last_idle >= HEARTBEAT_SECONDS:
                        self.heartbeat("idle")
                        last_idle = time.monotonic()
                except DB_ERRORS as error:
                    LOGGER.warning("MySQL chưa sẵn sàng cho worker: %s", type(error).__name__)
                    self.stop.wait(2)
                self.stop.wait(0.5)
        finally:
            self.stop.set()
            maintainer.join(timeout=2)
            try:
                self.heartbeat("stopped")
            except DB_ERRORS:
                pass


def main():
    multiprocessing.freeze_support()
    if os.name == "nt" and not getattr(sys, "frozen", False):
        # Windows spawn calls CreateProcess without CREATE_NO_WINDOW. A GUI
        # interpreter keeps these otherwise-detached stage workers console-free.
        windowless_python = Path(sys.executable).with_name("pythonw.exe")
        if windowless_python.is_file():
            multiprocessing.set_executable(windowless_python)
    from .runtime_logs import configure_log

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ensure_storage()
    configure_log("worker")
    worker = Worker()
    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), worker.request_stop)
    try:
        worker.run()
    finally:
        STORE.close()


if __name__ == "__main__":
    main()
