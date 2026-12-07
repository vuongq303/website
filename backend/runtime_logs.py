"""Rotating application logs and bounded, redacted views for local administrators."""

from __future__ import annotations

from collections import deque
from datetime import datetime, timedelta, timezone
from functools import lru_cache
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
from threading import RLock
import time
from urllib.parse import quote, quote_plus, unquote, urlsplit

from .system import LOGS


LOG_RETENTION_DAYS = 30
SUCCESS = 25
logging.addLevelName(SUCCESS, "SUCCESS")
_LEVEL_VALUES = {
    "DEBUG": logging.DEBUG, "INFO": logging.INFO, "SUCCESS": SUCCESS,
    "WARNING": logging.WARNING, "ERROR": logging.ERROR, "CRITICAL": logging.CRITICAL,
}
LEVELS = tuple(_LEVEL_VALUES)
_SERVICES = ("startup", "server", "web", "worker", "worker-task", "bandit", "bandit-install", "ollama", "media", "tts")
_LOG_NAME = re.compile(
    r"(?P<service>" + "|".join(sorted(_SERVICES, key=len, reverse=True)) + r")"
    r"(?:-(?P<pid>[1-9][0-9]{0,14}))?(?:\.stdout)?\.log(?:\.(?P<backup>[1-9][0-9]?))?"
)
_CONTEXT_SECRETS = {"DATABASE_URL", "MYSQL_USER", "MYSQL_USERNAME", "ADMIN_EMAIL", "VIDEO_ADMIN_EMAIL"}
_SECRET_KEY = re.compile(
    r"^(?:[A-Z0-9]+_)*(?:PASSWORD|PASSWD|PWD|API_?KEY|ACCESS_KEY|SECRET(?:_KEY)?|TOKEN)$"
)
_CREDENTIAL_FIELD = re.compile(
    r"(?i)(\b(?:[\w.-]*?[-_.])?(?:password|passwd|pwd|api[-_.]?key|client[-_.]?secret|"
    r"access[-_.]?token|refresh[-_.]?token|auth[-_.]?token|token|session[-_.]?id|"
    r"video_session|vietdub_session|mysql[-_.]?user(?:name)?|username|admin[-_.]?email)"
    r"""\b["']?\s*[:=]\s*)(\[ẩn\]|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;}\]]+)"""
)
_AUTHORIZATION = re.compile(
    r"""(?i)(\b(?:authorization|proxy-authorization)\b["']?\s*[:=]\s*["']?)(?:bearer|basic)\s+[^\s,'"\]}]+"""
)
_COOKIE = re.compile(r"""(?i)(\b(?:set-cookie|cookie)\b["']?\s*[:=]\s*)[^\r\n]+""")
_URI_PASSWORD = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^\s/]+@")
_URI_QUERY = re.compile(r"""(?i)\b((?:https?|mysql(?:\+pymysql)?)://[^\s?<>"']+)\?[^\s<>"']+""")
_SQL_LOGIN = re.compile(r"""(?i)(access denied for user\s+)['"][^'"\r\n]*['"]""")
_SECRET_VALUE = re.compile(
    r"\b(?:(?:hf_|gh[oprsu]_|github_pat_|sk-(?:proj-)?)[A-Za-z0-9_-]{12,}|"
    r"eyJ[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]{10,})"
    r"|\$argon2(?:id|i|d)\$[^\s,'\"]+"
)
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_CONTROLS = re.compile(r"[\x00-\x08\x0b-\x0d\x0e-\x1f\x7f]")
_PREFIX_LEVEL = re.compile(r"(?i)(?:^\s*\[?|\blevel=)(DEBUG|INFO|SUCCESS|WARN(?:ING)?|ERROR|CRITICAL|FATAL)\b")
_LEGACY = re.compile(
    r"^(?P<date>\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d(?:[,.]\d+)?(?:Z|[+-]\d\d:\d\d)?)"
    r"\s+(?P<level>DEBUG|INFO|SUCCESS|WARN(?:ING)?|ERROR|CRITICAL|FATAL)\s+(?P<message>.*)$"
)
_COLORS = {
    "DEBUG": "\033[90m", "INFO": "\033[36m", "SUCCESS": "\033[32m",
    "WARNING": "\033[33m", "ERROR": "\033[31m", "CRITICAL": "\033[1;31m",
}
_RELAY_PREFIX = "VIETDUB_LOG "
_RELAY_MAX_BYTES = 4000
_MAX_MESSAGE = 12_000
_TAIL_BYTES = 300_000
_MAX_FILES = 32
_MAX_ENTRIES = 1000
_LOCK = RLock()
_OUTPUT_LOCK = RLock()
_WRITE_FAILURES = deque(maxlen=8)


