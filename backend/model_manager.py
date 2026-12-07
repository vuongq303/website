"""Process-local, lazy inference sessions and measured TTS performance."""

from __future__ import annotations

from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
import logging
import os
from pathlib import Path
from threading import RLock
from time import perf_counter

import psutil

LOGGER = logging.getLogger(__name__)
_MIB = 1024**2


def performance_mode() -> str:
    mode = os.getenv("VIDEO_PERFORMANCE_MODE", "balanced").strip().lower()
    if mode == "saver":
        return "economy"
    return mode if mode in {"economy", "balanced", "high"} else "balanced"


def inference_threads() -> int:
    try:
        count = len(psutil.Process().cpu_affinity())
    except (AttributeError, NotImplementedError, psutil.Error):
        count = os.cpu_count() or 1
    mode = performance_mode()
    if mode == "economy":
        return 1
    if mode == "high":
        return min(8, max(1, count))
    return min(4, max(1, count // 2))


def asset_stamp(paths: tuple[Path, ...]) -> tuple:
    stamps = []
    for path in paths:
        info = path.stat()
        stamps.append((str(path), info.st_size, info.st_mtime_ns, info.st_ctime_ns))
    return tuple(stamps)


@dataclass
class LoadedModel:
    value: object
    name: str
    device: str
    estimated_bytes: int


class ModelManager:
    """Hold live sessions across adapters in one worker, with exclusive inference access."""

    def __init__(self):
        self._models: OrderedDict[tuple, LoadedModel] = OrderedDict()
        self._lock = RLock()
        self._loads = 0
        self._hits = 0
        self._load_seconds = 0.0
        self._generation_seconds = 0.0
        self._audio_seconds = 0.0
        self._utterances = 0
        self._success: set[str] = set()
        self._failed: set[str] = set()
        self._gpu_disabled = False
        self._active: LoadedModel | None = None

    def _reclaim(self, new_size: int) -> None:
        limit, ceiling = {
            "economy": (1, 512 * _MIB), "balanced": (2, 1024 * _MIB), "high": (3, 2048 * _MIB),
        }[performance_mode()]
        known = sum(item.estimated_bytes for item in self._models.values())
        try:
            available = psutil.virtual_memory().available
        except (OSError, psutil.Error):
            available = ceiling
        ceiling = min(ceiling, (available + known) // 3)
        while self._models and (len(self._models) >= limit or known + new_size > ceiling):
            key, stale = next(iter(self._models.items()))
            known -= stale.estimated_bytes
            self.discard(key)

    @contextmanager
    def use(self, key: tuple, name: str, estimated_bytes: int, loader):
        with self._lock:
            loaded = self._models.get(key)
            if loaded is None:
                self._reclaim(estimated_bytes)
                started = perf_counter()
                value, device = loader()
                elapsed = perf_counter() - started
                loaded = LoadedModel(value, name, device, estimated_bytes)
                self._models[key] = loaded
                self._loads += 1
                self._load_seconds += elapsed
                LOGGER.info("Đã nạp mô hình TTS %s trên %s sau %.3f giây", name, device, elapsed)
            else:
                self._models.move_to_end(key)
                self._hits += 1
            self._active = loaded
            yield loaded

    def discard(self, key: tuple) -> None:
        with self._lock:
            removed = self._models.pop(key, None)
            if self._active is removed:
                self._active = None

    def allow_cuda(self) -> bool:
        with self._lock:
            return not self._gpu_disabled and performance_mode() != "economy"

    def disable_cuda(self, key: tuple | None = None) -> None:
        with self._lock:
            self._gpu_disabled = True
            stale = [item for item, model in self._models.items() if item == key or model.device == "cuda"]
            for item in stale:
                self.discard(item)

    def record(self, voice: str, elapsed: float, duration: float | None) -> None:
        with self._lock:
            if duration is None:
                self._failed.add(voice)
                return
            self._success.add(voice)
            self._utterances += 1
            self._generation_seconds += elapsed
            self._audio_seconds += duration

    def snapshot(self) -> dict:
        with self._lock:
            accesses = self._loads + self._hits
            return {
                "mode": performance_mode(), "threads": inference_threads(),
                "model": self._active.name if self._active else None,
                "device": self._active.device if self._active else None,
                "resident_models": len(self._models), "model_loads": self._loads,
                "model_cache_hits": self._hits, "model_cache_hit_ratio": self._hits / accesses if accesses else None,
                "model_load_seconds": self._load_seconds, "utterances": self._utterances,
                "generation_seconds": self._generation_seconds, "audio_seconds": self._audio_seconds,
                "audio_per_wall_second": self._audio_seconds / self._generation_seconds if self._generation_seconds else None,
                "voices_succeeded": len(self._success), "voices_failed": len(self._failed),
                "cuda_fallback": self._gpu_disabled,
            }


TTS_MODELS = ModelManager()
