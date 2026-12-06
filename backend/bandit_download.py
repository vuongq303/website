"""Install the pinned BandIt-v2 source and official Zenodo checkpoint."""

from __future__ import annotations

import errno
import hashlib
import http.client
import json
import os
import re
import shutil
import tarfile
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4

BANDIT_SOURCE_REVISION = "d5563d9031e95fdaa3e5a73d5020b9a0df61adb6"
BANDIT_SOURCE_URL = f"https://codeload.github.com/kwatcharasupat/bandit-v2/tar.gz/{BANDIT_SOURCE_REVISION}"
BANDIT_CHECKPOINT_URL = "https://zenodo.org/records/12701995/files/checkpoint-multi.ckpt?download=1"
BANDIT_CHECKPOINT_MD5 = "fea2868787551b0cff36cfcf7c3622a3"
_SOURCE_ARCHIVE_SHA256 = "c01fc0e6ee58c6974e332e9d59c857446eead43b9e7132d34ac068f5cae9e608"
_SOURCE_ARCHIVE_BYTES = 38_779
_SOURCE_TREE_SHA256 = "b2f5faab299e9590afc28fc54754717a3db4d52116e9228f0b3c35a73c2ab8d7"
_SOURCE_ROOT = f"bandit-v2-{BANDIT_SOURCE_REVISION}"
_SOURCE_LIMIT = 4 * 1024 * 1024
_CHUNK = 1024 * 1024
_TIMEOUT = 30
_CONTENT_RANGE = re.compile(r"bytes (\d+)-(\d+)/(\d+)")
_UNSATISFIED_RANGE = re.compile(r"bytes \*/(\d+)")
Report = Callable[[dict], None]


class BanditDownloadError(RuntimeError):
    """A recoverable issue installing the official BandIt assets."""


class _ResumeChanged(BanditDownloadError):
    """The response belongs to a different downloadable resource version."""


class _OfficialRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        before = urlsplit(req.full_url)
        after = urlsplit(newurl)
        if (
            after.scheme != "https" or after.hostname != before.hostname
            or after.username is not None or after.password is not None
            or after.port not in {None, 443}
        ):
            raise BanditDownloadError("Máy chủ tải mô hình chuyển hướng ngoài địa chỉ HTTPS chính thức.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _event(
    report: Report | None, asset: str, phase: str, done: int, total: int | None,
    *, started: float | None = None, initial: int = 0,
) -> None:
    if report is None:
        return
    rate = (done - initial) / max(time.monotonic() - started, 0.001) if started is not None else 0.0
    report({
        "asset": asset,
        "phase": phase,
        "downloaded_bytes": done,
        "total_bytes": total,
        "bytes_per_second": rate,
        "eta_seconds": max(0, total - done) / rate if total is not None and rate > 0 else None,
        "percent": 100 * min(done / total, 1.0) if total else None,
    })


def _hash_checkpoint(path: Path, report: Report | None = None) -> str:
    digest = hashlib.md5(usedforsecurity=False)
    size = path.stat().st_size
    start = last = time.monotonic()
    done = 0
    _event(report, "checkpoint", "verifying", 0, size)
    with path.open("rb") as handle:
        while block := handle.read(_CHUNK):
            digest.update(block)
            done += len(block)
            now = time.monotonic()
            if report is not None and (now - last >= 0.5 or done == size):
                _event(report, "checkpoint", "verifying", done, size, started=start)
                last = now
    return digest.hexdigest()


def _source_tree_hash(path: Path) -> str:
    if not path.is_dir() or path.is_symlink():
        return ""
    files = []
    total = 0
    for root, directories, names in os.walk(path):
        directories[:] = [name for name in directories if name not in {".git", "__pycache__"}]
        current = Path(root)
        if any((current / name).is_symlink() for name in directories):
            return ""
        for name in names:
            if name in {".git", ".DS_Store"} or name.endswith((".pyc", ".pyo")):
                continue
            file = current / name
            if not file.is_file() or file.is_symlink():
                return ""
            total += file.stat().st_size
            files.append(file)
            if total > _SOURCE_LIMIT or len(files) > 512:
                return ""
    digest = hashlib.sha256()
    for file in sorted(files, key=lambda item: item.relative_to(path).as_posix()):
        relative = file.relative_to(path).as_posix().encode("utf-8")
        data = file.read_bytes().replace(b"\r\n", b"\n")
        digest.update(relative + b"\0" + hashlib.sha256(data).digest())
    return digest.hexdigest()


