"""Celery entry points for durable stages and local voice synthesis."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import logging
import os
from pathlib import Path
import re
import shutil
from threading import Event, Thread
import time
from uuid import uuid4

from celery import Celery
from celery.signals import worker_ready
from celery.worker import state as worker_state
from celery.worker.control import inspect_command
from kombu.exceptions import OperationalError as BrokerError
import pymysql

from .pipeline import execute, following_stage, write_json
from .store import Store
from .system import DATA, MODELS, ORIGINALS, OUTPUT, WORK, ensure_storage


LOGGER = logging.getLogger(__name__)
STORE = Store()
LEASE_SECONDS = 120
ID_PATTERN = re.compile(r"[0-9a-f]{32}")
SOURCE_PATTERN = re.compile(r"source\.(mp4|mkv|avi|mov|webm)")
PROCESS_STAGE = "video.process_stage"
PREVIEW_VOICE = "video.preview_voice"
MAINTENANCE = "video.maintenance"
VIDEO_QUEUE = "video"
MAINTENANCE_QUEUE = "video-maintenance"

celery_app = Celery(
    "video_translator",
    broker=os.environ.get("CELERY_BROKER_URL", "redis://127.0.0.1:6379/0"),
)
celery_app.conf.update(
    task_default_queue=VIDEO_QUEUE,
    task_ignore_result=True,
    task_serializer="json",
    accept_content=["json"],
    broker_connection_retry_on_startup=True,
    broker_connection_timeout=2,
    broker_transport_options={
        "socket_connect_timeout": 2,
        "socket_timeout": 2,
        "visibility_timeout": 12 * 60 * 60,
        "queue_order_strategy": "priority",
    },
    task_publish_retry=False,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    worker_max_tasks_per_child=16,
    task_routes={MAINTENANCE: {"queue": MAINTENANCE_QUEUE}},
    beat_schedule={
        "dispatch-and-recover-stages": {
            "task": MAINTENANCE, "schedule": 20.0,
            "options": {"queue": MAINTENANCE_QUEUE, "expires": 90},
        },
    },
)


def _integer_env(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.environ.get(name, default))
    except ValueError:
        value = default
    return max(minimum, min(maximum, value))


def _available_ram() -> int:
    limits = []
    try:
        limits.append(os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE"))
    except (OSError, ValueError, AttributeError):
        pass
    for path in (Path("/sys/fs/cgroup/memory.max"), Path("/sys/fs/cgroup/memory/memory.limit_in_bytes")):
        try:
            limits.append(int(path.read_text(encoding="ascii").strip()))
        except (OSError, ValueError):
            pass
    return min(limits) if limits else 0


def _stage_slots() -> int:
    limit = _integer_env("CELERY_STAGE_SLOTS", 1, 1, 64)
    ram = _available_ram()
    bytes_per_stage = _integer_env("CELERY_GIB_PER_STAGE", 6, 1, 256) * 1024**3
    if ram > 0:
        limit = min(limit, max(1, ram // bytes_per_stage))
    # Multiple jobs must not contend for the same exposed GPU and Ollama model.
    if Path("/dev/nvidiactl").exists():
        limit = 1
    return limit


def _lock_key(scope: str, identifier: str | int) -> str:
    return hashlib.sha256(f"video-translator/{scope}/{identifier}".encode()).hexdigest()


def _try_lock(connection, scope: str, identifier: str | int) -> bool:
    key = _lock_key(scope, identifier)
    acquired = connection.execute(
        "SELECT GET_LOCK(SHA2(CONCAT(DATABASE(), ':', %s), 256), 0) AS acquired", (key,),
    ).fetchone()
    return acquired["acquired"] == 1


@contextmanager
def _processing_lock(scope: str, identifier: str, *, resource_slot: bool = True):
    # Session locks cover a whole stage, independently of per-transaction lease updates.
    # Closing the connection releases the locks even when a Celery child is killed.
    with STORE.connect() as connection:
        acquired = _try_lock(connection, scope, identifier)
        if acquired and resource_slot:
            acquired = any(_try_lock(connection, "slot", index) for index in range(_stage_slots()))
        connection.commit()
        yield acquired


def _error_text(error: Exception) -> str:
    detail = str(error).strip() or type(error).__name__
    detail = detail.replace(str(DATA), "[dữ liệu]").replace(str(MODELS), "[mô hình]")
    return detail[-3500:]


def kick_pending() -> int:
    """Recover expired entries and enqueue durable, undispatched stage tickets."""
    count = 0
    try:
        with _processing_lock("dispatch", VIDEO_QUEUE, resource_slot=False) as acquired:
            if not acquired:
                return 0
            STORE.recover_stages()
            with celery_app.connection_for_write() as broker:
                capacity = max(2, 2 * _integer_env("CELERY_STAGE_SLOTS", 1, 1, 64))
                queue = celery_app.amqp.queues[VIDEO_QUEUE](broker.default_channel)
                _, depth, _ = queue.queue_declare()
                room = capacity - depth
                if room < 1:
                    return 0
                pending = STORE.reserve_dispatches(limit=room, delay_seconds=180)
                for ticket in pending:
                    celery_app.send_task(
                        PROCESS_STAGE,
                        args=(str(ticket["job_id"]), ticket["stage"], str(ticket["generation"])),
                        connection=broker, retry=False, priority=5,
                    )
                    count += 1
    except (BrokerError, OSError, pymysql.MySQLError) as error:
        # The MySQL ticket remains pending. The periodic sweep retries it.
        LOGGER.warning("Stage dispatch deferred: %s", type(error).__name__)
    return count


class StageInterrupted(Exception):
    """A user action or loss of ownership interrupted the stage at a safe point."""


class StageLease:
    def __init__(self, job_id: str, stage: str, generation: str, owner: str):
        self.job_id = job_id
        self.stage = stage
        self.generation = generation
        self.owner = owner
        self.done = Event()
        self.lost = Event()
        self.last_check = 0.0
        self.last_report = 0.0
        self.last_message = None

    def __enter__(self):
        self.thread = Thread(target=self._renew, name="stage-lease", daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *_exc_info):
        self.done.set()
        self.thread.join(timeout=1)

    def _renew(self):
        renewed_at = time.monotonic()
        while not self.done.wait(15):
            try:
                still_owned = STORE.heartbeat_stage(
                    self.job_id, self.stage, self.generation, self.owner, lease_seconds=LEASE_SECONDS,
                )
                if not still_owned:
                    self.lost.set()
                    return
                renewed_at = time.monotonic()
            except (OSError, pymysql.MySQLError):
                if time.monotonic() - renewed_at > LEASE_SECONDS - 20:
                    self.lost.set()
                    return

    def check(self, *, force=False):
        if self.lost.is_set():
            raise StageInterrupted("Quyền xử lý của worker đã hết hạn.")
        now = time.monotonic()
        if force or now - self.last_check > 0.5:
            job = STORE.get(self.job_id)
            if not job or job["state"] != "running" or job.get("control"):
                raise StageInterrupted("Đã nhận yêu cầu dừng xử lý.")
            self.last_check = now

    def report(self, stage, fraction, message, processed_seconds=None):
        self.check()
        now = time.monotonic()
        change = (stage, message)
        if change != self.last_message or now - self.last_report >= 0.5 or fraction >= 1:
            STORE.report(
                self.job_id, stage, max(0.0, min(100.0, 100 * fraction)), message, processed_seconds,
                generation=self.generation, claim_id=self.owner,
            )
            self.last_message = change
            self.last_report = now


def _source_path(job_id: str, source_name: str) -> Path:
    if not SOURCE_PATTERN.fullmatch(source_name):
        raise ValueError("Đường dẫn video nguồn không hợp lệ.")
    return ORIGINALS / job_id / source_name


def _execute_claim(job: dict, stage: str, generation: str, claim_id: str) -> None:
    job_id = str(job["id"])
    with StageLease(job_id, stage, generation, claim_id) as lease:
        try:
            ensure_storage()
            result = execute(
                stage, _source_path(job_id, job["source_name"]), WORK / job_id, OUTPUT / job_id,
                job["options"], job["metadata"], lease.report, lease.check,
            )
            lease.check(force=True)
        except StageInterrupted as error:
            STORE.finish_stage(job_id, stage, generation, claim_id, state="queued", message=str(error))
            return
        except (pymysql.OperationalError, pymysql.InterfaceError):
            # A lease renewal or maintenance will recover the ticket after a database outage.
            raise
        except Exception as error:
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
        )


@celery_app.task(bind=True, name=PROCESS_STAGE, max_retries=None)
def process_stage(self, job_id: str, stage: str, generation: str) -> None:
    if not ID_PATTERN.fullmatch(job_id):
        return
    claim_id = str(uuid4())
    try:
        with _processing_lock("job", job_id) as available:
            if not available:
                raise self.retry(countdown=5)
            job = STORE.claim_stage(job_id, stage, generation, claim_id, lease_seconds=LEASE_SECONDS)
            if job is None:
                return
            _execute_claim(job, stage, generation, claim_id)
    except (pymysql.OperationalError, pymysql.InterfaceError) as error:
        raise self.retry(exc=error, countdown=10)
    kick_pending()


def request_voice_preview(preview_id: str, text: str, voice: str, rate: float, pitch: float):
    if not ID_PATTERN.fullmatch(preview_id):
        raise ValueError("Mã nghe thử giọng không hợp lệ.")
    return celery_app.send_task(
        PREVIEW_VOICE, args=(preview_id, text, voice, rate, pitch),
        argsrepr="(<voice preview>)", retry=False, priority=0,
    )


@celery_app.task(bind=True, name=PREVIEW_VOICE, max_retries=24)
def preview_voice(self, preview_id: str, text: str, voice: str, rate: float, pitch: float) -> None:
    from .ai import VietnameseTTS

    if not ID_PATTERN.fullmatch(preview_id):
        return
    directory = WORK / "previews" / preview_id
    output = directory / "preview.wav"
    failure = directory / "error.json"
    with _processing_lock("preview", preview_id) as available:
        if not available:
            raise self.retry(countdown=5)
        if not (directory / "owner").is_file() or output.is_file() or failure.is_file():
            return
        try:
            VietnameseTTS().synthesize(text, voice, output, rate=rate, pitch=pitch)
        except Exception as error:
            if (directory / "owner").is_file():
                write_json(failure, {"error": _error_text(error)})


def _cleanup_temporary_files():
    now = time.time()
    previews = WORK / "previews"
    preview_seconds = _integer_env("VIDEO_PREVIEW_TTL_MINUTES", 60, 5, 1440) * 60
    if previews.is_dir():
        for path in previews.iterdir():
            if ID_PATTERN.fullmatch(path.name) and path.is_dir() and not path.is_symlink():
                with _processing_lock("preview", path.name, resource_slot=False) as acquired:
                    try:
                        expired = now - path.stat().st_mtime > preview_seconds
                    except FileNotFoundError:
                        continue
                    if acquired and expired:
                        shutil.rmtree(path, ignore_errors=True)

    cache_seconds = _integer_env("VIDEO_WORK_CACHE_TTL_HOURS", 72, 1, 720) * 3600
    if not WORK.is_dir():
        return
    for path in WORK.iterdir():
        if not ID_PATTERN.fullmatch(path.name) or not path.is_dir() or path.is_symlink():
            continue
        cache = path / "cache"
        if not cache.is_dir() or cache.is_symlink():
            continue
        with _processing_lock("job", path.name, resource_slot=False) as acquired:
            if not acquired:
                continue
            job = STORE.get(path.name)
            if job and job["state"] == "completed":
                updated = job["updated_at"]
                if isinstance(updated, str):
                    updated = datetime.fromisoformat(updated)
                if updated.tzinfo is None:
                    updated = updated.replace(tzinfo=timezone.utc)
                if now - updated.timestamp() > cache_seconds:
                    shutil.rmtree(cache, ignore_errors=True)


@celery_app.task(name=MAINTENANCE, soft_time_limit=60, time_limit=90, acks_late=False)
def maintenance() -> None:
    kick_pending()
    try:
        _cleanup_temporary_files()
    except (OSError, pymysql.MySQLError) as error:
        LOGGER.warning("Temporary cleanup deferred: %s", type(error).__name__)


@worker_ready.connect
def recover_at_startup(**_kwargs):
    kick_pending()


@inspect_command()
def video_resources(state):
    from .system import resource_status

    consumer = state.consumer
    return {
        "resources": resource_status(),
        "active": len(state.tset(worker_state.active_requests)),
        "concurrency": consumer.pool.limit,
        "queues": [queue.name for queue in consumer.task_consumer.queues],
        "server_slots": _stage_slots(),
        "prefetch": consumer.initial_prefetch_count,
    }
