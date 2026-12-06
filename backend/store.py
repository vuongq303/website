"""MySQL accounts, upload reservations, job state, and stage leases."""

import hashlib
import json
import os
from contextlib import contextmanager
from datetime import datetime, timezone
from urllib.parse import unquote, urlsplit
from uuid import uuid4

import pymysql
from pymysql.cursors import DictCursor


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class QuotaExceeded(ValueError):
    """The account has insufficient space to reserve an upload."""


_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS users (
        id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
        email VARCHAR(254) COLLATE utf8mb4_bin NOT NULL UNIQUE,
        password_hash VARCHAR(255) NOT NULL,
        role ENUM('admin', 'user') NOT NULL,
        quota_bytes BIGINT NOT NULL CHECK (quota_bytes > 0),
        created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS sessions (
        token_hash BINARY(32) PRIMARY KEY,
        user_id BIGINT UNSIGNED NOT NULL,
        expires_at DATETIME(6) NOT NULL,
        INDEX sessions_expiry (expires_at),
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS jobs (
        id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin PRIMARY KEY,
        owner_id BIGINT UNSIGNED NOT NULL,
        name TEXT NOT NULL,
        source_name VARCHAR(255) NOT NULL,
        state VARCHAR(24) NOT NULL,
        stage VARCHAR(32) NOT NULL DEFAULT '',
        progress DOUBLE NOT NULL DEFAULT 0 CHECK (progress BETWEEN 0 AND 100),
        processed_seconds DOUBLE NOT NULL DEFAULT 0 CHECK (processed_seconds >= 0),
        message TEXT NOT NULL,
        error TEXT,
        options JSON NOT NULL DEFAULT (JSON_OBJECT()),
        metadata JSON NOT NULL DEFAULT (JSON_OBJECT()),
        result JSON NOT NULL DEFAULT (JSON_OBJECT()),
        created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
        updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
        queued_at DATETIME(6),
        started_at DATETIME(6),
        elapsed_seconds DOUBLE NOT NULL DEFAULT 0,
        stage_started_at DATETIME(6),
        control ENUM('pause', 'cancel'),
        INDEX jobs_queue (state, queued_at, id),
        INDEX jobs_owner (owner_id, created_at DESC, id),
        FOREIGN KEY (owner_id) REFERENCES users(id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS uploads (
        id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin PRIMARY KEY,
        owner_id BIGINT UNSIGNED NOT NULL,
        source_name TEXT NOT NULL,
        size BIGINT NOT NULL CHECK (size > 0),
        `offset` BIGINT NOT NULL DEFAULT 0,
        state ENUM('receiving', 'finalized', 'cancelled', 'expired') NOT NULL,
        job_id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin UNIQUE,
        created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
        updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
        CHECK (`offset` BETWEEN 0 AND size),
        INDEX uploads_owner (owner_id, state),
        INDEX uploads_expiry (state, updated_at),
        FOREIGN KEY (owner_id) REFERENCES users(id),
        FOREIGN KEY (job_id) REFERENCES jobs(id) ON DELETE SET NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS logs (
        seq BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
        job_id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
        time DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
        message TEXT NOT NULL,
        INDEX logs_job (job_id, seq),
        FOREIGN KEY (job_id) REFERENCES jobs(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS job_stages (
        job_id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
        generation VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
        stage VARCHAR(32) NOT NULL,
        stage_index INT UNSIGNED NOT NULL,
        state ENUM('pending', 'running', 'completed', 'paused', 'cancelled', 'failed') NOT NULL,
        active_slot TINYINT AS (CASE WHEN state IN ('pending', 'running') THEN 1 END) STORED,
        attempt INT UNSIGNED NOT NULL DEFAULT 0,
        claim_id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin,
        lease_until DATETIME(6),
        dispatch_after DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
        result JSON NOT NULL DEFAULT (JSON_OBJECT()),
        message TEXT NOT NULL DEFAULT (''),
        error TEXT,
        created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
        updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
        started_at DATETIME(6),
        finished_at DATETIME(6),
        PRIMARY KEY (job_id, generation, stage_index),
        UNIQUE (job_id, generation, stage),
        UNIQUE (job_id, active_slot),
        INDEX job_stages_dispatch (state, dispatch_after),
        INDEX job_stages_lease (state, lease_until),
        FOREIGN KEY (job_id) REFERENCES jobs(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
)

_JOB_FIELDS = {
    "name", "state", "stage", "progress", "processed_seconds", "message", "error",
    "options", "metadata", "result", "queued_at", "started_at", "elapsed_seconds", "stage_started_at", "control",
}
_JSON_FIELDS = {"options", "metadata", "result"}
_CONTROLS = {
    "pause": ("paused", "Đã tạm dừng. Có thể tiếp tục từ dữ liệu đã lưu."),
    "cancel": ("cancelled", "Đã hủy tác vụ."),
}


def _record(row):
    if row is None:
        return None
    record = {}
    for key, value in row.items():
        if isinstance(value, datetime):
            value = value.replace(tzinfo=timezone.utc).isoformat(timespec="microseconds")
        elif key in _JSON_FIELDS and isinstance(value, str):
            value = json.loads(value)
        record[key] = value
    return record


def _elapsed(row, end):
    started = row["stage_started_at"]
    return row["elapsed_seconds"] + (max(0, (end - started).total_seconds()) if started else 0)


def _job_record(row):
    job = _record(row)
    if job and row["state"] == "running":
        job["elapsed_seconds"] = _elapsed(row, datetime.now(timezone.utc).replace(tzinfo=None))
    return job


def _db_time(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if value is not None and value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


class _Connection:
    def __init__(self, connection):
        self.connection = connection

    def execute(self, query, params=()):
        cursor = self.connection.cursor()
        cursor.execute(query, params)
        return cursor

    def commit(self):
        self.connection.commit()


class Store:
    def __init__(self, dsn=None):
        self.dsn = dsn or os.getenv("DATABASE_URL")

    @contextmanager
    def connect(self):
        if self.dsn:
            url = urlsplit(self.dsn)
            if url.scheme not in {"mysql", "mysql+pymysql"} or not url.hostname or not url.path.strip("/"):
                raise ValueError("DATABASE_URL phải có dạng mysql://user:password@host:port/database.")
            settings = {
                "host": url.hostname, "port": url.port or 3306, "database": unquote(url.path.lstrip("/")),
                "user": unquote(url.username or ""), "password": unquote(url.password or ""),
            }
        else:
            settings = {
                "host": os.getenv("MYSQL_HOST", "127.0.0.1"), "port": int(os.getenv("MYSQL_PORT", "3306")),
                "database": os.getenv("MYSQL_DATABASE", "vietdub"), "user": os.getenv("MYSQL_USER", "vietdub"),
                "password": os.getenv("MYSQL_PASSWORD", ""),
            }
        if ssl_ca := os.getenv("MYSQL_SSL_CA"):
            settings.update(ssl_ca=ssl_ca, ssl_verify_cert=True, ssl_verify_identity=True)
        connection = pymysql.connect(
            **settings, charset="utf8mb4", cursorclass=DictCursor, binary_prefix=True, connect_timeout=5,
            autocommit=False, init_command="SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED",
        )
        db = _Connection(connection)
        try:
            db.execute("SET time_zone = '+00:00'")
            yield db
            connection.commit()
        except BaseException:
            if connection.open:
                try:
                    connection.rollback()
                except pymysql.Error:
                    # A lost connection already ends the transaction on the server.
                    pass
            raise
        finally:
            if connection.open:
                connection.close()

    def initialize(self):
        with self.connect() as db:
            # API, worker, and scheduler may start together on a fresh database.
            database = db.execute("SELECT DATABASE() AS name").fetchone()["name"]
            lock = "vietdub:schema:" + hashlib.sha256(database.encode()).hexdigest()[:32]
            if db.execute("SELECT GET_LOCK(%s, 30) AS acquired", (lock,)).fetchone()["acquired"] != 1:
                raise RuntimeError("Không thể khóa MySQL để khởi tạo bảng dữ liệu.")
            try:
                for statement in _SCHEMA:
                    db.execute(statement)
            finally:
                db.execute("SELECT RELEASE_LOCK(%s)", (lock,))

    @staticmethod
    def add_log(db, job_id, message):
        db.execute("INSERT INTO logs(job_id, message) VALUES (%s, %s)", (job_id, message))

    def _job(self, db, job_id, owner_id=None, *, lock=False):
        query = "SELECT * FROM jobs WHERE id = %s"
        params = [job_id]
        if owner_id is not None:
            query += " AND owner_id = %s"
            params.append(owner_id)
        if lock:
            query += " FOR UPDATE"
        row = db.execute(query, params).fetchone()
        if row is not None:
            for key in _JSON_FIELDS:
                row[key] = json.loads(row[key])
        return row

    def _describe(self, db, row, logs=False):
        job = _job_record(row)
        if logs and job is not None:
            entries = db.execute(
                "SELECT time, message FROM logs WHERE job_id = %s ORDER BY seq DESC LIMIT 200",
                (job["id"],),
            ).fetchall()
            job["logs"] = [_record(entry) for entry in reversed(entries)]
            job["stages"] = self._stage_history(db, job["id"])
        return job

    def get(self, job_id, logs=False, *, owner_id=None):
        with self.connect() as db:
            return self._describe(db, self._job(db, job_id, owner_id), logs)

    @contextmanager
    def lock_job(self, job_id, owner_id=None):
        with self.connect() as db:
            yield db, _record(self._job(db, job_id, owner_id, lock=True))

    def list(self, *, owner_id=None, states=None, limit=None, offset=0):
        filters, params = [], []
        if owner_id is not None:
            filters.append("owner_id = %s")
            params.append(owner_id)
        if states is not None:
            states = tuple(states)
            if not states:
                return []
            filters.append("state IN (" + ", ".join(["%s"] * len(states)) + ")")
            params.extend(states)
        query = "SELECT * FROM jobs"
        if filters:
            query += " WHERE " + " AND ".join(filters)
        query += " ORDER BY created_at DESC, id DESC"
        if limit is not None or offset:
            query += " LIMIT %s"
            params.append(limit if limit is not None else 18446744073709551615)
        if offset:
            query += " OFFSET %s"
            params.append(offset)
        with self.connect() as db:
            return [_job_record(row) for row in db.execute(query, params)]

    def queue_positions(self):
        with self.connect() as db:
            rows = db.execute(
                """SELECT id, row_number() OVER (ORDER BY queued_at, id) AS position
                   FROM jobs WHERE state = 'queued'"""
            )
            return {row["id"]: row["position"] for row in rows}

    def stages(self, job_id, *, owner_id=None):
        with self.connect() as db:
            if self._job(db, job_id, owner_id) is None:
                return []
            return self._stage_history(db, job_id)

    @staticmethod
    def _stage_history(db, job_id):
        rows = db.execute(
            """SELECT stage, stage_index, generation, state, attempt, result, message, error,
                      created_at, updated_at, started_at, finished_at
               FROM job_stages WHERE job_id = %s
               ORDER BY created_at DESC, stage_index DESC LIMIT 200""",
            (job_id,),
        ).fetchall()
        return [_record(row) for row in reversed(rows)]

    def _change_job(self, db, job_id, changes):
        unknown = changes.keys() - _JOB_FIELDS
        if unknown:
            raise ValueError(f"Unknown job fields: {', '.join(sorted(unknown))}")
        assignments, params = [], []
        for key, value in changes.items():
            assignments.append(f"`{key}` = %s")
            if key in _JSON_FIELDS:
                value = _json(value)
            elif key.endswith("_at"):
                value = _db_time(value)
            params.append(value)
        assignments.append("updated_at = NOW(6)")
        query = "UPDATE jobs SET " + ", ".join(assignments) + " WHERE id = %s"
        db.execute(query, (*params, job_id))

    @staticmethod
    def _discard_pending(db, job_id, state):
        task_state = state if state in {"paused", "failed"} else "cancelled"
        db.execute(
            """UPDATE job_stages
               SET state = %s, updated_at = NOW(6), finished_at = NOW(6), claim_id = NULL, lease_until = NULL
               WHERE job_id = %s AND state = 'pending'""",
            (task_state, job_id),
        )

    def update(self, job_id, states, *, owner_id=None, log=None, **changes):
        with self.lock_job(job_id, owner_id) as (db, job):
            return self.update_locked(db, job, states, log=log, **changes)

    def update_locked(self, db, job, states, *, log=None, **changes):
        if not job or job["state"] not in states:
            return False
        job_id = job["id"]
        self._change_job(db, job_id, changes)
        new_state = changes.get("state")
        if new_state and new_state not in {"queued", "running"}:
            self._discard_pending(db, job_id, new_state)
        if log:
            self.add_log(db, job_id, log)
        return True

    def create_upload(self, upload_id, owner_id, source_name, size):
        with self.connect() as db:
            account = db.execute("SELECT quota_bytes FROM users WHERE id = %s FOR UPDATE", (owner_id,)).fetchone()
            if account is None:
                raise ValueError("Tài khoản không tồn tại.")
            used = db.execute(
                """SELECT COALESCE(sum(size), 0) AS used FROM uploads
                   WHERE owner_id = %s AND state IN ('receiving', 'finalized')""",
                (owner_id,),
            ).fetchone()["used"]
            if size > account["quota_bytes"] - used:
                raise QuotaExceeded("Không còn đủ dung lượng tải lên cho tài khoản này.")
            db.execute(
                """INSERT INTO uploads(id, owner_id, source_name, size, state)
                   VALUES (%s, %s, %s, %s, 'receiving')""",
                (upload_id, owner_id, source_name, size),
            )
            return _record(db.execute("SELECT * FROM uploads WHERE id = %s", (upload_id,)).fetchone())

    def get_upload(self, upload_id, owner_id):
        with self.connect() as db:
            return _record(db.execute(
                "SELECT * FROM uploads WHERE id = %s AND owner_id = %s", (upload_id, owner_id)
            ).fetchone())

    @contextmanager
    def lock_upload(self, upload_id, owner_id):
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM uploads WHERE id = %s AND owner_id = %s FOR UPDATE", (upload_id, owner_id)
            ).fetchone()
            yield db, _record(row)

    @staticmethod
    def advance_upload(db, upload_id, offset):
        updated = db.execute(
            """UPDATE uploads SET `offset` = %s, updated_at = NOW(6)
               WHERE id = %s AND state = 'receiving' AND `offset` <= %s AND %s <= size""",
            (offset, upload_id, offset, offset),
        ).rowcount
        return _record(db.execute("SELECT * FROM uploads WHERE id = %s", (upload_id,)).fetchone()) if updated else None

    def stale_uploads(self, expire_before, *, limit=100):
        with self.connect() as db:
            rows = db.execute(
                """SELECT * FROM uploads WHERE state = 'receiving' AND updated_at < %s
                   ORDER BY updated_at LIMIT %s""",
                (_db_time(expire_before), limit),
            )
            return [_record(row) for row in rows]

    @staticmethod
    def abandon_upload(db, upload_id, *, state="cancelled"):
        if state not in {"cancelled", "expired"}:
            raise ValueError("Invalid abandoned upload state")
        return bool(db.execute(
            """UPDATE uploads SET state = %s, updated_at = NOW(6)
               WHERE id = %s AND state = 'receiving'""",
            (state, upload_id),
        ).rowcount)

    def cancel_upload(self, upload_id, owner_id):
        with self.lock_upload(upload_id, owner_id) as (db, upload):
            return upload is not None and self.abandon_upload(db, upload_id)

    def finalize_upload(self, db, upload, job_id, source_name):
        if upload is None:
            return None
        if upload["state"] == "finalized":
            return _record(self._job(db, upload["job_id"], upload["owner_id"]))
        if upload["state"] != "receiving" or upload["offset"] != upload["size"]:
            return None
        message = "Đã tải video lên. Đang chờ đọc thông tin."
        db.execute(
            """INSERT INTO jobs(id, owner_id, name, source_name, state, stage, queued_at, message)
               VALUES (%s, %s, %s, %s, 'queued', 'probe', NOW(6), %s)""",
            (job_id, upload["owner_id"], upload["source_name"], source_name, message),
        )
        self._insert_stage(db, job_id, "probe", 0)
        db.execute(
            "UPDATE uploads SET state = 'finalized', job_id = %s, updated_at = NOW(6) WHERE id = %s",
            (job_id, upload["id"]),
        )
        self.add_log(db, job_id, message)
        return _record(self._job(db, job_id, upload["owner_id"]))

    @staticmethod
    def _insert_stage(db, job_id, stage, index, generation=None):
        generation = generation or uuid4().hex
        db.execute(
            """INSERT INTO job_stages(job_id, generation, stage, stage_index, state)
               VALUES (%s, %s, %s, %s, 'pending')""",
            (job_id, generation, stage, index),
        )
        return _record(db.execute(
            "SELECT * FROM job_stages WHERE job_id = %s AND generation = %s AND stage_index = %s",
            (job_id, generation, index),
        ).fetchone())

    def enqueue(self, job_id, states, stage, stage_index, *, owner_id=None, log=None, **changes):
        with self.lock_job(job_id, owner_id) as (db, job):
            return self.enqueue_locked(db, job, states, stage, stage_index, log=log, **changes)

    def enqueue_locked(self, db, job, states, stage, stage_index, *, log=None, **changes):
        if not job or job["state"] not in states or job["state"] == "running":
            return None
        job_id = job["id"]
        self._discard_pending(db, job_id, "cancelled")
        changes.update(state="queued", stage=stage, queued_at=timestamp(), control=None)
        self._change_job(db, job_id, changes)
        if log:
            self.add_log(db, job_id, log)
        return self._insert_stage(db, job_id, stage, stage_index)

    def schedule_stage(self, job_id, stage, index, *, generation=None):
        with self.connect() as db:
            job = self._job(db, job_id, lock=True)
            if not job or job["state"] != "queued":
                return None
            active = db.execute(
                "SELECT 1 FROM job_stages WHERE job_id = %s AND state IN ('pending', 'running')",
                (job_id,),
            ).fetchone()
            if active:
                return None
            self._change_job(db, job_id, {"stage": stage})
            return self._insert_stage(db, job_id, stage, index, generation)

    def pending_stages(self):
        with self.connect() as db:
            rows = db.execute(
                """SELECT s.* FROM job_stages s JOIN jobs j ON j.id = s.job_id
                   WHERE s.state = 'pending' AND j.state = 'queued'
                   ORDER BY j.queued_at, s.created_at"""
            )
            return [_record(row) for row in rows]

    def reserve_dispatches(self, *, limit=100, delay_seconds=20):
        with self.connect() as db:
            # The dispatch index lets LIMIT stop locking once this batch is full.
            rows = db.execute(
                """SELECT s.* FROM job_stages s FORCE INDEX (job_stages_dispatch)
                   WHERE s.state = 'pending' AND s.dispatch_after <= NOW(6)
                     AND EXISTS (SELECT 1 FROM jobs j WHERE j.id = s.job_id AND j.state = 'queued')
                   ORDER BY s.dispatch_after, s.job_id
                   LIMIT %s FOR UPDATE OF s SKIP LOCKED""",
                (limit,),
            ).fetchall()
            for row in rows:
                db.execute(
                    """UPDATE job_stages SET dispatch_after = TIMESTAMPADD(SECOND, %s, NOW(6))
                       WHERE job_id = %s AND generation = %s AND stage_index = %s""",
                    (delay_seconds, row["job_id"], row["generation"], row["stage_index"]),
                )
            return [_record(row) for row in rows]

    def claim_stage(self, job_id, stage, generation, claim_id, *, lease_seconds=120):
        with self.connect() as db:
            job = self._job(db, job_id, lock=True)
            if not job or job["state"] != "queued" or job["stage"] != stage:
                return None
            changed = db.execute(
                """UPDATE job_stages
                   SET state = 'running', attempt = attempt + 1, claim_id = %s,
                       lease_until = TIMESTAMPADD(SECOND, %s, SYSDATE(6)), updated_at = SYSDATE(6),
                       started_at = SYSDATE(6)
                   WHERE job_id = %s AND stage = %s AND generation = %s AND state = 'pending'""",
                (claim_id, lease_seconds, job_id, stage, generation),
            ).rowcount
            if not changed:
                return None
            db.execute(
                """UPDATE jobs SET state = 'running', control = NULL, updated_at = SYSDATE(6),
                       started_at = COALESCE(started_at, SYSDATE(6)), stage_started_at = SYSDATE(6)
                   WHERE id = %s""",
                (job_id,),
            )
            task = db.execute(
                "SELECT stage_index, attempt FROM job_stages WHERE job_id = %s AND stage = %s AND generation = %s",
                (job_id, stage, generation),
            ).fetchone()
            self.add_log(db, job_id, f"Bắt đầu công đoạn {stage}.")
            return {**_job_record(self._job(db, job_id)), **task, "generation": generation}

    def heartbeat_stage(self, job_id, stage, generation, claim_id, *, lease_seconds=120):
        with self.connect() as db:
            return bool(db.execute(
                """UPDATE job_stages SET lease_until = TIMESTAMPADD(SECOND, %s, SYSDATE(6))
                   WHERE job_id = %s AND stage = %s AND generation = %s AND claim_id = %s
                     AND state = 'running' AND lease_until > SYSDATE(6)""",
                (lease_seconds, job_id, stage, generation, claim_id),
            ).rowcount)

    @staticmethod
    def _running_stage(db, job_id, stage, generation, claim_id):
        return db.execute(
            """SELECT * FROM job_stages
               WHERE job_id = %s AND stage = %s AND generation = %s AND claim_id = %s
                 AND state = 'running' AND lease_until > SYSDATE(6)
               FOR UPDATE""",
            (job_id, stage, generation, claim_id),
        ).fetchone()

    def report(self, job_id, stage, progress, message, processed_seconds, *, generation=None, claim_id=None):
        with self.connect() as db:
            job = self._job(db, job_id, lock=True)
            if not job or job["state"] != "running":
                return False
            if generation is not None and self._running_stage(db, job_id, job["stage"], generation, claim_id) is None:
                return False
            changes = {"progress": progress, "message": message}
            if processed_seconds is not None:
                changes["processed_seconds"] = processed_seconds
            self._change_job(db, job_id, changes)
            if job["message"] != message:
                self.add_log(db, job_id, message)
            return True

    def finish_stage(
        self, job_id, stage, generation, claim_id, *, result=None, next_stage=None,
        state=None, message=None, error=None, metadata=None,
    ):
        with self.connect() as db:
            job = self._job(db, job_id, lock=True)
            if not job or job["state"] != "running" or self._running_stage(
                db, job_id, stage, generation, claim_id
            ) is None:
                return False
            if job["control"] in _CONTROLS:
                state, message = _CONTROLS[job["control"]]
                next_stage, error = None, None
            final_state = state or ("queued" if next_stage else "completed")
            message = message or f"Đã hoàn thành công đoạn {stage}."
            task_state = final_state if final_state in {"paused", "cancelled", "failed"} else "completed"
            if final_state == "queued" and next_stage is None:
                task_state = "pending"
            db.execute(
                """UPDATE job_stages
                   SET state = %s, result = %s, message = %s, error = %s,
                       updated_at = NOW(6), finished_at = CASE WHEN %s = 'pending' THEN NULL ELSE NOW(6) END,
                       claim_id = NULL, lease_until = NULL, dispatch_after = NOW(6)
                   WHERE job_id = %s AND stage = %s AND generation = %s""",
                (task_state, _json(result or {}), message, error, task_state, job_id, stage, generation),
            )
            changes = {
                "state": final_state, "message": message, "error": error, "control": None,
                "elapsed_seconds": _elapsed(job, datetime.now(timezone.utc).replace(tzinfo=None)),
                "stage_started_at": None,
            }
            if metadata is not None:
                changes["metadata"] = {**job["metadata"], **metadata}
            if result is not None:
                changes["result"] = {**job["result"], **result}
            if final_state == "queued":
                changes["queued_at"] = timestamp()
                if next_stage:
                    next_name, next_index = next_stage
                    self._insert_stage(db, job_id, next_name, next_index, generation)
                    changes["stage"] = next_name
            if final_state == "completed":
                changes["progress"] = 100
            elif final_state == "draft":
                changes.update(progress=0, processed_seconds=0, elapsed_seconds=0, started_at=None, queued_at=None)
            self._change_job(db, job_id, changes)
            self.add_log(db, job_id, message)
            return True

    def recover_stages(self, *, limit=100):
        with self.connect() as db:
            candidates = db.execute(
                """SELECT j.id, j.control, j.elapsed_seconds, j.stage_started_at, s.stage, s.generation, s.lease_until
                   FROM jobs j
                   JOIN job_stages s ON s.job_id = j.id
                   WHERE j.state = 'running' AND s.state = 'running' AND s.lease_until <= NOW(6)
                   ORDER BY s.lease_until, j.id LIMIT %s FOR UPDATE OF j SKIP LOCKED""",
                (limit,),
            ).fetchall()
            count = 0
            for job in candidates:
                state, message = _CONTROLS.get(
                    job["control"], ("queued", "Đã đưa công đoạn chưa hoàn thành trở lại hàng đợi.")
                )
                task_state = "pending" if state == "queued" else state
                changed = db.execute(
                    """UPDATE job_stages
                       SET state = %s, message = %s, lease_until = NULL, claim_id = NULL,
                           dispatch_after = NOW(6), updated_at = NOW(6),
                           finished_at = CASE WHEN %s = 'pending' THEN NULL ELSE NOW(6) END
                       WHERE job_id = %s AND stage = %s AND generation = %s
                         AND state = 'running' AND lease_until <= NOW(6)""",
                    (task_state, message, task_state, job["id"], job["stage"], job["generation"]),
                ).rowcount
                if changed:
                    changes = {
                        "state": state, "control": None, "message": message,
                        "elapsed_seconds": _elapsed(job, job["lease_until"]), "stage_started_at": None,
                    }
                    if state == "queued":
                        changes["queued_at"] = timestamp()
                    self._change_job(db, job["id"], changes)
                    self.add_log(db, job["id"], message)
                    count += 1
            return count