def _receipt_path(checkpoint: Path) -> Path:
    return checkpoint.with_name(checkpoint.name + ".verified.json")


def _file_stamp(path: Path) -> dict:
    info = path.stat()
    return {"size": info.st_size, "mtime_ns": info.st_mtime_ns, "ctime_ns": info.st_ctime_ns}


def _read_json(path: Path) -> dict:
    try:
        if not path.is_file() or path.is_symlink() or path.stat().st_size > 16 * 1024:
            return {}
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, UnicodeError, ValueError):
        return {}


def _write_json(path: Path, content: dict) -> None:
    with tempfile.TemporaryDirectory(prefix=".bandit-metadata-", dir=path.parent) as directory:
        temporary = Path(directory) / "record.json"
        temporary.write_text(json.dumps(content), encoding="utf-8")
        temporary.replace(path)


def check_assets(
    source: Path, checkpoint: Path, *, verify: bool = False, record_verification: bool = False,
) -> dict:
    """Report source integrity and checkpoint verification without network requests."""
    source = Path(source)
    checkpoint = Path(checkpoint)
    try:
        source_ready = _source_tree_hash(source) == _SOURCE_TREE_SHA256
    except (OSError, ValueError):
        source_ready = False
    checkpoint_state = "missing"
    try:
        if checkpoint.is_file() and not checkpoint.is_symlink():
            stamp = _file_stamp(checkpoint)
            receipt_path = _receipt_path(checkpoint)
            receipt = _read_json(receipt_path)
            expected_receipt = {**stamp, "md5": BANDIT_CHECKPOINT_MD5}
            if verify or (record_verification and receipt != expected_receipt):
                verified = _hash_checkpoint(checkpoint) == BANDIT_CHECKPOINT_MD5 and stamp == _file_stamp(checkpoint)
                checkpoint_state = "ready" if verified else "invalid"
                if verified and record_verification and receipt != expected_receipt:
                    _write_json(receipt_path, expected_receipt)
            elif receipt == expected_receipt:
                checkpoint_state = "ready"
            else:
                checkpoint_state = "unverified"
        elif checkpoint.exists() or checkpoint.is_symlink():
            checkpoint_state = "invalid"
        elif checkpoint.with_name(checkpoint.name + ".part").is_file():
            checkpoint_state = "partial"
    except (OSError, ValueError):
        checkpoint_state = "invalid"
    checkpoint_ready = checkpoint_state == "ready"
    return {
        "ready": source_ready and checkpoint_ready,
        "source_ready": source_ready,
        "checkpoint_ready": checkpoint_ready,
        "source_revision": BANDIT_SOURCE_REVISION,
        "checkpoint_md5": BANDIT_CHECKPOINT_MD5,
        "checkpoint_state": checkpoint_state,
    }


@contextmanager
def _install_lock(path: Path):
    if path.is_symlink():
        raise BanditDownloadError("Tệp khóa tải BandIt không hợp lệ.")
    with path.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt

            if handle.seek(0, os.SEEK_END) == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            acquire = lambda: msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            release = lambda: msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            acquire = lambda: fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            release = lambda: fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        try:
            acquire()
        except OSError as error:
            raise BanditDownloadError("Một tiến trình khác đang tải BandIt.") from error
        try:
            yield
        finally:
            release()


def _open_download(url: str, offset: int, validator: str | None):
    headers = {"User-Agent": "VietDub-BandIt/1.0", "Accept-Encoding": "identity"}
    if offset:
        headers["Range"] = f"bytes={offset}-"
        if isinstance(validator, str) and validator.isascii() and "\r" not in validator and "\n" not in validator:
            headers["If-Range"] = validator
    return build_opener(_OfficialRedirect()).open(Request(url, headers=headers), timeout=_TIMEOUT)