@lru_cache(maxsize=4)
def _secret_spellings(secrets: tuple[str, ...]) -> tuple[str, ...]:
    values = set()
    for secret in secrets:
        values.add(secret)
        values.add(quote(secret, safe="", errors="replace"))
        values.add(quote_plus(secret, safe="", errors="replace"))
        values.add(json.dumps(secret, ensure_ascii=True)[1:-1])
        values.add(json.dumps(secret, ensure_ascii=False)[1:-1])
        if secret.startswith(("mysql://", "mysql+pymysql://")):
            try:
                url = urlsplit(secret)
                for credential in (url.username, url.password):
                    if credential:
                        values.update((credential, unquote(credential)))
            except ValueError:
                pass
    return tuple(sorted(values, key=len, reverse=True))


def redact(value: object) -> str:
    """Remove known secrets and common credential forms before persisting or displaying logs."""
    text = _ANSI.sub("", str(value)[:_MAX_MESSAGE * 4]).replace("\r\n", "\n")
    text = _CONTROLS.sub("", text)
    secrets = tuple(secret for key, secret in os.environ.items() if secret and (
        key.upper() in _CONTEXT_SECRETS or _SECRET_KEY.fullmatch(key.upper())
    ))
    for secret in _secret_spellings(secrets):
        # Very short values can also occur within ordinary words.
        if len(secret) < 4:
            text = re.sub(rf"(?<!\w){re.escape(secret)}(?!\w)", "[ẩn]", text)
        else:
            text = text.replace(secret, "[ẩn]")
    text = _URI_PASSWORD.sub(r"\1[ẩn]@", text)
    text = _URI_QUERY.sub(r"\1?[ẩn]", text)
    text = _SQL_LOGIN.sub(r"\1'[ẩn]'", text)
    text = _AUTHORIZATION.sub(r"\1[ẩn]", text)
    text = _COOKIE.sub(r"\1[ẩn]", text)
    text = _CREDENTIAL_FIELD.sub(r"\1[ẩn]", text)
    return _SECRET_VALUE.sub("[ẩn]", text)[:_MAX_MESSAGE]


