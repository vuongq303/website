"""Credential-safe MySQL diagnostics shared by startup, health, and system tools."""

import errno
import re

from pymysql import MySQLError
from sqlalchemy import CheckConstraint, UniqueConstraint, inspect
from sqlalchemy.dialects import mysql
from sqlalchemy.exc import SQLAlchemyError

from .db_models import metadata
from .store import (
    DatabaseConfigurationError, DatabaseSchemaError, DatabaseVersionError, migration_files, require_mysql_version,
)

_CODES = {
    "ready": (
        "MySQL kết nối được và cấu trúc dữ liệu đã sẵn sàng.",
        "",
    ),
    "missing_configuration": (
        "Chưa cấu hình tài khoản MySQL.",
        "Sao chép .env.example thành .env rồi điền MYSQL_USER và MYSQL_PASSWORD. Kiểm tra DATABASE_URL nếu dùng cấu hình cũ.",
    ),
    "invalid_configuration": (
        "Cấu hình kết nối MySQL không hợp lệ.",
        "Kiểm tra tên máy chủ, MYSQL_PORT, MYSQL_DATABASE và cú pháp DATABASE_URL nếu đang dùng URL cũ.",
    ),
    "mysql_stopped": (
        "Dịch vụ MySQL cục bộ chưa lắng nghe trên cổng đã cấu hình.",
        "Mở Services trong Windows, khởi động dịch vụ MySQL rồi đối chiếu MYSQL_PORT với cấu hình của dịch vụ.",
    ),
    "mysql_unreachable": (
        "Không thể kết nối đến máy chủ MySQL.",
        "Kiểm tra địa chỉ, cổng, tường lửa và cấu hình TLS nếu có.",
    ),
    "invalid_credentials": (
        "MySQL từ chối thông tin đăng nhập.",
        "Kiểm tra MYSQL_USER, MYSQL_PASSWORD và máy chủ được phép đăng nhập của tài khoản MySQL trong Workbench.",
    ),
    "database_missing": (
        "Database đã cấu hình chưa tồn tại.",
        "Chạy database/schema.sql bằng tài khoản quản trị MySQL. Dùng cùng tên database trong tệp SQL và .env.",
    ),
    "tables_missing": (
        "Database thiếu bảng ứng dụng.",
        "Dùng tài khoản quản trị để chạy database/schema.sql hoặc cấp quyền phù hợp để ứng dụng tạo bảng còn thiếu.",
    ),
    "permission_denied": (
        "Tài khoản MySQL thiếu quyền cần thiết hoặc máy chủ đang ở chế độ chỉ đọc.",
        "Cấp quyền truy cập và ghi trên database của ứng dụng như hướng dẫn README. Tài khoản áp dụng migration cần thêm quyền DDL.",
    ),
    "schema_mismatch": (
        "Cấu trúc database chưa khớp với phiên bản ứng dụng.",
        "Sao lưu database. Đối chiếu chi tiết với database/schema.sql và các tệp trong database/migrations trước khi sửa.",
    ),
    "migrations_pending": (
        "Database còn migration chưa áp dụng.",
        "Khởi động ứng dụng bằng tài khoản có quyền migration hoặc áp dụng các tệp SQL theo thứ tự bằng tài khoản quản trị.",
    ),
    "unsupported_version": (
        "Phiên bản MySQL hiện tại không được hỗ trợ.",
        "Chạy MySQL Community Server 8.0.16 trở lên, ưu tiên bản LTS đang được hỗ trợ.",
    ),
    "database_error": (
        "Không thể hoàn tất kiểm tra MySQL.",
        "Kiểm tra dịch vụ, trạng thái database, cấu hình TLS và các tệp migration rồi chạy lại check_system.bat.",
    ),
}

# EXPLAIN exercises the permissions of real statements without changing application rows.
_WRITES = {
    "users": "IU",
    "sessions": "ID",
    "jobs": "IU",
    "uploads": "IU",
    "logs": "I",
    "job_stages": "IU",
    "preview_tasks": "IUD",
    "worker_heartbeats": "IU",
    "job_timelines": "IU",
    "job_speakers": "ID",
    "job_segments": "ID",
    "job_files": "IUD",
    "job_subtitles": "IUD",
}


def _status(code, details=None):
    message, hint = _CODES[code]
    result = {"status": "ready" if code == "ready" else "failed", "code": code, "message": message, "hint": hint}
    if details:
        result["details"] = details
    return result


def _mysql_error_code(error):
    driver_error = getattr(error, "orig", error)
    code = driver_error.args[0] if driver_error.args and isinstance(driver_error.args[0], int) else None
    return code, driver_error


