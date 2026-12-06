"""Provision the local models and verify the published digests."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import quote, urlsplit
from urllib.request import urlopen

from .desktop import ROOT, executable, local_json, local_ollama, settings_path


BANDIT_REVISION = "d5563d9031e95fdaa3e5a73d5020b9a0df61adb6"
WHISPER_REPOS = {
    name: f"Systran/faster-whisper-{name}"
    for name in ("tiny", "base", "small", "medium", "large-v2", "large-v3")
}
VIVOS_NAME = "vi_VN-vivos-x_low"
VIVOS_FOLDER = "vi/vi_VN/vivos/x_low"


def digest_file(path: Path, algorithm: str) -> str:
    with path.open("rb") as source:
        if algorithm != "git-sha1":
            return hashlib.file_digest(source, algorithm).hexdigest()
        digest = hashlib.sha1(usedforsecurity=False)
        digest.update(f"blob {path.stat().st_size}\0".encode("ascii"))
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
        return digest.hexdigest()


def safe_path(value: str) -> PurePosixPath:
    path = PurePosixPath(value)
    if path.is_absolute() or not path.parts or any(part in {"..", "."} or ":" in part or "\\" in part for part in path.parts):
        raise ValueError("Tên tệp trong manifest mô hình không hợp lệ.")
    return path


def verify(root: Path, entries: list[dict]) -> bool:
    seen = set()
    for entry in entries:
        name = safe_path(entry["path"])
        if name in seen:
            return False
        seen.add(name)
        path = root.joinpath(*name.parts)
        if not path.is_file() or path.stat().st_size != entry["size"]:
            return False
        try:
            path.resolve().relative_to(root.resolve())
        except ValueError:
            return False
        if digest_file(path, entry["algorithm"]) != entry["digest"]:
            return False
    return bool(seen)


def install_hf(repo: str, target: Path, required: set[str], *, manifest_name=".verified.json",
               token: str | None = None, flatten: bool = False, include_all: bool = False) -> None:
    from huggingface_hub import HfApi, snapshot_download

    manifest_path = target / manifest_name
    if manifest_path.is_file():
        try:
            recorded = json.loads(manifest_path.read_text(encoding="utf-8"))
            expected_names = {PurePosixPath(name).name if flatten else name for name in required}
            actual_names = {entry["path"] for entry in recorded["files"]}
            if recorded["repo"] == repo and expected_names <= actual_names and verify(target, recorded["files"]):
                print(f"Đã xác minh mô hình hiện có: {repo}.")
                return
        except (OSError, TypeError, ValueError, KeyError):
            pass
    info = HfApi().model_info(repo, token=token, files_metadata=True)
    available = {item.rfilename: item for item in info.siblings or []}
    if not info.sha or not required <= available.keys():
        raise RuntimeError(f"Danh sách tệp chính thức của {repo} không có đủ mô hình cần thiết.")
    selected = sorted(available.keys() if include_all else required)
    files = []
    for name in selected:
        item = available[name]
        sha256 = item.lfs.sha256 if item.lfs else None
        digest = sha256 or item.blob_id
        if not digest or item.size is None:
            raise RuntimeError(f"Thiếu checksum hoặc kích thước chính thức cho {repo}/{name}.")
        files.append({"path": name, "size": item.size, "algorithm": "sha256" if sha256 else "git-sha1", "digest": digest})
    target.mkdir(parents=True, exist_ok=True)
    size_required = sum(item["size"] for item in files)
    if shutil.disk_usage(target).free < size_required + 64 * 1024**2:
        raise RuntimeError(f"Không đủ dung lượng để tải {repo}.")
    with tempfile.TemporaryDirectory(prefix=".download-", dir=target.parent) as temporary:
        stage = Path(temporary)
        snapshot_download(repo_id=repo, revision=info.sha, allow_patterns=selected, local_dir=stage, token=token)
        if not verify(stage, files):
            raise RuntimeError(f"Checksum mô hình {repo} không khớp. Các tệp tải xuống sẽ không được dùng.")
        for entry in files:
            name = safe_path(entry["path"])
            origin = stage.joinpath(*name.parts)
            destination = target / name.name if flatten else target.joinpath(*name.parts)
            destination.parent.mkdir(parents=True, exist_ok=True)
            origin.replace(destination)
            entry["path"] = destination.relative_to(target).as_posix()
        staged_manifest = stage / manifest_name
        staged_manifest.write_text(json.dumps({"repo": repo, "revision": info.sha, "files": files}, indent=2),
                                   encoding="utf-8")
        staged_manifest.replace(manifest_path)
    print(f"Đã tải và xác minh {repo} ({info.sha[:10]}).")


def ollama_manifest(model: str) -> tuple[Path, Path]:
    if not re.fullmatch(r"[A-Za-z0-9][\w.-]*(?:/[A-Za-z0-9][\w.-]*){0,2}(?::[A-Za-z0-9][\w.-]*)?", model):
        raise ValueError("OLLAMA_MODEL không phải tên mô hình hợp lệ.")
    name, _, tag = model.partition(":")
    if tag in {"cloud"} or name.endswith("-cloud"):
        raise ValueError("Chọn mô hình Qwen cục bộ của Ollama.")
    parts = name.split("/")
    if len(parts) == 1:
        parts.insert(0, "library")
    if len(parts) == 2:
        parts.insert(0, "registry.ollama.ai")
    root = settings_path("OLLAMA_MODELS", str(Path.home() / ".ollama" / "models"))
    return root, root.joinpath("manifests", *parts, tag or "latest")


def verify_ollama(model: str) -> bool:
    root, manifest_path = ollama_manifest(model)
    if not manifest_path.is_file():
        return False
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        descriptors = [manifest["config"], *manifest["layers"]]
        for item in descriptors:
            digest = item["digest"]
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
                return False
            path = root / "blobs" / digest.replace(":", "-")
            if not path.is_file() or path.stat().st_size != item["size"] or digest_file(path, "sha256") != digest[7:]:
                return False
        return len(descriptors) > 1
    except (OSError, ValueError, KeyError, TypeError):
        return False


def install_ollama() -> None:
    model = os.getenv("OLLAMA_MODEL", "qwen2.5:7b")
    if verify_ollama(model):
        print(f"Đã xác minh trọng số Ollama hiện có: {model}.")
        return
    command = executable("OLLAMA_PATH", "ollama")
    if not command:
        raise RuntimeError("Thiếu Ollama CLI. Chạy install.bat trước.")
    directory, manifest_path = ollama_manifest(model)
    if manifest_path.is_file():
        raise RuntimeError(f"Checksum của {model} không khớp. Kiểm tra kho Ollama tại {directory} trước khi tải lại.")
    with local_ollama(required=True) as endpoint:
        installed = [item.get("name") for item in (local_json(endpoint + "/api/tags") or {}).get("models", [])]
        if model in installed or f"{model}:latest" in installed:
            raise RuntimeError("Ollama đã có mô hình nhưng không tìm thấy manifest của nó. Khai báo đúng OLLAMA_MODELS rồi thử lại.")
        env = {**os.environ, "OLLAMA_HOST": urlsplit(endpoint).netloc}
        subprocess.run([command, "pull", model], env=env, check=True)
    if not verify_ollama(model):
        raise RuntimeError(f"Không xác minh được các blob của {model}. Kiểm tra đường dẫn OLLAMA_MODELS.")


def download_bandit(name: str, checkpoint: Path) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]+\.ckpt", name):
        raise ValueError("BandItFile phải là tên tệp .ckpt trong bản ghi Zenodo chính thức.")
    base = "https://zenodo.org"
    with urlopen(f"{base}/api/records/12701995/files", timeout=30) as response:
        candidates = json.load(response)["entries"]
    entry = next((item for item in candidates if item["key"] == name), None)
    if not entry or not re.fullmatch(r"(?:md5:[0-9a-fA-F]{32}|sha256:[0-9a-fA-F]{64})", entry.get("checksum", "")):
        raise RuntimeError("Không tìm thấy checksum công bố cho tệp BandIt đã chọn.")
    algorithm, expected = entry["checksum"].lower().split(":", 1)
    with tempfile.TemporaryDirectory(prefix=".bandit-", dir=checkpoint.parent) as temporary:
        downloaded = Path(temporary) / "model.ckpt"
        with urlopen(f"{base}/records/12701995/files/{quote(name)}?download=1", timeout=90) as source, downloaded.open("wb") as output:
            shutil.copyfileobj(source, output, 1024 * 1024)
        if (downloaded.stat().st_size != entry["size"] or digest_file(downloaded, algorithm) != expected):
            raise RuntimeError("Checksum BandIt tải về không khớp với hồ sơ chính thức.")
        sha256 = digest_file(downloaded, "sha256")
        downloaded.replace(checkpoint)
        return sha256


def install_bandit(filename: str | None, sha256: str | None, models: Path) -> None:
    source = settings_path("VIDEO_TRANSLATOR_BANDIT_SOURCE", str(models / "bandit-v2" / "source"))
    checkpoint = settings_path("VIDEO_TRANSLATOR_BANDIT_CHECKPOINT", str(models / "bandit-v2" / "model.ckpt"))
    git = shutil.which("git")
    if not git:
        raise RuntimeError("Cần Git để lấy revision BandIt chính thức. Chạy install.bat.")
    source.parent.mkdir(parents=True, exist_ok=True)
    if not source.exists():
        with tempfile.TemporaryDirectory(prefix=".bandit-source-", dir=source.parent) as temporary:
            clone = Path(temporary) / "source"
            subprocess.run([git, "clone", "--no-checkout", "https://github.com/kwatcharasupat/bandit-v2.git", clone], check=True)
            subprocess.run([git, "-C", clone, "checkout", "--detach", BANDIT_REVISION], check=True)
            clone.rename(source)
    revision = subprocess.check_output([git, "-C", source, "rev-parse", "HEAD"], text=True).strip()
    if revision != BANDIT_REVISION or not (source / "configs/models/bandit-mus64.yaml").is_file():
        raise RuntimeError(f"Cần revision BandIt {BANDIT_REVISION}.")
    checkpoint.parent.mkdir(parents=True, exist_ok=True)
    record = checkpoint.with_suffix(checkpoint.suffix + ".sha256")
    if checkpoint.is_file():
        recorded_hash = (record.read_text(encoding="utf-8").split() or [""])[0] if record.is_file() else None
        expected = sha256 or recorded_hash
        if not expected or not re.fullmatch(r"[0-9a-fA-F]{64}", expected):
            raise RuntimeError("Cần BanditSHA256 hoặc file model.ckpt.sha256 cho checkpoint BandIt đã nhập.")
        if digest_file(checkpoint, "sha256") != expected.lower():
            raise RuntimeError("SHA-256 của checkpoint BandIt không khớp.")
    else:
        if not filename:
            raise RuntimeError("BandIt cần checkpoint musical-64 DnR v3 từ Zenodo 12701995. Xem docs/models.md.")
        expected = download_bandit(filename, checkpoint)
    record.write_text(expected.lower() + "\n", encoding="utf-8")
    print("Đã xác minh checkpoint BandIt.")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--skip-bandit", action="store_true")
    parser.add_argument("--bandit-file")
    parser.add_argument("--bandit-sha256")
    parser.add_argument("--piper", action="store_true")
    parser.add_argument("--diarization", action="store_true")
    args = parser.parse_args()
    os.chdir(ROOT)
    os.environ["HF_HUB_OFFLINE"] = "0"
    models = settings_path("VIDEO_TRANSLATOR_MODELS", "models")
    size = os.getenv("WHISPER_SIZE", "small")
    if size not in WHISPER_REPOS:
        parser.error("WHISPER_SIZE cần là tiny, base, small, medium, large-v2 hoặc large-v3.")

    failures = []

    def provision(name, install, *parameters, **options):
        try:
            install(*parameters, **options)
        except Exception as error:
            failures.append(name)
            message = str(error)
            if token := os.getenv("HF_TOKEN"):
                message = message.replace(token, "[đã ẩn]")
            print(f"{name}: {message}", file=sys.stderr)

    whisper = settings_path("WHISPER_MODEL", str(models / "whisper" / size))
    provision("Faster-Whisper", install_hf, WHISPER_REPOS[size], whisper,
              {"config.json", "model.bin", "tokenizer.json"}, include_all=True)
    provision("Ollama", install_ollama)
    if args.piper:
        piper = settings_path("PIPER_VOICE_DIR", str(models / "piper"))
        provision("Piper", install_hf, "rhasspy/piper-voices", piper,
                  {f"{VIVOS_FOLDER}/{VIVOS_NAME}.onnx", f"{VIVOS_FOLDER}/{VIVOS_NAME}.onnx.json"},
                  manifest_name=f".{VIVOS_NAME}.verified.json", flatten=True)
    if args.diarization:
        def install_diarization():
            from huggingface_hub import get_token

            token = get_token()
            diarization = settings_path("PYANNOTE_MODEL", str(models / "pyannote" / "community-1"))
            if not token and not (diarization / ".verified.json").is_file():
                raise RuntimeError("Hãy chấp nhận điều khoản Community-1 và thiết lập token Hugging Face chỉ đọc.")
            install_hf("pyannote/speaker-diarization-community-1", diarization, {"config.yaml"}, token=token, include_all=True)

        provision("Community-1", install_diarization)
    else:
        print("Community-1 cần quyền truy cập Hugging Face. Dùng download_models.bat -Diarization khi cần.")
    if not args.skip_bandit:
        provision("BandIt", install_bandit, args.bandit_file, args.bandit_sha256, models)
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