class _RedactRecord(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if getattr(record, "vietdub_redacted", False):
            return True
        try:
            record.msg = redact(record.getMessage())
        except (ValueError, TypeError):
            record.msg = "Không định dạng được nội dung nhật ký."
        record.args = ()
        if record.exc_info:
            record.exc_text = redact(logging.Formatter().formatException(record.exc_info))
        elif record.exc_text:
            record.exc_text = redact(record.exc_text)
        if record.stack_info:
            record.stack_info = redact(record.stack_info)
        record.vietdub_redacted = True
        return True


def _level_name(value: str) -> str:
    name = value.strip().upper()
    return {"WARN": "WARNING", "FATAL": "CRITICAL"}.get(name, name)


def _timestamp(value: float) -> str:
    return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _component(value: object, service: str) -> str:
    if not isinstance(value, str):
        return service
    label = redact(value).replace("[", "").replace("]", "").splitlines()
    return (label[0].strip()[:48] if label else "") or service


def _record_entry(record: logging.LogRecord, service: str) -> dict:
    message = "\n".join(part for part in (record.getMessage(), record.exc_text, record.stack_info) if part)
    return {
        "timestamp": _timestamp(record.created),
        "level": _level_name(record.levelname),
        "service": service,
        "component": _component(getattr(record, "component", ""), service),
        "logger": redact(record.name),
        "message": message[:_MAX_MESSAGE],
    }


class _JsonFormatter(logging.Formatter):
    def __init__(self, service: str) -> None:
        super().__init__()
        self.service = service

    def format(self, record: logging.LogRecord) -> str:
        return json.dumps(_record_entry(record, self.service), ensure_ascii=False)


class _ApplicationHandler(RotatingFileHandler):
    def __init__(self, service: str) -> None:
        if service not in _SERVICES:
            raise ValueError("Nguồn nhật ký không hợp lệ.")
        LOGS.mkdir(parents=True, exist_ok=True)
        self.pid = os.getpid()
        self.service = service
        self.last_error_at = -float("inf")
        super().__init__(
            LOGS / f"{service}-{self.pid}.log", maxBytes=2 * 1024**2, backupCount=3,
            encoding="utf-8", errors="replace", delay=True,
        )
        self.addFilter(_RedactRecord())
        self.setFormatter(_JsonFormatter(service))

    def emit(self, record: logging.LogRecord) -> None:
        record.vietdub_saved = True
        super().emit(record)

    def _open(self):
        path = Path(self.baseFilename)
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags, 0o600)
        try:
            actual = os.fstat(descriptor)
            expected = _regular_file(path)
            if expected is None or (actual.st_dev, actual.st_ino) != (expected.st_dev, expected.st_ino):
                raise OSError("Tệp nhật ký không phải là tệp riêng trong thư mục ứng dụng.")
            return os.fdopen(descriptor, "a", encoding="utf-8", errors="replace")
        except BaseException:
            os.close(descriptor)
            raise

    def handleError(self, record: logging.LogRecord) -> None:
        # The GUI supervisor can route sys.stderr back to this same logger.
        # Report a failed sink without recursively trying to write to it.
        record.vietdub_saved = False
        now = time.monotonic()
        if now - self.last_error_at < 30:
            return
        self.last_error_at = now
        failure = sys.exc_info()[1]
        message = f"Không ghi được nhật ký ({type(failure).__name__}). Kiểm tra quyền truy cập và dung lượng ổ đĩa."
        entry = {
            "timestamp": _timestamp(record.created), "level": "ERROR", "service": self.service,
            "component": self.service, "logger": "backend.runtime_logs", "message": message,
        }
        with _LOCK:
            _WRITE_FAILURES.append(entry)
        if sys.__stderr__ is not None:
            write_terminal(entry, stream=sys.__stderr__)


_HANDLERS: dict[tuple[int, str], _ApplicationHandler] = {}


def _handler(service: str) -> _ApplicationHandler:
    key = os.getpid(), service
    with _LOCK:
        if key not in _HANDLERS:
            _HANDLERS[key] = _ApplicationHandler(service)
        return _HANDLERS[key]


def _logging_level() -> int:
    name = _level_name(os.getenv("VIDEO_LOG_LEVEL", "INFO"))
    return _LEVEL_VALUES.get(name, logging.INFO)


def _env_flag(name: str) -> bool:
    return os.getenv(name, "").lower() in {"1", "true", "yes", "on"}


def _terminal_colors(stream) -> bool:
    if os.getenv("NO_COLOR") or os.getenv("VIDEO_LOG_COLOR", "auto").lower() in {
        "0", "false", "no", "off", "never",
    }:
        return False
    try:
        if not stream.isatty():
            return False
        if os.name != "nt":
            return os.getenv("TERM") != "dumb"

        import ctypes
        from ctypes import wintypes
        import msvcrt

        handle = msvcrt.get_osfhandle(stream.fileno())
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.GetConsoleMode.argtypes = wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)
        kernel.SetConsoleMode.argtypes = wintypes.HANDLE, wintypes.DWORD
        mode = wintypes.DWORD()
        return bool(kernel.GetConsoleMode(handle, ctypes.byref(mode)) and kernel.SetConsoleMode(handle, mode.value | 4))
    except (AttributeError, OSError, ValueError):
        return False


def _terminal_line(entry: dict, color: bool) -> str:
    level = entry["level"]
    badge = f"[{level}]"
    if color and level in _COLORS:
        badge = f"{_COLORS[level]}{badge}\033[0m"
    component = (entry.get("component") or entry["service"]).upper()
    prefix = f"[{entry['timestamp']}] {badge} [{component}]"
    return "\n".join(f"{prefix} {line}" for line in (entry["message"].splitlines() or [""]))