def _length(headers) -> int | None:
    value = headers.get("Content-Length")
    if value is None:
        return None
    if not value.isascii() or not value.isdecimal():
        raise BanditDownloadError("Máy chủ tải BandIt trả kích thước không hợp lệ.")
    return int(value)


def _response_size(response, requested: int) -> tuple[int, int | None, int | None]:
    headers = response.headers
    if headers.get("Content-Encoding", "identity").lower() != "identity":
        raise BanditDownloadError("Máy chủ tải BandIt trả mã hóa nội dung ngoài dự kiến.")
    content_type = headers.get_content_type() if headers.get("Content-Type") is not None else ""
    if content_type.startswith("text/") or content_type in {"application/json", "application/problem+json", "application/xml"}:
        raise BanditDownloadError("Máy chủ trả trang thông báo thay cho tệp mô hình BandIt.")
    length = _length(headers)
    if response.status == 200:
        return 0, length, length
    if response.status == 206:
        match = _CONTENT_RANGE.fullmatch(headers.get("Content-Range", "").strip())
        if match:
            start, end, total = map(int, match.groups())
            count = end - start + 1
            if start == requested and start <= end < total and (length is None or count == length):
                return start, total, count
    raise BanditDownloadError("Máy chủ trả phạm vi tải tiếp BandIt không hợp lệ.")


def _disk_check(path: Path, required: int | None):
    if required is not None and shutil.disk_usage(path).free < required:
        raise BanditDownloadError(
            f"Ổ đĩa thiếu dung lượng cho BandIt. Cần thêm chỗ trống để ghi {required / 1024**3:.2f} GiB còn lại."
        )


def _validator(headers) -> str | None:
    tag = headers.get("ETag")
    return tag if tag and not tag.startswith("W/") else headers.get("Last-Modified")


def _stream_response(response, path, meta, url, asset, report, requested, *, limit=None):
    offset, total, count = _response_size(response, requested)
    if limit is not None and total is not None and total > limit:
        raise BanditDownloadError("Gói mã nguồn BandIt vượt kích thước dự kiến.")
    previous = _read_json(meta) if meta is not None else {}
    validator = _validator(response.headers)
    previous_total = previous.get("total")
    previous_validator = previous.get("validator")
    if offset and isinstance(previous_total, int) and previous_total != total:
        raise _ResumeChanged("Kích thước tệp BandIt đã thay đổi trên máy chủ.")
    if offset and isinstance(previous_validator, str) and validator and validator != previous_validator:
        raise _ResumeChanged("Máy chủ đã đổi tệp trong lúc tải tiếp BandIt.")
    _disk_check(path.parent, total - offset if total is not None else None)
    start = last = time.monotonic()
    done = offset
    _event(report, asset, "downloading", done, total)
    try:
        with path.open("ab" if offset else "wb") as output:
            if meta is not None:
                _write_json(meta, {"url": url, "total": total, "validator": validator or (previous_validator if offset else None)})
            while block := response.read(_CHUNK):
                done += len(block)
                if (total is not None and done > total) or (limit is not None and done > limit):
                    raise BanditDownloadError("Máy chủ trả nhiều dữ liệu BandIt hơn kích thước dự kiến.")
                output.write(block)
                now = time.monotonic()
                if now - last >= 0.5:
                    _event(report, asset, "downloading", done, total, started=start, initial=offset)
                    last = now
            output.flush()
            os.fsync(output.fileno())
    except (OSError, http.client.HTTPException) as error:
        if isinstance(error, OSError) and error.errno == errno.ENOSPC:
            raise BanditDownloadError("Ổ đĩa hết chỗ khi lưu BandIt. Giải phóng dung lượng rồi tải tiếp.") from error
        raise BanditDownloadError("Tải BandIt bị gián đoạn. Phần đã ghi có thể dùng để tải tiếp.") from error
    _event(report, asset, "downloading", done, total or done, started=start, initial=offset)
    if count is not None and done - offset != count:
        raise BanditDownloadError("Máy chủ đóng kết nối sớm. Hãy thử lại để tải tiếp BandIt.")
    return done, total