def _diagnose(error, host):
    code, driver_error = _mysql_error_code(error)
    if code in {1045, 1130, 1698, 2059, 2061}:
        return "invalid_credentials"
    if code == 1049:
        return "database_missing"
    if code in {1044, 1142, 1143, 1227, 1290, 1370, 1410}:
        return "permission_denied"
    if code == 1146:
        return "tables_missing"
    if code in {1054, 1072, 1215, 1347, 1812, 1824, 3780}:
        return "schema_mismatch"
    if code in {2002, 2003, 2005, 2006, 2013, 2026} or isinstance(driver_error, OSError):
        origin = getattr(driver_error, "original_exception", driver_error)
        refused = getattr(origin, "errno", None) in {errno.ECONNREFUSED, 10061} or (
            getattr(origin, "winerror", None) == 10061
        )
        if refused and host in {"localhost", "127.0.0.1", "::1"}:
            return "mysql_stopped"
        return "mysql_unreachable"
    return "database_error"


def _normalized_expression(value):
    if value is None:
        return None
    return re.sub(r"[\s()`]+", "", str(value).casefold()).replace("_utf8mb4", "").strip("'")


def _base_type(column_type):
    raw = str(column_type.compile(dialect=mysql.dialect())).lower()
    raw = re.split(r" character set | collate ", raw)[0]
    raw = re.sub(r"^(integer|bigint|smallint|tinyint)\(\d+\)", r"\1", raw)
    return re.sub(r"\s+", "", raw.replace("integer", "int"))


def _fields_match(column, observed):
    actual_type = observed["type"]
    if _base_type(column.type) != _base_type(actual_type) or column.nullable != observed["nullable"]:
        return False
    collation = getattr(column.type, "collation", None)
    charset = getattr(column.type, "charset", None)
    actual_collation = getattr(actual_type, "collation", None)
    actual_charset = getattr(actual_type, "charset", None)
    if (collation and collation != actual_collation) or (charset and charset != actual_charset):
        return False
    if (column.autoincrement is True) != bool(observed.get("autoincrement")):
        return False
    if column.computed is not None:
        computed = observed.get("computed", {})
        return bool(computed.get("persisted")) == column.computed.persisted and (
            _normalized_expression(column.computed.sqltext) == _normalized_expression(computed.get("sqltext"))
        )
    expected_default = column.server_default.arg if column.server_default is not None else None
    return _normalized_expression(expected_default) == _normalized_expression(observed.get("default"))


def _table_issues(table, inspector):
    observed = {item["name"]: item for item in inspector.get_columns(table.name)}
    issues = []
    for column in table.c:
        reference = f"{table.name}.{column.name}"
        if column.name not in observed:
            issues.append(f"Thiếu cột {reference}.")
        elif not _fields_match(column, observed[column.name]):
            issues.append(f"Sai kiểu, ràng buộc hoặc mặc định của cột {reference}.")
    if any(
        name not in table.c and not found["nullable"] and found.get("default") is None
        and not found.get("autoincrement") and not found.get("computed")
        for name, found in observed.items()
    ):
        issues.append(f"Bảng {table.name} có thêm cột bắt buộc chưa được ứng dụng hỗ trợ.")
    expected_pk = [column.name for column in table.primary_key]
    if inspector.get_pk_constraint(table.name)["constrained_columns"] != expected_pk:
        issues.append(f"Sai khóa chính của {table.name}.")
    indexes = {index["name"]: index for index in inspector.get_indexes(table.name)}
    for index in table.indexes:
        actual = indexes.get(index.name)
        columns = [
            (expression.element if hasattr(expression, "element") else expression).name
            for expression in index.expressions
        ]
        if not actual or actual["column_names"] != columns or bool(actual["unique"]) != index.unique:
            issues.append(f"Thiếu hoặc sai chỉ mục {table.name}.{index.name}.")
    expected_unique = {
        tuple(constraint.columns.keys()) for constraint in table.constraints if isinstance(constraint, UniqueConstraint)
    }
    observed_unique = {
        tuple(index["column_names"]) for index in indexes.values() if index["unique"]
    }
    if expected_unique - observed_unique:
        issues.append(f"Thiếu khóa duy nhất của {table.name}.")
    expected_checks = {
        _normalized_expression(constraint.sqltext) for constraint in table.constraints
        if isinstance(constraint, CheckConstraint)
    }
    observed_checks = {
        _normalized_expression(check.get("sqltext")) for check in inspector.get_check_constraints(table.name)
    }
    if expected_checks - observed_checks:
        issues.append(f"Thiếu ràng buộc CHECK của {table.name}.")
    expected_fk = {
        (tuple(fk.column_keys), fk.referred_table.name, tuple(element.column.name for element in fk.elements),
         fk.ondelete or "RESTRICT")
        for fk in table.foreign_key_constraints
    }
    observed_fk = {
        (tuple(fk["constrained_columns"]), fk["referred_table"], tuple(fk["referred_columns"]),
         fk["options"].get("ondelete", "RESTRICT"))
        for fk in inspector.get_foreign_keys(table.name)
    }
    if expected_fk - observed_fk:
        issues.append(f"Thiếu hoặc sai khóa ngoại của {table.name}.")
    expected_storage = table.dialect_options["mysql"]
    observed_storage = inspector.get_table_options(table.name)
    if observed_storage.get("mysql_engine", "").lower() != expected_storage["engine"].lower():
        issues.append(f"Sai bộ máy lưu trữ của {table.name}.")
    if observed_storage.get("mysql_default charset", "").lower() != expected_storage["charset"].lower():
        issues.append(f"Sai bộ ký tự mặc định của {table.name}.")
    return issues


