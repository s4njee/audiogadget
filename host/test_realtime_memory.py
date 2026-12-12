import base64
import json
import unittest

from realtime import RealtimeReply


class FakeSocket:
    def __init__(self, events):
        self.events = iter(events)
        self.sent = []
        self.closed = False

    def send(self, value):
        self.sent.append(json.loads(value))

    def recv(self):
        return json.dumps(next(self.events))

    def shutdown(self):
        self.closed = True


class RealtimeMemoryTests(unittest.TestCase):
    def reply(self, events):
        reply = object.__new__(RealtimeReply)
        socket = FakeSocket(events)
        reply._take_session = lambda: socket
        return reply, socket

    def test_history_is_ordered_and_final_transcript_is_reported(self):
        reply, socket = self.reply([
            {"type": "response.output_audio.delta", "delta": base64.b64encode(b"\x01\x01" * 500).decode()},
            {"type": "response.output_audio_transcript.done", "transcript": "Blue."},
            {"type": "response.done", "response": {"status": "completed"}},
        ])
        history = [{"role": "user", "text": "Remember blue"},
                   {"role": "assistant", "text": "Okay."}]
        transcript = []
        self.assertTrue(b"".join(reply.iter_pcm("What color?", history=history,
                                               on_transcript=transcript.append)))
        self.assertEqual(transcript, ["Blue."])
        inputs = socket.sent[0]["response"]["input"]
        self.assertEqual([item["role"] for item in inputs], ["user", "assistant", "user"])
        self.assertEqual(inputs[1]["content"][0]["type"], "output_text")
        self.assertTrue(socket.closed)

    def test_interrupted_response_does_not_report_completed_transcript(self):
        reply, socket = self.reply([
            {"type": "response.output_audio.delta", "delta": base64.b64encode(b"\x01\x01" * 500).decode()},
            {"type": "response.output_audio_transcript.done", "transcript": "Full reply."},
            {"type": "response.done", "response": {"status": "completed"}},
        ])
        transcript = []
        chunks = reply.iter_pcm("Question?", on_transcript=transcript.append)
        next(chunks)
        chunks.close()
        self.assertEqual(transcript, [])
        self.assertTrue(socket.closed)


if __name__ == "__main__":
    unittest.main()
