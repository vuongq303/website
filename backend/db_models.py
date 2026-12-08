"""SQLAlchemy Core definitions for the MySQL schema."""

from sqlalchemy import CheckConstraint, Column, Computed, ForeignKey, Index, MetaData, Table, UniqueConstraint, text
from sqlalchemy.dialects import mysql
from sqlalchemy.schema import CreateColumn, CreateTable

metadata = MetaData()
_TABLE_OPTIONS = {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4"}
_NOW = text("CURRENT_TIMESTAMP(6)")


def _id():
    return mysql.VARCHAR(64, charset="ascii", collation="ascii_bin")


def _label(length):
    return mysql.VARCHAR(length, collation="utf8mb4_bin")


def _utc(name, *, default=False, nullable=True):
    return Column(name, mysql.DATETIME(fsp=6), nullable=nullable, server_default=_NOW if default else None)


def _json(name):
    return Column(name, mysql.JSON, nullable=False, server_default=text("(JSON_OBJECT())"))


def _job_id(*, primary_key=False):
    return Column(
        "job_id", _id(), ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False, primary_key=primary_key,
    )


schema_migrations = Table(
    "schema_migrations", metadata,
    Column("version", mysql.INTEGER(unsigned=True), primary_key=True, autoincrement=False),
    _utc("applied_at", default=True, nullable=False),
    **_TABLE_OPTIONS,
)

users = Table(
    "users", metadata,
    Column("id", mysql.BIGINT(unsigned=True), primary_key=True, autoincrement=True),
    Column("email", _label(254), nullable=False, unique=True),
    Column("password_hash", mysql.VARCHAR(255), nullable=False),
    Column("role", mysql.ENUM("admin", "user"), nullable=False),
    Column("quota_bytes", mysql.BIGINT, nullable=False),
    _utc("created_at", default=True, nullable=False),
    CheckConstraint("quota_bytes > 0"),
    **_TABLE_OPTIONS,
)

sessions = Table(
    "sessions", metadata,
    Column("token_hash", mysql.BINARY(32), primary_key=True),
    Column("user_id", mysql.BIGINT(unsigned=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    _utc("expires_at", nullable=False),
    Index("sessions_expiry", "expires_at"),
    **_TABLE_OPTIONS,
)

jobs = Table(
    "jobs", metadata,
    Column("id", _id(), primary_key=True),
    Column("owner_id", mysql.BIGINT(unsigned=True), ForeignKey("users.id"), nullable=False),
    Column("name", mysql.TEXT, nullable=False),
    Column("source_name", mysql.VARCHAR(255), nullable=False),
    Column("state", mysql.VARCHAR(24), nullable=False),
    Column("stage", mysql.VARCHAR(32), nullable=False, server_default=""),
    Column("progress", mysql.DOUBLE, nullable=False, server_default=text("0")),
    Column("processed_seconds", mysql.DOUBLE, nullable=False, server_default=text("0")),
    Column("message", mysql.TEXT, nullable=False),
    Column("error", mysql.TEXT),
    _json("options"),
    _json("metadata"),
    _json("result"),
    _utc("created_at", default=True, nullable=False),
    _utc("updated_at", default=True, nullable=False),
    _utc("queued_at"),
    _utc("started_at"),
    Column("elapsed_seconds", mysql.DOUBLE, nullable=False, server_default=text("0")),
    _utc("stage_started_at"),
    Column("control", mysql.ENUM("pause", "cancel")),
    CheckConstraint("progress BETWEEN 0 AND 100"),
    CheckConstraint("processed_seconds >= 0"),
    Index("jobs_queue", "state", "queued_at", "id"),
    **_TABLE_OPTIONS,
)
Index("jobs_owner", jobs.c.owner_id, jobs.c.created_at.desc(), jobs.c.id)

uploads = Table(
    "uploads", metadata,
    Column("id", _id(), primary_key=True),
    Column("owner_id", mysql.BIGINT(unsigned=True), ForeignKey("users.id"), nullable=False),
    Column("source_name", mysql.TEXT, nullable=False),
    Column("size", mysql.BIGINT, nullable=False),
    Column("offset", mysql.BIGINT, nullable=False, server_default=text("0"), quote=True),
    Column("state", mysql.ENUM("receiving", "finalized", "cancelled", "expired"), nullable=False),
    Column("job_id", _id(), ForeignKey("jobs.id", ondelete="SET NULL"), unique=True),
    _utc("created_at", default=True, nullable=False),
    _utc("updated_at", default=True, nullable=False),
    CheckConstraint("size > 0"),
    CheckConstraint("`offset` BETWEEN 0 AND size"),
    Index("uploads_owner", "owner_id", "state"),
    Index("uploads_expiry", "state", "updated_at"),
    **_TABLE_OPTIONS,
)

logs = Table(
    "logs", metadata,
    Column("seq", mysql.BIGINT(unsigned=True), primary_key=True, autoincrement=True),
    _job_id(),
    _utc("time", default=True, nullable=False),
    Column("message", mysql.TEXT, nullable=False),
    Index("logs_job", "job_id", "seq"),
    **_TABLE_OPTIONS,
)

job_stages = Table(
    "job_stages", metadata,
    _job_id(primary_key=True),
    Column("generation", _id(), primary_key=True),
    Column("stage", mysql.VARCHAR(32), nullable=False),
    Column("stage_index", mysql.INTEGER(unsigned=True), primary_key=True, autoincrement=False),
    Column("state", mysql.ENUM("pending", "running", "completed", "paused", "cancelled", "failed"), nullable=False),
    Column("active_slot", mysql.TINYINT, Computed("CASE WHEN state IN ('pending', 'running') THEN 1 END", persisted=True)),
    Column("attempt", mysql.INTEGER(unsigned=True), nullable=False, server_default=text("0")),
    Column("claim_id", _id()),
    _utc("lease_until"),
    _utc("dispatch_after", default=True, nullable=False),
    _json("result"),
    Column("message", mysql.TEXT, nullable=False, server_default=text("('')")),
    Column("error", mysql.TEXT),
    _utc("created_at", default=True, nullable=False),
    _utc("updated_at", default=True, nullable=False),
    _utc("started_at"),
    _utc("finished_at"),
    UniqueConstraint("job_id", "generation", "stage"),
    UniqueConstraint("job_id", "active_slot"),
    Index("job_stages_dispatch", "state", "dispatch_after"),
    Index("job_stages_lease", "state", "lease_until"),
    **_TABLE_OPTIONS,
)

preview_tasks = Table(
    "preview_tasks", metadata,
    Column("id", _id(), primary_key=True),
    Column("owner_id", mysql.BIGINT(unsigned=True), ForeignKey("users.id", ondelete="CASCADE")),
    Column("text", mysql.TEXT, nullable=False),
    Column("voice", mysql.VARCHAR(120), nullable=False),
    Column("rate", mysql.DOUBLE, nullable=False),
    Column("pitch", mysql.DOUBLE, nullable=False),
    Column("state", mysql.ENUM("pending", "running", "ready", "failed", "cancelled"), nullable=False),
    Column("attempt", mysql.INTEGER(unsigned=True), nullable=False, server_default=text("0")),
    Column("claim_id", _id()),
    Column("retry_id", _id()),
    _utc("lease_until"),
    _utc("available_at", default=True, nullable=False),
    Column("error", mysql.TEXT),
    _utc("created_at", default=True, nullable=False),
    _utc("updated_at", default=True, nullable=False),
    CheckConstraint("rate BETWEEN 0.5 AND 2"),
    CheckConstraint("pitch BETWEEN -12 AND 12"),
    Index("preview_tasks_owner", "owner_id", "id"),
    Index("preview_tasks_queue", "state", "available_at", "id"),
    Index("preview_tasks_lease", "state", "lease_until"),
    **_TABLE_OPTIONS,
)

worker_heartbeats = Table(
    "worker_heartbeats", metadata,
    Column("id", _id(), primary_key=True),
    Column("hostname", mysql.VARCHAR(255), nullable=False),
    Column("pid", mysql.INTEGER(unsigned=True), nullable=False),
    Column("state", mysql.VARCHAR(24), nullable=False),
    Column("active_job_id", _id(), ForeignKey("jobs.id", ondelete="SET NULL")),
    Column("stage", mysql.VARCHAR(32)),
    _json("resources"),
    _utc("started_at", default=True, nullable=False),
    _utc("last_seen", default=True, nullable=False),
    Index("worker_heartbeats_seen", "last_seen"),
    **_TABLE_OPTIONS,
)

job_timelines = Table(
    "job_timelines", metadata,
    _job_id(primary_key=True),
    Column("language", mysql.VARCHAR(16)),
    Column("duration", mysql.DOUBLE),
    _json("payload"),
    _utc("updated_at", default=True, nullable=False),
    CheckConstraint("duration >= 0"),
    **_TABLE_OPTIONS,
)

job_speakers = Table(
    "job_speakers", metadata,
    _job_id(primary_key=True),
    Column("speaker_id", _label(128), primary_key=True),
    Column("name", mysql.VARCHAR(255)),
    Column("voice", mysql.VARCHAR(120)),
    _json("payload"),
    **_TABLE_OPTIONS,
)

job_segments = Table(
    "job_segments", metadata,
    _job_id(primary_key=True),
    Column("segment_id", _label(128), primary_key=True),
    Column("position", mysql.INTEGER(unsigned=True), nullable=False),
    Column("start_seconds", mysql.DOUBLE, nullable=False),
    Column("end_seconds", mysql.DOUBLE, nullable=False),
    Column("speaker_id", _label(128)),
    Column("source_text", mysql.LONGTEXT, nullable=False),
    Column("translation", mysql.LONGTEXT, nullable=False),
    _json("payload"),
    CheckConstraint("start_seconds >= 0 AND end_seconds >= start_seconds"),
    UniqueConstraint("job_id", "position"),
    Index("job_segments_speaker", "job_id", "speaker_id"),
    **_TABLE_OPTIONS,
)

job_files = Table(
    "job_files", metadata,
    _job_id(primary_key=True),
    Column("kind", _label(80), primary_key=True),
    Column("storage", mysql.ENUM("originals", "work", "output"), primary_key=True),
    Column("filename", _label(255), primary_key=True),
    Column("size_bytes", mysql.BIGINT(unsigned=True), nullable=False),
    _utc("updated_at", default=True, nullable=False),
    **_TABLE_OPTIONS,
)

job_subtitles = Table(
    "job_subtitles", metadata,
    _job_id(primary_key=True),
    Column("format", mysql.ENUM("srt", "vtt", "ass"), primary_key=True),
    Column("filename", _label(255), nullable=False),
    Column("size_bytes", mysql.BIGINT(unsigned=True), nullable=False),
    _utc("updated_at", default=True, nullable=False),
    **_TABLE_OPTIONS,
)

BASELINE = (schema_migrations, users, sessions, jobs, uploads, logs, job_stages)
NATIVE_WORKER = (preview_tasks, worker_heartbeats, job_timelines, job_speakers, job_segments, job_files, job_subtitles)

# These additions have safe defaults for rows from earlier MySQL installations.
COMPATIBLE_JOB_COLUMNS = (jobs.c.elapsed_seconds, jobs.c.stage_started_at)


def add_column_statement(column):
    dialect = mysql.dialect()
    definition = str(CreateColumn(column).compile(dialect=dialect))
    return f"ALTER TABLE {dialect.identifier_preparer.quote(column.table.name)} ADD COLUMN {definition}"


def create_statement(table):
    """Compile indexed MySQL DDL that can be safely rerun in a SQL client."""
    dialect = mysql.dialect()
    compiled = str(CreateTable(table, if_not_exists=True).compile(dialect=dialect)).strip()
    definition = "\n".join(line.rstrip() for line in compiled.splitlines())
    definition = definition.replace("\n)ENGINE=", "\n) ENGINE=")
    if not table.indexes:
        return definition
    # MySQL has no CREATE INDEX IF NOT EXISTS. Embed the indexes in CREATE TABLE.
    indexes = []
    for index in sorted(table.indexes, key=lambda index: index.name):
        name = dialect.identifier_preparer.quote(index.name)
        expressions = ", ".join(
            str(expression.compile(dialect=dialect, compile_kwargs={"include_table": False}))
            for expression in index.expressions
        )
        kind = "UNIQUE INDEX" if index.unique else "INDEX"
        indexes.append(f"{kind} {name} ({expressions})")
    columns, closing, options = definition.rpartition("\n)")
    return columns + ",\n\t" + ",\n\t".join(indexes) + closing + options
