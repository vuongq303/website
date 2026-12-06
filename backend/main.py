"""Loopback-only application entry point."""

import json
import logging
import math
import mimetypes
import os
import re
import shutil
import tempfile
import threading
import time
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from .store import Store, timestamp
from .system import CORE_PROCESSING, DATA, FFMPEG, FFPROBE, ROOT, check_storage, gpu_status, health, processing_packages

LOGGER = logging.getLogger(__name__)
DIST = ROOT / "frontend" / "dist"
MEDIA_ROOT = DATA / "jobs"
STORE = Store(DATA / "jobs.sqlite3")
EXTENSIONS = {".mp4", ".mkv", ".avi", ".mov", ".webm"}
STEM_FILES = {key: f"{key}.wav" for key in ("dialogue", "music", "effects", "translated", "mixed")}
SUBTITLE_FILES = {key: f"subtitles.{key}" for key in ("srt", "vtt", "ass")}
WAKE = threading.Event()
STOP = threading.Event()
MUTATION = threading.Lock()
GPU_WORK = threading.Lock()


class JobInterrupted(RuntimeError):
    pass


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Levels(StrictModel):
    dialogue: float = Field(0, ge=0, le=150)
    music: float = Field(100, ge=0, le=150)
    effects: float = Field(100, ge=0, le=150)
    translated: float = Field(100, ge=0, le=150)


class RenderOptions(StrictModel):
    format: Literal["mp4", "mkv"] = "mp4"
    subtitle_mode: Literal["none", "sidecar", "soft", "burn"] = "sidecar"
    keep_original: bool = False
    levels: Levels = Field(default_factory=Levels)
    voice: str | None = Field(None, max_length=120)


class StartOptions(RenderOptions):
    language: str = Field("auto", pattern=r"^(auto|[a-z]{2,3})$")
    audio_stream: int | None = Field(None, ge=0)
    dialogue_stream: int | None = Field(None, ge=0)
    music_stream: int | None = Field(None, ge=0)
    effects_stream: int | None = Field(None, ge=0)
    review: bool = True
    device: Literal["auto", "cpu", "cuda"] = "auto"
    separation: Literal["auto", "bandit", "tracks", "none"] = "auto"
    diarize: bool = False


class TimelineEdit(StrictModel):
    segments: list[dict] = Field(max_length=100_000)
    speakers: list[dict] | None = Field(None, max_length=5_000)


class VoicePreview(StrictModel):
    voice: str = Field(min_length=1, max_length=120)
    text: str = Field(min_length=1, max_length=500)
    rate: float = Field(1, ge=0.5, le=2)
    pitch: float = Field(0, ge=-12, le=12)


@contextmanager
def worker_lock():
    """Ensure recovery and processing have a single owner even across processes."""
    with (DATA / "worker.lock").open("a+b") as lock:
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
        except OSError as exc:
            raise RuntimeError(f"Một máy chủ khác đang sử dụng thư mục {DATA}.") from exc
        yield


def run_job(job):
    from .pipeline import run

    job_id = job["id"]
    job_dir = MEDIA_ROOT / job_id
    source = job_dir / job["source_name"]
    last_change = None
    last_update = 0.0
    last_check = 0.0

    def check(force=False):
        nonlocal last_check
        if STOP.is_set():
            raise JobInterrupted("Đang dừng máy chủ.")
        now = time.monotonic()
        if force or now - last_check > 0.2:
            last_check = now
            current = STORE.get(job_id)
            if current is None or current["control"]:
                raise JobInterrupted("Đã nhận yêu cầu dừng xử lý.")

    def report(stage, fraction, message, processed_seconds=None):
        nonlocal last_change, last_update
        check()
        now = time.monotonic()
        change = (stage, message)
        if change != last_change or now - last_update >= 0.5 or fraction >= 1:
            STORE.report(job_id, stage, max(0.0, min(100.0, 100 * fraction)), message, processed_seconds)
            last_change, last_update = change, now

    check_storage(source, job["metadata"]["duration"])
    with GPU_WORK:
        check(force=True)
        result = run(job_dir, source, job["options"], report, check)
        check(force=True)
    state = result.pop("state")
    if state not in {"review", "completed"}:
        raise RuntimeError(f"Trạng thái xử lý không hợp lệ: {state}")
    message = "Bản dịch đã sẵn sàng để chỉnh sửa." if state == "review" else "Đã tạo video và các tệp xuất."
    STORE.finish(job_id, state, message, result=result)


