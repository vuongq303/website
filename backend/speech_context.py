"""Bounded contextual speech grouping and conservative WAV pause alignment."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
import re
import wave


SPEECH_REVISION = 1
MAX_LINES = 4
MAX_GAP = 0.75
MAX_SPAN = 15.0
MAX_CHARACTERS = 540
PAUSE_SECONDS = 0.10


@dataclass(frozen=True)
class Cue:
    index: int
    speaker: str
    start: float
    end: float
    text: str
    voice: str
    rate: float
    pitch: float
    emotion: str | None = None


def groups(cues: Iterable[Cue]) -> Iterable[list[Cue]]:
    batch: list[Cue] = []
    characters = 0
    for cue in cues:
        if batch:
            first, previous = batch[0], batch[-1]
            compatible = (
                cue.speaker != "speaker-unknown" and cue.speaker == previous.speaker
                and (cue.voice, cue.rate, cue.pitch, cue.emotion)
                == (previous.voice, previous.rate, previous.pitch, previous.emotion)
                and cue.index == previous.index + 1 and 0 <= cue.start - previous.end <= MAX_GAP
                and len(batch) < MAX_LINES and cue.end - first.start <= MAX_SPAN
                and characters + len(cue.text) + 2 <= MAX_CHARACTERS
            )
            if not compatible:
                yield batch
                batch = []
                characters = 0
        batch.append(cue)
        characters += len(cue.text) + 2
    if batch:
        yield batch


def reading_text(cues: list[Cue]) -> str:
    parts = []
    for position, cue in enumerate(cues):
        text = cue.text
        if position + 1 < len(cues) and not text.rstrip('\"”»\')]}').endswith((".", "?", "!", "…", ",", ":", ";")):
            following = cues[position + 1]
            continuation = following.text[0].islower() and following.start - cue.end < 0.25
            text += "," if continuation else "."
        parts.append(text)
    return " ".join(parts)


def _text_weight(text: str) -> float:
    words = re.findall(r"\w+", text)
    return max(1.0, sum(0.75 + min(len(word), 12) * 0.15 for word in words))


def _find_pauses(samples, sample_rate: int) -> tuple[int, int, list[tuple[int, int]]]:
    import numpy as np

    block_size = max(1, round(sample_rate * 0.01))
    blocks = samples[:len(samples) // block_size * block_size].reshape(-1, block_size, samples.shape[1])
    if not len(blocks):
        return 0, 0, []
    energy = np.sqrt(np.mean(blocks.astype(np.float32) ** 2, axis=(1, 2)))
    threshold = max(16, float(np.percentile(energy, 85)) * 0.055)
    sounding = np.flatnonzero(energy > threshold)
    if not len(sounding):
        return 0, 0, []
    first, last = int(sounding[0]), int(sounding[-1]) + 1
    pauses = []
    minimum = round(PAUSE_SECONDS * sample_rate / block_size)
    for left, right in zip(sounding[:-1], sounding[1:]):
        if right - left - 1 >= minimum:
            pauses.append((int(left + 1) * block_size, int(right) * block_size))
    return first * block_size, last * block_size, pauses


def _boundaries(samples, sample_rate, cues):
    first, last, pauses = _find_pauses(samples, sample_rate)
    active = last - first
    if active < sample_rate * 0.2 * len(cues) or len(pauses) < len(cues) - 1:
        return None

    weights = [_text_weight(cue.text) for cue in cues]
    weight = sum(weights)
    source_duration = cues[-1].end - cues[0].start
    tolerance = round(sample_rate * min(0.65, max(0.24, active / sample_rate * 0.15)))
    minimum_spacing = round(sample_rate * 0.19)
    boundaries = [0]
    elapsed_weight = 0.0
    for index, cue in enumerate(cues[:-1]):
        elapsed_weight += weights[index]
        source_position = (cue.end + cues[index + 1].start) / 2 - cues[0].start
        expected = first + active * (0.8 * elapsed_weight / weight + 0.2 * source_position / source_duration)
        candidates = []
        for start, end in pauses:
            middle = (start + end) // 2
            if middle - boundaries[-1] < minimum_spacing or last - middle < minimum_spacing:
                continue
            distance = abs(middle - expected)
            if distance <= tolerance:
                score = distance - min(end - start, sample_rate * 0.30) * 0.18
                candidates.append((score, middle))
        candidates.sort()
        if not candidates or (len(candidates) > 1 and candidates[1][0] - candidates[0][0] < sample_rate * 0.08):
            return None
        boundaries.append(candidates[0][1])
    boundaries.append(len(samples))

    active_boundaries = [first, *boundaries[1:-1], last]
    for start, end, lexical_weight in zip(active_boundaries[:-1], active_boundaries[1:], weights, strict=True):
        predicted = active * lexical_weight / weight
        if end - start < max(minimum_spacing, predicted * 0.50) or end - start > predicted * 1.80:
            return None
    return boundaries


def split_reading(source: Path, cues: list[Cue], destinations: list[Path], check) -> list[float] | None:
    """Split on credible quiet pauses only. Any uncertain reading falls back to single cues."""
    import numpy as np

    if all(path.is_file() for path in destinations):
        try:
            durations = []
            for path in destinations:
                with wave.open(str(path), "rb") as clip:
                    durations.append(clip.getnframes() / clip.getframerate())
            return durations
        except (EOFError, OSError, wave.Error):
            pass
    try:
        with wave.open(str(source), "rb") as recording:
            channels, size, rate, frames, _typ, _description = recording.getparams()
            if size != 2 or channels not in (1, 2) or frames > rate * 45:
                return None
            pcm = recording.readframes(frames)
    except (EOFError, OSError, wave.Error):
        return None
    if len(pcm) != frames * channels * size:
        return None

    check()
    samples = np.frombuffer(pcm, dtype="<i2").reshape(-1, channels)
    boundaries = _boundaries(samples, rate, cues)
    if boundaries is None:
        return None

    durations = []
    for path, start, end in zip(destinations, boundaries[:-1], boundaries[1:], strict=True):
        check()
        temporary = path.with_suffix(".tmp.wav")
        with wave.open(str(temporary), "wb") as clip:
            clip.setnchannels(channels)
            clip.setsampwidth(size)
            clip.setframerate(rate)
            clip.writeframes(memoryview(pcm)[start * channels * size:end * channels * size])
        temporary.replace(path)
        durations.append((end - start) / rate)
    return durations
