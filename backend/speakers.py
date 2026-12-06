"""Local speaker identification and deterministic dubbing voice assignment."""

from __future__ import annotations

from collections import Counter, defaultdict
from importlib.util import find_spec
from pathlib import Path
from statistics import median

from .system import MODELS


SPEAKER_MODEL_URL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/"
    "wespeaker_en_voxceleb_resnet34.onnx"
)
SPEAKER_MODEL_SHA256 = "5ef208a9da1453335308a6b6f4e6dfbd7e183a38b604de0a57664f45d257fe94"
PROFILE_VERSION = 1
DEFAULT_SPEAKER = "speaker-1"
SPEAKER_SIMILARITY = 0.84


def speaker_embedding_model() -> Path:
    return MODELS / "speakers" / "wespeaker_en_voxceleb_resnet34.onnx"


def speaker_embedding_available() -> bool:
    return speaker_embedding_model().is_file() and find_spec("sherpa_onnx") is not None


def speaker_id(line: dict) -> str:
    return str(line.get("speaker") or DEFAULT_SPEAKER)


def select_automatic_voices(timeline: dict, voices: list[dict]) -> dict[str, str]:
    """Assign one neural voice to each detected speaker, consistently across renders."""
    choices = [voice for voice in voices if voice.get("available", True)
               and voice.get("quality") == "neural" and voice.get("automatic", True)]
    if not choices:
        return {}

    profiles = {str(profile["id"]): profile for profile in timeline.get("speakers", []) if profile.get("id")}
    ordered = dict.fromkeys(speaker_id(line) for line in timeline.get("segments", []))
    ordered = sorted(ordered, key=lambda identifier: (identifier == "speaker-unknown", identifier))
    assigned: dict[str, str] = {}
    uses: Counter[str] = Counter()
    for identifier in ordered:
        profile = profiles.get(identifier, {})
        vocal_type = {"lower": "male", "higher": "female"}.get(profile.get("voice_register"))
        matches = [voice for voice in choices if voice.get("gender") == vocal_type] if vocal_type else []
        voice = min(matches or choices, key=lambda candidate: uses[candidate["id"]])
        assigned[identifier] = voice["id"]
        uses[voice["id"]] += 1
    return assigned


def speech_controls(line: dict, speaker: dict) -> tuple[float, float]:
    rate = line.get("rate")
    pitch = line.get("pitch")
    return (
        float(rate if rate is not None else speaker.get("speed", speaker.get("rate", 1.0)) or 1.0),
        float(pitch if pitch is not None else speaker.get("pitch") or 0.0),
    )


def _embedding_extractor():
    import sherpa_onnx

    config = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
        model=str(speaker_embedding_model()), num_threads=2, debug=False, provider="cpu",
    )
    if not config.validate():
        raise RuntimeError("Không nạp được mô hình phân biệt người nói WeSpeaker.")
    return sherpa_onnx.SpeakerEmbeddingExtractor(config)


def _speech_register(samples, rate: int) -> float | None:
    import numpy as np
    from scipy.signal import find_peaks, resample_poly
    from math import gcd

    target = 8000
    divisor = gcd(rate, target)
    signal = resample_poly(samples, target // divisor, rate // divisor)
    frame_length = int(0.045 * target)
    minimum = target // 380
    maximum = target // 70
    frequencies = []
    energy = float(np.sqrt(np.mean(signal**2))) if signal.size else 0.0
    if energy < 0.002:
        return None

    starts = np.linspace(0, max(0, len(signal) - frame_length), num=18, dtype=int)
    for start in dict.fromkeys(starts.tolist()):
        frame = signal[start:start + frame_length]
        if len(frame) < frame_length:
            continue
        frame = frame - np.mean(frame)
        zero = float(np.dot(frame, frame))
        if zero < frame_length * max(0.002, energy * 0.7) ** 2:
            continue
        autocorrelation = np.correlate(frame, frame, "full")[frame_length - 1:]
        peaks, _ = find_peaks(autocorrelation[minimum - 1:maximum + 2], height=zero * 0.54)
        peaks += minimum - 1
        if peaks.size:
            scores = autocorrelation[peaks]
            lag = int(peaks[scores >= float(np.max(scores)) * 0.86][0])
            frequencies.append(target / lag)
    return float(median(frequencies)) if len(frequencies) >= 3 else None


def _clip(audio, line: dict):
    import numpy as np

    rate = audio.samplerate
    start = max(0, round(rate * float(line["start"])))
    end = min(len(audio), round(rate * float(line["end"])))
    if end - start < round(0.35 * rate):
        return None
    length = min(end - start, rate * 5)
    audio.seek(start + (end - start - length) // 2)
    return np.ascontiguousarray(audio.read(length, dtype="float32", always_2d=True).mean(axis=1))


def _embedding(extractor, samples, rate):
    import numpy as np

    if samples.size < 0.55 * rate or float(np.sqrt(np.mean(samples**2))) < 0.0015:
        return None
    stream = extractor.create_stream()
    stream.accept_waveform(sample_rate=rate, waveform=samples)
    stream.input_finished()
    if not extractor.is_ready(stream):
        return None
    vector = np.asarray(extractor.compute(stream), dtype=np.float32)
    norm = float(np.linalg.norm(vector))
    return vector / norm if np.isfinite(norm) and norm > 0 else None


def identify_speakers(dialogue: Path, segments: list[dict], *, use_embeddings: bool, progress) -> dict:
    """Label ASR spans with local embeddings or add register estimates to existing diarization."""
    import numpy as np
    import soundfile as sf

    extractor = _embedding_extractor() if use_embeddings else None
    centroids: dict = {}
    registers = defaultdict(list)
    uncertain = []
    with sf.SoundFile(dialogue) as audio:
        for index, line in enumerate(segments):
            progress(float(line["start"]))
            samples = _clip(audio, line)
            identifier = None if use_embeddings else line.get("speaker")
            line["speaker"] = identifier
            if samples is not None:
                if extractor is not None:
                    embedding = _embedding(extractor, samples, audio.samplerate)
                    if embedding is not None:
                        scores = [(float(np.dot(vector, embedding)), label) for label, (vector, _) in centroids.items()]
                        similarity, label = max(scores, default=(0.0, ""))
                        if similarity < SPEAKER_SIMILARITY and samples.size < 0.95 * audio.samplerate:
                            uncertain.append(index)
                            continue
                        identifier = label if similarity >= SPEAKER_SIMILARITY else f"speaker-{len(centroids) + 1}"
                        center, count = centroids.get(identifier, (embedding, 0))
                        combined = center * min(count, 8) + embedding
                        centroids[identifier] = (combined / np.linalg.norm(combined), count + 1)
                if identifier:
                    pitch = _speech_register(samples, audio.samplerate)
                    if pitch is not None:
                        registers[identifier].append(pitch)
            if identifier is None and use_embeddings:
                uncertain.append(index)
            line["speaker"] = identifier

    if use_embeddings and len(centroids) == 1:
        identifier = next(iter(centroids))
        for index in uncertain:
            segments[index]["speaker"] = identifier
    elif use_embeddings:
        for index in uncertain:
            if 0 < index < len(segments) - 1:
                before, line, after = segments[index - 1:index + 2]
                if (before["speaker"] and before["speaker"] == after["speaker"]
                        and after["start"] - line["end"] < 0.6 and line["start"] - before["end"] < 0.6):
                    line["speaker"] = before["speaker"]
    return {
        identifier: ("lower" if median(pitches) <= 150 else "higher" if median(pitches) >= 205 else None)
        for identifier, pitches in registers.items() if pitches
    }
