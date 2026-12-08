from pathlib import Path
import json
import tempfile
import unittest
from unittest.mock import patch
import wave

from backend import main, voice_preview


def write_sample(path):
    with wave.open(str(path), "wb") as audio:
        audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        audio.writeframes(b"\x01\x00" * 160)


class PreviewTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        self.audio = self.path / "preview.wav"
        self.item = {"id": "a" * 32, "owner_id": 1, "voice": "voice-test",
                     "text": "Xin chào", "rate": 1.0, "pitch": 0.0}

    def test_public_status_requires_committed_and_playable(self):
        write_sample(self.audio)
        for state, expected in (("pending", "queued"), ("running", "processing"), ("cancelled", "cancelled")):
            with self.subTest(state=state):
                status = main.public_preview({**self.item, "state": state}, self.path)
                self.assertEqual(status["status"], expected)
                self.assertNotIn("url", status)
        ready = {**self.item, "state": "ready"}
        self.assertEqual(main.public_preview(ready, self.path)["status"], "completed")
        self.audio.write_bytes(self.audio.read_bytes()[:-1])
        with patch.object(main.STORE, "invalidate_preview") as invalidate:
            result = main.public_preview(ready, self.path)
        self.assertEqual(result["status"], "failed")
        self.assertNotIn("url", result)
        invalidate.assert_called_once_with(self.item["id"], owner_id=1, error=result["error"], db=None)

    def test_repeated_submission_requires_the_same_settings_and_model(self):
        directory = self.path / "previews" / self.item["id"]
        directory.mkdir(parents=True)
        request = directory / "request.json"
        request.write_text(json.dumps({"volume": 0.8, "audio_key": "current"}), encoding="utf-8")
        write_sample(directory / "preview.wav")
        key = voice_preview.preview_request_key(self.item, {"volume": 0.8})
        candidate = {**self.item, "state": "ready"}
        with patch.object(main, "WORK", self.path), patch.object(main.STORE, "matching_previews", return_value=[candidate]):
            result = main.match_voice_preview(None, self.item, key, self.path / "current.wav")
            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["id"], self.item["id"])
            self.assertTrue(result["cached"])
            self.assertIsNone(main.match_voice_preview(None, self.item, key, self.path / "old-model.wav"))
            different_key = voice_preview.preview_request_key(self.item, {"volume": 1.0})
            self.assertIsNone(main.match_voice_preview(None, self.item, different_key, self.path / "current.wav"))
            candidate["state"] = "running"
            self.assertEqual(main.match_voice_preview(None, self.item, key, None)["status"], "processing")

    def test_preview_cache_reuses_output_and_separates_parameters(self):
        class ExampleAdapter:
            version = "v1"
            runs = 0

            def cache_key(self, voice):
                return self.version

            def synthesize(self, text, voice, output, **options):
                self.runs += 1
                write_sample(output)

        tts = ExampleAdapter()
        with patch.object(voice_preview, "CACHE", self.path / "cache"):
            def render(item):
                return voice_preview.synthesize_preview(tts, item, {}, self.audio, lambda: None)

            self.assertFalse(render(self.item))
            original = self.audio.read_bytes()
            self.assertTrue(render(self.item))
            self.assertEqual(self.audio.read_bytes(), original)
            self.assertFalse(render({**self.item, "pitch": 2}))
            self.assertFalse(render({**self.item, "owner_id": 2}))
            tts.version = "v2"
            self.assertFalse(render(self.item))
        self.assertEqual(tts.runs, 4)


if __name__ == "__main__":
    unittest.main()
