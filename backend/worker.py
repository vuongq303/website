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
from threading import Event, Lock, Thread
import time
from uuid import uuid4

import psutil
import pymysql
from sqlalchemy.exc import SQLAlchemyError

from .pipeline import execute, following_stage, write_json
from .runtime_logs import redact
from .store import Store
from .system import DATA, MODELS, ORIGINALS, OUTPUT, WORK, ensure_storage, resource_status


LOGGER = logging.getLogger(__name__)
STORE = Store()
DB_ERRORS = (pymysql.MySQLError, SQLAlchemyError)
LEASE_SECONDS = 120
HEARTBEAT_SECONDS = 10
PROGRESS_LOG_SECONDS = 5
GIB = 1024**3
PERFORMANCE_SLOTS = {"economy": 1, "balanced": 2, "high": 4}
DEVICE_STAGES = {"separate", "transcribe", "diarize"}
ID_PATTERN = re.compile(r"[0-9a-f]{32}")
SOURCE_PATTERN = re.compile(r"source\.(mp4|mkv|avi|mov|webm)")


def _integer_env(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.environ.get(name, default))
    except ValueError:
        value = default
    return max(minimum, min(maximum, value))


def _performance_mode() -> str:
    mode = os.getenv("VIDEO_PERFORMANCE_MODE", "balanced").strip().lower()
    if mode == "saver":
        return "economy"
    return mode if mode in PERFORMANCE_SLOTS else "balanced"


def _slot_limit(mode: str) -> int:
    ceiling = PERFORMANCE_SLOTS[mode]
    return _integer_env("VIDEO_WORKER_SLOTS", ceiling, 1, ceiling)


