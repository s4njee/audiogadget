import io
import unittest
import wave

from wake import WakeAssistant


class ASR:
    text = ""

    def transcribe(self, audio):
        return self.text


class TTS:
    def synthesize(self, text):
        return text.encode()


class CallModeTests(unittest.TestCase):
    def setUp(self):
        self.asr = ASR()
        self.questions = []
        self.commands = []
        def answer(question):
            self.questions.append(question)
            return "Answer."
        def command(question):
            self.commands.append(question)
            return "TV command." if question == "TV off" else None
        self.assistant = WakeAssistant(self.asr, answer, TTS(), local_command=command)
        output = io.BytesIO()
        with wave.open(output, "wb") as wav:
            wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            wav.writeframes(bytes(16000))
        self.audio = output.getvalue()

    def speak(self, words):
        self.asr.text = words
        return self.assistant(self.audio)

    def test_call_mode_allows_unprefixed_questions_and_commands_then_ends(self):
        self.assertEqual(self.speak("What time is it?")[0], 204)
        self.assertEqual(self.speak("Sarah, start call"), (200, b"Call started. I'm listening."))
        self.assertEqual(self.speak("What time is it?"), (200, b"Answer."))
        self.assertEqual(self.speak("TV off"), (200, b"TV command."))
        self.assertEqual(self.speak("Sarah, end call"), (200, b"Call ended."))
        self.assertEqual(self.speak("What time is it?")[0], 204)
        self.assertEqual(self.questions, ["What time is it?"])

    def test_auto_web_handles_natural_and_explicit_queries_after_local_commands(self):
        class StreamingVoice:
            web_search = True

            def iter_pcm(self, question, **kwargs):
                yield question.encode()

        self.assistant.realtime = StreamingVoice()
        self.assertEqual(self.speak("Sarah, TV off"), (200, b"TV command."))
        self.assertEqual(self.speak("Sarah, look up scores"), (200, b"look up scores"))
        self.assertEqual(self.speak("Sarah, who won today?"), (200, b"who won today?"))
        self.assertEqual(self.speak("Who won today?")[0], 204)

    def test_background_start_call_without_sarah_does_not_activate(self):
        self.assertEqual(self.speak("start call")[0], 204)
        self.assertEqual(self.speak("What time is it?")[0], 204)


if __name__ == "__main__":
    unittest.main()
