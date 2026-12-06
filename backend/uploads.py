"""Resumable disk uploads with MySQL tracking the committed offset."""

from __future__ import annotations

import os
import re
import shutil
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException, Request
from starlette.concurrency import run_in_threadpool

from .store import QuotaExceeded, Store
from .system import ORIGINALS, UPLOADS

EXTENSIONS = {".mp4", ".mkv", ".avi", ".mov", ".webm"}
MAX_UPLOAD_BYTES = int(os.getenv("MAX_UPLOAD_BYTES", str(12 * 1024**3)))
CHUNK_BYTES = int(os.getenv("UPLOAD_CHUNK_BYTES", str(8 * 1024**2)))
EXPIRE_HOURS = int(os.getenv("UPLOAD_EXPIRY_HOURS", "48"))
DISK_RESERVE = 128 * 1024**2
ID_PATTERN = re.compile(r"[0-9a-f]{32}")


def validate_id(identifier: str, message: str) -> None:
    if not ID_PATTERN.fullmatch(identifier):
        raise HTTPException(404, message)


def safe_filename(filename: str) -> str:
    name = filename.replace("\\", "/").rsplit("/", 1)[-1].strip()
    if len(name) > 250 or any(ord(character) < 32 for character in name):
        raise HTTPException(422, "Tên video không hợp lệ.")
    if Path(name).suffix.lower() not in EXTENSIONS:
        raise HTTPException(415, "Chỉ hỗ trợ video MP4, MKV, AVI, MOV hoặc WEBM.")
    return name


def upload_info(row):
    return {"id": row["id"], "offset": row["offset"], "size": row["size"], "chunk_size": CHUNK_BYTES}


def ensure_disk(path: Path, addition: int):
    if shutil.disk_usage(path).free < addition + DISK_RESERVE:
        raise HTTPException(507, "Ổ đĩa máy chủ không còn đủ dung lượng.")


def begin(store: Store, owner_id: int, filename: str, size: int):
    name = safe_filename(filename)
    if size <= 0 or size > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "Kích thước tệp vượt giới hạn cho mỗi video.")
    ensure_disk(UPLOADS, size)
    try:
        return upload_info(store.create_upload(uuid4().hex, owner_id, name, size))
    except QuotaExceeded as exc:
        raise HTTPException(413, "Video vượt dung lượng lưu trữ còn lại của tài khoản.") from exc


def get_upload(store, owner_id, upload_id):
    validate_id(upload_id, "Không tìm thấy lượt tải.")
    row = store.get_upload(upload_id, owner_id)
    if not row or row["state"] not in {"receiving", "finalized"}:
        raise HTTPException(404, "Không tìm thấy lượt tải.")
    return row


def conflict(offset: int):
    return HTTPException(409, "Vị trí tải không khớp. Kiểm tra lại số byte đã lưu.",
                         headers={"Upload-Offset": str(offset)})


def part_path(upload_id):
    return UPLOADS / f"{upload_id}.part"


def original_path(upload):
    suffix = Path(upload["source_name"]).suffix.lower()
    return ORIGINALS / upload["id"] / ("source" + suffix)


def append_chunk(store, owner_id, upload_id, requested_offset, chunk_path, length):
    with store.lock_upload(upload_id, owner_id) as (conn, row):
        if not row or row["state"] not in {"receiving", "finalized"}:
            raise HTTPException(404, "Không tìm thấy lượt tải.")
        if row["state"] != "receiving" or requested_offset != row["offset"]:
            raise conflict(row["offset"])
        if requested_offset + length > row["size"]:
            raise HTTPException(413, "Phần tải vượt kích thước video đã khai báo.")
        ensure_disk(UPLOADS, length)
        path = part_path(upload_id)
        committed = row["offset"]
        if (path.stat().st_size if path.exists() else 0) < committed:
            raise HTTPException(409, "Tệp tải dở đã mất dữ liệu. Vui lòng tạo lượt tải mới.")
        with path.open("r+b" if path.exists() else "wb") as target, chunk_path.open("rb") as chunk:
            # A failed transaction can leave a physical suffix beyond MySQL's offset.
            target.truncate(committed)
            target.seek(committed)
            shutil.copyfileobj(chunk, target, length=1024 * 1024)
            target.flush()
            os.fsync(target.fileno())
        offset = committed + length
        store.advance_upload(conn, upload_id, offset)
        return upload_info({**row, "offset": offset})


