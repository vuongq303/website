"""Server defaults selected for new jobs by the local administrator."""

import json
import os
import re
from uuid import uuid4

from .system import DATA


OVERRIDES = DATA / "model-settings.json"
WHISPER_MODELS = {
    "tiny", "tiny.en", "base", "base.en", "small", "small.en", "medium", "medium.en",
    "large-v1", "large-v2", "large-v3", "distil-large-v3", "distil-medium.en", "distil-small.en", "turbo",
    "large-v3-turbo",
}
OLLAMA_TAG = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*(?:/[a-zA-Z0-9][a-zA-Z0-9_.-]*)?(?::[a-zA-Z0-9][a-zA-Z0-9_.-]*)?")


def validated(whisper, ollama):
    whisper = whisper.strip()
    ollama = ollama.strip()
    if whisper and whisper not in WHISPER_MODELS:
        raise ValueError("Tên mô hình Whisper chưa được hỗ trợ. Để trống để dùng đường dẫn trong .env.")
    if ollama and (not OLLAMA_TAG.fullmatch(ollama) or ollama.endswith((":cloud", "-cloud"))):
        raise ValueError("Nhập tên mô hình Ollama cục bộ hợp lệ, ví dụ qwen2.5:7b.")
    return {"whisper_model": whisper, "ollama_model": ollama}


def get_settings():
    try:
        value = json.loads(OVERRIDES.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return validated("", "")
    if not isinstance(value, dict):
        raise ValueError("Tệp cấu hình mô hình không hợp lệ.")
    return validated(value.get("whisper_model", ""), value.get("ollama_model", ""))


def save(whisper, ollama):
    settings = validated(whisper, ollama)
    temporary = OVERRIDES.with_name(f".models-{uuid4().hex}.tmp")
    try:
        with temporary.open("x", encoding="utf-8") as file:
            json.dump(settings, file, ensure_ascii=False)
        temporary.replace(OVERRIDES)
    finally:
        temporary.unlink(missing_ok=True)
    return settings


def snapshot():
    settings = get_settings()
    return {
        "WHISPER_MODEL": settings["whisper_model"] or os.getenv("WHISPER_MODEL", "small"),
        "OLLAMA_MODEL": settings["ollama_model"] or os.getenv("OLLAMA_MODEL", "qwen2.5:7b"),
    }