def worker():
    while not STOP.is_set():
        job = STORE.claim()
        if not job:
            WAKE.wait(0.5)
            WAKE.clear()
            continue
        try:
            run_job(job)
        except JobInterrupted:
            STORE.finish(job["id"], "queued", "Đã lưu tiến độ để tiếp tục khi máy chủ khởi động lại.")
        except Exception as exc:
            if STOP.is_set():
                STORE.finish(job["id"], "queued", "Đã lưu tiến độ để tiếp tục khi máy chủ khởi động lại.")
                return
            LOGGER.exception("Processing failed for %s", job["id"])
            error = str(exc).strip()[-4000:] or type(exc).__name__
            STORE.finish(job["id"], "failed", f"Lỗi xử lý: {error}", error=error)


@asynccontextmanager
async def lifespan(_app):
    import asyncio

    MEDIA_ROOT.mkdir(parents=True, exist_ok=True)
    with worker_lock():
        STORE.initialize()
        STOP.clear()
        thread = threading.Thread(target=worker, name="video-translator-worker", daemon=True)
        thread.start()
        try:
            yield
        finally:
            STOP.set()
            WAKE.set()
            await asyncio.to_thread(thread.join)


app = FastAPI(title="AI Video Translator", lifespan=lifespan)


@app.middleware("http")
async def local_requests(request: Request, call_next):
    if request.url.path.startswith("/api/"):
        origin = request.headers.get("origin")
        host = request.url.hostname
        local_hosts = {"localhost", "127.0.0.1", "::1", "testserver"}
        allowed_hosts = local_hosts | {
            entry.strip().lower() for entry in os.getenv("VIDEO_TRANSLATOR_HOSTS", "").split(",") if entry.strip()
        }
        if host is None or host.lower() not in allowed_hosts:
            return JSONResponse({"detail": "Máy chủ này chỉ nhận truy cập cục bộ."}, status_code=403)
        if origin and urlsplit(origin).netloc.lower() != request.url.netloc.lower():
            return JSONResponse({"detail": "Nguồn truy cập khác địa chỉ máy chủ."}, status_code=403)
        if request.headers.get("sec-fetch-site") == "cross-site":
            return JSONResponse({"detail": "Truy cập từ trang khác bị từ chối."}, status_code=403)
    return await call_next(request)


def require_job(job_id, logs=False):
    if not re.fullmatch(r"[0-9a-f]{32}", job_id):
        raise HTTPException(404, "Không tìm thấy tác vụ.")
    job = STORE.get(job_id, logs=logs)
    if job is None:
        raise HTTPException(404, "Không tìm thấy tác vụ.")
    return job


def file_paths(job):
    job_dir = MEDIA_ROOT / job["id"]
    files = {"source": job_dir / job["source_name"]}
    files.update({key: job_dir / filename for key, filename in STEM_FILES.items()})
    files.update({key: job_dir / filename for key, filename in SUBTITLE_FILES.items()})
    if not (job_dir / "stems.json").is_file():
        for key in ("dialogue", "music", "effects"):
            files.pop(key, None)
    if job["state"] == "completed":
        extension = job["options"].get("format", "mp4")
        files["output"] = job_dir / f"output.{extension}"
    if job["state"] in {"queued", "running"}:
        for key in (*SUBTITLE_FILES, "translated", "mixed"):
            files.pop(key, None)
    return {key: path for key, path in files.items() if path.is_file()}


def describe(job):
    result = {key: value for key, value in job.items() if key not in {"source_name", "queued_at", "control"}}
    result["pending_action"] = job["control"]
    result["files"] = {key: f"/api/jobs/{job['id']}/files/{key}" for key in file_paths(job)}
    return result


@app.get("/api/health")
def get_health():
    return health()


@app.get("/api/voices")
def get_voices():
    from .ai import VietnameseTTS

    return {"voices": VietnameseTTS().voices()}


