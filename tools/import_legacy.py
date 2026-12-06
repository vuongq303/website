"""Offline import of standalone VietDub projects into the MySQL deployment."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


JOB_ID = re.compile(r"[0-9a-f]{32}")
SOURCE_FILE = re.compile(r"source\.(mp4|mkv|avi|mov|webm)")
ORIGINAL_STEMS = ("dialogue.wav", "music.wav", "effects.wav")
OTHER_AUDIO = ("translated.wav", "mixed.wav")
SUBTITLES = ("subtitles.srt", "subtitles.vtt", "subtitles.ass")
OUTPUTS = ("output.mp4", "output.mkv")
MARKER = ".legacy-import.json"
OPTION_FIELDS = {
    "format", "subtitle_mode", "keep_original", "levels", "voice", "language", "audio_stream",
    "dialogue_stream", "music_stream", "effects_stream", "review", "device", "separation", "diarize",
}


class ImportErrorDetail(ValueError):
    """An individual project could not safely be imported."""


@dataclass
class Project:
    job_id: str
    name: str
    source: Path
    state: str
    message: str
    options: dict
    metadata: dict
    result: dict
    created_at: datetime
    files: dict[Path, list[Path]]


@contextmanager
def legacy_database(directory: Path):
    """Use an isolated copy so SQLite cannot write a lock or journal beside the originals."""
    database = directory / "jobs.sqlite3"
    if not database.is_file() or database.is_symlink():
        raise ImportErrorDetail("Không tìm thấy jobs.sqlite3 hợp lệ trong bản sao dữ liệu cũ.")
    with tempfile.TemporaryDirectory(prefix="vietdub-legacy-db-") as temporary:
        snapshot = Path(temporary) / database.name
        shutil.copyfile(database, snapshot)
        # SQLite needs the committed frames still in WAL when the backup was taken.
        wal = directory / "jobs.sqlite3-wal"
        if wal.is_file() and not wal.is_symlink():
            shutil.copyfile(wal, snapshot.with_name(wal.name))
        with closing(sqlite3.connect(snapshot.as_uri() + "?mode=ro", uri=True)) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only = ON")
            connection.execute("PRAGMA trusted_schema = OFF")
            yield connection


def known_file(directory: Path, filename: str) -> Path | None:
    path = directory / filename
    if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(directory):
        return None
    return path


def json_object(raw: str | bytes | None) -> dict:
    try:
        data = json.loads(raw) if raw else {}
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def timeline_file(directory: Path) -> Path | None:
    path = known_file(directory, "timeline.json")
    if path is None:
        return None
    data = json_object(path.read_bytes())
    segments = data.get("segments")
    if not isinstance(segments, list) or not isinstance(data.get("language"), str):
        return None
    if any(
        not isinstance(segment, dict)
        or not isinstance(segment.get("id"), str)
        or not isinstance(segment.get("text"), str)
        or not isinstance(segment.get("translation"), str)
        or not isinstance(segment.get("start"), (int, float))
        or not isinstance(segment.get("end"), (int, float))
        for segment in segments
    ):
        return None
    try:
        json.dumps(data, allow_nan=False)
    except (TypeError, ValueError):
        return None
    return path


def display_name(name: str, source: Path) -> str:
    if not isinstance(name, str):
        return source.name
    leaf = name.replace("\\", "/").rsplit("/", 1)[-1].strip()
    leaf = "".join(character for character in leaf if character.isprintable())
    if not leaf or len(leaf) > 250 or Path(leaf).suffix.lower() != source.suffix:
        return source.name
    return leaf


def project_plan(row: sqlite3.Row, legacy_jobs: Path) -> Project:
    from backend.media import MediaError, probe
    from backend.system import ORIGINALS, OUTPUT, WORK

    job_id = row["id"]
    filename = row["source_name"]
    if not isinstance(job_id, str) or not JOB_ID.fullmatch(job_id):
        raise ImportErrorDetail("Mã dự án cũ không hợp lệ.")
    if not isinstance(filename, str) or not SOURCE_FILE.fullmatch(filename):
        raise ImportErrorDetail("Tên tệp nguồn cũ không hợp lệ.")
    folder = legacy_jobs / job_id
    if folder.is_symlink() or not folder.is_dir():
        raise ImportErrorDetail("Không tìm thấy thư mục dự án cũ hợp lệ.")
    source = known_file(folder, filename)
    if source is None or source.stat().st_size <= 0:
        raise ImportErrorDetail("Không tìm thấy video nguồn.")

    try:
        metadata = probe(source)
    except MediaError as error:
        raise ImportErrorDetail("FFprobe không đọc được video nguồn.") from error

    options = {key: value for key, value in json_object(row["options"]).items() if key in OPTION_FIELDS}
    try:
        json.dumps(options, allow_nan=False)
    except ValueError:
        options = {}
    if options.get("format") not in ("mp4", "mkv"):
        options["format"] = "mp4"
    timeline = timeline_file(folder)
    stems = [known_file(folder, name) for name in ORIGINAL_STEMS]
    stems_marker = known_file(folder, "stems.json")
    has_stems = stems_marker is not None and all(path and path.stat().st_size > 44 for path in stems)
    if has_stems:
        stems = [*stems, stems_marker]
    else:
        stems = []

    if row["state"] == "completed":
        preferred = f"output.{options.get('format')}"
        names = (preferred, *OUTPUTS) if preferred in OUTPUTS else OUTPUTS
        output = next((path for name in names if (path := known_file(folder, name)) and path.stat().st_size), None)
    else:
        output = None

    if output:
        try:
            probe(output)
        except MediaError:
            output = None

    files = {ORIGINALS / job_id: [source]}
    work_files = list(stems)
    result = {}
    if output:
        state = "completed"
        message = "Đã nhập dự án và video hoàn chỉnh từ ứng dụng cũ."
        options["format"] = output.suffix.lstrip(".")
        result = {"duration": metadata["duration"], "output": output.name}
        video_mode = json_object(row["result"]).get("video_mode")
        if video_mode in ("copy", "encode"):
            result["video_mode"] = video_mode
        files[OUTPUT / job_id] = [output] + [
            path for name in SUBTITLES if (path := known_file(folder, name))
        ]
        work_files.extend(path for name in OTHER_AUDIO if (path := known_file(folder, name)))
    elif row["state"] in {"completed", "review"} and timeline and has_stems:
        state = "review"
        message = "Đã nhập bản dịch để duyệt hoặc xuất lại video."
    else:
        state = "draft"
        message = "Đã nhập video nguồn. Bấm Bắt đầu xử lý để chạy lại trên hệ thống mới."

    if timeline and has_stems and state in {"review", "completed"}:
        work_files.append(timeline)
        data = json_object(timeline.read_bytes())
        result.update(language=data["language"], segments=len(data["segments"]))
    if work_files:
        files[WORK / job_id] = work_files

    try:
        created_at = datetime.fromisoformat(row["created_at"])
        if created_at.tzinfo:
            created_at = created_at.astimezone(timezone.utc).replace(tzinfo=None)
        if not 1000 <= created_at.year <= 9999:
            raise ValueError
    except (TypeError, ValueError):
        created_at = datetime.fromtimestamp(source.stat().st_mtime, timezone.utc).replace(tzinfo=None)

    return Project(
        job_id, display_name(row["name"] or source.name, source), source, state, message,
        options, metadata, result, created_at, files,
    )


def file_sizes(paths: list[Path]) -> dict[str, int]:
    return {path.name: path.stat().st_size for path in paths}


def marker_data(project: Project, owner_id: int, paths: list[Path]) -> dict:
    signature = hashlib.sha256(str(project.source.absolute()).encode()).hexdigest()
    return {
        "owner": owner_id,
        "job": project.job_id,
        "source": signature,
        "files": file_sizes(paths),
        "modified_ns": {path.name: path.stat().st_mtime_ns for path in paths},
    }


def was_placed(target: Path, data: dict) -> bool:
    mark = known_file(target, MARKER) if target.is_dir() and not target.is_symlink() else None
    return (
        mark is not None
        and json_object(mark.read_bytes()) == data
        and all(
            (path := known_file(target, name)) is not None and path.stat().st_size == size
            and path.stat().st_mtime_ns == data["modified_ns"][name]
            for name, size in data["files"].items()
        )
    )


def target_plan(project: Project, owner_id: int) -> list[tuple[Path, list[Path], dict]]:
    from backend.system import ORIGINALS, OUTPUT, WORK

    pending = []
    for root in (ORIGINALS, WORK, OUTPUT):
        target = root / project.job_id
        paths = project.files.get(target)
        data = marker_data(project, owner_id, paths) if paths else {}
        if target.exists() or target.is_symlink():
            if not paths or not was_placed(target, data):
                raise ImportErrorDetail("Đã tồn tại thư mục đích mang cùng mã dự án.")
        elif paths:
            pending.append((target, paths, data))
    return pending


def copy_project_files(target: Path, paths: list[Path], marker: dict) -> None:
    # Rename a fully copied directory on the same volume. Only directories with
    # a matching marker and identical file stats can be reused on interrupted imports.
    stage = Path(tempfile.mkdtemp(prefix=".legacy-", dir=target.parent))
    try:
        for source in paths:
            destination = stage / source.name
            if source.is_symlink():
                raise ImportErrorDetail("Tệp nguồn đã thay đổi trong khi nhập.")
            with source.open("rb") as incoming, destination.open("xb") as outgoing:
                shutil.copyfileobj(incoming, outgoing, 1024 * 1024)
                outgoing.flush()
                os.fsync(outgoing.fileno())
            shutil.copystat(source, destination, follow_symlinks=False)
            if destination.stat().st_size != marker["files"][source.name]:
                raise ImportErrorDetail("Kích thước tệp nguồn đã thay đổi trong khi nhập.")
        (stage / MARKER).write_text(json.dumps(marker, allow_nan=False), encoding="utf-8")
        if target.exists() or target.is_symlink():
            raise ImportErrorDetail("Đã tồn tại thư mục đích mang cùng mã dự án.")
        stage.rename(target)
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def import_project(store, project: Project, owner_id: int, dry_run: bool, planned_bytes: int = 0) -> bool:
    size = project.source.stat().st_size
    with store.connect() as db:
        if not dry_run:
            # The lock is scoped to this connection and serializes concurrent
            # invocations targeting the same ID before they touch the filesystem.
            lock = "vietdub:legacy:" + project.job_id
            if db.execute("SELECT GET_LOCK(%s, 5) AS acquired", (lock,)).fetchone()["acquired"] != 1:
                raise ImportErrorDetail("Một phiên nhập khác đang xử lý dự án này.")
        if db.execute("SELECT id FROM jobs WHERE id = %s", (project.job_id,)).fetchone():
            return False
        if db.execute("SELECT id FROM uploads WHERE id = %s", (project.job_id,)).fetchone():
            raise ImportErrorDetail("Mã dự án trùng với một lượt tải đã có.")

        pending = target_plan(project, owner_id)
        account = db.execute("SELECT quota_bytes FROM users WHERE id = %s", (owner_id,)).fetchone()
        used = db.execute(
            """SELECT COALESCE(SUM(size), 0) AS used FROM uploads
               WHERE owner_id = %s AND state IN ('receiving', 'finalized')""",
            (owner_id,),
        ).fetchone()["used"]
        if account is None or used + size + planned_bytes > account["quota_bytes"]:
            raise ImportErrorDetail("Video vượt dung lượng lưu trữ còn lại của tài khoản.")
        if dry_run:
            return True

        for target, paths, marker in pending:
            copy_project_files(target, paths, marker)

        account = db.execute("SELECT quota_bytes FROM users WHERE id = %s FOR UPDATE", (owner_id,)).fetchone()
        used = db.execute(
            """SELECT COALESCE(SUM(size), 0) AS used FROM uploads
               WHERE owner_id = %s AND state IN ('receiving', 'finalized')""",
            (owner_id,),
        ).fetchone()["used"]
        if account is None or used + size > account["quota_bytes"]:
            raise ImportErrorDetail("Dung lượng trống của tài khoản đã thay đổi trong khi nhập.")

        stages = {"draft": ("probe", 0), "review": ("review", 70), "completed": ("completed", 100)}
        stage, progress = stages[project.state]
        db.execute(
            """INSERT INTO jobs
               (id, owner_id, name, source_name, state, stage, progress, processed_seconds, message,
                options, metadata, result, created_at)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            (
                project.job_id, owner_id, project.name, project.source.name, project.state,
                stage, progress, project.metadata["duration"] if progress else 0, project.message,
                json.dumps(project.options, ensure_ascii=False, allow_nan=False),
                json.dumps(project.metadata, ensure_ascii=False, allow_nan=False),
                json.dumps(project.result, ensure_ascii=False, allow_nan=False),
                project.created_at,
            ),
        )
        db.execute(
            """INSERT INTO uploads(id, owner_id, source_name, size, `offset`, state, job_id)
               VALUES (%s, %s, %s, %s, %s, 'finalized', %s)""",
            (project.job_id, owner_id, project.name, size, size, project.job_id),
        )
        store.add_log(db, project.job_id, project.message)
    return True


