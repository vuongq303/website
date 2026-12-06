"""Local rotating logs for the Python web server and worker."""

import logging
import os
from logging.handlers import RotatingFileHandler

from .system import LOGS


def configure_log(service: str) -> None:
    LOGS.mkdir(parents=True, exist_ok=True)
    filename = LOGS / f"{service}-{os.getpid()}.log"
    root = logging.getLogger()
    if any(getattr(handler, "baseFilename", None) == str(filename) for handler in root.handlers):
        return
    handler = RotatingFileHandler(filename, maxBytes=2 * 1024**2, backupCount=2, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    root.addHandler(handler)
    root.setLevel(logging.INFO)


def recent_system_logs():
    files = []
    for service in ("web", "worker"):
        for path in LOGS.glob(f"{service}-*.log"):
            try:
                files.append((path.stat().st_mtime, path))
            except FileNotFoundError:
                continue
    entries = []
    for _, path in sorted(files, reverse=True)[:4]:
        try:
            with path.open("rb") as logfile:
                logfile.seek(max(0, path.stat().st_size - 24_000))
                lines = logfile.read(24_000).decode("utf-8", errors="replace").splitlines()
        except OSError:
            continue
        entries.extend(lines[-25:])
    return sorted(entries, reverse=True)[:100]