def _transfer(url: str, path: Path, *, asset: str, report: Report | None, meta: Path | None = None, limit=None):
    partial = _read_json(meta) if meta is not None else {}
    allow_resume = meta is not None and partial.get("url", url) == url
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise BanditDownloadError("Đường dẫn phần tải tạm BandIt không hợp lệ.")
    offset = path.stat().st_size if allow_resume and path.is_file() else 0
    full = partial.get("total")
    if offset and isinstance(full, int) and offset == full:
        return
    if isinstance(full, int) and offset > full:
        offset = 0
    try:
        while True:
            try:
                response = _open_download(url, offset, partial.get("validator"))
            except HTTPError as error:
                with error:
                    if error.code != 416 or not offset:
                        raise BanditDownloadError(f"Máy chủ chính thức trả lỗi HTTP {error.code} khi tải BandIt.") from error
                    match = _UNSATISFIED_RANGE.fullmatch(error.headers.get("Content-Range", "").strip())
                    if match and int(match.group(1)) == offset:
                        return
                offset = 0
                continue
            with response:
                try:
                    done, total = _stream_response(response, path, meta, url, asset, report, offset, limit=limit)
                except _ResumeChanged:
                    offset = 0
                    partial = {}
                    continue
            if total is None or done == total:
                return
            if done <= offset:
                raise BanditDownloadError("Tải BandIt không nhận thêm dữ liệu. Hãy thử lại.")
            offset = done
            partial = _read_json(meta) if meta is not None else {}
    except URLError as error:
        tunnel = re.match(r"Tunnel connection failed: (\d{3})(?:\s|$)", str(error.reason))
        if tunnel:
            raise BanditDownloadError(
                f"Proxy từ chối kết nối tới nguồn tải BandIt chính thức (HTTP {tunnel.group(1)})."
            ) from error
        raise BanditDownloadError("Không thể kết nối HTTPS tới nguồn tải BandIt chính thức.") from error
    except (TimeoutError, http.client.HTTPException) as error:
        raise BanditDownloadError("Kết nối tới nguồn tải BandIt bị gián đoạn. Hãy thử lại.") from error


def _extract_source(archive: Path, destination: Path):
    total = 0
    with tarfile.open(archive, "r:gz") as bundle:
        for count, member in enumerate(bundle, 1):
            raw = member.name.split("/")
            if (
                raw[0] != _SOURCE_ROOT
                or any(
                    part in {"", ".", ".."} or "\\" in part or ":" in part or part.endswith((".", " "))
                    or PureWindowsPath(part).is_reserved()
                    for part in raw
                )
            ):
                raise BanditDownloadError("Gói mã nguồn BandIt chứa đường dẫn không hợp lệ.")
            relative = PurePosixPath(*raw[1:])
            target = destination.joinpath(*relative.parts)
            total += member.size
            if count > 512 or total > _SOURCE_LIMIT or not (member.isdir() or member.isfile()):
                raise BanditDownloadError("Gói mã nguồn BandIt chứa mục ngoài dự kiến.")
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with bundle.extractfile(member) as input_file, target.open("xb") as output:
                    shutil.copyfileobj(input_file, output)


def _install_source(source: Path, report: Report | None):
    _event(report, "source", "checking", 0, None)
    if _source_tree_hash(source) == _SOURCE_TREE_SHA256:
        _event(report, "source", "ready", _SOURCE_ARCHIVE_BYTES, _SOURCE_ARCHIVE_BYTES)
        return
    if source.is_symlink() or (source.exists() and not source.is_dir()):
        raise BanditDownloadError("Đường dẫn mã nguồn BandIt phải là một thư mục thông thường.")
    had_source = source.is_dir()
    known_location = source.name == "source" and source.parent.name == "bandit-v2"
    has_bandit_files = (source / "src/models/bandit/bandit.py").is_file()
    if had_source and not (known_location or has_bandit_files) and next(source.iterdir(), None) is not None:
        raise BanditDownloadError(
            "Đường dẫn mã nguồn tùy chỉnh chứa dữ liệu khác. Chọn thư mục riêng cho BandIt trong cấu hình."
        )
    source.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".bandit-source-", dir=source.parent) as directory:
        archive = Path(directory) / "source.tar.gz"
        _transfer(BANDIT_SOURCE_URL, archive, asset="source", report=report, limit=_SOURCE_LIMIT)
        size = archive.stat().st_size
        _event(report, "source", "verifying", 0, size)
        if hashlib.sha256(archive.read_bytes()).hexdigest() != _SOURCE_ARCHIVE_SHA256:
            raise BanditDownloadError("SHA-256 của gói mã nguồn BandIt không khớp bản đã ghim.")
        extracted = Path(directory) / "source"
        extracted.mkdir()
        _extract_source(archive, extracted)
        if _source_tree_hash(extracted) != _SOURCE_TREE_SHA256:
            raise BanditDownloadError("Mã nguồn BandIt không khớp revision đã xác minh.")
        backup = None
        if source.exists():
            if _source_tree_hash(source) == _SOURCE_TREE_SHA256:
                _event(report, "source", "ready", size, size)
                return
            if not had_source or source.is_symlink() or not source.is_dir():
                raise BanditDownloadError("Đã xuất hiện thư mục khác trong lúc cài BandIt.")
            backup = source.with_name(f"{source.name}.previous-{uuid4().hex[:12]}")
            source.replace(backup)
        try:
            extracted.replace(source)
        except OSError:
            if backup is not None:
                backup.replace(source)
            raise
        _event(report, "source", "ready", size, size)