def _relay_frame(entry: dict, saved: bool) -> str:
    payload = {**entry, "saved": saved}
    while True:
        frame = _RELAY_PREFIX + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        if len(frame.encode("utf-8", errors="replace")) < _RELAY_MAX_BYTES:
            return frame
        # Keep each frame small enough for a single pipe write and keep the
        # complete record in the child process's own file.
        payload["message"] = payload["message"][:len(payload["message"]) // 2] + " …"
        payload["logger"] = payload["logger"][:120]


def _write_output(stream, line: str) -> None:
    # Web, worker, and tool readers may share the supervisor's console.
    with _OUTPUT_LOCK:
        try:
            stream.write(line + "\n")
            stream.flush()
        except (OSError, UnicodeError, ValueError):
            # A parent can close its pipe while the child is shutting down.
            # The rotating log remains the durable copy.
            pass


class _OutputHandler(logging.Handler):
    def __init__(self, service: str, stream, *, relay: bool) -> None:
        super().__init__()
        self.service = service
        self.stream = stream
        self.relay = relay
        self.color = not relay and _terminal_colors(stream)
        self.addFilter(_RedactRecord())

    def send(self, entry: dict, *, saved: bool) -> None:
        if self.relay and _logging_level() == logging.DEBUG and len(entry["message"].encode("utf-8")) > 3000:
            # Keep complete diagnostics in verbose mode without writing oversized pipe frames.
            message = entry["message"]
            for line in message.splitlines():
                for start in range(0, max(1, len(line)), 640):
                    fragment = {**entry, "message": line[start:start + 640]}
                    _write_output(self.stream, _relay_frame(fragment, saved))
            return
        line = _relay_frame(entry, saved) if self.relay else _terminal_line(entry, self.color)
        _write_output(self.stream, line)

    def emit(self, record: logging.LogRecord) -> None:
        self.send(_record_entry(record, self.service), saved=getattr(record, "vietdub_saved", False))


def write_terminal(entry: dict, *, stream=None) -> None:
    """Display a previously read log without writing it to a second file."""
    target = stream if stream is not None else sys.__stdout__
    if target is None:
        return
    service = entry.get("service", "startup")
    if service not in _SERVICES:
        service = "startup"
    level = _level_name(str(entry.get("level", "INFO")))
    try:
        timestamp = _timestamp(datetime.fromisoformat(entry.get("timestamp", "")).timestamp())
    except (OSError, OverflowError, TypeError, ValueError):
        timestamp = _timestamp(time.time())
    safe = {
        "service": service,
        "component": _component(entry.get("component"), service),
        "timestamp": timestamp,
        "level": level if level in LEVELS else "INFO",
        "message": redact(entry.get("message", "")),
    }
    _write_output(target, _terminal_line(safe, _terminal_colors(target)))


def _add_output(logger: logging.Logger, service: str, *, console, relay, stream) -> None:
    local = next((item for item in logger.handlers if isinstance(item, _OutputHandler)), None)
    inherited = local
    if inherited is None and logger is not logging.getLogger():
        inherited = next((item for item in logging.getLogger().handlers if isinstance(item, _OutputHandler)), None)
    if relay is None:
        relay = False if console is True else (inherited.relay if inherited else _env_flag("VIDEO_LOG_RELAY"))
    if console is None:
        console = not inherited.relay if inherited else _env_flag("VIDEO_LOG_CONSOLE")
    if stream is None:
        stream = inherited.stream if inherited is not None else sys.__stdout__
    if console or relay:
        if (local is not None and local.service == service and local.stream is stream
                and local.relay == relay and logger.handlers[-1] is local):
            return
    if local is not None:
        logger.removeHandler(local)
    if (console or relay) and stream is not None:
        logger.addHandler(_OutputHandler(service, stream, relay=relay))


def configure_log(service: str, *, console: bool | None = None, stream=None, relay: bool | None = None) -> None:
    """Write application records to the rotating sink and optionally the console or a parent pipe."""
    handler = _handler(service)
    with _LOCK:
        root = logging.getLogger()
        for existing in root.handlers[:]:
            if ((isinstance(existing, _ApplicationHandler) and existing is not handler)
                    or type(existing) is logging.StreamHandler):
                root.removeHandler(existing)
            elif existing is not handler and not any(isinstance(item, _RedactRecord) for item in existing.filters):
                existing.addFilter(_RedactRecord())
        if handler not in root.handlers:
            root.addHandler(handler)
        root.setLevel(_logging_level())
        _add_output(root, service, console=console, relay=relay, stream=stream)

        if service in {"web", "server"}:
            for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
                log = logging.getLogger(name)
                for existing in log.handlers[:]:
                    if type(existing) is logging.StreamHandler:
                        log.removeHandler(existing)
                log.propagate = True


def service_logger(service: str, *, console: bool | None = None, stream=None,
                   relay: bool | None = None) -> logging.Logger:
    """Capture one subprocess stream without altering the web server's logger."""
    handler = _handler(service)
    with _LOCK:
        logger = logging.getLogger(f"vietdub.{service}")
        for existing in logger.handlers[:]:
            if isinstance(existing, _ApplicationHandler) and existing is not handler:
                logger.removeHandler(existing)
        if handler not in logger.handlers:
            logger.addHandler(handler)
        logger.propagate = False
        logger.setLevel(_logging_level())
        _add_output(logger, service, console=console, relay=relay, stream=stream)
        return logger


def stream_process_log(lines, logger: logging.Logger, level: int = logging.INFO) -> None:
    for line in lines:
        if isinstance(line, bytes):
            line = line.decode("utf-8", errors="replace")
        line = line.rstrip()
        if not line:
            continue
        if line.startswith(_RELAY_PREFIX) and _forward_relay(line, logger):
            continue
        match = _PREFIX_LEVEL.search(line)
        severity = _LEVEL_VALUES.get(_level_name(match[1]), level) if match else level
        logger.log(severity, "%s", line)


def _forward_relay(line: str, logger: logging.Logger) -> bool:
    raw = line[len(_RELAY_PREFIX):]
    if len(raw) > _RELAY_MAX_BYTES:
        return False
    try:
        payload = json.loads(raw)
    except (ValueError, RecursionError):
        return False
    if (not isinstance(payload, dict) or payload.get("service") not in _SERVICES
            or not isinstance(payload.get("saved"), bool)):
        return False
    entry = _entry(raw, payload["service"], time.time())
    if entry is None:
        return False
    severity = _LEVEL_VALUES[entry["level"]]
    if not logger.isEnabledFor(severity):
        return True
    if payload["saved"]:
        for handler in logger.handlers:
            if isinstance(handler, _OutputHandler):
                handler.send(entry, saved=True)
        return True

    record = logger.makeRecord(
        entry["logger"] or logger.name, severity, "", 0, entry["message"], (), None,
        extra={"component": entry["component"]},
    )
    record.created = datetime.fromisoformat(entry["timestamp"]).timestamp()
    logger.handle(record)
    return True


def _regular_file(path: Path):
    try:
        info = path.stat(follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or path.is_symlink():
            return None
        return info
    except OSError:
        return None


def _log_files():
    try:
        for path in LOGS.iterdir():
            match = _LOG_NAME.fullmatch(path.name)
            if match and (info := _regular_file(path)):
                yield info, path, match
    except OSError:
        return


def _lines(path: Path, expected):
    try:
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(path, flags), "rb") as file:
            actual = os.fstat(file.fileno())
            if ((actual.st_dev, actual.st_ino) != (expected.st_dev, expected.st_ino)
                    or not stat.S_ISREG(actual.st_mode) or actual.st_nlink != 1):
                return
            incomplete = max(0, actual.st_size - _TAIL_BYTES)
            file.seek(incomplete)
            data = file.read(_TAIL_BYTES)
        lines = data.decode("utf-8", errors="replace").splitlines()
        yield from lines[bool(incomplete):]
    except OSError:
        return


def _entry(line: str, service: str, modified: float) -> dict | None:
    if not line or len(line) > _MAX_MESSAGE * 10:
        return None
    try:
        value = json.loads(line)
    except (ValueError, TypeError, RecursionError):
        value = None
    if isinstance(value, dict) and isinstance(value.get("message"), str):
        timestamp, severity = value.get("timestamp"), value.get("level")
        if not isinstance(timestamp, str) or not isinstance(severity, str):
            return None
        try:
            when = datetime.fromisoformat(timestamp).timestamp()
        except (OSError, OverflowError, ValueError):
            return None
        message = value["message"]
        logger = value.get("logger", "")
        logger = logger if isinstance(logger, str) else ""
        component = value.get("component")
    else:
        match = _LEGACY.fullmatch(line)
        when = modified
        if match:
            try:
                when = datetime.fromisoformat(match["date"].replace(",", ".")).timestamp()
            except (OSError, OverflowError, ValueError):
                pass
        prefix = _PREFIX_LEVEL.search(line) if match is None else None
        severity = match["level"] if match else (prefix[1] if prefix else "INFO")
        message = match["message"] if match else line
        logger = ""
        component = None
    severity = _level_name(severity)
    try:
        timestamp = _timestamp(when)
    except (OSError, OverflowError, ValueError):
        return None
    return {
        "timestamp": timestamp,
        "level": severity if severity in LEVELS else "INFO",
        "service": service,
        "component": _component(component, service),
        "logger": redact(logger),
        "message": redact(message),
    }


def _matching_entries(level: str, query: str):
    files = sorted(_log_files(), key=lambda item: item[0].st_mtime_ns, reverse=True)[:_MAX_FILES]
    with _LOCK:
        failures = tuple(_WRITE_FAILURES)

    def matches(entry):
        if level == "SERIOUS":
            if entry["level"] not in {"ERROR", "CRITICAL"}:
                return False
        elif level in LEVELS and entry["level"] != level:
            return False
        return not query or any(query in entry.get(key, "").casefold()
                                for key in ("message", "logger", "service", "component"))

    yield from (entry for entry in failures if matches(entry))
    for info, path, match in files:
        for line in _lines(path, info):
            entry = _entry(line, match["service"], info.st_mtime)
            if entry is not None and matches(entry):
                yield entry


def read_logs(*, level: str = "", query: str = "", limit: int = 250) -> list[dict]:
    """Read a bounded, newest-first view from allowlisted application files."""
    from heapq import nlargest

    count = min(max(int(limit), 1), _MAX_ENTRIES)
    entries = _matching_entries(_level_name(level.strip()), query.strip()[:200].casefold())
    return nlargest(count, entries, key=lambda entry: entry["timestamp"])


def _text(entry: dict) -> str:
    component = entry.get("component", entry["service"])
    return f"{entry['timestamp']} {entry['level']} [{component}] {entry['logger']} {entry['message']}".rstrip()


def recent_system_logs() -> list[str]:
    return [_text(entry) for entry in read_logs(limit=100)]


def export_logs(*, level: str = "", query: str = "") -> str:
    return "\n".join(_text(entry) for entry in reversed(read_logs(level=level, query=query, limit=_MAX_ENTRIES))) + "\n"


def delete_old_logs(*, days: int = LOG_RETENTION_DAYS) -> int:
    """Remove expired history while keeping current or possibly active log files."""
    if not 1 <= days <= 3650:
        raise ValueError("Số ngày lưu nhật ký không hợp lệ.")
    try:
        import psutil
    except ImportError:
        psutil = None

    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).timestamp()
    removed = 0
    for info, path, match in _log_files():
        if info.st_mtime >= cutoff:
            continue
        pid = int(match["pid"]) if match["pid"] else None
        if not match["backup"]:
            if pid is None or psutil is None or pid >= 2**31:
                continue
            try:
                if psutil.pid_exists(pid):
                    continue
            except (OSError, psutil.Error):
                continue
        try:
            current = _regular_file(path)
            if current and (current.st_dev, current.st_ino, current.st_mtime_ns) == (
                info.st_dev, info.st_ino, info.st_mtime_ns,
            ):
                path.unlink()
                removed += 1
        except OSError:
            continue
    return removed


def open_log_directory() -> None:
    LOGS.mkdir(parents=True, exist_ok=True)
    try:
        if os.name == "nt":
            os.startfile(str(LOGS))
            return
        opener = shutil.which("xdg-open") if os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY") else None
        if opener:
            subprocess.Popen([opener, str(LOGS)], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return
    except OSError as error:
        raise RuntimeError("Không mở được thư mục nhật ký trên máy này.") from error
    raise RuntimeError("Máy chủ này không có giao diện để mở thư mục nhật ký.")