def _gpu_slots(resources: dict) -> int:
    devices = resources.get("gpu", {}).get("devices") or []
    if not devices:
        return 0
    # Current CUDA consumers use the default visible device, not every adapter.
    if os.getenv("CUDA_VISIBLE_DEVICES", "").strip() == "-1":
        return 0
    visible = os.getenv("CUDA_VISIBLE_DEVICES", "").split(",", 1)[0].strip()
    device = next((item for item in devices if str(item.get("index")) == visible), devices[0])
    total, used = device.get("memory_total_bytes"), device.get("memory_used_bytes")
    if total is None or used is None:
        return 0
    per_stage = _integer_env("VIDEO_WORKER_GIB_PER_GPU_STAGE", 6, 1, 256) * GIB
    return max(0, (total - used - GIB // 2) // per_stage)


def _memory_budget(available: int) -> int:
    """Respect a Linux cgroup v2 ceiling when stricter than available host RAM."""
    if not sys.platform.startswith("linux"):
        return available
    root = Path("/sys/fs/cgroup")
    try:
        membership = next(line[3:] for line in Path("/proc/self/cgroup").read_text().splitlines()
                          if line.startswith("0::"))
    except (OSError, StopIteration):
        return available
    nested = root / membership.lstrip("/")
    directories = (nested, *nested.parents) if root in nested.parents else (root,)
    for directory in directories:
        if directory != root and root not in directory.parents:
            break
        try:
            limit = (directory / "memory.max").read_text().strip()
            if limit == "max":
                continue
            used = int((directory / "memory.current").read_text())
            available = min(available, max(0, int(limit) - used))
        except (OSError, ValueError):
            continue
    return available


def _stage_slots(resources: dict, mode: str) -> int:
    ram = resources.get("ram_budget_available_bytes", resources.get("memory", {}).get("available_bytes")) or 0
    per_stage = _integer_env("VIDEO_WORKER_GIB_PER_STAGE", 6, 1, 256) * GIB
    slots = min(_slot_limit(mode), max(1, (ram - GIB) // per_stage))
    gpu_slots = _gpu_slots(resources)
    return min(slots, gpu_slots) if mode != "economy" and gpu_slots else slots


class ResourceMonitor:
    def __init__(self):
        self.mode = _performance_mode()
        self.snapshot = {"server_slots": 1, "performance_mode": self.mode, "auto_device": "cpu"}
        self.next_sample = 0.0
        self.lock = Lock()

    def sample(self) -> dict:
        with self.lock:
            now = time.monotonic()
            if now < self.next_sample:
                return self.snapshot
            self.next_sample = now + 30
            try:
                resources = resource_status()
                resources["ram_budget_available_bytes"] = _memory_budget(resources["memory"]["available_bytes"] or 0)
                resources["server_slots"] = _stage_slots(resources, self.mode)
                resources["performance_mode"] = self.mode
                resources["auto_device"] = "cuda" if self.mode != "economy" and _gpu_slots(resources) else "cpu"
                self.snapshot = resources
            except Exception as error:
                self.snapshot = {**self.snapshot, "server_slots": 1, "auto_device": "cpu",
                                 "metrics_error": _error_text(error)}
                LOGGER.warning("Chưa thể cập nhật số liệu tài nguyên worker: %s", self.snapshot["metrics_error"])
            return self.snapshot


def _format_metric(value, divisor=1, unit="") -> str:
    return f"{value / divisor:.1f}{unit}" if isinstance(value, (int, float)) else "chưa có số liệu"


def _log_resources(resources: dict) -> None:
    with STORE.connect() as connection:
        jobs = connection.execute("SELECT COUNT(*) AS total FROM jobs WHERE state = 'queued'").fetchone()["total"]
        previews = connection.execute(
            "SELECT COUNT(*) AS total FROM preview_tasks WHERE state = 'pending'"
        ).fetchone()["total"]
    cpu, memory = resources.get("cpu", {}), resources.get("memory", {})
    gpu = resources.get("gpu", {}).get("devices", [])
    cards = ", ".join(
        f"{item['name']} {_format_metric(item.get('usage_percent'), unit='%')}, VRAM "
        f"{_format_metric(item.get('memory_used_bytes'), GIB, ' GiB')} / "
        f"{_format_metric(item.get('memory_total_bytes'), GIB, ' GiB')}" for item in gpu
    )
    LOGGER.info("Hiệu suất %s · tối đa %s tác vụ đồng thời theo tài nguyên · tự động chọn %s · "
                "CPU %s · RAM %s / %s · GPU %s · chờ %s video, %s yêu cầu giọng đọc.",
                resources["performance_mode"], resources["server_slots"], resources["auto_device"].upper(),
                _format_metric(cpu.get("usage_percent"), unit="%"),
                _format_metric(memory.get("used_bytes"), GIB, " GiB"),
                _format_metric(memory.get("total_bytes"), GIB, " GiB"), cards or "chưa phát hiện",
                jobs, previews)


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
    detail = redact(str(error).strip() or type(error).__name__)
    return detail.replace(str(DATA), "[ẩn]").replace(str(MODELS), "[ẩn]")[-3500:]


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
        self.last_progress_log = -float("inf")
        self.last_logged_phase = None
        self.last_logged_percent = 0.0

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
        percent = max(0.0, min(100.0, 100 * fraction))
        if change != self.last_message or now - self.last_report >= 0.5 or fraction >= 1:
            if not STORE.report(
                self.job_id, stage, percent, message, processed_seconds,
                generation=self.generation, claim_id=self.claim_id,
            ):
                raise StageInterrupted("Quyền xử lý của worker đã hết hạn.")
            self.last_message = change
            self.last_report = now
            if (
                stage != self.last_logged_phase or now - self.last_progress_log >= PROGRESS_LOG_SECONDS
                or percent == 100 and self.last_logged_percent < 100
            ):
                processed = f" · đã xử lý {processed_seconds:.1f} giây video" if processed_seconds is not None else ""
                LOGGER.info("Tác vụ %s · %s · %.1f%% tiến độ dự án%s · %s",
                            self.job_id, stage, percent, processed, redact(message))
                self.last_progress_log = now
                self.last_logged_phase = stage
                self.last_logged_percent = percent


def _execute_stage(job: dict, claim_id: str, stop) -> None:
    job_id, stage, generation = job["id"], job["stage"], job["generation"]
    started = time.monotonic()
    control = StageControl(job_id, stage, generation, claim_id, stop)
    LOGGER.info("Tác vụ %s bắt đầu công đoạn %s, lần %s.", job_id, stage, job["attempt"])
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
        options = job["options"]
        if stage in DEVICE_STAGES and options.get("device", "auto") == "auto":
            whisper_device = os.getenv("WHISPER_DEVICE", "auto") if stage != "separate" else "auto"
            if job.get("_auto_device") == "cpu" and whisper_device == "auto":
                options = {**options, "device": "cpu"}
                LOGGER.info("Tác vụ %s dùng CPU cho %s theo cấu hình và VRAM hiện khả dụng.", job_id, stage)
        result = execute(
            stage, ORIGINALS / job_id / job["source_name"], work, OUTPUT / job_id,
            options, job["metadata"], control.report, control.check,
        )
        control.check(force=True)
    except StageInterrupted as error:
        LOGGER.info("Tác vụ %s dừng công đoạn %s sau %.1f giây. %s",
                    job_id, stage, time.monotonic() - started, _error_text(error))
        if not stop.is_set():
            STORE.finish_stage(job_id, stage, generation, claim_id, state="queued", message=str(error))
        return
    except DB_ERRORS:
        raise
    except Exception as error:
        if stop.is_set():
            return
        detail = _error_text(error)
        LOGGER.exception("Tác vụ %s lỗi ở công đoạn %s sau %.1f giây. %s",
                         job_id, stage, time.monotonic() - started, detail)
        STORE.finish_stage(
            job_id, stage, generation, claim_id, state="failed", error=detail,
            message=f"Lỗi xử lý: {detail}",
        )
        return

    next_stage = None if result.state else following_stage(stage, job["options"])
    committed = STORE.finish_stage(
        job_id, stage, generation, claim_id, next_stage=next_stage, state=result.state,
        message=result.message, result=result.result, metadata=result.metadata,
        timeline=result.timeline, files=result.files,
    )
    if committed:
        LOGGER.info("Tác vụ %s đã lưu trạng thái công đoạn %s sau %.1f giây.",
                    job_id, stage, time.monotonic() - started)
    else:
        LOGGER.warning("Tác vụ %s đã mất quyền cập nhật công đoạn %s sau %.1f giây.",
                       job_id, stage, time.monotonic() - started)


def _execute_preview(item: dict, claim_id: str, stop) -> None:
    from .ai import VietnameseTTS
    from .pipeline import log_tts_metrics

    preview_id = item["id"]
    if not ID_PATTERN.fullmatch(preview_id):
        return
    started = time.monotonic()
    directory = WORK / "previews" / preview_id
    output, failure = directory / "preview.wav", directory / "error.json"

    def check():
        if stop.is_set():
            raise StageInterrupted("Đã nhận yêu cầu dừng worker.")

    def progress(message):
        check()
        detail = _error_text(RuntimeError(message))
        write_json(directory / "progress.json", {"message": detail})
        LOGGER.info("Tác vụ giọng đọc %s · %s", preview_id, detail)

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
                try:
                    tts.ensure_voice(item["voice"], progress=progress, check=check)
                    check()
                    if action == "install":
                        (directory / "installed").touch()
                    else:
                        progress("Đang tạo bản nghe thử giọng đọc.")
                        _synthesize_preview(tts, item, details, output, check)
                finally:
                    log_tts_metrics(tts)
                    tts.close()
        check()
        failure.unlink(missing_ok=True)
    except StageInterrupted:
        LOGGER.info("Tác vụ giọng đọc %s đã dừng sau %.1f giây.", preview_id, time.monotonic() - started)
        return
    except Exception as error:
        if stop.is_set():
            return
        detail = _error_text(error)
        LOGGER.exception("Tác vụ giọng đọc %s thất bại sau %.1f giây. %s",
                         preview_id, time.monotonic() - started, detail)
        if directory.is_dir():
            write_json(failure, {"error": detail})
        STORE.finish_preview(preview_id, claim_id, "failed", error=detail)
        return
    if STORE.finish_preview(preview_id, claim_id, "ready"):
        LOGGER.info("Tác vụ giọng đọc %s đã sẵn sàng sau %.1f giây.", preview_id, time.monotonic() - started)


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


class _TaskLogPipe:
    def __init__(self, connection):
        self.connection = connection

    def write(self, frame: str) -> int:
        try:
            self.connection.send_bytes(frame.encode("utf-8", errors="replace"))
        except OSError:
            pass  # The task also writes to its own rotating file.
        return len(frame)

    def flush(self) -> None:
        pass


def _relay_task_logs(connection) -> None:
    from .runtime_logs import service_logger, stream_process_log

    logger = service_logger("worker-task")
    with connection:
        while True:
            try:
                frame = connection.recv_bytes()
            except (EOFError, OSError):
                return
            stream_process_log([frame], logger)


def _child_main(kind: str, item: dict, claim_id: str, stop, log_pipe=None) -> None:
    from .runtime_logs import configure_log

    if item.get("_performance_mode"):
        os.environ["VIDEO_PERFORMANCE_MODE"] = item["_performance_mode"]
    if log_pipe is None:
        configure_log("worker-task")
    else:
        configure_log("worker-task", relay=True, stream=_TaskLogPipe(log_pipe))
    done = Event()
    watcher = Thread(target=_watch_parent, args=(done,), name="worker-parent", daemon=True)
    watcher.start()
    try:
        try:
            if kind == "preview":
                _execute_preview(item, claim_id, stop)
            else:
                _execute_stage(item, claim_id, stop)
        finally:
            done.set()
            STORE.close()
    except Exception:
        LOGGER.exception("Tiến trình phụ của tác vụ %s (%s) gặp lỗi.", item["id"], item.get("stage", kind))
        raise SystemExit(1) from None
    finally:
        if log_pipe is not None:
            log_pipe.close()


def prune_project_speech_cache(job_id: str, *, minimum_age: float = 86400) -> dict | None:
    """Sweep safe intermediates when the project has no active or queued stage."""
    from .pipeline import prune_unused_speech_cache

    if not ID_PATTERN.fullmatch(job_id):
        return None
    with STORE.connect() as connection, _named_lock(connection, "job", job_id) as acquired:
        if not acquired:
            return None
        job = STORE.get(job_id)
        if not job or job["state"] in {"running", "queued", "paused"}:
            return None
        return prune_unused_speech_cache(WORK / job_id, minimum_age=minimum_age)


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
    speech_age = _integer_env("VIDEO_SPEECH_CACHE_HOURS", 24, 1, 720) * 3600
    for path in WORK.iterdir():
        if not ID_PATTERN.fullmatch(path.name) or not path.is_dir() or path.is_symlink():
            continue
        if (path / "speech").is_dir():
            stats = prune_project_speech_cache(path.name, minimum_age=speech_age)
            if stats and stats["removed"]:
                LOGGER.info("Cache giọng đọc %s · đã dọn %s tệp trung gian, giải phóng %.2f MiB.",
                            path.name, stats["removed"], stats["bytes"] / 1024**2)
        cache = path / "cache"
        if not cache.is_dir() or cache.is_symlink():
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
    def __init__(self, *, stop=None, monitor=None, pool_slot=0):
        self.id = uuid4().hex
        self.hostname = socket.gethostname()
        self.stop = Event() if stop is None else stop
        self.monitor = ResourceMonitor() if monitor is None else monitor
        self.pool_slot = pool_slot
        marker = os.environ.get("VIDEO_WORKER_STOP_FILE")
        self.marker = Path(marker).expanduser().resolve() if marker else None
        self.context = multiprocessing.get_context("spawn")
        self.stage_timeout = _integer_env("VIDEO_WORKER_STAGE_TIMEOUT", 43200, 5, 604800)
        self.preview_timeout = _integer_env("VIDEO_WORKER_PREVIEW_TIMEOUT", 180, 5, 3600)
        self.voice_download_timeout = _integer_env("VIDEO_VOICE_DOWNLOAD_TIMEOUT", 1800, 60, 7200)
        self.stop_timeout = _integer_env("VIDEO_WORKER_STOP_TIMEOUT", 30, 1, 300)
        self.max_attempts = _integer_env("VIDEO_WORKER_MAX_ATTEMPTS", 3, 1, 10)
        self.next_metrics_log = 0.0
        self.preferred_job = None
        self.last_kind = None

    def request_stop(self, *_args):
        self.stop.set()

    def shutdown_requested(self) -> bool:
        if self.marker and self.marker.is_file():
            self.stop.set()
        return self.stop.is_set()

    def heartbeat(self, state, kind=None, item=None):
        resources = self.monitor.sample()
        STORE.heartbeat_worker(
            self.id, hostname=self.hostname, pid=os.getpid(), state=state,
            active_job_id=item["id"] if kind == "stage" else None,
            stage=item["stage"] if kind == "stage" else kind,
            resources={**resources, "pool_slot": self.pool_slot},
        )
        now = time.monotonic()
        if not self.pool_slot and state != "stopped" and now >= self.next_metrics_log:
            self.next_metrics_log = now + 30
            _log_resources(resources)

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
        else:
            committed = STORE.finish_stage(
                item["id"], item["stage"], item["generation"], claim_id, state=state, message=message,
                error=None if retry else message, retry_delay=delay,
            )
        if committed:
            level = logging.INFO if reason in {"shutdown", "locked"} else logging.WARNING if retry else logging.ERROR
            LOGGER.log(level, "Tác vụ %s · %s · lần %s · %s",
                       item["id"], item.get("stage", kind), attempt, message)

    def watch(self, connection, kind, item, claim_id):
        stop_child = self.context.Event()
        item = {**item, "_performance_mode": self.monitor.mode}
        if kind == "stage":
            item = {**item, "_auto_device": self.monitor.snapshot["auto_device"]}
        recv_logs = send_logs = relay = None
        if os.getenv("VIDEO_LOG_RELAY") == "1" and sys.stdout is not None:
            recv_logs, send_logs = self.context.Pipe(duplex=False)
        process = self.context.Process(target=_child_main, args=(kind, item, claim_id, stop_child, send_logs))
        try:
            process.start()
        except OSError:
            if recv_logs is not None:
                recv_logs.close()
            LOGGER.exception("Không khởi chạy được tiến trình của tác vụ %s.", item["id"])
            self.settle_exit(kind, item, claim_id, "crash")
            return
        finally:
            if send_logs is not None:
                send_logs.close()
        if recv_logs is not None:
            relay = Thread(target=_relay_task_logs, args=(recv_logs,), name="worker-log-relay", daemon=True)
            relay.start()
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
            if relay is not None:
                relay.join(timeout=2)
        if reason is not None or exit_code != 0:
            self.settle_exit(kind, item, claim_id, reason or "crash")

    def _poll(self):
        next_idle = 0.0
        delay = 0.25
        try:
            while not self.shutdown_requested():
                try:
                    now = time.monotonic()
                    if now >= next_idle:
                        self.heartbeat("idle")
                        next_idle = now + HEARTBEAT_SECONDS
                    slots = self.monitor.snapshot["server_slots"]
                    if self.pool_slot < slots and self._process_assignment(slots):
                        next_idle, delay = 0.0, 0.25
                        continue
                except DB_ERRORS as error:
                    LOGGER.warning("MySQL chưa sẵn sàng cho worker: %s", type(error).__name__)
                    delay = 2.0
                self.stop.wait(delay)
                delay = min(2.0, delay * 1.5)
        finally:
            try:
                self.heartbeat("stopped")
            except DB_ERRORS:
                pass

    def _process_assignment(self, slots: int) -> bool:
        with _resource_slot(slots) as connection:
            assignment = self.claim() if connection is not None else None
            if assignment is None:
                return False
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
            return True

    def _run_additional_slot(self):
        try:
            self._poll()
        except Exception:
            LOGGER.exception("Luồng xử lý phụ %s dừng đột ngột.", self.pool_slot + 1)

    def run(self):
        from .database_status import check_database

        ensure_storage()
        database = check_database(STORE, initialize=False)
        if database["status"] != "ready":
            raise RuntimeError(f"{database['message']} {database.get('hint', '')}".strip())
        maintainer = Thread(target=_maintenance, args=(self.stop,), name="worker-maintenance", daemon=True)
        slots = _slot_limit(self.monitor.mode)
        threads = []
        LOGGER.info("Worker %s đã khởi động với chế độ %s, giới hạn cấu hình %s tác vụ.",
                    self.id, self.monitor.mode, slots)
        try:
            maintainer.start()
            for index in range(1, slots):
                worker = Worker(stop=self.stop, monitor=self.monitor, pool_slot=index)
                thread = Thread(target=worker._run_additional_slot, name=f"worker-slot-{index}")
                thread.start()
                threads.append(thread)
            self._poll()
        finally:
            self.stop.set()
            for thread in threads:
                thread.join()
            if maintainer.ident is not None:
                maintainer.join(timeout=2)
            LOGGER.info("Worker %s đã dừng.", self.id)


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
    except Exception:
        LOGGER.exception("Worker không thể tiếp tục hoạt động.")
        raise SystemExit(1) from None
    finally:
        STORE.close()


if __name__ == "__main__":
    main()
