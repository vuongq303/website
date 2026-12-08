"""MySQL accounts, upload reservations, job state, and stage leases."""

import hashlib
import json
import os
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from functools import cached_property
from pathlib import Path
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from sqlalchemy import create_engine, event
from sqlalchemy.engine import URL
from sqlalchemy.exc import DBAPIError

from .db_models import COMPATIBLE_JOB_COLUMNS, add_column_statement, create_statement, metadata


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class QuotaExceeded(ValueError):
    """The account has insufficient space to reserve an upload."""


class DatabaseConfigurationError(ValueError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


class DatabaseVersionError(RuntimeError):
    """The server is outside the supported MySQL versions."""


class DatabaseSchemaError(RuntimeError):
    """A schema incompatibility prevents additive initialization."""


_MIGRATIONS = Path(__file__).resolve().parent.parent / "database" / "migrations"
DEFAULT_MYSQL_HOST = "127.0.0.1"
DEFAULT_MYSQL_PORT = 3306
DEFAULT_MYSQL_DATABASE = "ai_video_translator"


def migration_files():
    files = sorted(_MIGRATIONS.glob("[0-9][0-9][0-9][0-9]_*.sql"))
    if not files:
        raise RuntimeError("Thiếu các tệp migration của MySQL.")
    return {int(path.name.split("_", 1)[0]): path for path in files}


def require_mysql_version(version):
    try:
        version_numbers = tuple(int(value) for value in version.split("-", 1)[0].split(".")[:3])
    except (AttributeError, ValueError):
        raise DatabaseVersionError from None
    if "mariadb" in version.lower() or version_numbers < (8, 0, 16):
        raise DatabaseVersionError


def mysql_url(dsn=None):
    dsn = dsn or os.getenv("DATABASE_URL")
    try:
        if dsn:
            parsed = urlsplit(dsn)
            if (
                parsed.scheme not in {"mysql", "mysql+pymysql"}
                or not parsed.hostname or not parsed.path.strip("/") or parsed.fragment
            ):
                raise ValueError
            host, database = parsed.hostname, unquote(parsed.path.lstrip("/"))
            port = parsed.port if parsed.port is not None else DEFAULT_MYSQL_PORT
            username = unquote(parsed.username or "")
            password = unquote(parsed.password) if parsed.password is not None else None
        else:
            host = os.getenv("MYSQL_HOST", DEFAULT_MYSQL_HOST).strip()
            port = int(os.getenv("MYSQL_PORT", str(DEFAULT_MYSQL_PORT)))
            database = os.getenv("MYSQL_DATABASE", DEFAULT_MYSQL_DATABASE).strip()
            username, password = os.getenv("MYSQL_USER", ""), os.getenv("MYSQL_PASSWORD")
        if not host or not database or not 1 <= port <= 65535:
            raise ValueError
    except ValueError:
        raise DatabaseConfigurationError("invalid_configuration") from None
    if not username.strip() or password is None:
        raise DatabaseConfigurationError("missing_configuration")
    return URL.create(
        "mysql+pymysql", username=username, password=password, host=host, port=port,
        database=database, query={"charset": "utf8mb4"},
    )

_JOB_FIELDS = {
    "name", "state", "stage", "progress", "processed_seconds", "message", "error",
    "options", "metadata", "result", "queued_at", "started_at", "elapsed_seconds", "stage_started_at", "control",
}
_JSON_FIELDS = {"options", "metadata", "result", "resources", "payload"}
_JOB_JSON_FIELDS = {"options", "metadata", "result"}
_CONTROLS = {
    "pause": ("paused", "Đã tạm dừng. Có thể tiếp tục từ dữ liệu đã lưu."),
    "cancel": ("cancelled", "Đã hủy tác vụ."),
}
_PREVIEW_RETRY_STATES = {"failed", "cancelled"}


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


class _Result:
    def __init__(self, result):
        self.result = result

    @property
    def rowcount(self):
        return self.result.rowcount

    @property
    def lastrowid(self):
        return self.result.lastrowid

    def fetchone(self):
        row = self.result.mappings().fetchone()
        return dict(row) if row is not None else None

    def fetchall(self):
        return list(self)

    def __iter__(self):
        return (dict(row) for row in self.result.mappings())


class _Connection:
    def __init__(self, connection):
        self.connection = connection

    def execute(self, query, params=()):
        try:
            return _Result(self.connection.exec_driver_sql(query, tuple(params)))
        except DBAPIError as error:
            raise error.orig from error

    def executemany(self, query, parameters):
        if parameters:
            try:
                self.connection.exec_driver_sql(query, parameters)
            except DBAPIError as error:
                raise error.orig from error

    def commit(self):
        self.connection.commit()

    def get_lock(self, name, timeout=0):
        return self.execute("SELECT GET_LOCK(%s, %s) AS acquired", (name, timeout)).fetchone()["acquired"] == 1

    def release_lock(self, name):
        self.execute("SELECT RELEASE_LOCK(%s)", (name,)).fetchone()

    @contextmanager
    def advisory_lock(self, name, timeout=0):
        acquired = self.get_lock(name, timeout=timeout)
        try:
            yield acquired
        finally:
            if acquired and not self.connection.invalidated:
                self.release_lock(name)


class Store:
    def __init__(self, dsn=None):
        self.dsn = dsn

    @cached_property
    def engine(self):
        url = mysql_url(self.dsn)
        connect_args = {"connect_timeout": 5, "binary_prefix": True}
        if ssl_ca := os.getenv("MYSQL_SSL_CA"):
            connect_args.update(ssl_ca=ssl_ca, ssl_verify_cert=True, ssl_verify_identity=True)
        try:
            pool_size = int(os.getenv("MYSQL_POOL_SIZE", "5"))
            max_overflow = int(os.getenv("MYSQL_MAX_OVERFLOW", "10"))
            if pool_size < 1 or max_overflow < 0:
                raise ValueError
        except ValueError:
            raise DatabaseConfigurationError("invalid_configuration") from None
        engine = create_engine(
            url,
            connect_args=connect_args, isolation_level="READ COMMITTED", pool_pre_ping=True,
            pool_size=pool_size, max_overflow=max_overflow,
            pool_timeout=30, pool_recycle=1800, pool_reset_on_return=None,
        )

        @event.listens_for(engine, "connect")
        def set_session_timezone(connection, _record):
            with connection.cursor() as cursor:
                cursor.execute("SET time_zone = '+00:00'")

        @event.listens_for(engine, "reset")
        def reset_connection(connection, _record, state):
            if not state.terminate_only:
                connection.rollback()
                with connection.cursor() as cursor:
                    cursor.execute("SELECT RELEASE_ALL_LOCKS()")
                    cursor.fetchone()
                connection.rollback()

        return engine

    @contextmanager
    def connect(self):
        try:
            with self.engine.connect() as connection:
                yield _Connection(connection)
                connection.commit()
        except DBAPIError as error:
            raise error.orig from error

    def close(self):
        engine = self.__dict__.pop("engine", None)
        if engine is not None:
            engine.dispose()

    def initialize(self):
        with self.connect() as db:
            server = db.execute("SELECT DATABASE() AS name, VERSION() AS version").fetchone()
            require_mysql_version(server["version"])
            lock = "vietdub:schema:" + hashlib.sha256(server["name"].encode()).hexdigest()[:32]
            with db.advisory_lock(lock, timeout=30) as acquired:
                if not acquired:
                    raise RuntimeError("Không thể khóa MySQL để khởi tạo bảng dữ liệu.")
                tables = {row["name"]: row["type"] for row in db.execute(
                    """SELECT TABLE_NAME AS name, TABLE_TYPE AS type
                       FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE()"""
                )}
                for name in metadata.tables:
                    if name in tables and tables[name] != "BASE TABLE":
                        raise DatabaseSchemaError(f"Đối tượng {name} phải là bảng MySQL.")
                migrations = migration_files()
                applied = set()
                if "schema_migrations" in tables:
                    applied = {row["version"] for row in db.execute("SELECT version FROM schema_migrations")}
                    if applied - migrations.keys():
                        raise DatabaseSchemaError("Database đã áp dụng migration của một phiên bản ứng dụng mới hơn.")
                for table in metadata.sorted_tables:
                    if table.name not in tables:
                        db.execute(create_statement(table))
                job_columns = {row["name"] for row in db.execute(
                    """SELECT COLUMN_NAME AS name FROM information_schema.COLUMNS
                       WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'jobs'"""
                )}
                for column in COMPATIBLE_JOB_COLUMNS:
                    if column.name not in job_columns:
                        db.execute(add_column_statement(column))
                for number, path in migrations.items():
                    if number not in applied:
                        # Each plain SQL statement ends with a semicolon at the end of a line.
                        for statement in path.read_text(encoding="utf-8").split(";\n"):
                            if statement.strip():
                                db.execute(statement.strip())
                        db.commit()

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
            for key in _JOB_JSON_FIELDS:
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

    def get(self, job_id, logs=False, *, owner_id=None, db=None):
        with (self.connect() if db is None else nullcontext(db)) as connection:
            return self._describe(connection, self._job(connection, job_id, owner_id), logs)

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
        self.save_files(job_id, [{
            "kind": "source", "storage": "originals", "filename": source_name, "size_bytes": upload["size"],
        }], db=db)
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

    def claim_next_stage(self, worker_id, claim_id, *, lease_seconds=120, preferred_job_id=None):
        with self.connect() as db:
            ready = """ AND EXISTS (SELECT 1 FROM job_stages s
                       WHERE s.job_id = j.id AND s.state = 'pending' AND s.stage = j.stage
                         AND s.dispatch_after <= NOW(6))"""
            selected = None
            if preferred_job_id:
                selected = db.execute(
                    "SELECT j.id FROM jobs j WHERE j.id = %s AND j.state = 'queued'" + ready
                    + " FOR UPDATE OF j SKIP LOCKED",
                    (preferred_job_id,),
                ).fetchone()
            if not selected:
                selected = db.execute(
                    "SELECT j.id FROM jobs j FORCE INDEX (jobs_queue) WHERE j.state = 'queued'" + ready
                    + " ORDER BY j.queued_at, j.id LIMIT 1 FOR UPDATE OF j SKIP LOCKED"
                ).fetchone()
            if not selected:
                return None
            job = self._job(db, selected["id"])
            ticket = db.execute(
                "SELECT generation FROM job_stages WHERE job_id = %s AND stage = %s AND state = 'pending'",
                (job["id"], job["stage"]),
            ).fetchone()
            if not ticket:
                return None
            result = self._claim_stage(db, job, job["stage"], ticket["generation"], claim_id, lease_seconds)
            if result:
                result["worker_id"] = worker_id
            return result

    def claim_stage(self, job_id, stage, generation, claim_id, *, lease_seconds=120):
        with self.connect() as db:
            job = self._job(db, job_id, lock=True)
            return self._claim_stage(db, job, stage, generation, claim_id, lease_seconds)

    def _claim_stage(self, db, job, stage, generation, claim_id, lease_seconds):
        if not job or job["state"] != "queued" or job["stage"] != stage:
            return None
        job_id = job["id"]
        changed = db.execute(
            """UPDATE job_stages
               SET state = 'running', attempt = attempt + 1, claim_id = %s,
                   lease_until = TIMESTAMPADD(SECOND, %s, SYSDATE(6)), updated_at = SYSDATE(6),
                   started_at = SYSDATE(6)
               WHERE job_id = %s AND stage = %s AND generation = %s AND state = 'pending'
                 AND dispatch_after <= SYSDATE(6)""",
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
        state=None, message=None, error=None, metadata=None, retry_delay=0, timeline=None, files=None,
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
                       claim_id = NULL, lease_until = NULL, dispatch_after = TIMESTAMPADD(SECOND, %s, NOW(6))
                   WHERE job_id = %s AND stage = %s AND generation = %s""",
                (task_state, _json(result or {}), message, error, task_state, retry_delay, job_id, stage, generation),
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
            if timeline is not None:
                self.save_timeline(job_id, timeline, db=db)
            if files is not None:
                self.save_files(job_id, files, db=db, replace_subtitles=stage == "subtitles")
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

    def heartbeat_worker(
        self, worker_id, *, hostname, pid, state, active_job_id=None, stage=None, resources=None,
    ):
        with self.connect() as db:
            db.execute(
                """INSERT INTO worker_heartbeats(id, hostname, pid, state, active_job_id, stage, resources)
                   VALUES (%s, %s, %s, %s, %s, %s, %s)
                   ON DUPLICATE KEY UPDATE hostname = VALUES(hostname), pid = VALUES(pid),
                       state = VALUES(state), active_job_id = VALUES(active_job_id), stage = VALUES(stage),
                       resources = VALUES(resources), last_seen = NOW(6)""",
                (worker_id, hostname, pid, state, active_job_id, stage, _json(resources or {})),
            )

    def list_workers(self, *, max_age=90):
        with self.connect() as db:
            rows = db.execute(
                """SELECT *, last_seen > TIMESTAMPADD(SECOND, -%s, NOW(6)) AS recent
                   FROM worker_heartbeats ORDER BY last_seen DESC LIMIT 200""",
                (max_age,),
            ).fetchall()
        workers = []
        for row in rows:
            recent = row.pop("recent")
            worker = _record(row)
            worker["name"] = f"{worker['hostname']}:{worker['pid']}"
            worker["status"] = "online" if recent and worker["state"] != "stopped" else "offline"
            workers.append(worker)
        return workers

    @staticmethod
    def _insert_preview(db, preview_id, owner_id, text, voice, rate, pitch, *, ready=False):
        db.execute(
            """INSERT INTO preview_tasks(id, owner_id, text, voice, rate, pitch, state)
               VALUES (%s, %s, %s, %s, %s, %s, %s)""",
            (preview_id, owner_id, text, voice, rate, pitch, "ready" if ready else "pending"),
        )

    @staticmethod
    def _preview(db, preview_id, *, owner_id=None, lock=False, snapshot=False):
        columns = "id, owner_id, voice, state, error" if snapshot else "*"
        query = f"SELECT {columns} FROM preview_tasks WHERE id = %s"
        params = [preview_id]
        if owner_id is not None:
            query += " AND owner_id = %s"
            params.append(owner_id)
        if lock:
            query += " FOR UPDATE"
        return _record(db.execute(query, params).fetchone())

    def enqueue_preview(self, preview_id, text, voice, rate, pitch, *, owner_id=None, db=None, ready=False):
        with (self.connect() if db is None else nullcontext(db)) as connection:
            self._insert_preview(connection, preview_id, owner_id, text, voice, rate, pitch, ready=ready)

    @staticmethod
    def matching_previews(db, item):
        # Fresh ready rows remain inside even the shortest configured retention period.
        return db.execute(
            """SELECT id, owner_id, voice, state, error FROM preview_tasks
               WHERE owner_id = %s AND CAST(voice AS BINARY) = CAST(%s AS BINARY)
                 AND CAST(text AS BINARY) = CAST(%s AS BINARY) AND rate = %s AND pitch = %s
                 AND (state IN ('pending', 'running') OR
                     (state = 'ready' AND updated_at >= TIMESTAMPADD(MINUTE, -1, NOW(6))))
               ORDER BY created_at DESC""",
            (item["owner_id"], item["voice"], item["text"], item["rate"], item["pitch"]),
        ).fetchall()

    def get_preview(self, preview_id, *, owner_id=None, snapshot=False):
        with self.connect() as db:
            return self._preview(db, preview_id, owner_id=owner_id, snapshot=snapshot)

    def get_preview_state(self, preview_id):
        with self.connect() as db:
            row = db.execute(
                """SELECT state, claim_id, COALESCE(lease_until > SYSDATE(6), FALSE) AS leased
                   FROM preview_tasks WHERE id = %s""",
                (preview_id,),
            ).fetchone()
            if row is not None:
                row["leased"] = bool(row["leased"])
            return row

    def preview_claim_active(self, preview_id, claim_id):
        row = self.get_preview_state(preview_id)
        return bool(row and row["state"] == "running" and row["leased"] and row["claim_id"] == claim_id)

    def cancel_preview(self, preview_id, *, owner_id):
        if owner_id is None:
            return None
        with self.connect() as db:
            row = self._preview(db, preview_id, owner_id=owner_id, lock=True)
            if row is None or row["state"] not in {"pending", "running"}:
                return row
            db.execute(
                """UPDATE preview_tasks SET state = 'cancelled', claim_id = NULL, lease_until = NULL,
                       error = NULL, updated_at = NOW(6) WHERE id = %s""",
                (preview_id,),
            )
            return self._preview(db, preview_id)

    def invalidate_preview(self, preview_id, *, owner_id, error, db=None):
        if owner_id is None:
            return None
        with (self.connect() if db is None else nullcontext(db)) as connection:
            return connection.execute(
                """UPDATE preview_tasks SET state = 'failed', error = %s, updated_at = NOW(6)
                   WHERE id = %s AND owner_id = %s AND state = 'ready'""",
                (error, preview_id, owner_id),
            ).rowcount

    def retry_preview(self, preview_id, new_id, *, owner_id):
        """Return the failed/cancelled task's one replacement, or the current task if retry is inapplicable."""
        if owner_id is None:
            return None
        with self.connect() as db:
            row = self._preview(db, preview_id, owner_id=owner_id, lock=True)
            if row is None or row["state"] not in _PREVIEW_RETRY_STATES:
                return row
            if row["retry_id"]:
                return self._preview(db, row["retry_id"], owner_id=owner_id)
            self._insert_preview(db, new_id, owner_id, row["text"], row["voice"], row["rate"], row["pitch"])
            db.execute("UPDATE preview_tasks SET retry_id = %s WHERE id = %s", (new_id, preview_id))
            return self._preview(db, new_id)

    def claim_preview(self, claim_id, *, lease_seconds=120):
        with self.connect() as db:
            ticket = db.execute(
                """SELECT id FROM preview_tasks FORCE INDEX (preview_tasks_queue)
                   WHERE state = 'pending' AND available_at <= NOW(6)
                   ORDER BY available_at, id LIMIT 1 FOR UPDATE SKIP LOCKED"""
            ).fetchone()
            if not ticket:
                return None
            db.execute(
                """UPDATE preview_tasks SET state = 'running', claim_id = %s, attempt = attempt + 1,
                       lease_until = TIMESTAMPADD(SECOND, %s, SYSDATE(6)), updated_at = SYSDATE(6)
                   WHERE id = %s""",
                (claim_id, lease_seconds, ticket["id"]),
            )
            return _record(db.execute("SELECT * FROM preview_tasks WHERE id = %s", (ticket["id"],)).fetchone())

    def heartbeat_preview(self, preview_id, claim_id, *, lease_seconds=120):
        with self.connect() as db:
            return bool(db.execute(
                """UPDATE preview_tasks SET lease_until = TIMESTAMPADD(SECOND, %s, SYSDATE(6))
                   WHERE id = %s AND claim_id = %s AND state = 'running' AND lease_until > SYSDATE(6)""",
                (lease_seconds, preview_id, claim_id),
            ).rowcount)

    def finish_preview(self, preview_id, claim_id, state, *, error=None, retry_delay=0):
        if state == "queued":
            state = "pending"
        if state not in {"pending", "ready", "failed"}:
            raise ValueError("Invalid voice preview state")
        with self.connect() as db:
            return bool(db.execute(
                """UPDATE preview_tasks
                   SET state = %s, error = %s, claim_id = NULL, lease_until = NULL,
                       updated_at = NOW(6), available_at = TIMESTAMPADD(SECOND, %s, NOW(6))
                   WHERE id = %s AND claim_id = %s AND state = 'running' AND lease_until > SYSDATE(6)""",
                (state, error, retry_delay, preview_id, claim_id),
            ).rowcount)

    def recover_previews(self, *, max_attempts=3, limit=100):
        with self.connect() as db:
            # Identify expired rows by the lease index, then lock them by primary key,
            # in the same order as owner cancellation and worker finalization.
            candidates = db.execute(
                """SELECT id FROM preview_tasks FORCE INDEX (preview_tasks_lease)
                   WHERE state = 'running' AND lease_until <= NOW(6)
                   ORDER BY lease_until, id LIMIT %s""",
                (limit,),
            ).fetchall()
            if not candidates:
                return 0
            identifiers = [row["id"] for row in candidates]
            placeholders = ", ".join(["%s"] * len(identifiers))
            return db.execute(
                f"""UPDATE preview_tasks FORCE INDEX (PRIMARY)
                   SET state = IF(attempt >= %s, 'failed', 'pending'),
                       error = IF(attempt >= %s, %s, NULL), claim_id = NULL, lease_until = NULL,
                       available_at = NOW(6), updated_at = NOW(6)
                   WHERE id IN ({placeholders}) AND state = 'running' AND lease_until <= NOW(6)
                   ORDER BY id""",
                (max_attempts, max_attempts, "Đã hết số lần thử tạo giọng.", *identifiers),
            ).rowcount

    def stale_previews(self, expire_before, *, limit=100):
        with self.connect() as db:
            return [_record(row) for row in db.execute(
                """SELECT id, state, updated_at FROM preview_tasks
                   WHERE state IN ('ready', 'failed', 'cancelled') AND updated_at < %s ORDER BY updated_at LIMIT %s""",
                (_db_time(expire_before), limit),
            )]

    def delete_preview(self, preview_id, *, expire_before=None):
        query = "DELETE FROM preview_tasks WHERE id = %s AND state IN ('ready', 'failed', 'cancelled')"
        params = [preview_id]
        if expire_before is not None:
            query += " AND updated_at < %s"
            params.append(_db_time(expire_before))
        with self.connect() as db:
            return bool(db.execute(query, params).rowcount)

    def load_timeline(self, job_id, *, owner_id=None, db=None):
        query = "SELECT t.payload FROM job_timelines t JOIN jobs j ON j.id = t.job_id WHERE t.job_id = %s"
        params = [job_id]
        if owner_id is not None:
            query += " AND j.owner_id = %s"
            params.append(owner_id)
        with (self.connect() if db is None else nullcontext(db)) as connection:
            row = connection.execute(query, params).fetchone()
            return json.loads(row["payload"]) if row else None

    def save_timeline(self, job_id, timeline, *, db=None):
        with (self.connect() if db is None else nullcontext(db)) as connection:
            if db is None and self._job(connection, job_id, lock=True) is None:
                return False
            connection.execute(
                """INSERT INTO job_timelines(job_id, language, duration, payload)
                   VALUES (%s, %s, %s, %s)
                   ON DUPLICATE KEY UPDATE language = VALUES(language), duration = VALUES(duration),
                       payload = VALUES(payload), updated_at = NOW(6)""",
                (job_id, timeline.get("language"), timeline.get("duration"), _json(timeline)),
            )
            connection.execute("DELETE FROM job_segments WHERE job_id = %s", (job_id,))
            connection.execute("DELETE FROM job_speakers WHERE job_id = %s", (job_id,))
            connection.executemany(
                "INSERT INTO job_speakers(job_id, speaker_id, name, voice, payload) VALUES (%s, %s, %s, %s, %s)",
                [
                    (job_id, str(speaker["id"]), speaker.get("name"), speaker.get("voice"), _json(speaker))
                    for speaker in timeline.get("speakers", [])
                ],
            )
            connection.executemany(
                """INSERT INTO job_segments(job_id, segment_id, position, start_seconds, end_seconds, speaker_id,
                                            source_text, translation, payload)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                [
                    (
                        job_id, str(segment["id"]), position, segment["start"], segment["end"], segment.get("speaker"),
                        segment.get("text", ""), segment.get("translation", ""), _json(segment),
                    )
                    for position, segment in enumerate(timeline.get("segments", []))
                ],
            )
            return True

    def list_files(self, job_id, *, owner_id=None):
        query = "SELECT f.* FROM job_files f JOIN jobs j ON j.id = f.job_id WHERE f.job_id = %s"
        params = [job_id]
        if owner_id is not None:
            query += " AND j.owner_id = %s"
            params.append(owner_id)
        with self.connect() as db:
            return [_record(row) for row in db.execute(query + " ORDER BY f.kind, f.filename", params)]

    def save_files(self, job_id, files, *, db=None, replace_subtitles=False):
        records, subtitles = [], []
        for value in files:
            kind, storage, name, size = (value[key] for key in ("kind", "storage", "filename", "size_bytes"))
            if not name or name in {".", ".."} or any(char in name for char in "\\/:\x00"):
                raise ValueError("Tên tệp lưu trữ không hợp lệ.")
            records.append((job_id, kind, storage, name, size))
            suffix = name.removeprefix("subtitles.")
            if storage == "output" and suffix in {"srt", "vtt", "ass"} and name != suffix:
                subtitles.append((job_id, suffix, name, size))
        with (self.connect() if db is None else nullcontext(db)) as connection:
            if replace_subtitles:
                connection.execute("DELETE FROM job_subtitles WHERE job_id = %s", (job_id,))
                connection.execute(
                    """DELETE FROM job_files WHERE job_id = %s AND storage = 'output'
                       AND filename IN ('subtitles.srt', 'subtitles.vtt', 'subtitles.ass')""",
                    (job_id,),
                )
            connection.executemany(
                """INSERT INTO job_files(job_id, kind, storage, filename, size_bytes) VALUES (%s, %s, %s, %s, %s)
                   ON DUPLICATE KEY UPDATE size_bytes = VALUES(size_bytes), updated_at = NOW(6)""",
                records,
            )
            connection.executemany(
                """INSERT INTO job_subtitles(job_id, format, filename, size_bytes) VALUES (%s, %s, %s, %s)
                   ON DUPLICATE KEY UPDATE filename = VALUES(filename), size_bytes = VALUES(size_bytes),
                       updated_at = NOW(6)""",
                subtitles,
            )