def _check_schema(db):
    inspector = inspect(db.connection)
    present = set(inspector.get_table_names())
    views = set(inspector.get_view_names())
    quote = mysql.dialect().identifier_preparer.quote
    missing = []
    issues = []
    for table in metadata.sorted_tables:
        if table.name not in present:
            if table.name in views:
                issues.append(f"Đối tượng {table.name} phải là bảng MySQL.")
                continue
            try:
                # Table lists can omit tables when this account has insufficient rights.
                db.execute(f"SELECT 1 FROM {quote(table.name)} LIMIT 0").fetchall()
            except MySQLError as error:
                if _mysql_error_code(error)[0] != 1146:
                    raise
                missing.append(table.name)
    if missing:
        return _status("tables_missing", missing)
    if issues:
        return _status("schema_mismatch", issues)

    migrations_table = metadata.tables["schema_migrations"]
    issues = _table_issues(migrations_table, inspector)
    if issues:
        return _status("schema_mismatch", issues[:20])

    applied = {row["version"] for row in db.execute("SELECT version FROM schema_migrations")}
    required = migration_files().keys()
    if applied - required:
        return _status("schema_mismatch", ["Database đã áp dụng migration của một phiên bản ứng dụng mới hơn."])
    if pending := sorted(required - applied):
        return _status("migrations_pending", [f"Migration {version:04}" for version in pending])

    for table in metadata.sorted_tables:
        if table is not migrations_table:
            issues.extend(_table_issues(table, inspector))
    if issues:
        return _status("schema_mismatch", issues[:20])
    if db.execute("SELECT @@global.read_only AS enabled").fetchone()["enabled"]:
        return _status("permission_denied")

    for table in metadata.sorted_tables:
        table_sql = quote(table.name)
        columns = ", ".join(quote(column.name) for column in table.c)
        db.execute(f"SELECT {columns} FROM {table_sql} LIMIT 0").fetchall()
        operations = _WRITES.get(table.name, "")
        if "I" in operations:
            writable = ", ".join(quote(column.name) for column in table.c if column.computed is None)
            db.execute(f"EXPLAIN INSERT INTO {table_sql} ({writable}) SELECT {writable} FROM {table_sql} WHERE FALSE").fetchall()
        if "U" in operations:
            target = next(column for column in table.c if column.name in {"state", "name", "password_hash", "payload", "size_bytes"})
            name = quote(target.name)
            db.execute(f"EXPLAIN UPDATE {table_sql} SET {name} = {name} WHERE FALSE").fetchall()
        if "D" in operations:
            db.execute(f"EXPLAIN DELETE FROM {table_sql} WHERE FALSE").fetchall()
    return _status("ready")


def _probe_server(db):
    db.execute("SELECT 1").fetchone()
    version = db.execute("SELECT VERSION() AS version").fetchone()["version"]
    require_mysql_version(version)


def check_database(store, *, initialize=False):
    """Check the current MySQL instance without returning connection details."""
    host = None
    try:
        host = store.engine.url.host
        if initialize:
            with store.connect() as db:
                _probe_server(db)
            store.initialize()
        with store.connect() as db:
            _probe_server(db)
            return _check_schema(db)
    except DatabaseConfigurationError as error:
        return _status(error.code)
    except DatabaseVersionError:
        return _status("unsupported_version")
    except DatabaseSchemaError as error:
        return _status("schema_mismatch", [str(error)])
    except (MySQLError, SQLAlchemyError, OSError, RuntimeError) as error:
        return _status(_diagnose(error, host))
