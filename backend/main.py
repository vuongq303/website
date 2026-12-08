"""Authenticated API. Video processing and synthesis are dispatched to workers."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import mimetypes
import os
import re
import shutil
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from functools import lru_cache
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import Depends, FastAPI, Form, HTTPException, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from pymysql import MySQLError
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from . import bandit_install, model_settings, runtime_logs, speakers, uploads
from .auth import AccountExists, Auth, InvalidAccount, SESSION_COOKIE, SESSION_MAX_AGE
from .runtime_logs import configure_log
from .startup import StartupStatus, component, database_check_failed
from .store import Store
from .system import (
    ORIGINALS, OUTPUT, ROOT, WORK, check_storage, health, resource_status,
)
from .voice_preview import (
    playable_audio, preview_cache_path, preview_details, preview_request_key, publish_cached_preview,
)
from .web_address import browser_origins, configured_host, configured_port

LOGGER = logging.getLogger(__name__)
STORE = Store()
AUTH = Auth(STORE)
STARTUP = StartupStatus(STORE, AUTH)
STEM_FILES = {key: f"{key}.wav" for key in ("dialogue", "music", "effects", "translated", "mixed")}
SUBTITLE_FILES = {key: f"subtitles.{key}" for key in ("srt", "vtt", "ass")}
SESSION_SECURE = os.getenv("SESSION_SECURE", "false").lower() in {"1", "true", "yes"}
DEFAULT_ORIGINS = browser_origins(configured_host(), configured_port())


def parse_origin(value: str) -> str | None:
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username
        or parsed.password or parsed.path not in {"", "/"} or parsed.query or parsed.fragment
    ):
        return None
    host = parsed.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    expected_port = 443 if parsed.scheme == "https" else 80
    return f"{parsed.scheme}://{host}" + (f":{port}" if port and port != expected_port else "")


PUBLIC_ORIGINS = {
    origin for value in (*DEFAULT_ORIGINS, *os.getenv("PUBLIC_ORIGINS", "").split(","))
    if (origin := parse_origin(value.strip())) is not None
}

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
    diarize: bool = True


class TimelineEdit(StrictModel):
    segments: list[dict] = Field(max_length=100_000)
    voice: str | None = Field(None, min_length=1, max_length=120)


class VoicePreview(StrictModel):
    voice: str = Field(min_length=1, max_length=120)
    text: str = Field(min_length=1, max_length=500)
    rate: float = Field(1, ge=0.5, le=2)
    pitch: float = Field(0, ge=-12, le=12)
    volume: float = Field(1, ge=0, le=2)
    emotion: str | None = Field(None, max_length=40)


class SegmentVoicePreview(StrictModel):
    segment_id: str | int
    text: str = Field(min_length=1, max_length=500)
    voice: str | None = Field(None, min_length=1, max_length=120)
    project_voice: str | None = Field(None, min_length=1, max_length=120)
    rate: float | None = Field(None, ge=0.5, le=2)
    pitch: float | None = Field(None, ge=-12, le=12)
    volume: float | None = Field(None, ge=0, le=2)
    emotion: str | None = Field(None, max_length=40)


class RegenerateVoice(StrictModel):
    segment_id: str | int


class VoiceInstall(StrictModel):
    voice: str = Field(min_length=1, max_length=120)


class Credentials(StrictModel):
    email: str = Field(min_length=3, max_length=254)
    password: SecretStr = Field(min_length=1, max_length=256)


class UploadStart(StrictModel):
    filename: str = Field(min_length=1, max_length=512)
    size: int = Field(gt=0, strict=True)


async def expire_uploads():
    while True:
        if STARTUP.database["status"] != "ready" or STARTUP.storage["status"] != "ready":
            await asyncio.sleep(5)
            continue
        try:
            await run_in_threadpool(uploads.cleanup, STORE)
        except (OSError, MySQLError, SQLAlchemyError) as error:
            LOGGER.warning("Dọn tệp tải dở chưa thực hiện được (%s).", type(error).__name__)
        await asyncio.sleep(900)


@asynccontextmanager
async def lifespan(_app):
    STARTUP.reset()
    logging.getLogger("uvicorn.access").disabled = True
    try:
        configure_log("web")
    except OSError:
        LOGGER.warning("Không mở được thư mục nhật ký; tiếp tục ghi ra cửa sổ chạy server.")
    tasks = [
        asyncio.create_task(STARTUP.monitor()),
        asyncio.create_task(expire_uploads()),
        asyncio.create_task(run_in_threadpool(bandit_install.verify_existing)),
    ]
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.gather(*tasks)
        STORE.close()


app = FastAPI(title="AI Video Translator", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=ROOT / "backend" / "static", check_dir=False), name="static")
templates = Jinja2Templates(directory=ROOT / "backend" / "templates")


@app.middleware("http")
async def protect_requests(request: Request, call_next):
    host = request.headers.get("host", "")
    candidates = {parse_origin(f"{scheme}://{host}") for scheme in ("http", "https")}
    if not PUBLIC_ORIGINS.intersection(candidates):
        return JSONResponse({"detail": "Địa chỉ máy chủ chưa được cấu hình."}, status_code=403)
    origin = request.headers.get("origin")
    fetch_site = request.headers.get("sec-fetch-site")
    if origin is not None:
        normalized = parse_origin(origin)
        if not normalized or normalized not in PUBLIC_ORIGINS or normalized not in candidates:
            return JSONResponse({"detail": "Nguồn truy cập chưa được cấu hình."}, status_code=403)
    if fetch_site == "cross-site" or (
        request.method not in {"GET", "HEAD", "OPTIONS"} and origin is None and fetch_site == "same-site"
    ):
        return JSONResponse({"detail": "Truy cập từ trang khác bị từ chối."}, status_code=403)
    response = await call_next(request)
    if not request.url.path.startswith("/static/"):
        response.headers.setdefault("Cache-Control", "private, no-store")
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "same-origin"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; media-src 'self' blob:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    )
    return response


@app.middleware("http")
async def log_http_request(request: Request, call_next):
    started = time.monotonic()
    status_code = 500
    try:
        response = await call_next(request)
        status_code = response.status_code
        return response
    finally:
        route = request.scope.get("route")
        if request.url.path.startswith("/api/") or request.url.path in {"/health", "/ready"} or status_code >= 400:
            template = getattr(route, "path", None) or "<unmatched>"
            level = logging.ERROR if status_code >= 500 else logging.WARNING if status_code >= 400 else logging.INFO
            if (request.url.path in {"/health", "/ready"} and request.headers.get("user-agent") == "VietDub-Supervisor"
                    or request.method == "GET" and status_code == 200 and template == "/api/voices/preview/{preview_id}"):
                level = logging.DEBUG
            LOGGER.log(level, "%s %s HTTP %d · %.1f ms", request.method, template, status_code,
                       (time.monotonic() - started) * 1000, extra={"component": "HTTP"})


@app.exception_handler(RequestValidationError)
async def invalid_request(_request, exc):
    # Pydantic validation reports can otherwise echo untrusted input and credentials.
    errors = [{"loc": error["loc"], "msg": error["msg"], "type": error["type"]} for error in exc.errors()]
    return JSONResponse(status_code=422, content={"detail": errors})


def current_account(request: Request):
    token = request.cookies.get(SESSION_COOKIE)
    return AUTH.authenticate(token) if token and STARTUP.database["status"] == "ready" else None


def require_database():
    if STARTUP.database["status"] != "ready":
        raise HTTPException(503, STARTUP.database)


def require_processing():
    for status in (STARTUP.storage, *STARTUP.media.values()):
        if status["status"] != "ready":
            raise HTTPException(503, status["message"])


@app.exception_handler(MySQLError)
@app.exception_handler(SQLAlchemyError)
async def database_request_error(request: Request, error):
    LOGGER.warning("Yêu cầu MySQL thất bại (%s).", type(error).__name__)
    STARTUP.database = database_check_failed()
    if request.url.path in {"/", "/system", "/login", "/register"}:
        return await run_in_threadpool(render_system, request, None)
    return JSONResponse({"detail": STARTUP.database}, status_code=503)


def require_user(request: Request):
    require_database()
    user = current_account(request)
    if not user:
        raise HTTPException(401, "Phiên đăng nhập đã hết hạn. Hãy đăng nhập lại.")
    return user


CurrentUser = Annotated[dict, Depends(require_user)]


def require_admin(user: CurrentUser):
    if user["role"] != "admin":
        raise HTTPException(403, "Tài khoản quản trị mới có quyền truy cập.")
    return user


Admin = Annotated[dict, Depends(require_admin)]


def set_session(response: Response, token: str) -> None:
    response.set_cookie(SESSION_COOKIE, token, max_age=SESSION_MAX_AGE, httponly=True,
                        secure=SESSION_SECURE, samesite="lax", path="/")


@app.get("/health")
def live():
    return {"status": "ok", "service": "vietdub", "mode": STARTUP.readiness()["status"]}


@app.get("/ready")
def ready():
    status = STARTUP.readiness()
    return JSONResponse(status, status_code=200 if status["worker_can_start"] else 503)


@app.get("/api/ready")
def api_ready():
    status = STARTUP.readiness()
    if status["worker_can_start"]:
        return {**status, "status": "ok"}
    return JSONResponse(status, status_code=503)


def register_account(email, password):
    require_database()
    try:
        AUTH.register(email, password)
    except InvalidAccount as exc:
        raise HTTPException(422, str(exc)) from exc
    except AccountExists as exc:
        raise HTTPException(409, "Email đã được đăng ký.") from exc
    authenticated = AUTH.login(email, password)
    if authenticated is None:
        raise HTTPException(503, "Tài khoản đã tạo. Vui lòng đăng nhập lại.")
    return authenticated


@app.post("/api/auth/register", status_code=201)
def register(body: Credentials, response: Response):
    user, token = register_account(body.email, body.password.get_secret_value())
    set_session(response, token)
    return user


@app.post("/api/auth/login")
def login(body: Credentials, response: Response):
    require_database()
    authenticated = AUTH.login(body.email, body.password.get_secret_value())
    if authenticated is None:
        raise HTTPException(401, "Email hoặc mật khẩu không đúng.")
    user, token = authenticated
    set_session(response, token)
    return user


@app.post("/api/auth/logout")
def logout(request: Request, response: Response):
    token = request.cookies.get(SESSION_COOKIE)
    if token and STARTUP.database["status"] == "ready":
        AUTH.logout(token)
    response.delete_cookie(SESSION_COOKIE, httponly=True, secure=SESSION_SECURE, path="/", samesite="lax")
    return {"ok": True}


@app.get("/api/me")
def me(user: CurrentUser):
    return user


def require_job(job_id, user, *, logs=False):
    uploads.validate_id(job_id, "Không tìm thấy tác vụ.")
    job = STORE.get(job_id, logs=logs, owner_id=user["id"])
    if job is None:
        raise HTTPException(404, "Không tìm thấy tác vụ.")
    return job


def file_paths(job):
    job_id = job["id"]
    work = WORK / job_id
    output = OUTPUT / job_id
    files = {}
    if (job.get("metadata") or {}).get("width"):
        files["source"] = ORIGINALS / job_id / job["source_name"]
    if (work / "stems.json").is_file():
        files.update({key: work / STEM_FILES[key] for key in ("dialogue", "music", "effects")})
    if job["state"] not in {"queued", "running"}:
        files.update({key: work / STEM_FILES[key] for key in ("translated", "mixed")})
        if job["state"] == "completed":
            files.update({key: output / filename for key, filename in SUBTITLE_FILES.items()})
            extension = job["options"].get("format", "mp4")
            files["output"] = output / f"output.{extension}"
    return {key: path for key, path in files.items() if path.is_file()}


def safe_log(message):
    if not isinstance(message, str):
        return message
    # FFmpeg/model diagnostics are useful in the UI; private paths and deploy
    # credentials belong only in server logs.
    for variable in ("DATABASE_URL", "MYSQL_PASSWORD", "ADMIN_PASSWORD", "HF_TOKEN",
                     "VIDEO_TRANSLATOR_DATA", "VIDEO_TRANSLATOR_MODELS"):
        if value := os.getenv(variable):
            message = message.replace(value, "[ẩn]")
    return re.sub(r"(?i)\b(https?://[^\s?]+)\?[^\s]+", r"\1?[ẩn]", message)


def public_job(job, queue_position=None):
    keys = ("id", "name", "state", "stage", "progress", "processed_seconds", "message", "error",
            "options", "metadata", "created_at", "updated_at", "result")
    result = {key: job.get(key) for key in keys}
    result["options"] = {key: value for key, value in (result["options"] or {}).items() if not key.startswith("_")}
    result["message"] = safe_log(result["message"])
    result["error"] = safe_log(result["error"])
    result["pending_action"] = job.get("control")
    result["files"] = {key: f"/api/jobs/{job['id']}/files/{key}" for key in file_paths(job)}
    result["queue_position"] = queue_position
    result["elapsed_seconds"] = round(job.get("elapsed_seconds") or 0)
    result["eta_seconds"] = export_eta(job)
    if "logs" in job:
        result["logs"] = [{"time": item["time"], "message": safe_log(item["message"])} for item in job["logs"]]
    if "stages" in job:
        result["stages"] = [
            {key: item[key] for key in ("name", "state", "stage", "status", "stage_index", "updated_at",
                                        "started_at", "finished_at", "attempt") if key in item}
            for item in job["stages"]
        ]
    return result


def export_eta(job):
    # Rates from short stages do not predict later AI model runtimes.
    # Once FFmpeg is exporting, its measured video position can estimate the rest.
    if job["state"] != "running" or job["stage"] != "export":
        return None
    processed = job.get("processed_seconds") or 0
    duration = job.get("metadata", {}).get("duration") or 0
    if not 0 < processed < duration:
        return None
    stage = next((item for item in reversed(job.get("stages", []))
                  if item.get("stage") == "export" and item.get("state") == "running"), {})
    if not stage.get("started_at"):
        return None
    start = datetime.fromisoformat(stage["started_at"])
    elapsed = (datetime.now(timezone.utc) - start).total_seconds()
    return round(elapsed * (duration - processed) / processed) if elapsed >= 2 else None


def positions(jobs):
    queued = sorted((job for job in jobs if job["state"] == "queued"),
                    key=lambda job: (job.get("queued_at") or job["created_at"], job["id"]))
    return {job["id"]: index for index, job in enumerate(queued, 1)}


def owner_jobs(user):
    jobs = STORE.list(owner_id=user["id"])
    queue = positions(jobs)
    return {"jobs": [public_job(job, queue.get(job["id"])) for job in jobs]}


def owner_job(job_id, user):
    job = require_job(job_id, user, logs=True)
    queue = positions(STORE.list(owner_id=user["id"], states=("queued",))) if job["state"] == "queued" else {}
    return public_job(job, queue.get(job_id))


@lru_cache(maxsize=1)
def worker_snapshots(_interval):
    return [
        {**worker, "active": int(worker["state"] == "running"),
         "concurrency": (worker.get("resources") or {}).get("server_slots", 1)}
        for worker in STORE.list_workers()
    ]


def active_workers():
    if STARTUP.database["status"] != "ready":
        return []
    return worker_snapshots(int(time.monotonic()) // 5)


@lru_cache(maxsize=1)
def optional_health(_interval):
    try:
        return health()
    except (ImportError, OSError, TypeError, ValueError, RuntimeError) as error:
        LOGGER.warning("Không đọc được một số trạng thái thiết bị (%s).", type(error).__name__)
        return {"status": "limited", "ollama": {}, "gpu": {}, "disk": {}}


@app.get("/api/health")
def get_health(_user: CurrentUser):
    status = dict(optional_health(int(time.monotonic()) // 5))
    # Public troubleshooting is limited to feature availability and server capacity.
    status.pop("packages", None)
    if "ollama" in status:
        status["ollama"] = {key: value for key, value in status["ollama"].items()
                            if key in {"available", "installed", "model"}}
    workers = active_workers()
    status["workers_online"] = sum(worker.get("status") == "online" for worker in workers)
    status.update({key: check["status"] == "ready" for key, check in STARTUP.media.items()})
    status["separation"] = bandit_install.status()["state"] == "ready"
    return status


@app.get("/api/models/bandit")
def bandit_status(_user: CurrentUser):
    return bandit_install.status(can_install=True)


@app.post("/api/models/bandit/install", status_code=202)
def bandit_install_request(_user: CurrentUser):
    try:
        return bandit_install.start()
    except (OSError, ValueError, RuntimeError) as error:
        LOGGER.warning("Không thể khởi chạy trình cài BandIt (%s).", type(error).__name__)
        raise HTTPException(
            503, "Không thể chạy trình cài BandIt. Kiểm tra quyền ghi vào thư mục mô hình và nhật ký.",
        ) from error


@app.get("/api/voices")
def get_voices(_user: CurrentUser, catalog: bool = False):
    voices = voice_catalog(include_downloadable=catalog)
    return {"voices": [voice for voice in voices if voice.get("quality") != "legacy"] if catalog else voices}


def voice_catalog(*, include_downloadable=True):
    from .ai import VietnameseTTS

    return VietnameseTTS().voices(include_downloadable=include_downloadable)


def catalog_voice(voice, inventory):
    record = next((record for record in inventory if record["id"] == voice), None)
    if record is None:
        raise HTTPException(422, "Giọng đọc này chưa có trong thư viện cài đặt.")
    return record


@app.post("/api/voices/preview", status_code=202)
def preview_voice(body: VoicePreview, user: CurrentUser):
    record = catalog_voice(body.voice, voice_catalog())
    validate_voice_emotion(record, body.emotion)
    return enqueue_voice_preview(user, body.text, body.voice, body.rate, body.pitch,
                                 details={"download": not record["available"], "volume": body.volume,
                                          "emotion": body.emotion})


@app.post("/api/voices/install", status_code=202)
def install_voice(body: VoiceInstall, user: CurrentUser):
    record = catalog_voice(body.voice, voice_catalog())
    if record["available"]:
        return {"status": "completed", "action": "install", "voice": body.voice}
    return enqueue_voice_preview(user, "Chuẩn bị mô hình giọng đọc", body.voice, 1, 0,
                                 details={"action": "install", "download": True})


def voice_segment(timeline, identifier):
    line = next((line for line in timeline["segments"] if str(line["id"]) == str(identifier)), None)
    if line is None:
        raise HTTPException(404, "Không tìm thấy câu thoại trên dòng thời gian.")
    return line


def effective_voice(timeline, line, options, inventory):
    from .ai import AIError
    from .pipeline import resolve_segment_voice

    explicit = line.get("voice") or timeline.get("voice", options.get("voice"))
    try:
        voice = resolve_segment_voice(timeline, line, options, inventory)
    except AIError as exc:
        raise HTTPException(422 if explicit else 409, safe_log(str(exc))) from exc
    if not voice:
        raise HTTPException(409, "Chọn một giọng có thể tải, hoặc chạy download_models.bat -TtsOnly.")
    record = catalog_voice(voice, inventory)
    validate_voice_emotion(record, line.get("emotion"))
    return record


def validate_voice_emotion(record, emotion):
    if emotion and emotion != "neutral" and emotion not in {option["id"] for option in record.get("emotion_options", [])}:
        raise HTTPException(422, "Giọng đã chọn chưa hỗ trợ tùy chọn cảm xúc này.")


@app.post("/api/jobs/{job_id}/voices/preview", status_code=202)
def preview_segment_voice(job_id: str, body: SegmentVoicePreview, user: CurrentUser):
    job = require_job(job_id, user)
    timeline = owned_timeline(job_id, user)
    line = dict(voice_segment(timeline, body.segment_id))
    if "project_voice" in body.model_fields_set:
        timeline["voice"] = body.project_voice
    for key in ("voice", "rate", "pitch", "volume", "emotion"):
        if key in body.model_fields_set:
            line[key] = getattr(body, key)
    record = effective_voice(timeline, line, job["options"], voice_catalog())
    identifier = speakers.speaker_id(line)
    profile = next((item for item in timeline.get("speakers", []) if item.get("id") == identifier), {})
    rate, pitch = speakers.speech_controls(line, profile)
    return enqueue_voice_preview(user, body.text, record["id"], rate, pitch, details={
        "emotion": line.get("emotion"), "volume": line.get("volume"), "download": not record["available"],
    })


@app.post("/api/jobs/{job_id}/voices/regenerate", status_code=202)
def regenerate_segment_voice(job_id: str, body: RegenerateVoice, user: CurrentUser):
    job = require_job(job_id, user)
    if job["state"] not in {"review", "completed"}:
        raise HTTPException(409, "Chỉ tạo lại giọng riêng khi bản dịch đang chờ duyệt hoặc đã hoàn tất.")
    timeline = owned_timeline(job_id, user)
    line = voice_segment(timeline, body.segment_id)
    if not line.get("translation", "").strip():
        raise HTTPException(422, "Câu này chưa có nội dung để tạo giọng.")
    record = effective_voice(timeline, line, job["options"], voice_catalog())
    return enqueue_voice_preview(user, "Tạo lại lời thoại đã lưu", record["id"], 1, 0, details={
        "action": "regenerate", "job_id": job_id, "segment_id": str(line["id"]),
        "download": not record["available"],
    })


def prepare_preview_request(preview_id, owner_id, details):
    directory = WORK / "previews" / preview_id
    directory.mkdir(parents=True, exist_ok=False)
    try:
        (directory / "owner").write_text(str(owner_id), encoding="ascii")
        (directory / "request.json").write_text(json.dumps(details, ensure_ascii=False), encoding="utf-8")
    except (OSError, ValueError):
        discard_preview_request(directory)
        raise
    return directory


def discard_preview_request(directory):
    try:
        shutil.rmtree(directory)
    except OSError:
        LOGGER.warning("Không thể dọn thư mục yêu cầu nghe thử chưa được xếp hàng.", exc_info=True)


def match_voice_preview(db, item, key, cache_path):
    for candidate in STORE.matching_previews(db, item):
        directory = WORK / "previews" / candidate["id"]
        try:
            previous = preview_details(directory)
            same_request = bool(previous and previous.get("action", "preview") == "preview"
                                and preview_request_key(item, previous) == key)
        except (OSError, TypeError, ValueError):
            continue
        if not same_request:
            continue
        if candidate["state"] == "ready" and (cache_path is None or previous.get("audio_key") != cache_path.stem):
            continue
        response = public_preview(candidate, directory, db=db)
        if response["status"] != "failed":
            if response["status"] == "completed":
                response["cached"] = True
            return response
    return None


def enqueue_voice_preview(user, text, voice, rate, pitch, *, details):
    require_processing()
    started = time.perf_counter()
    preview_id = uuid4().hex
    owner_id = user["id"]
    item = {"owner_id": owner_id, "text": text, "voice": voice, "rate": rate, "pitch": pitch}
    action = details.get("action", "preview")
    direct_preview = action == "preview"
    LOGGER.info("TTS %s · API nhận yêu cầu %s cho giọng %s.", preview_id, action, voice)
    directory = None
    committed = False
    try:
        cache_path = None
        if direct_preview and not details.get("download"):
            from .ai import VietnameseTTS

            cache_path = preview_cache_path(VietnameseTTS(), item, details)
            details = {**details, "audio_key": cache_path.stem}
        key = preview_request_key(item, details) if direct_preview else None
        with STORE.connect() as db:
            lock = db.advisory_lock(key, timeout=3) if key else contextlib.nullcontext(True)
            with lock as acquired:
                if not acquired:
                    raise HTTPException(503, "Một yêu cầu nghe thử giống hệt đang được gửi. Hãy thử lại.")
                if key and (existing := match_voice_preview(db, item, key, cache_path)):
                    LOGGER.info("TTS %s · API dùng tác vụ %s đang ở trạng thái %s.",
                                preview_id, existing["id"], existing["status"])
                    return existing
                directory = prepare_preview_request(preview_id, owner_id, details)
                used_cache = False
                if cache_path is not None:
                    try:
                        used_cache = publish_cached_preview(cache_path, directory / "preview.wav", lambda: None)
                    except OSError:
                        LOGGER.warning("Không đọc được cache cho yêu cầu nghe thử %s; chuyển cho worker.",
                                       preview_id, exc_info=True)
                if used_cache:
                    (directory / "cache-hit").touch()
                database_started = time.perf_counter()
                STORE.enqueue_preview(preview_id, text, voice, rate, pitch, owner_id=owner_id, db=db, ready=used_cache)
                db.commit()  # Make it visible before another API request acquires the same lock.
                committed = True
                database_seconds = time.perf_counter() - database_started
    except HTTPException:
        raise
    except Exception as exc:
        LOGGER.exception("Không thể đưa yêu cầu nghe thử vào hàng đợi.")
        if directory is not None and not committed:
            discard_preview_request(directory)
        raise HTTPException(503, "Hàng đợi nghe thử chưa sẵn sàng.") from exc
    if used_cache:
        LOGGER.info("Nghe thử %s · dùng WAV từ cache qua API · MySQL %.1f ms · tổng %.1f ms.",
                    preview_id, database_seconds * 1000, (time.perf_counter() - started) * 1000)
        return public_preview({**item, "id": preview_id, "state": "ready"}, directory)
    LOGGER.info("Đã xếp hàng giọng đọc %s · MySQL %.1f ms · tổng %.1f ms.",
                preview_id, database_seconds * 1000, (time.perf_counter() - started) * 1000)
    return {"id": preview_id, "status": "queued"}


def owned_preview(preview_id, user, *, snapshot=False):
    uploads.validate_id(preview_id, "Không tìm thấy bản nghe thử.")
    directory = WORK / "previews" / preview_id
    preview = STORE.get_preview(preview_id, owner_id=user["id"], snapshot=snapshot)
    if preview is None:
        raise HTTPException(404, "Không tìm thấy bản nghe thử.")
    return preview, directory


@app.get("/api/voices/preview/{preview_id}")
def preview_status(preview_id: str, user: CurrentUser):
    preview, directory = owned_preview(preview_id, user, snapshot=True)
    return public_preview(preview, directory)


def public_preview(preview, directory, *, db=None):
    identifier, state = preview["id"], preview["state"]
    result = {"id": identifier, "voice": preview["voice"]}
    if state == "pending":
        return {**result, "status": "queued"}
    if state == "cancelled":
        return {**result, "status": "cancelled", "message": "Đã hủy yêu cầu tạo giọng."}
    if state == "running":
        message = "Worker đang xử lý yêu cầu giọng đọc."
        try:
            progress = json.loads((directory / "progress.json").read_text(encoding="utf-8"))
            if isinstance(progress, dict):
                message = safe_log(progress.get("message")) or message
        except (OSError, ValueError):
            LOGGER.debug("Chưa đọc được cập nhật tiến độ của yêu cầu giọng đọc %s.", identifier)
        return {**result, "status": "processing", "message": message}
    if state == "ready":
        if (directory / "installed").is_file():
            return {**result, "status": "completed", "action": "install"}
        if playable_audio(directory / "preview.wav"):
            return {**result, "status": "completed", "url": f"/api/voices/preview/{identifier}/audio",
                    "cached": (directory / "cache-hit").is_file()}
        message = "Tệp WAV của bản nghe thử không còn tồn tại hoặc không phát được. Hãy thử tạo lại."
        STORE.invalidate_preview(identifier, owner_id=preview["owner_id"], error=message, db=db)
        LOGGER.warning("Bản nghe thử %s đã lưu trạng thái hoàn tất nhưng WAV không phát được.", identifier)
        return {**result, "status": "failed", "error": message}
    return {**result, "status": "failed",
            "error": safe_log(preview.get("error")) or "Bản nghe thử không còn sẵn sàng."}


@app.post("/api/voices/preview/{preview_id}/cancel")
def cancel_voice_preview(preview_id: str, user: CurrentUser):
    uploads.validate_id(preview_id, "Không tìm thấy bản nghe thử.")
    preview = STORE.cancel_preview(preview_id, owner_id=user["id"])
    if preview is None:
        raise HTTPException(404, "Không tìm thấy bản nghe thử.")
    return public_preview(preview, WORK / "previews" / preview_id)


@app.post("/api/voices/preview/{preview_id}/retry", status_code=202)
def retry_voice_preview(preview_id: str, user: CurrentUser):
    require_processing()
    preview, original = owned_preview(preview_id, user)
    state = public_preview(preview, original)["status"]
    if state not in {"failed", "cancelled"}:
        raise HTTPException(409, "Chỉ có thể thử lại yêu cầu giọng đọc đã lỗi hoặc bị hủy.")
    if not (original / "request.json").is_file():
        raise HTTPException(410, "Yêu cầu cũ đã hết hạn. Hãy tạo bản nghe thử mới.")
    try:
        details = preview_details(original)
    except (OSError, ValueError) as exc:
        LOGGER.warning("Không thể đọc thiết lập để thử lại %s.", preview_id, exc_info=True)
        raise HTTPException(409, "Thiết lập của yêu cầu cũ không đọc được. Hãy tạo bản nghe thử mới.") from exc
    replacement = uuid4().hex
    directory = None
    try:
        directory = prepare_preview_request(replacement, user["id"], details)
        result = STORE.retry_preview(preview_id, replacement, owner_id=user["id"])
    except Exception as exc:
        LOGGER.exception("Không thể thử lại yêu cầu giọng đọc %s.", preview_id)
        if directory is not None:
            discard_preview_request(directory)
        raise HTTPException(503, "Hàng đợi nghe thử chưa sẵn sàng.") from exc
    if result is None or result["id"] != replacement:
        discard_preview_request(directory)
    if result is None:
        raise HTTPException(404, "Không tìm thấy bản nghe thử.")
    if result["id"] == preview_id:
        raise HTTPException(409, "Trạng thái yêu cầu đã đổi. Hãy kiểm tra lại bản nghe thử.")
    return public_preview(result, WORK / "previews" / result["id"])


@app.api_route("/api/voices/preview/{preview_id}/audio", methods=["GET", "HEAD"])
def preview_audio(preview_id: str, user: CurrentUser):
    preview, directory = owned_preview(preview_id, user, snapshot=True)
    if "url" not in public_preview(preview, directory):
        raise HTTPException(404, "Bản nghe thử chưa sẵn sàng.")
    LOGGER.debug("TTS %s · API trả WAV đã kiểm tra.", preview_id)
    return FileResponse(directory / "preview.wav", media_type="audio/wav")


@app.post("/api/uploads", status_code=201)
def upload_start(body: UploadStart, user: CurrentUser):
    require_processing()
    return uploads.begin(STORE, user["id"], body.filename, body.size)


@app.head("/api/uploads/{upload_id}")
def upload_position(upload_id: str, user: CurrentUser):
    row = uploads.get_upload(STORE, user["id"], upload_id)
    return Response(headers={"Upload-Offset": str(row["offset"]), "Upload-Length": str(row["size"]),
                             "Upload-Chunk-Size": str(uploads.CHUNK_BYTES)})


@app.put("/api/uploads/{upload_id}")
async def upload_part(upload_id: str, request: Request, user: CurrentUser):
    return await uploads.receive_chunk(STORE, user["id"], upload_id, request)


@app.post("/api/uploads/{upload_id}/complete")
def upload_complete(upload_id: str, user: CurrentUser):
    job = uploads.complete(STORE, user["id"], upload_id)
    if job is None:
        raise HTTPException(404, "Không tìm thấy tác vụ.")
    return public_job(job)


@app.delete("/api/uploads/{upload_id}", status_code=204)
def upload_cancel(upload_id: str, user: CurrentUser):
    if not uploads.abandon(STORE, user["id"], upload_id):
        raise HTTPException(404, "Không tìm thấy lượt tải có thể hủy.")
    return Response(status_code=204)


@app.get("/api/jobs")
def list_jobs(user: CurrentUser):
    return owner_jobs(user)


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str, user: CurrentUser):
    return owner_job(job_id, user)


def json_event(event, value):
    return f"event: {event}\ndata: {json.dumps(jsonable_encoder(value), ensure_ascii=False)}\n\n"


def events(request, event, load):
    token = request.cookies.get(SESSION_COOKIE)

    async def stream():
        last_value = ""
        last_ping = last_auth = time.monotonic()
        while not await request.is_disconnected():
            now = time.monotonic()
            try:
                if now - last_auth >= 10:
                    if not await run_in_threadpool(AUTH.authenticate, token):
                        yield json_event("session-expired", {})
                        return
                    last_auth = now
                value = await run_in_threadpool(load)
            except (MySQLError, SQLAlchemyError):
                STARTUP.database = database_check_failed()
                return
            except HTTPException as exc:
                if exc.status_code == 404:
                    return
                raise
            frame = json_event(event, value)
            if frame != last_value:
                yield frame
                last_value = frame
                last_ping = now
            elif now - last_ping >= 15:
                yield ": keepalive\n\n"
                last_ping = now
            await asyncio.sleep(1)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache, no-transform"})


@app.get("/api/events")
def job_list_events(request: Request, user: CurrentUser):
    return events(request, "jobs", lambda: owner_jobs(user))


@app.get("/api/jobs/{job_id}/events")
def job_events(job_id: str, request: Request, user: CurrentUser):
    require_job(job_id, user)
    return events(request, "job", lambda: owner_job(job_id, user))

def validate_tracks(job, options):
    tracks = {item["index"] for item in job["metadata"].get("audio_tracks", [])}
    if not tracks:
        raise HTTPException(422, "Video không có đường âm thanh để nhận diện.")
    for key in ("audio_stream", "dialogue_stream", "music_stream", "effects_stream"):
        if options[key] is not None and options[key] not in tracks:
            raise HTTPException(422, f"Chỉ số đường âm thanh không hợp lệ: {options[key]}.")


def validate_processing(job):
    # Model libraries and accelerators belong to workers. The API shares only
    # storage and the queue, so it checks the source and disk budget here.
    require_processing()
    source = ORIGINALS / job["id"] / job["source_name"]
    try:
        check_storage(source, job["metadata"]["duration"])
    except RuntimeError as exc:
        raise HTTPException(507, safe_log(str(exc))) from exc
    except OSError as exc:
        raise HTTPException(409, "Tệp nguồn không còn sẵn sàng trên máy chủ.") from exc


def enqueue_locked(conn, job, stage, *, options=None, reset=False):
    from .pipeline import STAGE_INDEX

    message = "Đã đưa vào hàng đợi."
    changes = {"message": message, "error": None, "control": None}
    if options is not None:
        changes["options"] = options
    if reset:
        changes["progress"] = 0
        changes["processed_seconds"] = 0
    if STORE.enqueue_locked(conn, job, (job["state"],), stage, STAGE_INDEX[stage],
                            log=message, **changes) is None:
        raise HTTPException(409, "Tác vụ vừa đổi trạng thái. Hãy tải lại.")


def locked_job(row):
    if not row:
        raise HTTPException(404, "Không tìm thấy tác vụ.")
    return row


@app.post("/api/jobs/{job_id}/start")
def start_job(job_id: str, body: StartOptions, user: CurrentUser):
    uploads.validate_id(job_id, "Không tìm thấy tác vụ.")
    with STORE.lock_job(job_id, user["id"]) as (conn, row):
        job = locked_job(row)
        if job["state"] != "draft":
            raise HTTPException(409, "Chỉ có thể bắt đầu sau khi video đã được phân tích.")
        options = body.model_dump()
        options["_models"] = model_settings.snapshot()
        validate_tracks(job, options)
        validate_processing(job)
        enqueue_locked(conn, job, "extract", options=options, reset=True)
    return owner_job(job_id, user)


@app.post("/api/jobs/{job_id}/render")
def render_job(job_id: str, body: RenderOptions, user: CurrentUser):
    uploads.validate_id(job_id, "Không tìm thấy tác vụ.")
    with STORE.lock_job(job_id, user["id"]) as (conn, row):
        job = locked_job(row)
        if job["state"] not in {"review", "completed"}:
            raise HTTPException(409, "Chỉ xuất video sau khi đã tạo bản dịch.")
        if not (WORK / job_id / "timeline.json").is_file() and STORE.load_timeline(
            job_id, owner_id=user["id"], db=conn,
        ) is None:
            raise HTTPException(409, "Không tìm thấy bản dịch đã lưu.")
        options = {**job["options"], **body.model_dump(exclude_unset=True), "render": True}
        validate_processing(job)
        enqueue_locked(conn, job, "synthesize", options=options)
    return owner_job(job_id, user)


@app.post("/api/jobs/{job_id}/{action}")
def control_job(job_id: str, action: Literal["pause", "resume", "cancel", "retry"], user: CurrentUser):
    uploads.validate_id(job_id, "Không tìm thấy tác vụ.")
    changes = {}
    with STORE.lock_job(job_id, user["id"]) as (conn, row):
        job = locked_job(row)
        state = job["state"]
        if action == "retry" and state == "cancelled" and not job["options"] and job["metadata"].get("width"):
            changes = {"state": "draft", "error": None}
            message = "Đã khôi phục video để chỉnh thiết lập."
        elif (action == "resume" and state == "paused") or (action == "retry" and state in {"failed", "cancelled"}):
            enqueue_locked(conn, job, job["stage"] or "probe")
        elif action == "pause" and state == "queued":
            changes = {"state": "paused"}
            message = "Đã tạm dừng tác vụ trong hàng đợi."
        elif action == "cancel" and state in {"draft", "queued", "paused", "review"}:
            changes = {"state": "cancelled"}
            message = "Đã hủy tác vụ."
        elif action in {"pause", "cancel"} and state == "running":
            if job.get("control") != "cancel":
                changes = {"control": action}
                message = "Đang tạm dừng tác vụ…" if action == "pause" else "Đang hủy tác vụ…"
        else:
            raise HTTPException(409, "Lệnh không phù hợp với trạng thái hiện tại.")
        if changes:
            STORE.update_locked(conn, job, (state,), log=message, message=message, **changes)
    return owner_job(job_id, user)


def load_timeline(job_id):
    path = WORK / job_id / "timeline.json"
    try:
        return path, json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise HTTPException(404, "Chưa có bản dịch.") from exc


@app.get("/api/jobs/{job_id}/timeline")
def get_timeline(job_id: str, user: CurrentUser):
    require_job(job_id, user)
    return owned_timeline(job_id, user)


def owned_timeline(job_id, user):
    return STORE.load_timeline(job_id, owner_id=user["id"]) or load_timeline(job_id)[1]


def validate_timeline(segments, duration):
    ids = set()
    for segment in segments:
        segment_id = segment.get("id")
        if type(segment_id) not in (str, int) or str(segment_id) in ids or not 1 <= len(str(segment_id)) <= 120:
            raise HTTPException(422, "ID của từng câu phải hợp lệ và duy nhất.")
        ids.add(str(segment_id))
        start, end = segment.get("start"), segment.get("end")
        if not all(type(value) in (float, int) for value in (start, end)):
            raise HTTPException(422, "Thời gian câu thoại phải là số hữu hạn.")
        if not 0 <= start < end <= duration + 0.001:
            raise HTTPException(422, "Thời gian câu thoại phải nằm trong thời lượng của video.")
        for key in ("text", "translation"):
            if not isinstance(segment.get(key), str) or len(segment[key]) > 16_000:
                raise HTTPException(422, "Nội dung câu thoại phải là chuỗi văn bản hợp lệ.")
        for key in ("speaker", "voice", "gender", "emotion"):
            value = segment.get(key)
            if value is not None and (not isinstance(value, str) or len(value) > 120):
                raise HTTPException(422, f"Giá trị {key} không hợp lệ.")
        for key, low, high in (("rate", 0.5, 2), ("pitch", -12, 12), ("volume", 0, 2)):
            value = segment.get(key)
            if value is not None and (type(value) not in (float, int) or not low <= value <= high):
                raise HTTPException(422, f"Giá trị {key} nằm ngoài khoảng hỗ trợ.")


@app.put("/api/jobs/{job_id}/timeline")
def update_timeline(job_id: str, body: TimelineEdit, user: CurrentUser):
    uploads.validate_id(job_id, "Không tìm thấy tác vụ.")
    inventory = voice_catalog()
    known_voices = {record["id"] for record in inventory}
    known_emotions = {"neutral", *(option["id"] for record in inventory for option in record.get("emotion_options", []))}
    if body.voice is not None and body.voice not in known_voices:
        raise HTTPException(422, "Giọng mặc định chưa có trong thư viện cài đặt.")
    with STORE.lock_job(job_id, user["id"]) as (conn, row):
        job = locked_job(row)
        if job["state"] not in {"review", "completed"}:
            raise HTTPException(409, "Chỉ chỉnh bản dịch khi tác vụ đang chờ duyệt hoặc đã hoàn tất.")
        timeline = STORE.load_timeline(job_id, owner_id=user["id"], db=conn)
        path = WORK / job_id / "timeline.json"
        if timeline is None:
            path, timeline = load_timeline(job_id)
        validate_timeline(body.segments, job["metadata"]["duration"])
        existing = {str(segment["id"]): segment for segment in timeline["segments"]}
        for segment in body.segments:
            previous = existing.get(str(segment["id"]), {})
            if segment.get("voice") and segment["voice"] != previous.get("voice") and segment["voice"] not in known_voices:
                raise HTTPException(422, "Một câu đang chọn giọng ngoài thư viện cài đặt.")
            if segment.get("emotion") and segment["emotion"] not in known_emotions:
                raise HTTPException(422, "Tùy chọn cảm xúc của câu không hợp lệ.")
            segment["speaker"] = previous.get("speaker")
            segment["translation_edited"] = (
                bool(previous.get("translation_edited")) or previous.get("translation") != segment["translation"]
            )
        preserve_voice_history(job, path, timeline)
        timeline["segments"] = sorted(body.segments, key=lambda segment: segment["start"])
        if "voice" in body.model_fields_set:
            timeline["voice"] = body.voice
        try:
            payload = json.dumps(timeline, ensure_ascii=False, allow_nan=False)
        except ValueError as exc:
            raise HTTPException(422, "Timeline chứa giá trị không hợp lệ.") from exc
        STORE.save_timeline(job_id, timeline, db=conn)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".editing")
        try:
            temporary.write_text(payload, encoding="utf-8")
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
        message = "Đã lưu thay đổi trên timeline."
        STORE.update_locked(conn, job, (job["state"],), state="review", message=message, log=message)
        return timeline


def preserve_voice_history(job, path, timeline):
    from .pipeline import JobFiles, preserve_segment_cache

    try:
        files = JobFiles(ORIGINALS / job["id"] / job["source_name"], path.parent,
                         OUTPUT / job["id"], job["options"], job["metadata"])
        preserve_segment_cache(files, timeline)
    except (OSError, ValueError, RuntimeError, TypeError, KeyError) as error:
        LOGGER.warning("Không thể giữ bộ nhớ giọng đọc của bản dịch trước (%s).", type(error).__name__)


@app.api_route("/api/jobs/{job_id}/files/{key}", methods=["GET", "HEAD"])
def get_file(job_id: str, key: str, user: CurrentUser, download: bool = False):
    job = require_job(job_id, user)
    path = file_paths(job).get(key)
    if path is None:
        raise HTTPException(404, "Tệp chưa sẵn sàng.")
    filename = job["name"] if key == "source" else path.name
    mime = {"srt": "application/x-subrip", "vtt": "text/vtt", "ass": "text/plain"}.get(key)
    return FileResponse(path, filename=filename, content_disposition_type="attachment" if download else "inline",
                        media_type=mime or mimetypes.guess_type(path)[0] or "application/octet-stream")


@app.get("/api/admin/resources")
def admin_resources(_admin: Admin):
    result = resource_status()
    bandit_ready = bandit_install.status()["state"] == "ready"
    result["models"]["separation"].update(installed=bandit_ready, status="ready" if bandit_ready else "missing")
    jobs = STORE.list(states=("queued", "running"))
    queue = positions(jobs)
    workers = active_workers()
    result["workers"] = workers
    result["running"] = [public_job(job) for job in jobs if job["state"] == "running"]
    result["queued"] = [public_job(job, queue.get(job["id"])) for job in jobs if job["state"] == "queued"]
    return result


# HTML pages and HTMX partial responses share the authenticated API helpers.

def html(request, template, *, user=None, status_code=200, **context):
    return templates.TemplateResponse(
        request, template, context={"user": user, **context}, status_code=status_code,
    )


def page_user(request, *, admin=False):
    require_database()
    user = current_account(request)
    if not user:
        if request.headers.get("hx-request") == "true":
            raise HTTPException(401, "Phiên đã hết hạn.", headers={"HX-Redirect": "/login"})
        raise HTTPException(303, headers={"Location": "/login"})
    if admin and user["role"] != "admin":
        raise HTTPException(303, headers={"Location": "/system"})
    return user


def limited_web():
    return not STARTUP.readiness()["worker_can_start"] or not any(
        worker.get("status") == "online" for worker in active_workers()
    )


@app.get("/login")
@app.get("/register")
def auth_page(request: Request):
    if STARTUP.database["status"] != "ready":
        return render_system(request, None)
    if current_account(request):
        return RedirectResponse("/", status_code=303)
    return html(request, "auth.html", register=request.url.path == "/register", error=None, email="",
                limited=limited_web())


@app.post("/login")
@app.post("/register")
def auth_form(request: Request, email: Annotated[str, Form(max_length=254)],
              password: Annotated[str, Form(max_length=256)]):
    if STARTUP.database["status"] != "ready":
        return render_system(request, None, status_code=503)
    registering = request.url.path == "/register"
    try:
        authenticated = register_account(email, password) if registering else AUTH.login(email, password)
    except HTTPException as exc:
        return html(request, "auth.html", register=registering, error=exc.detail, email=email,
                    status_code=exc.status_code)
    if authenticated is None:
        return html(request, "auth.html", register=registering, error="Email hoặc mật khẩu không đúng.",
                    email=email, status_code=401)
    _, token = authenticated
    response = RedirectResponse("/", status_code=303)
    set_session(response, token)
    return response


@app.post("/logout")
def logout_form(request: Request):
    response = RedirectResponse("/login", status_code=303)
    logout(request, response)
    return response


@app.get("/")
def dashboard_page(request: Request):
    if STARTUP.database["status"] != "ready":
        return render_system(request, None)
    user = current_account(request)
    if user is None:
        return html(request, "auth.html", register=False, error=None, email="", limited=limited_web())
    return html(request, "dashboard.html", user=user, limited=limited_web(), **owner_jobs(user))


@app.get("/upload")
def upload_page(request: Request):
    return html(request, "upload.html", user=page_user(request))


@app.get("/projects")
@app.get("/queue")
@app.get("/exports")
def jobs_page(request: Request):
    user = page_user(request)
    view = request.url.path[1:]
    return html(request, f"{view}.html", user=user, view=view, **owner_jobs(user))


@app.get("/fragments/jobs")
def jobs_fragment(request: Request, view: Literal["dashboard", "projects", "queue", "exports"] = "projects"):
    user = page_user(request)
    return html(request, "fragments/job_list.html", user=user, view=view, **owner_jobs(user))


def project_context(job_id, user):
    job = owner_job(job_id, user)
    timeline = None
    if job["state"] in {"review", "completed"}:
        try:
            timeline = get_timeline(job_id, user)
        except HTTPException as exc:
            if exc.status_code != 404:
                raise
    return {"user": user, "job": job, "timeline": timeline,
            "health": get_health(user), "bandit": bandit_install.status(can_install=True),
            "voices": voice_catalog() if timeline else []}


@app.get("/projects/{job_id}")
def project_page(job_id: str, request: Request):
    return html(request, "project.html", section=None, **project_context(job_id, page_user(request)))


@app.get("/projects/{job_id}/status")
def project_status_fragment(job_id: str, request: Request):
    user = page_user(request)
    return html(request, "fragments/project_status.html", user=user, job=owner_job(job_id, user))


ProjectSection = Literal["timeline", "speakers", "voices", "audio", "preview"]
LEGACY_SPEAKER_SECTIONS = {"speakers", "voices"}


@app.get("/projects/{job_id}/workspace")
def project_workspace(job_id: str, request: Request, section: ProjectSection | None = None):
    if section in LEGACY_SPEAKER_SECTIONS:
        section = "timeline"
    return html(request, "fragments/project_workspace.html", section=section,
                **project_context(job_id, page_user(request)))


@app.get("/projects/{job_id}/{section}")
def project_section(job_id: str, section: ProjectSection, request: Request):
    context = project_context(job_id, page_user(request))
    if section in LEGACY_SPEAKER_SECTIONS:
        return RedirectResponse(f"/projects/{job_id}/timeline", status_code=307)
    return html(request, "project.html", section=section, **context)


@app.get("/settings")
def settings_page(request: Request):
    user = page_user(request)
    return html(request, "settings.html", user=user, health=get_health(user))


LogLevel = Literal["", "DEBUG", "INFO", "SUCCESS", "WARNING", "ERROR", "CRITICAL", "SERIOUS", "serious"]
LogQuery = Annotated[str, Query(max_length=200)]


def can_open_log_folder(request):
    return (os.name == "nt" and request.client is not None and request.client.host in {"127.0.0.1", "::1"}
            and request.url.hostname in {"localhost", "127.0.0.1", "::1"})


@app.get("/api/admin/system-logs")
def system_logs(request: Request, _admin: Admin, level: LogLevel = "", q: LogQuery = "",
                limit: Annotated[int, Query(ge=1, le=500)] = 250):
    records = runtime_logs.read_logs(level=level.upper(), query=q, limit=limit)
    return {
        "entries": [{"time": row["timestamp"], "level": row["level"],
                     "source": row["service"], "message": row["message"]} for row in records],
        "open_folder_supported": can_open_log_folder(request),
        "retention_days": runtime_logs.LOG_RETENTION_DAYS,
    }


@app.get("/api/admin/system-logs/export")
def download_system_logs(_admin: Admin, level: LogLevel = "", q: LogQuery = ""):
    return Response(runtime_logs.export_logs(level=level.upper(), query=q), media_type="text/plain",
                    headers={"Content-Disposition": 'attachment; filename="vietdub-system-logs.txt"'})


@app.post("/api/admin/system-logs/open-folder")
def show_log_folder(request: Request, _admin: Admin):
    if not can_open_log_folder(request):
        raise HTTPException(409, "Chỉ mở thư mục nhật ký từ phiên VietDub cục bộ trên Windows.")
    try:
        runtime_logs.open_log_directory()
    except (OSError, RuntimeError) as exc:
        raise HTTPException(503, "Windows chưa mở được thư mục nhật ký.") from exc
    return {"ok": True}


@app.post("/api/admin/system-logs/clear-old")
def clear_old_system_logs(_admin: Admin):
    deleted = runtime_logs.delete_old_logs()
    LOGGER.info("Quản trị viên đã dọn %d tệp nhật ký cũ.", deleted)
    return {"deleted": deleted}


@lru_cache(maxsize=1)
def optional_resources(_interval):
    try:
        return resource_status()
    except (ImportError, OSError, TypeError, ValueError, RuntimeError) as error:
        LOGGER.warning("Không đọc được trạng thái tài nguyên (%s).", type(error).__name__)
        return {}


def render_system(request, user, *, status_code=200):
    try:
        status = get_health(user)
    except (MySQLError, SQLAlchemyError):
        STARTUP.database = database_check_failed()
        status = {}
        user = None
    resources = optional_resources(int(time.monotonic()) // 5)
    models = resources.get("models", {})
    bandit = bandit_install.status(can_install=user is not None)
    asr_hint = "Chạy download_models.bat để chuẩn bị mô hình."
    model_hints = {
        "separation": "Cài BandIt v2 ở mục bên dưới, hoặc dùng các đường âm thanh có sẵn trong video.",
        "asr": asr_hint,
        "translation": "Khởi động Ollama rồi chạy download_models.bat để tải mô hình dịch.",
        "tts": "Chạy download_models.bat để tải giọng Neural TTS tiếng Việt.",
        "diarization": "Chạy download_models.bat để tải mô hình tự động phân biệt người nói.",
    }
    components = {
        "web": component("ready", "FastAPI đang trả lời yêu cầu."),
        "database": STARTUP.database,
        "worker": (
            component("ready", f"{status['workers_online']} worker có heartbeat.")
            if status.get("workers_online")
            else component("warning", "Chưa nhận được heartbeat từ worker.",
                           "Kiểm tra MySQL và công cụ video, sau đó xem logs/worker.log.")
        ),
        **STARTUP.media,
        "ollama": (
            component("ready", "Ollama cục bộ đang phản hồi.")
            if status.get("ollama", {}).get("available")
            else component("warning", "Ollama cục bộ chưa phản hồi.",
                           "Khởi động Ollama và kiểm tra OLLAMA_URL trong .env.")
        ),
    }
    for key, hint in model_hints.items():
        installed = bandit["state"] == "ready" if key == "separation" else models.get(key, {}).get("installed")
        components[key] = (
            component("ready", "Đã phát hiện mô hình hoặc bộ tạo giọng.")
            if installed else component("warning", "Chưa xác nhận mô hình sẵn sàng.", hint)
        )
    gpu = resources.get("gpu", status.get("gpu", {}))
    gpu_memory = [device.get("memory_total_bytes") for device in gpu.get("devices", [])
                  if isinstance(device, dict) and device.get("memory_total_bytes")]
    gpu_message = "Đã phát hiện GPU NVIDIA tương thích CUDA."
    if gpu_memory:
        gpu_message += f" VRAM {max(gpu_memory) / 1024**3:.1f} GiB."
    components["gpu"] = (
        component("ready", gpu_message) if gpu.get("available") else
        component("warning", "Chưa xác nhận CUDA tương thích. Các công đoạn hỗ trợ CPU vẫn có thể chạy.",
                  "Chạy check_system.bat để xem driver, CUDA và PyTorch.")
    )
    storage = dict(STARTUP.storage)
    if storage["status"] == "ready" and (free_bytes := status.get("disk", {}).get("free_bytes")) is not None:
        storage["message"] += f" Dung lượng trống {free_bytes / 1024**3:.1f} GiB."
    components["storage"] = storage
    if STARTUP.admin:
        components["admin_configuration"] = STARTUP.admin
    limited = any(components[key]["status"] != "ready" for key in (
        "database", "worker", "ffmpeg", "ffprobe", "storage", "asr", "translation", "tts",
    ))
    return html(request, "system.html", user=user, status_code=status_code, components=components,
                database=STARTUP.database, health=status, resources=resources, limited=limited, bandit=bandit)


@app.get("/system")
def system_page(request: Request):
    return render_system(request, current_account(request))


@app.get("/admin")
def admin_page(request: Request):
    user = page_user(request, admin=True)
    return html(request, "admin.html", user=user, resources=admin_resources(user))


@app.get("/fragments/admin")
def admin_fragment(request: Request):
    user = page_user(request, admin=True)
    return html(request, "fragments/admin.html", user=user, resources=admin_resources(user))


@app.get("/admin/models")
def model_page(request: Request, saved: bool = False):
    user = page_user(request, admin=True)
    return html(request, "models.html", user=user, resources=admin_resources(user),
                model_settings=model_settings.get_settings(), saved=saved, error=None,
                bandit=bandit_install.status(can_install=True))


@app.post("/admin/models")
def model_form(request: Request, whisper_model: Annotated[str, Form(max_length=64)] = "",
               ollama_model: Annotated[str, Form(max_length=120)] = ""):
    user = page_user(request, admin=True)
    try:
        model_settings.save(whisper_model, ollama_model)
    except ValueError as exc:
        return html(request, "models.html", user=user, resources=admin_resources(user),
                    model_settings={"whisper_model": whisper_model, "ollama_model": ollama_model},
                    saved=False, error=str(exc), status_code=422, bandit=bandit_install.status(can_install=True))
    return RedirectResponse("/admin/models?saved=true", status_code=303)


@app.get("/logs")
def logs_page(request: Request):
    user = page_user(request)
    latest = STORE.list(owner_id=user["id"], limit=15)
    jobs = [owner_job(job["id"], user) for job in latest]
    return html(request, "logs.html", user=user, jobs=jobs)
