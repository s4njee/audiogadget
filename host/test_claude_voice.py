import io
import json
import threading
import unittest
from unittest.mock import patch

from claude_voice import ClaudeVoice


class EchoSpeech:
    voice = "test"

    def iter_pcm(self, text):
        yield text.encode()


class ClaudeVoiceTests(unittest.TestCase):
    def setUp(self):
        with patch.dict("os.environ", ANTHROPIC_API_KEY="test"):
            self.voice = ClaudeVoice(EchoSpeech())

    def test_first_audio_before_last_delta_and_ordered_transcript(self):
        resume = threading.Event()

        def stream(question, history):
            yield "Pi is 3."
            yield "14."
            yield " It"
            if not resume.wait(2):
                raise TimeoutError
            yield " keeps going."

        self.voice._deltas = stream
        saved = []
        audio = self.voice.iter_pcm("Pi?", on_transcript=saved.append)
        self.assertEqual(next(audio), b"Pi is 3.14.")
        self.assertEqual(saved, [])
        resume.set()
        self.assertEqual(list(audio), [b"It keeps going."])
        self.assertEqual(saved, ["Pi is 3.14. It keeps going."])

    def test_token_limit_speaks_notice_in_place_of_unfinished_sentence(self):
        events = (
            b'data: {"type":"content_block_delta","delta":{"type":"text_delta",'
            b'"text":"A complete sentence. An unfinished"}}\n\n'
            b'data: {"type":"message_delta","delta":{"stop_reason":"max_tokens"}}\n\n'
            b'data: {"type":"message_stop"}\n\n'
        )
        saved = []
        with patch("urllib.request.urlopen", return_value=io.BytesIO(events)):
            audio = list(self.voice.iter_pcm("Tell me a story", on_transcript=saved.append))
        self.assertEqual(audio, [b"A complete sentence.", b"I couldn't finish that answer."])
        self.assertEqual(saved, ["A complete sentence. I couldn't finish that answer."])

    def test_token_limit_before_answer_speaks_notice(self):
        events = (
            b'data: {"type":"message_delta","delta":{"stop_reason":"max_tokens"}}\n\n'
            b'data: {"type":"message_stop"}\n\n'
        )
        with patch("urllib.request.urlopen", return_value=io.BytesIO(events)):
            self.assertEqual(list(self.voice.iter_pcm("Tell me a story")),
                             [b"I couldn't finish that answer."])

    def test_interrupted_response_is_not_saved(self):
        self.voice._deltas = lambda *args: iter(["Four"])
        saved = []
        audio = self.voice.iter_pcm("Two plus two?", on_transcript=saved.append)
        self.assertEqual(next(audio), b"Four")
        audio.close()
        self.assertEqual(saved, [])

    def test_stream_requires_message_stop(self):
        events = b'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"Hi"}}\n\n'
        saved = []
        with patch("urllib.request.urlopen", return_value=io.BytesIO(events)):
            with self.assertRaisesRegex(RuntimeError, "closed early"):
                list(self.voice.iter_pcm("Hi", on_transcript=saved.append))
        self.assertEqual(saved, [])

    def test_auto_search_is_limited_and_only_answer_text_is_spoken(self):
        self.voice.web_search = True
        blocks = [
            {"type": "content_block_delta", "delta": {"type": "input_json_delta",
                                                      "partial_json": "query"}},
            {"type": "content_block_start", "content_block": {
                "type": "web_search_tool_result", "content": [{"title": "Result"}]}},
            {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Answer."}},
            {"type": "content_block_delta", "delta": {"type": "citations_delta"}},
            {"type": "message_stop"},
        ]
        events = "".join("data: " + json.dumps(e) + "\n\n" for e in blocks).encode()
        with patch("urllib.request.urlopen", return_value=io.BytesIO(events)) as send:
            self.assertEqual(list(self.voice.iter_pcm("What is new?")), [b"Answer."])
            body = json.loads(send.call_args.args[0].data)
            self.assertEqual(body["tool_choice"], {"type": "auto"})
            self.assertEqual(body["thinking"], {"type": "disabled"})
            self.assertGreaterEqual(body["max_tokens"], 1024)
            self.assertEqual(body["tools"][0]["max_uses"], 1)

    def test_sse_filters_non_text_events(self):
        events = (b'data: {"type":"ping"}\n\n'
                  b'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"Hi"}}\n\n'
                  b'data: {"type":"message_stop"}\n\n')
        with patch("urllib.request.urlopen", return_value=io.BytesIO(events)):
            self.assertEqual(list(self.voice.iter_pcm("Hello")), [b"Hi"])


if __name__ == "__main__":
    unittest.main()