async def receive_chunk(store, owner_id, upload_id, request: Request):
    incoming = request.headers.get("upload-offset", "")
    if not re.fullmatch(r"[0-9]{1,20}", incoming):
        raise HTTPException(400, "Thiếu hoặc sai tiêu đề Upload-Offset.")
    offset = int(incoming)
    row = await run_in_threadpool(get_upload, store, owner_id, upload_id)
    if row["state"] != "receiving" or row["offset"] != offset:
        raise conflict(row["offset"])
    limit = min(CHUNK_BYTES, row["size"] - offset)
    header = request.headers.get("content-length")
    if header and (not re.fullmatch(r"[0-9]{1,20}", header) or int(header) > limit):
        raise HTTPException(413, "Phần tải vượt kích thước cho phép.")

    incoming_file = tempfile.NamedTemporaryFile(prefix=".chunk-", dir=UPLOADS, delete=False)
    chunk_path = Path(incoming_file.name)
    length = 0
    try:
        with incoming_file:
            async for piece in request.stream():
                if not piece:
                    continue
                length += len(piece)
                if length > limit:
                    raise HTTPException(413, "Phần tải vượt kích thước cho phép.")
                await run_in_threadpool(incoming_file.write, piece)
        if length == 0:
            raise HTTPException(422, "Phần tải rỗng.")
        return await run_in_threadpool(append_chunk, store, owner_id, upload_id, offset, chunk_path, length)
    finally:
        chunk_path.unlink(missing_ok=True)


def complete(store, owner_id, upload_id):
    validate_id(upload_id, "Không tìm thấy lượt tải.")
    with store.lock_upload(upload_id, owner_id) as (conn, row):
        if not row or row["state"] not in {"receiving", "finalized"}:
            raise HTTPException(404, "Không tìm thấy lượt tải.")
        if row["state"] == "finalized":
            return store.get(row["job_id"], owner_id=owner_id)
        if row["offset"] != row["size"]:
            raise conflict(row["offset"])
        part = part_path(upload_id)
        source = original_path(row)
        if part.is_file() and part.stat().st_size == row["size"]:
            source.parent.mkdir(parents=True, exist_ok=True)
            part.replace(source)
        elif not source.is_file() or source.stat().st_size != row["size"]:
            raise HTTPException(409, "Không tìm thấy video đã tải đủ.")
        # The rename precedes the DB commit. If the API stops between them, the
        # next completion request recognizes the file and performs the same commit.
        job = store.finalize_upload(conn, row, upload_id, source.name)
        if job is None:
            raise HTTPException(409, "Không thể hoàn tất lượt tải.")
        return job


def abandon(store, owner_id, upload_id, *, state="cancelled", expire_before=None):
    validate_id(upload_id, "Không tìm thấy lượt tải.")
    with store.lock_upload(upload_id, owner_id) as (conn, row):
        if not row or row["state"] != "receiving":
            return False
        if expire_before is not None and datetime.fromisoformat(row["updated_at"]) >= expire_before:
            return False
        store.abandon_upload(conn, upload_id, state=state)
    # Terminal reservations cannot be completed or written after their commit.
    part_path(upload_id).unlink(missing_ok=True)
    original_path(row).unlink(missing_ok=True)
    return True


def cleanup(store: Store) -> None:
    cutoff = datetime.now(timezone.utc) - timedelta(hours=EXPIRE_HOURS)
    for row in store.stale_uploads(cutoff):
        abandon(store, row["owner_id"], row["id"], state="expired", expire_before=cutoff)
    timestamp = cutoff.timestamp()
    for path in UPLOADS.glob(".chunk-*"):
        try:
            if path.stat().st_mtime < timestamp:
                path.unlink(missing_ok=True)
        except FileNotFoundError:
            continue