def _install_checkpoint(checkpoint: Path, report: Report | None):
    _event(report, "checkpoint", "checking", 0, None)
    stamp = None
    if checkpoint.is_file() and not checkpoint.is_symlink():
        before = _file_stamp(checkpoint)
        receipt = _read_json(_receipt_path(checkpoint))
        if receipt == {**before, "md5": BANDIT_CHECKPOINT_MD5}:
            _event(report, "checkpoint", "ready", before["size"], before["size"])
            return
        if _hash_checkpoint(checkpoint, report) == BANDIT_CHECKPOINT_MD5 and before == _file_stamp(checkpoint):
            stamp = before
    elif checkpoint.exists() or checkpoint.is_symlink():
        raise BanditDownloadError("Đường dẫn checkpoint BandIt phải là một tệp thông thường.")
    if stamp is None:
        partial = checkpoint.with_name(checkpoint.name + ".part")
        meta = checkpoint.with_name(checkpoint.name + ".part.json")
        _transfer(BANDIT_CHECKPOINT_URL, partial, asset="checkpoint", report=report, meta=meta)
        if _hash_checkpoint(partial, report) != BANDIT_CHECKPOINT_MD5:
            partial.unlink(missing_ok=True)
            meta.unlink(missing_ok=True)
            raise BanditDownloadError("MD5 của phần tải BandIt không khớp nguồn chính thức. Hãy tải lại.")
        backup = None
        if checkpoint.exists():
            backup = checkpoint.with_name(f"{checkpoint.name}.unverified-{uuid4().hex[:12]}")
            checkpoint.replace(backup)
        try:
            partial.replace(checkpoint)
        except OSError:
            if backup is not None:
                backup.replace(checkpoint)
            raise
        meta.unlink(missing_ok=True)
        stamp = _file_stamp(checkpoint)
    _write_json(_receipt_path(checkpoint), {**stamp, "md5": BANDIT_CHECKPOINT_MD5})
    _event(report, "checkpoint", "ready", stamp["size"], stamp["size"])


def install_assets(source: Path, checkpoint: Path, *, report: Report | None = None) -> dict:
    """Verify or install both assets, keeping checkpoint progress on connection errors."""
    source, checkpoint = Path(source), Path(checkpoint)
    if checkpoint.resolve().is_relative_to(source.resolve()):
        raise BanditDownloadError("Đặt checkpoint bên ngoài thư mục mã nguồn BandIt, ví dụ ngay cạnh thư mục source.")
    try:
        checkpoint.parent.mkdir(parents=True, exist_ok=True)
        lock = checkpoint.with_name(checkpoint.name + ".install.lock")
        with _install_lock(lock):
            _install_source(source, report)
            _install_checkpoint(checkpoint, report)
        return check_assets(source, checkpoint)
    except (OSError, tarfile.TarError) as error:
        raise BanditDownloadError("Không thể ghi hoặc mở tệp BandIt. Kiểm tra dung lượng và quyền thư mục.") from error
