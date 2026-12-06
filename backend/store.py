"""Persistent job state and atomic transitions for the local worker."""

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


JSON_COLUMNS = {"options", "metadata", "result"}


class Store:
    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def connect(self):
        connection = sqlite3.connect(self.path, timeout=15)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def initialize(self):
        with self.connect() as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    source_name TEXT NOT NULL,
                    state TEXT NOT NULL,
                    stage TEXT NOT NULL DEFAULT '',
                    progress REAL NOT NULL DEFAULT 0,
                    processed_seconds REAL NOT NULL DEFAULT 0,
                    message TEXT NOT NULL DEFAULT '',
                    error TEXT,
                    options TEXT NOT NULL DEFAULT '{}',
                    metadata TEXT NOT NULL,
                    result TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    queued_at TEXT,
                    control TEXT
                );
                CREATE INDEX IF NOT EXISTS jobs_queue ON jobs (state, queued_at);
                CREATE TABLE IF NOT EXISTS logs (
                    seq INTEGER PRIMARY KEY,
                    job_id TEXT NOT NULL REFERENCES jobs(id),
                    time TEXT NOT NULL,
                    message TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS logs_job ON logs (job_id, seq);
            """)
            for row in db.execute("SELECT id, control FROM jobs WHERE state = 'running'").fetchall():
                state = {"pause": "paused", "cancel": "cancelled"}.get(row["control"], "queued")
                message = "Tác vụ được khôi phục sau khi máy chủ khởi động lại."
                db.execute(
                    "UPDATE jobs SET state=?, control=NULL, updated_at=?, message=? WHERE id=?",
                    (state, timestamp(), message, row["id"]),
                )
                self.add_log(db, row["id"], message)

    @staticmethod
    def add_log(db, job_id, message):
        db.execute("INSERT INTO logs(job_id,time,message) VALUES(?,?,?)", (job_id, timestamp(), message))

    def _decode(self, row, db, logs=False):
        if row is None:
            return None
        job = dict(row)
        for column in JSON_COLUMNS:
            job[column] = json.loads(job[column])
        if logs:
            entries = db.execute(
                "SELECT time,message FROM logs WHERE job_id=? ORDER BY seq DESC LIMIT 200",
                (job["id"],),
            ).fetchall()
            job["logs"] = [dict(entry) for entry in reversed(entries)]
        return job

    def get(self, job_id, logs=False):
        with self.connect() as db:
            return self._decode(db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone(), db, logs)

    def list(self):
        with self.connect() as db:
            return [
                self._decode(row, db)
                for row in db.execute("SELECT * FROM jobs ORDER BY created_at DESC, rowid DESC")
            ]

    def create(self, job_id, name, source_name, metadata):
        now = timestamp()
        message = "Đã đọc thông tin video."
        with self.connect() as db:
            db.execute(
                """INSERT INTO jobs(id,name,source_name,state,metadata,created_at,updated_at,message)
                   VALUES(?,?,?,'draft',?,?,?,?)""",
                (job_id, name, source_name, json.dumps(metadata, ensure_ascii=False), now, now, message),
            )
            self.add_log(db, job_id, message)
        return self.get(job_id, logs=True)

    def update(self, job_id, states, *, log=None, **changes):
        changes["updated_at"] = timestamp()
        values = [json.dumps(value, ensure_ascii=False) if key in JSON_COLUMNS else value
                  for key, value in changes.items()]
        columns = ", ".join(f"{key}=?" for key in changes)
        expected = ", ".join("?" for _ in states)
        with self.connect() as db:
            changed = db.execute(
                f"UPDATE jobs SET {columns} WHERE id=? AND state IN ({expected})",
                (*values, job_id, *states),
            ).rowcount
            if changed and log:
                self.add_log(db, job_id, log)
        return bool(changed)

    def claim(self):
        with self.connect() as db:
            row = db.execute(
                """UPDATE jobs SET state='running', updated_at=?, control=NULL
                   WHERE id=(SELECT id FROM jobs WHERE state='queued' ORDER BY queued_at,rowid LIMIT 1)
                   AND state='queued' RETURNING *""",
                (timestamp(),),
            ).fetchone()
            if row:
                self.add_log(db, row["id"], "Bắt đầu xử lý.")
            return self._decode(row, db)

    def report(self, job_id, stage, progress, message, processed_seconds):
        with self.connect() as db:
            previous = db.execute("SELECT stage,message FROM jobs WHERE id=?", (job_id,)).fetchone()
            db.execute(
                """UPDATE jobs SET stage=?, progress=?, message=?,
                   processed_seconds=COALESCE(?,processed_seconds), updated_at=?
                   WHERE id=? AND state='running'""",
                (stage, progress, message, processed_seconds, timestamp(), job_id),
            )
            if previous and (previous["stage"], previous["message"]) != (stage, message):
                self.add_log(db, job_id, message)

    def finish(self, job_id, state, message, *, error=None, result=None):
        # Resolve a control request racing with the last unit of processing.
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT control,result FROM jobs WHERE id=? AND state='running'", (job_id,)).fetchone()
            if not row:
                return
            requested = {
                "pause": ("paused", "Đã tạm dừng. Có thể tiếp tục từ dữ liệu đã lưu."),
                "cancel": ("cancelled", "Đã hủy tác vụ."),
            }.get(row["control"])
            if requested:
                state, message = requested
                error = None
            payload = json.dumps(result, ensure_ascii=False) if result is not None else row["result"]
            db.execute(
                """UPDATE jobs SET state=?,message=?,error=?,result=?,updated_at=?,control=NULL,
                   progress=CASE WHEN ?='completed' THEN 100 ELSE progress END WHERE id=?""",
                (state, message, error, payload, timestamp(), state, job_id),
            )
            self.add_log(db, job_id, message)
