import io
import json
import time
import unittest
import urllib.request
import urllib.error
import wave
from unittest.mock import patch

from conversation_memory import MemoryCoordinator
from stream_server import PCMStream
from test_conversation_memory import FakeCard
from wake import WakeAssistant


class FakeASR:
    def __init__(self):
        self.text = "Sarah, remember blue"

    def transcribe(self, audio):
        return self.text


class FakeRealtime:
    def __init__(self):
        self.histories = []

    def iter_pcm(self, question, *, history=(), on_transcript=None):
        self.histories.append(list(history))
        yield b"\x01\x02" * 500
        if on_transcript:
            on_transcript("I will remember blue.")


class FakeTTS:
    def __init__(self):
        self.texts = []

    def iter_pcm(self, text):
        self.texts.append(text)
        yield b"\x01\x02" * 500


class MemoryVoiceTests(unittest.TestCase):
    def setUp(self):
        self.card = FakeCard()
        self.memory = MemoryCoordinator(self.card, retry_seconds=0.01)
        self.memory.start()
        self.wait_ready()
        self.asr = FakeASR()
        self.realtime = FakeRealtime()
        self.tts = FakeTTS()
        self.wake = WakeAssistant(self.asr, None, self.tts,
                                  realtime=self.realtime, memory=self.memory)
        self.server = PCMStream(host="127.0.0.1", port=0)
        self.server.wake_handler = self.wake
        self.server.start()
        self.base = "http://127.0.0.1:" + str(self.server._server.server_address[1])
        data = io.BytesIO()
        with wave.open(data, "wb") as wav:
            wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            wav.writeframes(bytes(16000))
        self.wav = data.getvalue()

    def tearDown(self):
        self.server.stop()
        self.memory.close()

    def wait_ready(self):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            with self.memory._lock:
                if self.memory._ready and self.memory._jobs.unfinished_tasks == 0:
                    return
            time.sleep(0.005)
        self.fail("memory not ready")

    def ask(self, request_id):
        request = urllib.request.Request(
            self.base + "/wake", data=self.wav,
            headers={"X-Wake-Token": self.wake.token, "X-Playback-Rate": "24000",
                     "X-Wake-Stream": "1", "X-Wake-Early-Reply": "1",
                     "X-Wake-Memory-ID": request_id},
        )
        with urllib.request.urlopen(request, timeout=2) as response:
            return response.status, response.read()

    def playback(self, request_id, played):
        request = urllib.request.Request(
            self.base + "/memory/playback",
            data=json.dumps({"id": request_id, "played": played}).encode(),
            headers={"X-Wake-Token": self.wake.token},
        )
        with urllib.request.urlopen(request, timeout=2) as response:
            self.assertEqual(response.status, 200)

    def test_playback_confirmation_saves_and_next_turn_uses_history(self):
        first = "a" * 32
        self.assertTrue(self.ask(first)[1])
        self.assertEqual(self.card.current, "")
        self.playback(first, True)
        self.wait_ready()
        self.assertTrue(self.card.current)
        self.asr.text = "Sarah, what color?"
        second = "b" * 32
        self.assertTrue(self.ask(second)[1])
        self.assertEqual(self.realtime.histories[-1][0]["text"], "remember blue")
        self.playback(second, False)
        self.wait_ready()
        self.assertEqual(self.memory.store.memory.messages[-1]["text"], "[Reply interrupted.]")

    def test_warning_does_not_reset_until_playback(self):
        with patch("conversation_memory.WARN_AT_BYTES", 8):
            request_id = "c" * 32
            status, audio = self.ask(request_id)
            self.assertEqual(status, 200)
            self.assertEqual(len(audio), 2000)
            self.assertEqual(self.card.current, "")
            self.playback(request_id, False)
            self.wait_ready()
            # An interrupted answer is stored without falsely resetting memory.
            self.assertEqual(self.memory.store.memory.messages[-1]["text"], "[Reply interrupted.]")

    def test_spoken_warning_resets_only_after_playback_confirmation(self):
        with patch("conversation_memory.WARN_AT_BYTES", 8):
            request_id = "d" * 32
            status, audio = self.ask(request_id)
            self.assertEqual(status, 200)
            self.assertEqual(len(audio), 2000)
            self.assertEqual(self.card.current, "")
            self.playback(request_id, True)
            self.wait_ready()
            self.assertEqual(self.memory.store.memory.messages, [])
            self.assertFalse(self.memory.store.memory.warning_due)
            self.assertEqual(len(self.card.records), 2)

    def test_card_failure_warns_and_still_handles_local_command(self):
        self.asr.text = "Sarah, TV off"
        self.wake.local_command = lambda question: "TV command sent."
        with self.memory._lock:
            self.memory._ready = False
        status, audio = self.ask("e" * 32)
        self.assertEqual(status, 200)
        self.assertTrue(audio)
        self.assertTrue(any("can't save" in text for text in self.tts.texts))
        self.assertIn("TV command sent.", self.tts.texts)
        self.assertEqual(self.card.current, "")

    def test_playback_confirmation_requires_wake_token(self):
        request = urllib.request.Request(
            self.base + "/memory/playback",
            data=json.dumps({"id": "f" * 32, "played": True}).encode(),
            headers={"X-Wake-Token": "wrong"},
        )
        with self.assertRaises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(request, timeout=2)
        self.assertEqual(exc.exception.code, 401)


if __name__ == "__main__":
    unittest.main()