def parser() -> argparse.ArgumentParser:
    command = argparse.ArgumentParser(
        description=(
            "Nhập dự án từ VietDub cũ (jobs.sqlite3 và jobs/) sang MySQL cho một tài khoản đã có."
        ),
        epilog=(
            "Dùng bản sao dữ liệu của ứng dụng cũ đã dừng, gắn chỉ đọc khi dùng Docker. "
            "Dùng cùng cấu hình MySQL và VIDEO_TRANSLATOR_DATA của máy chủ mới. "
            "Các tác vụ cũ chưa hoàn tất quay về bản nháp để có thể bắt đầu xử lý lại. "
            "Dự án trùng mã được bỏ qua. Công cụ chỉ nhập dự án và tệp đã biết."
        ),
    )
    command.add_argument("--legacy-data", required=True, type=Path, help="Thư mục chứa jobs.sqlite3 và jobs/.")
    command.add_argument("--owner-email", required=True, help="Email của tài khoản MySQL đã đăng ký.")
    command.add_argument("--dry-run", action="store_true", help="Xem dự án dự kiến nhập mà không ghi MySQL hoặc tệp.")
    return command


def main() -> int:
    args = parser().parse_args()
    from pymysql import MySQLError

    from backend.auth import _email
    from backend.store import Store
    from backend.system import DATA, ensure_storage

    try:
        directory = args.legacy_data.expanduser().resolve(strict=True)
        legacy_jobs = directory / "jobs"
        if not legacy_jobs.is_dir() or legacy_jobs.is_symlink():
            raise ImportErrorDetail("Không tìm thấy thư mục jobs/ hợp lệ trong dữ liệu cũ.")
        if DATA == directory or DATA.is_relative_to(directory) or directory.is_relative_to(DATA):
            raise ImportErrorDetail("Thư mục dữ liệu cũ và dữ liệu mới phải tách riêng.")
        address = _email(args.owner_email)
        store = Store()
        with store.connect() as db:
            owner = db.execute("SELECT id FROM users WHERE email = %s", (address,)).fetchone()
        if not owner:
            raise ImportErrorDetail("Tài khoản nhận dự án chưa có trong MySQL.")
        if not args.dry_run:
            ensure_storage()

        imported = duplicates = rejected = planned_bytes = 0
        with legacy_database(directory) as connection:
            rows = connection.execute(
                "SELECT id, name, source_name, state, options, result, created_at FROM jobs ORDER BY created_at, id"
            )
            for row in rows:
                job_id = row["id"] if isinstance(row["id"], str) and JOB_ID.fullmatch(row["id"]) else "(không hợp lệ)"
                try:
                    # A repeat run does not require files for projects already present.
                    if job_id != "(không hợp lệ)" and store.get(job_id):
                        duplicates += 1
                        continue
                    project = project_plan(row, legacy_jobs)
                    if import_project(store, project, owner["id"], args.dry_run, planned_bytes):
                        imported += 1
                        if args.dry_run:
                            planned_bytes += project.source.stat().st_size
                        prefix = "Có thể nhập" if args.dry_run else "Đã nhập"
                        print(f"{prefix} {job_id} ({project.state})")
                    else:
                        duplicates += 1
                except (ImportErrorDetail, OSError, MySQLError) as error:
                    rejected += 1
                    detail = str(error) if isinstance(error, ImportErrorDetail) else type(error).__name__
                    print(f"Bỏ qua {job_id}: {detail}", file=sys.stderr)
        print(f"Sẵn sàng/đã nhập: {imported}. Trùng mã: {duplicates}. Có lỗi: {rejected}.")
        return 1 if rejected else 0
    except (ImportErrorDetail, OSError, ValueError, sqlite3.Error, MySQLError) as error:
        detail = str(error) if isinstance(error, (ImportErrorDetail, ValueError)) else type(error).__name__
        print(f"Không thể nhập dữ liệu cũ: {detail}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