@app.post("/api/voices/preview")
def preview_voice(body: VoicePreview):
    from .ai import AIError, VietnameseTTS

    preview_dir = Path(tempfile.mkdtemp(prefix="voice-", dir=DATA))
    audio = preview_dir / "preview.wav"
    try:
        VietnameseTTS().synthesize(body.text, body.voice, audio, rate=body.rate, pitch=body.pitch)
    except (AIError, ValueError, OSError) as exc:
        shutil.rmtree(preview_dir, ignore_errors=True)
        raise HTTPException(422, str(exc)) from exc
    return FileResponse(audio, media_type="audio/wav", background=BackgroundTask(shutil.rmtree, preview_dir))


@app.get("/api/jobs")
def list_jobs():
    return {"jobs": [describe(job) for job in STORE.list()]}


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str):
    return describe(require_job(job_id, logs=True))


@contextmanager
def upload_target(filename):
    if not shutil.which(FFPROBE):
        raise HTTPException(503, "Không tìm thấy FFprobe. Chạy install.bat và kiểm tra PATH.")
    original_name = (filename or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    suffix = Path(original_name).suffix.lower()
    if suffix not in EXTENSIONS:
        raise HTTPException(415, "Chỉ hỗ trợ video MP4, MKV, AVI, MOV hoặc WEBM.")
    if any(ord(character) < 32 for character in original_name) or len(original_name) > 250:
        raise HTTPException(422, "Tên video chứa ký tự không hợp lệ hoặc quá dài.")
    job_id = uuid4().hex
    folder = MEDIA_ROOT / job_id
    folder.mkdir()
    source = folder / ("source" + suffix)
    try:
        yield source, job_id, original_name
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise


def save_upload_chunk(output, chunk):
    if shutil.disk_usage(DATA).free < 128 * 1024**2 + len(chunk):
        raise HTTPException(507, "Ổ đĩa hết dung lượng để lưu video.")
    try:
        output.write(chunk)
    except OSError as exc:
        raise HTTPException(507, f"Không thể ghi video: {exc}") from exc


def register_upload(source, job_id, original_name):
    from .media import probe

    try:
        metadata = probe(source)
    except (OSError, RuntimeError, ValueError) as exc:
        raise HTTPException(422, f"Không thể đọc video: {exc}") from exc
    if not metadata.get("width") or not metadata.get("height") or metadata.get("duration", 0) <= 0:
        raise HTTPException(422, "Tệp không có hình ảnh video hoặc thời lượng hợp lệ.")
    return describe(STORE.create(job_id, original_name, source.name, metadata))


@app.post("/api/jobs", status_code=201)
def upload_video(file: Annotated[UploadFile, File()]):
    with upload_target(file.filename) as (source, job_id, name):
        with source.open("xb") as output:
            while chunk := file.file.read(1024 * 1024):
                save_upload_chunk(output, chunk)
        return register_upload(source, job_id, name)


@app.post("/api/upload", status_code=201)
async def stream_video(request: Request, filename: str):
    size_header = request.headers.get("content-length")
    if size_header and size_header.isdigit() and int(size_header) + 128 * 1024**2 > shutil.disk_usage(DATA).free:
        raise HTTPException(507, "Không đủ dung lượng đĩa để lưu video.")
    with upload_target(filename) as (source, job_id, name):
        with source.open("xb") as output:
            async for chunk in request.stream():
                if chunk:
                    await run_in_threadpool(save_upload_chunk, output, chunk)
        return await run_in_threadpool(register_upload, source, job_id, name)


def queue(job, states, options, *, reset=True):
    if not shutil.which(FFMPEG) or not shutil.which(FFPROBE):
        raise HTTPException(503, "Thiếu FFmpeg hoặc FFprobe. Chạy install.bat và kiểm tra PATH.")
    try:
        check_storage(MEDIA_ROOT / job["id"] / job["source_name"], job["metadata"]["duration"])
    except RuntimeError as exc:
        raise HTTPException(507, str(exc)) from exc
    message = "Đã đưa vào hàng đợi."
    progress = {"stage": "queued", "progress": 0, "processed_seconds": 0} if reset else {}
    if not STORE.update(job["id"], states, state="queued", queued_at=timestamp(),
                        options=options, message=message, error=None, control=None, log=message, **progress):
        raise HTTPException(409, "Tác vụ vừa đổi trạng thái. Tải lại trang để xem trạng thái mới.")
    WAKE.set()
    return get_job(job["id"])


@app.post("/api/jobs/{job_id}/start")
def start_job(job_id: str, body: StartOptions):
    with MUTATION:
        job = require_job(job_id)
        if job["state"] != "draft":
            raise HTTPException(409, "Chỉ có thể bắt đầu tác vụ mới.")
        if not job["metadata"].get("audio_tracks"):
            raise HTTPException(422, "Video không có đường âm thanh để nhận diện.")
        packages = processing_packages()
        required = (*CORE_PROCESSING, "pyannote.audio", "torch") if body.diarize else CORE_PROCESSING
        missing = [package for package in required if packages[package] is None]
        if missing:
            raise HTTPException(503, f"Thiếu thư viện: {', '.join(missing)}. Kiểm tra install.bat.")
        if body.device == "cuda" and not gpu_status()["available"]:
            raise HTTPException(422, "Faster-Whisper không tìm thấy CUDA tương thích. Chọn Tự động hoặc CPU.")
        options = body.model_dump()
        tracks = {item["index"] for item in job["metadata"]["audio_tracks"]}
        for key in ("audio_stream", "dialogue_stream", "music_stream", "effects_stream"):
            if options[key] is not None and options[key] not in tracks:
                raise HTTPException(422, f"Chỉ số đường âm thanh không hợp lệ: {options[key]}.")
        return queue(job, ("draft",), options)


@app.post("/api/jobs/{job_id}/render")
def render_job(job_id: str, body: RenderOptions):
    with MUTATION:
        job = require_job(job_id)
        if job["state"] not in {"review", "completed"}:
            raise HTTPException(409, "Chỉ xuất video sau khi đã tạo bản dịch.")
        if not (MEDIA_ROOT / job_id / "timeline.json").is_file():
            raise HTTPException(409, "Không tìm thấy bản dịch đã lưu.")
        options = {**job["options"], **body.model_dump(exclude_unset=True), "render": True}
        return queue(job, ("review", "completed"), options)


@app.post("/api/jobs/{job_id}/{action}")
def control_job(job_id: str, action: Literal["pause", "resume", "cancel", "retry"]):
    with MUTATION:
        job = require_job(job_id)
        state = job["state"]
        if action == "retry" and state == "cancelled" and not job["options"]:
            changes = {"state": "draft"}
            message = "Đã khôi phục video để chỉnh thiết lập."
        elif (action == "resume" and state == "paused") or (action == "retry" and state in {"failed", "cancelled"}):
            return queue(job, (state,), job["options"], reset=False)
        elif action == "pause" and state == "queued":
            changes = {"state": "paused"}
            message = "Đã tạm dừng tác vụ trong hàng đợi."
        elif action == "cancel" and state in {"draft", "queued", "paused", "review"}:
            changes = {"state": "cancelled"}
            message = "Đã hủy tác vụ."
        elif action in {"pause", "cancel"} and state == "running":
            if job["control"] == "cancel":
                return describe(job)
            changes = {"control": action}
            message = "Đang tạm dừng tác vụ…" if action == "pause" else "Đang hủy tác vụ…"
        else:
            raise HTTPException(409, "Lệnh không phù hợp với trạng thái hiện tại.")
        if not STORE.update(job_id, (state,), log=message, message=message, **changes):
            raise HTTPException(409, "Tác vụ vừa đổi trạng thái. Hãy thử lại.")
        WAKE.set()
        return get_job(job_id)


def read_timeline(job_id):
    job = require_job(job_id)
    path = MEDIA_ROOT / job["id"] / "timeline.json"
    if not path.is_file():
        raise HTTPException(404, "Chưa có bản dịch.")
    return job, path, json.loads(path.read_text(encoding="utf-8"))


@app.get("/api/jobs/{job_id}/timeline")
def get_timeline(job_id: str):
    return read_timeline(job_id)[2]


def validate_timeline(segments, duration):
    ids = set()
    for segment in segments:
        segment_id = segment.get("id")
        if type(segment_id) not in (str, int) or str(segment_id) in ids or not 1 <= len(str(segment_id)) <= 120:
            raise HTTPException(422, "ID của từng câu phải hợp lệ và duy nhất.")
        ids.add(str(segment_id))
        start, end = segment.get("start"), segment.get("end")
        if not all(type(value) in (float, int) and math.isfinite(value) for value in (start, end)):
            raise HTTPException(422, "Thời gian câu thoại phải là số hữu hạn.")
        if not 0 <= start < end <= duration + 0.001:
            raise HTTPException(422, "Thời gian câu thoại phải nằm trong thời lượng của video.")
        for key in ("text", "translation"):
            if not isinstance(segment.get(key), str) or len(segment[key]) > 16_000:
                raise HTTPException(422, "Nội dung câu thoại phải là chuỗi văn bản hợp lệ.")
        for key in ("speaker", "voice", "gender"):
            value = segment.get(key)
            if value is not None and (not isinstance(value, str) or len(value) > 120):
                raise HTTPException(422, f"Giá trị {key} không hợp lệ.")
        for key, low, high in (("rate", 0.5, 2), ("pitch", -12, 12)):
            value = segment.get(key)
            if value is not None and (type(value) not in (float, int) or not low <= value <= high):
                raise HTTPException(422, f"Giá trị {key} nằm ngoài khoảng hỗ trợ.")


@app.put("/api/jobs/{job_id}/timeline")
def update_timeline(job_id: str, body: TimelineEdit):
    with MUTATION:
        job, path, timeline = read_timeline(job_id)
        if job["state"] not in {"review", "completed"}:
            raise HTTPException(409, "Chỉ chỉnh sửa bản dịch khi tác vụ đang chờ duyệt hoặc đã hoàn tất.")
        validate_timeline(body.segments, job["metadata"]["duration"])
        timeline["segments"] = sorted(body.segments, key=lambda segment: segment["start"])
        if body.speakers is not None:
            ids = set()
            for speaker in body.speakers:
                identifier = speaker.get("id")
                if not isinstance(identifier, str) or not 1 <= len(identifier) <= 120 or identifier in ids:
                    raise HTTPException(422, "ID nhân vật phải là chuỗi duy nhất.")
                ids.add(identifier)
                for key in ("name", "voice", "gender"):
                    value = speaker.get(key)
                    if value is not None and (not isinstance(value, str) or len(value) > 120):
                        raise HTTPException(422, f"Giá trị {key} của nhân vật không hợp lệ.")
                for key, low, high in (("speed", 0.5, 2), ("pitch", -12, 12)):
                    value = speaker.get(key)
                    if value is not None and (type(value) not in (float, int) or not low <= value <= high):
                        raise HTTPException(422, f"Giá trị {key} của nhân vật nằm ngoài khoảng hỗ trợ.")
            timeline["speakers"] = body.speakers
        try:
            payload = json.dumps(timeline, ensure_ascii=False, allow_nan=False)
        except ValueError as exc:
            raise HTTPException(422, "Timeline chứa giá trị không hợp lệ.") from exc
        temporary = path.with_suffix(".editing")
        temporary.write_text(payload, encoding="utf-8")
        temporary.replace(path)
        message = "Đã lưu thay đổi trên timeline."
        STORE.update(job_id, ("review", "completed"), state="review", message=message, log=message)
        return timeline


@app.get("/api/jobs/{job_id}/files/{key}")
def get_file(job_id: str, key: str, download: bool = False):
    job = require_job(job_id)
    path = file_paths(job).get(key)
    if path is None:
        raise HTTPException(404, "Tệp chưa sẵn sàng.")
    filename = job["name"] if key == "source" else path.name
    mime = {"srt": "application/x-subrip", "vtt": "text/vtt", "ass": "text/plain"}.get(key)
    return FileResponse(path, filename=filename, content_disposition_type="attachment" if download else "inline",
                        media_type=mime or mimetypes.guess_type(path)[0] or "application/octet-stream",
                        headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})


if (DIST / "assets").is_dir():
    app.mount("/assets", StaticFiles(directory=DIST / "assets"), name="assets")


@app.get("/favicon.svg", include_in_schema=False)
def favicon():
    if not (DIST / "favicon.svg").is_file():
        raise HTTPException(404)
    return FileResponse(DIST / "favicon.svg")


@app.get("/", include_in_schema=False)
def web():
    if not (DIST / "index.html").is_file():
        raise HTTPException(503, "Giao diện chưa được build. Chạy npm ci và npm run build trong frontend.")
    return FileResponse(DIST / "index.html")
