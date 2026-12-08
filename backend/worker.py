"""Independent MySQL-backed video worker with isolated stage processes."""

from __future__ import annotations

from time import monotonic as _monotonic

_IMPORT_STARTED = _monotonic()

from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
import faulthandler
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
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
from .system import (
    CREATE_NO_WINDOW, DATA, MODELS, ORIGINALS, OUTPUT, ROOT, WORK, ensure_storage,
    prepare_child_python, resource_status, stop_subprocess,
)
from .tts_worker import InferenceResources


LOGGER = logging.getLogger(__name__)
STORE = Store()
DB_ERRORS = (pymysql.MySQLError, SQLAlchemyError)
LEASE_SECONDS = 120
HEARTBEAT_SECONDS = 10
CONTROL_POLL_SECONDS = 1
CONTROL_STOP_GRACE_SECONDS = 3
TASK_MESSAGE_BYTES = 4096
PROGRESS_LOG_SECONDS = 5
GIB = 1024**3
PERFORMANCE_SLOTS = {"economy": 1, "balanced": 2, "high": 4}
DEVICE_STAGES = {"separate", "transcribe", "diarize"}
HEAVY_STAGES = DEVICE_STAGES | {"translate", "synthesize"}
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
                if os.name == "nt":
                    try:
                        paging = psutil.swap_memory()
                        resources["pagefile"] = {"total_bytes": paging.total, "used_bytes": paging.used}
                    except (OSError, psutil.Error):
                        pass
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
    paging = resources.get("pagefile")
    pagefile = (f" · Pagefile {_format_metric(paging['used_bytes'], GIB, ' GiB')} / "
                f"{_format_metric(paging['total_bytes'], GIB, ' GiB')}") if paging else ""
    LOGGER.info("Hiệu suất %s · tối đa %s tác vụ đồng thời theo tài nguyên · tự động chọn %s · "
                "CPU %s · RAM %s / %s%s · GPU %s · chờ %s video, %s yêu cầu giọng đọc.",
                resources["performance_mode"], resources["server_slots"], resources["auto_device"].upper(),
                _format_metric(cpu.get("usage_percent"), unit="%"),
                _format_metric(memory.get("used_bytes"), GIB, " GiB"),
                _format_metric(memory.get("total_bytes"), GIB, " GiB"), pagefile, cards or "chưa phát hiện",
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
    _stop_observed_children(reversed(children))


def _stop_observed_children(children) -> None:
    for child in children:
        try:
            child.kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass


def _observe_children(process: subprocess.Popen, observed: set[psutil.Process]) -> None:
    try:
        subject = psutil.Process(process.pid)
        if subject.ppid() != os.getpid() or process.poll() is not None:
            return
        observed.intersection_update(child for child in observed if child.is_running())
        observed.update(subject.children(recursive=True))
    except psutil.Error:
        pass


def _watch_child_control(reader_fd: int, stop: Event, done: Event, parent: psutil.Process) -> None:
    # Wait on the raw file descriptor so forced interpreter shutdown never
    # tries to flush a Python buffered reader locked by this daemon thread.
    try:
        os.read(reader_fd, 1)
    except OSError:
        pass
    stop.set()
    while not done.is_set():
        try:
            alive = parent.is_running() and parent.status() != psutil.STATUS_ZOMBIE
        except psutil.NoSuchProcess:
            alive = False
        except psutil.AccessDenied:
            alive = True
        if not alive:
            _kill_descendants(os.getpid())
            os._exit(1)
        done.wait(0.25)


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


def _record_tts_profile(tts, before: dict, profile: dict) -> None:
    after = tts.performance()
    for key in ("model_loads", "model_cache_hits", "model_load_seconds", "generation_seconds", "audio_seconds"):
        profile[key] = after[key] - before[key]
    profile.update(model=after["model"], device=after["device"], resident_models=after["resident_models"])
    phases = after.get("last_phase_seconds")
    if phases and phases != before.get("last_phase_seconds"):
        profile["adapter_phases"] = phases


@contextmanager
def _preview_phase(preview_id: str, profile: dict, key: str, operation: str):
    started = time.perf_counter()
    LOGGER.info("TTS %s · bắt đầu %s.", preview_id, operation)
    try:
        yield
    finally:
        elapsed = time.perf_counter() - started
        profile[key] = elapsed
        LOGGER.info("TTS %s · thời gian %s %.3f giây.", preview_id, operation, elapsed)


@contextmanager
def _preview_stack_watchdog(preview_id: str):
    seconds = _integer_env("VIDEO_TTS_TRACE_AFTER_SECONDS", 30, 0, 3600)
    armed = False
    if seconds and sys.stderr is not None:
        LOGGER.debug("TTS %s · ghi stack trace nếu chạy quá %s giây.", preview_id, seconds)
        try:
            faulthandler.dump_traceback_later(seconds, file=sys.stderr)
        except (OSError, RuntimeError, ValueError):
            LOGGER.warning("Không bật được chẩn đoán ngăn xếp TTS %s.", preview_id, exc_info=True)
        else:
            armed = True
    try:
        yield
    finally:
        if armed:
            faulthandler.cancel_dump_traceback_later()


def _execute_preview(item: dict, claim_id: str, stop, *, resident_tts=None, profile=None) -> None:
    from .ai import VietnameseTTS
    from .pipeline import log_tts_metrics
    from .voice_preview import playable_audio, preview_details, synthesize_preview

    preview_id = item["id"]
    if not ID_PATTERN.fullmatch(preview_id):
        return
    started = time.perf_counter()
    profile = {} if profile is None else profile
    directory = WORK / "previews" / preview_id
    output, failure = directory / "preview.wav", directory / "error.json"

    def check(*, verify_claim=False):
        if stop.is_set():
            raise StageInterrupted("Đã nhận yêu cầu dừng worker.")
        if verify_claim and not STORE.preview_claim_active(preview_id, claim_id):
            raise StageInterrupted("Yêu cầu nghe thử đã dừng hoặc hết hạn.")

    def progress(message):
        check()
        detail = _error_text(RuntimeError(message))
        write_json(directory / "progress.json", {"message": detail})
        LOGGER.info("Tác vụ giọng đọc %s · %s", preview_id, detail)

    try:
        check(verify_claim=True)
        marker = directory / "owner"
        if not marker.is_file() or marker.read_text(encoding="ascii").strip() != str(item["owner_id"]):
            raise RuntimeError("Phiên nghe thử đã hết hạn.")
        details = preview_details(directory)
        action = details.get("action", "preview")
        if action == "install" or not playable_audio(output):
            LOGGER.info("Bắt đầu tác vụ giọng đọc %s (%s).", preview_id, action)
            temporary = _preview_task_folder(preview_id, claim_id)
            temporary.mkdir(exist_ok=True)
            pending_audio = temporary / "preview.wav"
            if action == "regenerate":
                before = resident_tts.performance() if resident_tts is not None else None
                try:
                    with _preview_phase(preview_id, profile, "synthesis_total", "tạo lại câu thoại"):
                        _regenerate_preview(item, details, pending_audio, check, progress, tts=resident_tts)
                finally:
                    if before is not None:
                        _record_tts_profile(resident_tts, before, profile)
            else:
                tts = resident_tts if resident_tts is not None else VietnameseTTS()
                before = tts.performance()
                try:
                    with _preview_phase(preview_id, profile, "model_check", "kiểm tra mô hình và giọng cục bộ"):
                        tts.ensure_voice(item["voice"], progress=progress, check=check)
                    check()
                    if action == "install":
                        (directory / "installed").touch()
                    else:
                        progress("Đang tạo bản nghe thử giọng đọc.")
                        with _preview_phase(preview_id, profile, "synthesis_total", "tổng hợp WAV nghe thử"):
                            cache_hit = synthesize_preview(tts, item, details, pending_audio, check)
                        profile["disk_cache"] = cache_hit
                        if cache_hit:
                            (directory / "cache-hit").touch()
                            progress("Đã dùng lại âm thanh nghe thử từ cache.")
                finally:
                    _record_tts_profile(tts, before, profile)
                    if resident_tts is None:
                        log_tts_metrics(tts)
                        tts.close()
            if action != "install":
                with _preview_phase(preview_id, profile, "publish_wav", "kiểm tra và công bố WAV"):
                    if not playable_audio(pending_audio):
                        raise RuntimeError("Tệp nghe thử rỗng hoặc hỏng. Hãy thử lại hoặc chọn giọng khác.")
                    check(verify_claim=True)
                    pending_audio.replace(output)
        check(verify_claim=True)
        failure.unlink(missing_ok=True)
    except StageInterrupted:
        LOGGER.info("Tác vụ giọng đọc %s đã dừng sau %.1f giây.", preview_id, time.perf_counter() - started)
        return
    except Exception as error:
        if stop.is_set():
            return
        detail = _error_text(error)
        LOGGER.exception("Tác vụ giọng đọc %s thất bại sau %.1f giây. %s",
                         preview_id, time.perf_counter() - started, detail)
        if directory.is_dir():
            write_json(failure, {"error": detail})
        with _preview_phase(preview_id, profile, "database_finish", "ghi lỗi vào MySQL"):
            STORE.finish_preview(preview_id, claim_id, "failed", error=detail)
        return
    with _preview_phase(preview_id, profile, "database_finish", "cập nhật kết quả MySQL"):
        committed = STORE.finish_preview(preview_id, claim_id, "ready")
    if committed:
        LOGGER.info("Tác vụ giọng đọc %s đã sẵn sàng sau %.1f giây.", preview_id, time.perf_counter() - started)


def _preview_task_folder(preview_id: str, claim_id: str) -> Path:
    return WORK / "previews" / preview_id / f".worker-{claim_id}"


def _cleanup_preview_task(preview_id: str, claim_id: str, *, cancelled: bool) -> None:
    if not ID_PATTERN.fullmatch(preview_id) or not ID_PATTERN.fullmatch(claim_id):
        return
    temporary = _preview_task_folder(preview_id, claim_id)
    shutil.rmtree(temporary, ignore_errors=True)
    if cancelled:
        for filename in ("preview.wav", "preview-source.wav", "preview.tmp.wav", "installed", "error.json", "cache-hit"):
            try:
                (temporary.parent / filename).unlink(missing_ok=True)
            except OSError:
                LOGGER.warning("Chưa dọn được tệp tạm nghe thử %s của tác vụ %s.", filename, preview_id)


def _regenerate_preview(item, details, output, check, progress, *, tts=None):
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
        # Keep the named project lock, but end the transaction opened by the reads.
        connection.commit()
        if timeline is None:
            timeline = json.loads((work / "timeline.json").read_text(encoding="utf-8"))
        files = JobFiles(ORIGINALS / job_id / job["source_name"], work, OUTPUT / job_id,
                         job["options"], job["metadata"])
        remake_segment_voice(files, timeline, str(details["segment_id"]), output, check, progress=progress, tts=tts)


def _relay_task_logs(stream) -> None:
    from .runtime_logs import service_logger, stream_process_log

    try:
        stream_process_log(stream, service_logger("worker-task"))
    except (OSError, ValueError):
        pass  # The task also writes to its own rotating file.


def _read_task_request() -> tuple[dict, psutil.Process]:
    line = sys.stdin.buffer.readline(TASK_MESSAGE_BYTES + 1)
    if len(line) > TASK_MESSAGE_BYTES or not line.endswith(b"\n"):
        raise ValueError("Yêu cầu khởi chạy tác vụ không hợp lệ.")
    request = json.loads(line)
    if request["kind"] not in {"preview", "stage"} or not all(
        isinstance(request[key], str) and ID_PATTERN.fullmatch(request[key]) for key in ("id", "claim_id")
    ):
        raise ValueError("Định danh tác vụ không hợp lệ.")
    return request, _verify_parent(request)


def _verify_parent(request: dict) -> psutil.Process:
    if request["parent_pid"] != os.getppid():
        raise ValueError("Tiến trình giám sát tác vụ không hợp lệ.")
    parent = psutil.Process(request["parent_pid"])
    if parent.create_time() != request["parent_created"]:
        raise ValueError("Tiến trình giám sát tác vụ đã thay đổi.")
    return parent


def _resident_preview(request: dict, stop: Event, tts) -> dict:
    preview_id, claim_id = request["id"], request["claim_id"]
    if not all(isinstance(value, str) and ID_PATTERN.fullmatch(value) for value in (preview_id, claim_id)):
        raise ValueError("Định danh nghe thử không hợp lệ.")
    started = time.perf_counter()
    profile = {}
    with _preview_stack_watchdog(preview_id):
        with _preview_phase(preview_id, profile, "store_fetch", "đọc tác vụ từ MySQL"):
            item = STORE.get_preview(preview_id)
        if item and item["state"] == "running" and item["claim_id"] == claim_id:
            _execute_preview(item, claim_id, stop, resident_tts=tts, profile=profile)
    profile["child_wall_seconds"] = time.perf_counter() - started
    try:
        profile["rss_bytes"] = psutil.Process().memory_info().rss
    except (OSError, psutil.Error):
        pass
    return profile


def _tts_main() -> None:
    from .tts_worker import serve

    os.environ.setdefault("VIDEO_TTS_DIAGNOSTICS", "1")
    try:
        serve(verify_parent=_verify_parent, execute=_resident_preview, kill_descendants=_kill_descendants,
              import_seconds=time.monotonic() - _IMPORT_STARTED)
    except (EOFError, StopIteration):
        return
    except Exception:
        LOGGER.exception("Tiến trình TTS nghe thử đã dừng do lỗi.")
        raise SystemExit(1) from None
    finally:
        STORE.close()


def _task_main() -> None:
    from .runtime_logs import configure_log

    configure_log("worker-task")
    stop, done = Event(), Event()
    request = None
    try:
        request, parent = _read_task_request()
        os.environ["VIDEO_PERFORMANCE_MODE"] = request["performance_mode"]
        Thread(target=_watch_child_control, args=(sys.stdin.fileno(), stop, done, parent),
               name="worker-control", daemon=True).start()
        item_id = request["id"]
        claim_id = request["claim_id"]
        if request["kind"] == "preview":
            os.environ.setdefault("VIDEO_TTS_DIAGNOSTICS", "1")
            with _preview_stack_watchdog(item_id):
                item = STORE.get_preview(item_id)
                if item and item["state"] == "running" and item["claim_id"] == claim_id:
                    _execute_preview(item, claim_id, stop)
        else:
            stage, generation = request["stage"], request["generation"]
            if STORE.heartbeat_stage(item_id, stage, generation, claim_id, lease_seconds=LEASE_SECONDS):
                item = STORE.get(item_id)
                if item and item["state"] == "running" and item["stage"] == stage:
                    item.update(generation=generation, attempt=request["attempt"], _auto_device=request["auto_device"])
                    _execute_stage(item, claim_id, stop)
    except Exception:
        LOGGER.exception("Tiến trình phụ của tác vụ %s gặp lỗi.", request["id"] if request else "chưa xác định")
        raise SystemExit(1) from None
    finally:
        done.set()
        STORE.close()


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
    from .voice_preview import prune_preview_cache

    prune_preview_cache()
    now = time.time()
    previews = WORK / "previews"
    preview_age = _integer_env("VIDEO_PREVIEW_TTL_MINUTES", 60, 5, 1440) * 60
    preview_cutoff = datetime.fromtimestamp(now - preview_age, timezone.utc)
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
                if acquired and (STORE.delete_preview(path.name, expire_before=preview_cutoff)
                                 or STORE.get_preview_state(path.name) is None):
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
    def __init__(self, *, stop=None, monitor=None, inference=None, pool_slot=0):
        self.id = uuid4().hex
        self.hostname = socket.gethostname()
        self.stop = Event() if stop is None else stop
        self.monitor = ResourceMonitor() if monitor is None else monitor
        self.pool_slot = pool_slot
        marker = os.environ.get("VIDEO_WORKER_STOP_FILE")
        self.marker = Path(marker).expanduser().resolve() if marker else None
        self.created = psutil.Process().create_time()
        self.inference = inference if inference is not None else InferenceResources(
            self.created, self.monitor.mode, _integer_env("VIDEO_TTS_IDLE_SECONDS", 180, 5, 3_600),
        )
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
        retry = reason in {"shutdown", "control"} or attempt < self.max_attempts
        if kind == "preview" and reason == "timeout":
            retry = False
        messages = {
            "shutdown": "Đã lưu tiến độ để tiếp tục sau khi worker khởi động lại.",
            "control": "Đã dừng công đoạn theo yêu cầu tạm dừng hoặc hủy.",
            "timeout": "Công đoạn vượt quá thời gian xử lý được cấu hình.",
            "crash": "Tiến trình xử lý đóng đột ngột.",
            "locked": "Công đoạn đang chờ tài nguyên được giải phóng.",
        }
        message = messages[reason]
        delay = min(60, 2 ** min(attempt, 6)) if retry and reason not in {"shutdown", "control"} else 0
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
            level = logging.INFO if reason in {"shutdown", "control", "locked"} else logging.WARNING if retry else logging.ERROR
            LOGGER.log(level, "Tác vụ %s · %s · lần %s · %s",
                       item["id"], item.get("stage", kind), attempt, message)

    def _control_reason(self, kind, item, claim_id):
        if kind == "preview":
            preview = STORE.get_preview_state(item["id"])
            if preview and preview["state"] == "cancelled":
                return "cancelled"
            if preview and preview["state"] in {"ready", "failed"}:
                return "finished"
            if not preview or preview["state"] != "running" or preview["claim_id"] != claim_id or not preview["leased"]:
                return "claim_lost"
            return None
        job = STORE.get(item["id"])
        if not job or job["state"] != "running" or job["stage"] != item["stage"]:
            return "finished"
        return "control" if job.get("control") else None

    def _monitor_child(self, process, interrupt, observed, connection, kind, item, claim_id, *, completion=None):
        from .voice_preview import preview_details

        start = time.monotonic()
        last_renewed = start
        next_heartbeat = start
        next_control = start
        stopping_at = None
        reason = None
        limit = self.preview_timeout if kind == "preview" else self.stage_timeout
        if kind == "preview":
            try:
                if preview_details(WORK / "previews" / item["id"]).get("download"):
                    limit = max(limit, self.voice_download_timeout)
            except (OSError, ValueError):
                pass
        while process.poll() is None and (completion is None or not completion.is_done()):
            now = time.monotonic()
            poll_control = now >= next_control
            if poll_control:
                next_control = now + CONTROL_POLL_SECONDS
                _observe_children(process, observed)
            if reason is None:
                if self.shutdown_requested():
                    reason = "shutdown"
                elif now - start >= limit:
                    reason = "timeout"
                elif poll_control:
                    try:
                        reason = self._control_reason(kind, item, claim_id)
                    except DB_ERRORS:
                        pass

                if reason is None and now >= next_heartbeat:
                    next_heartbeat = now + HEARTBEAT_SECONDS
                    try:
                        # Keep the MySQL session holding execution locks alive.
                        connection.execute("SELECT 1").fetchone()
                        connection.commit()
                        if self.renew_claim(kind, item, claim_id):
                            last_renewed = now
                            self.heartbeat("running", kind, item)
                        else:
                            reason = self._control_reason(kind, item, claim_id) or "claim_lost"
                    except DB_ERRORS:
                        if now - last_renewed >= LEASE_SECONDS - HEARTBEAT_SECONDS:
                            reason = "claim_lost"

                if reason is not None:
                    try:
                        interrupt()
                    except OSError:
                        LOGGER.debug("Không gửi được tín hiệu dừng tác vụ %s.", item["id"], exc_info=True)
                    grace = (self.stop_timeout if reason == "shutdown" else
                             min(self.stop_timeout, CONTROL_STOP_GRACE_SECONDS))
                    stopping_at = now + grace

            if stopping_at is not None and now >= stopping_at:
                break
            if completion is not None:
                completion.finished.wait(0.1)
            else:
                try:
                    process.wait(timeout=0.2)
                except subprocess.TimeoutExpired:
                    pass
        return reason

    def watch(self, connection, kind, item, claim_id):
        request = {
            "kind": kind, "id": item["id"], "claim_id": claim_id, "parent_pid": os.getpid(),
            "parent_created": self.created, "performance_mode": self.monitor.mode,
        }
        if kind == "stage":
            request.update(stage=item["stage"], generation=item["generation"], attempt=item["attempt"],
                           auto_device=self.monitor.snapshot["auto_device"])
        payload = json.dumps(request, separators=(",", ":")).encode("utf-8") + b"\n"
        if len(payload) > TASK_MESSAGE_BYTES:
            raise ValueError("Thông tin khởi chạy tác vụ vượt giới hạn của worker.")
        command, environment = prepare_child_python([sys.executable, "-u", "-m", "backend.worker", "--task"])
        with ExitStack() as handles:
            try:
                process = subprocess.Popen(
                    command, cwd=ROOT, env=environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT, creationflags=CREATE_NO_WINDOW, bufsize=0,
                )
            except OSError:
                LOGGER.exception("Không khởi chạy được tiến trình của tác vụ %s.", item["id"])
                self.settle_exit(kind, item, claim_id, "crash")
                return
            writer = handles.enter_context(process.stdin)
            stream = handles.enter_context(process.stdout)
            relay = Thread(target=_relay_task_logs, args=(stream,), name="worker-log-relay", daemon=True)
            started = time.monotonic()
            observed = set()
            try:
                relay.start()
                LOGGER.debug("Đã khởi chạy tiến trình %s cho tác vụ %s.", process.pid, item["id"])
                try:
                    if writer.write(payload) != len(payload):
                        raise OSError("Chưa gửi đầy đủ thông tin khởi chạy tiến trình.")
                except OSError:
                    LOGGER.exception("Không gửi được thông tin cho tiến trình của tác vụ %s.", item["id"])
                    reason = "crash"
                else:
                    reason = self._monitor_child(process, writer.close, observed, connection, kind, item, claim_id)
            finally:
                try:
                    writer.close()
                except OSError:
                    pass
                if process.poll() is None:
                    LOGGER.warning("Buộc dừng tiến trình %s của tác vụ %s.", process.pid, item["id"])
                    try:
                        stop_subprocess(process)
                    except (OSError, subprocess.TimeoutExpired):
                        LOGGER.exception("Không thể xác nhận tiến trình %s của tác vụ %s đã dừng.",
                                         process.pid, item["id"])
                _stop_observed_children(observed)
                exit_code = process.poll()
                if relay.ident is not None:
                    relay.join(timeout=2)
        if exit_code is None:
            return  # Keep the execution lease from being reassigned immediately.
        if kind == "preview":
            cancelled = reason == "cancelled"
            state = None
            try:
                state = STORE.get_preview_state(item["id"])
                cancelled = cancelled or (state is not None and state["state"] == "cancelled")
            except DB_ERRORS:
                pass
            _cleanup_preview_task(item["id"], claim_id, cancelled=cancelled)
            if cancelled:
                LOGGER.info("Đã hủy tác vụ nghe thử %s và thu hồi tiến trình %s sau %.2f giây.",
                            item["id"], process.pid, time.monotonic() - started)
                return
            if reason is None and state and state["state"] == "running" and state["claim_id"] == claim_id:
                reason = "crash"
        elif reason is None and exit_code == 0:
            job = STORE.get(item["id"])
            if job and job["state"] == "running" and job["stage"] == item["stage"]:
                reason = "control" if job.get("control") else "crash"
        if reason in {"cancelled", "claim_lost", "finished"}:
            return
        if reason is not None or exit_code != 0:
            self.settle_exit(kind, item, claim_id, reason or "crash")

    def _restore_preview_cache(self, item, claim_id) -> bool:
        from .ai import AIError
        from .voice_preview import preview_details, reuse_cached_preview

        preview_id = item["id"]
        if not ID_PATTERN.fullmatch(preview_id):
            return False
        temporary = _preview_task_folder(preview_id, claim_id)
        directory = temporary.parent
        marker = directory / "owner"

        def check():
            if self.shutdown_requested() or not STORE.preview_claim_active(preview_id, claim_id):
                raise StageInterrupted("Yêu cầu nghe thử đã dừng hoặc hết hạn.")

        cancelled = False
        try:
            if not marker.is_file() or marker.read_text(encoding="ascii").strip() != str(item["owner_id"]):
                return False
            details = preview_details(directory)
            if details.get("action", "preview") != "preview":
                return False
            temporary.mkdir(exist_ok=True)
            pending = temporary / "preview.wav"
            if not reuse_cached_preview(item, details, pending, check):
                return False
            check()
            pending.replace(directory / "preview.wav")
            (directory / "cache-hit").touch()
            (directory / "error.json").unlink(missing_ok=True)
            if STORE.finish_preview(preview_id, claim_id, "ready"):
                LOGGER.info("Đã dùng lại âm thanh nghe thử %s từ cache.", preview_id)
            else:
                state = STORE.get_preview_state(preview_id)
                cancelled = bool(state and state["state"] == "cancelled")
            return True
        except StageInterrupted:
            if self.shutdown_requested():
                self.settle_exit("preview", item, claim_id, "shutdown")
            else:
                state = STORE.get_preview_state(preview_id)
                cancelled = bool(state and state["state"] == "cancelled")
            return True
        except (AIError, OSError, ValueError):
            return False  # The isolated task can proceed normally if cache data is inaccessible.
        finally:
            _cleanup_preview_task(preview_id, claim_id, cancelled=cancelled)

    def _watch_resident(self, connection, item, claim_id, resource_wait):
        preview = self.inference.preview
        started = time.monotonic()
        observed = set()
        cold = False
        reason = None
        try:
            cold = preview.submit(item["id"], claim_id)
            process = preview.process
            LOGGER.info("TTS %s · đã gửi đến tiến trình %s (%s).", item["id"], process.pid,
                        "mới" if cold else "đang thường trú")
            reason = self._monitor_child(
                process, lambda: preview.cancel(claim_id), observed, connection, "preview", item, claim_id,
                completion=preview,
            )
        except (OSError, ValueError):
            LOGGER.exception("Không gửi được tác vụ %s tới tiến trình TTS nghe thử.", item["id"])
            reason = "crash"
        finally:
            if not preview.finished.is_set() and preview.process is not None:
                if preview.process.poll() is None:
                    LOGGER.warning("Buộc dừng tiến trình TTS nghe thử %s (%s).", preview.process.pid, reason or "IPC")
                try:
                    preview.close(force=True)
                except (OSError, subprocess.TimeoutExpired):
                    LOGGER.exception("Không thể xác nhận tiến trình TTS nghe thử đã dừng.")
                _stop_observed_children(observed)

        state = STORE.get_preview_state(item["id"])
        cancelled = bool(state and state["state"] == "cancelled")
        _cleanup_preview_task(item["id"], claim_id, cancelled=cancelled)
        if cancelled:
            LOGGER.info("Đã hủy tác vụ nghe thử %s (%s).", item["id"],
                        "giữ tiến trình TTS" if preview.finished.is_set() else "đã dừng tiến trình")
        elif state and state["state"] == "running" and state["claim_id"] == claim_id:
            self.settle_exit("preview", item, claim_id, reason if reason in {"shutdown", "timeout"} else "crash")
            state = STORE.get_preview_state(item["id"])
        try:
            queued = datetime.fromisoformat(item["created_at"])
            claimed = datetime.fromisoformat(item["updated_at"])
            queue_wait = max(0.0, (claimed - queued).total_seconds())
        except (KeyError, TypeError, ValueError):
            queue_wait = None
        profile = {
            **(preview.boot_profile if cold else {}), **(preview.result or {}), "cold": cold,
            "queue_wait": queue_wait, "resource_wait": resource_wait, "wall_seconds": time.monotonic() - started,
            "state": state["state"] if state else None,
        }
        LOGGER.info("Hồ sơ TTS %s: %s", item["id"], json.dumps(profile, ensure_ascii=False, separators=(",", ":")))

    def _reserve_inference(self, connection, kind, item, claim_id, resource):
        next_renew = time.monotonic() + HEARTBEAT_SECONDS
        if resource == "preview":
            self.inference.set_preview_waiting(True)
        try:
            while not self.inference.reserve(resource):
                if self.shutdown_requested():
                    self.settle_exit(kind, item, claim_id, "shutdown")
                    return False
                if reason := self._control_reason(kind, item, claim_id):
                    if reason == "control":
                        self.settle_exit(kind, item, claim_id, reason)
                    return False
                if time.monotonic() >= next_renew:
                    connection.execute("SELECT 1").fetchone()
                    connection.commit()
                    if not self.renew_claim(kind, item, claim_id):
                        return False
                    self.heartbeat("running", kind, item)
                    next_renew = time.monotonic() + HEARTBEAT_SECONDS
                self.stop.wait(0.5)
            return True
        finally:
            if resource == "preview":
                self.inference.set_preview_waiting(False)

    def _run_assignment(self, connection, kind, item, claim_id):
        from .voice_preview import preview_details

        if kind == "preview":
            LOGGER.info("Worker nhận tác vụ giọng đọc %s · lần %s.", item["id"], item["attempt"])
            if self._restore_preview_cache(item, claim_id):
                return
            try:
                action = preview_details(WORK / "previews" / item["id"]).get("action", "preview")
            except (OSError, ValueError):
                action = None
            resource = "preview" if action in {"preview", "regenerate"} else "speech"
        elif item["stage"] in HEAVY_STAGES and not (
            item["stage"] == "separate" and item["options"].get("separation") in {"none", "tracks"}
        ):
            resource = "speech" if item["stage"] == "synthesize" else "stage"
        else:
            self.watch(connection, kind, item, claim_id)
            return

        waiting_since = time.monotonic()
        if self._reserve_inference(connection, kind, item, claim_id, resource):
            try:
                if resource == "preview":
                    self._watch_resident(connection, item, claim_id, time.monotonic() - waiting_since)
                else:
                    self.watch(connection, kind, item, claim_id)
            finally:
                self.inference.release(resource)

    def _poll(self):
        next_idle = 0.0
        delay = 0.25
        try:
            while not self.shutdown_requested():
                try:
                    now = time.monotonic()
                    if not self.pool_slot:
                        self.inference.reclaim_idle()
                    if now >= next_idle:
                        self.heartbeat("idle")
                        if not self.pool_slot and self.inference.preview.process is not None:
                            self.inference.reclaim_idle(_memory_budget(psutil.virtual_memory().available))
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
                    self._run_assignment(connection, kind, item, claim_id)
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
                worker = Worker(stop=self.stop, monitor=self.monitor, inference=self.inference, pool_slot=index)
                thread = Thread(target=worker._run_additional_slot, name=f"worker-slot-{index}")
                thread.start()
                threads.append(thread)
            self._poll()
        finally:
            self.stop.set()
            for thread in threads:
                thread.join()
            self.inference.close()
            if maintainer.ident is not None:
                maintainer.join(timeout=2)
            LOGGER.info("Worker %s đã dừng.", self.id)


def main():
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
    if sys.argv[1:] == ["--task"]:
        _task_main()
    elif sys.argv[1:] == ["--tts"]:
        _tts_main()
    else:
        main()
