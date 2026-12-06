"""Provision the local models and verify the published digests."""

from __future__ import annotations

import argparse
import hashlib
from importlib.metadata import PackageNotFoundError, version
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from urllib.parse import urlsplit
from urllib.request import urlopen

from .desktop import ROOT, executable, local_json, local_ollama, settings_path


WHISPER_REPOS = {
    name: f"Systran/faster-whisper-{name}"
    for name in ("tiny", "base", "small", "medium", "large-v2", "large-v3")
}
VIVOS_NAME = "vi_VN-vivos-x_low"
VIVOS_FOLDER = "vi/vi_VN/vivos/x_low"
VAIS_NAME = "vi_VN-vais1000-medium"
VAIS_ARCHIVE = f"vits-piper-{VAIS_NAME}"
VAIS_ARCHIVE_SHA256 = "fa1367710767d36ed5cf13b4a449e20c35ffd12791c2e47c2e64142bfa55551a"
VAIS_FILES = {
    f"{VAIS_NAME}.onnx.json": (f"{VAIS_NAME}.onnx.json", "fafb9da1354ed4b77c31af228ed41fb41cd825c14cffa105454b25e6ae751ee0"),
    "MODEL_CARD": (f"{VAIS_NAME}.MODEL_CARD", "302db8a930ffc2b1c2181db26deaf8272116eca2b08b8f80da6375b0a994af7b"),
    f"{VAIS_NAME}.onnx": (f"{VAIS_NAME}.onnx", "df1512ef3265609f147ae23726b8c8867c6d28e60acb9ffca3545e11783b809f"),
}


def digest_file(path: Path, algorithm: str) -> str:
    with path.open("rb") as source:
        if algorithm != "git-sha1":
            return hashlib.file_digest(source, algorithm).hexdigest()
        digest = hashlib.sha1(usedforsecurity=False)
        digest.update(f"blob {path.stat().st_size}\0".encode("ascii"))
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
        return digest.hexdigest()


def install_release_asset(url: str, target: Path, sha256: str) -> None:
    if target.is_file():
        if digest_file(target, "sha256") == sha256:
            print(f"Đã xác minh mô hình hiện có: {target.name}.")
            return
        raise RuntimeError(f"SHA-256 của {target.name} không khớp. Di chuyển tệp này để tải lại bản chính thức.")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".download-", dir=target.parent) as temporary:
        staged = Path(temporary) / target.name
        with urlopen(url, timeout=45) as source, staged.open("xb") as output:
            size = source.headers.get("Content-Length", "")
            if size.isdigit() and shutil.disk_usage(target.parent).free < int(size) + 16 * 1024**2:
                raise RuntimeError(f"Không đủ dung lượng để tải {target.name}.")
            shutil.copyfileobj(source, output, 1024 * 1024)
        if digest_file(staged, "sha256") != sha256:
            raise RuntimeError(f"SHA-256 của {target.name} không khớp với bản phát hành chính thức.")
        staged.replace(target)
    print(f"Đã tải và xác minh {target.name}.")


def install_speaker_embedding() -> None:
    from backend.speakers import SPEAKER_MODEL_SHA256, SPEAKER_MODEL_URL, speaker_embedding_model

    install_release_asset(SPEAKER_MODEL_URL, speaker_embedding_model(), SPEAKER_MODEL_SHA256)


def install_diarization(models: Path) -> None:
    from huggingface_hub import get_token

    token = get_token()
    target = settings_path("PYANNOTE_MODEL", str(models / "pyannote" / "community-1"))
    if not token and not (target / ".verified.json").is_file():
        raise RuntimeError("Hãy chấp nhận điều khoản Community-1 và thiết lập token Hugging Face chỉ đọc.")
    install_hf("pyannote/speaker-diarization-community-1", target, {"config.yaml"}, token=token, include_all=True)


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


def install_vieneu(models: Path) -> None:
    from backend.tts_models import VIENEU_CODEC_FILES, VIENEU_CODEC_REPO, VIENEU_GRAPH_FILES, VIENEU_MODEL_REPO, VIENEU_VERSION

    target = settings_path("VIENEU_MODEL_DIR", str(models / "vieneu-v3-turbo"))
    install_hf(VIENEU_MODEL_REPO, target, {f"onnx_update/{name}" for name in VIENEU_GRAPH_FILES})
    install_hf(VIENEU_CODEC_REPO, target / "codec", set(VIENEU_CODEC_FILES))
    try:
        if version("vieneu") == VIENEU_VERSION:
            return
    except PackageNotFoundError:
        pass
    if sys.prefix == sys.base_prefix:
        raise RuntimeError("Chạy install.bat để tạo .venv trước khi cài SDK VieNeu-TTS.")
    subprocess.run([sys.executable, "-m", "pip", "--disable-pip-version-check", "--no-input", "install",
                    "-r", str(ROOT / "requirements.txt"), f"vieneu=={VIENEU_VERSION}"], check=True)


def install_vais(target: Path) -> None:
    missing = {}
    for name, (local_name, checksum) in VAIS_FILES.items():
        path = target / local_name
        if not path.is_file():
            missing[f"{VAIS_ARCHIVE}/{name}"] = (local_name, checksum)
        elif digest_file(path, "sha256") != checksum:
            raise RuntimeError(f"SHA-256 của {path.name} không khớp. Di chuyển tệp này để tải giọng chính thức.")
    if not missing:
        print(f"Đã xác minh giọng neural có sẵn: {VAIS_NAME}.")
        return

    target.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".piper-", dir=target.parent) as temporary:
        stage = Path(temporary)
        archive = stage / f"{VAIS_ARCHIVE}.tar.bz2"
        url = f"https://github.com/k2-fsa/sherpa-onnx/releases/download/tts-models/{archive.name}"
        install_release_asset(url, archive, VAIS_ARCHIVE_SHA256)
        with tarfile.open(archive, "r|bz2") as bundle:
            for member in bundle:
                if member.name in missing and member.isfile():
                    name, _ = missing[member.name]
                    with bundle.extractfile(member) as data, (stage / name).open("xb") as output:
                        shutil.copyfileobj(data, output, 1024 * 1024)
        for name, checksum in missing.values():
            path = stage / name
            if not path.is_file() or digest_file(path, "sha256") != checksum:
                raise RuntimeError(f"SHA-256 của {name} không khớp với bản phát hành chính thức.")
        for name, _ in missing.values():
            (stage / name).replace(target / name)
    print(f"Đã cài giọng neural {VAIS_NAME}.")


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


def install_bandit() -> None:
    from backend.bandit_install import install

    install()


def main() -> int:
    parser = argparse.ArgumentParser()
    bandit = parser.add_mutually_exclusive_group()
    bandit.add_argument("--skip-bandit", action="store_true", help="Bỏ qua BandIt khi tải các mô hình còn lại.")
    bandit.add_argument("--bandit-only", action="store_true", help="Chỉ tải và xác minh checkpoint BandIt v2 chính thức.")
    bandit.add_argument("--tts-only", action="store_true", help="Chỉ chuẩn bị mô hình giọng đọc neural và WeSpeaker.")
    parser.add_argument("--piper", action="store_true", help="Tải thêm giọng Piper VIVOS cho dự án cũ.")
    parser.add_argument("--diarization", action="store_true")
    args = parser.parse_args()
    os.chdir(ROOT)
    os.environ["HF_HUB_OFFLINE"] = "0"
    failures = []

    def provision(name, install, *parameters, required=True, **options):
        try:
            install(*parameters, **options)
        except Exception as error:
            if required:
                failures.append(name)
            message = str(error)
            if token := os.getenv("HF_TOKEN"):
                message = message.replace(token, "[đã ẩn]")
            level = "Lỗi" if required else "Cảnh báo"
            print(f"{level} · {name}: {message}", file=sys.stderr)
            return False
        return True

    if args.bandit_only:
        if args.piper or args.diarization:
            parser.error("--bandit-only dùng riêng với BandIt. Bỏ cờ này để tải thêm Piper hoặc Community-1.")
        provision("BandIt", install_bandit)
        return int(bool(failures))

    models = settings_path("VIDEO_TRANSLATOR_MODELS", "models")
    piper = settings_path("PIPER_VOICE_DIR", str(models / "piper"))

    def install_tts_models():
        piper_ready = provision("Piper VAIS 1000", install_vais, piper, required=False)
        vieneu_ready = provision("VieNeu-TTS v3 Turbo", install_vieneu, models, required=False)
        if not vieneu_ready:
            if piper_ready:
                print("Giọng neural sẵn có: Piper VAIS 1000 medium.")
            else:
                failures.append("Giọng neural tiếng Việt")
                print("Chưa chuẩn bị được giọng neural tiếng Việt. Kiểm tra các lỗi tải mô hình phía trên.", file=sys.stderr)
        if args.piper:
            provision("Piper VIVOS", install_hf, "rhasspy/piper-voices", piper,
                      {f"{VIVOS_FOLDER}/{VIVOS_NAME}.onnx", f"{VIVOS_FOLDER}/{VIVOS_NAME}.onnx.json"},
                      manifest_name=f".{VIVOS_NAME}.verified.json", flatten=True)

    if args.tts_only:
        provision("WeSpeaker", install_speaker_embedding)
        install_tts_models()
        if args.diarization:
            provision("Community-1", install_diarization, models)
        return int(bool(failures))

    size = os.getenv("WHISPER_SIZE", "small")
    if size not in WHISPER_REPOS:
        parser.error("WHISPER_SIZE cần là tiny, base, small, medium, large-v2 hoặc large-v3.")
    whisper = settings_path("WHISPER_MODEL", str(models / "whisper" / size))
    provision("Faster-Whisper", install_hf, WHISPER_REPOS[size], whisper,
              {"config.json", "model.bin", "tokenizer.json"}, include_all=True)
    provision("WeSpeaker", install_speaker_embedding)
    provision("Ollama", install_ollama)
    install_tts_models()
    if args.diarization:
        provision("Community-1", install_diarization, models)
    else:
        print("Community-1 cần quyền truy cập Hugging Face. Dùng download_models.bat -Diarization khi cần.")
    if not args.skip_bandit:
        provision("BandIt", install_bandit)
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
