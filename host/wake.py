"""Local wake-phrase matching and capped OpenAI replies for the gadget."""

from __future__ import annotations

import io
import json
import os
import re
import threading
import time
import urllib.request
import wave

from answerer import load_api_key, speakable
from asr import TARGET_RATE
from conversation_memory import MemoryErrorState, WarningDue, WARNING

MAX_UTTERANCE = 44 + 12 * TARGET_RATE * 2
MAX_BUTTON_UTTERANCE = 44 + 30 * TARGET_RATE * 2
MAX_WORDS = 100
FOLLOWUP_SECONDS = 12
DEFAULT_MODEL = "gpt-5.4-mini"
WAKE_PHRASE = re.compile(r"^\W*sarah?(?=$|[\s,.:;!?—–-])[\s,.:;!?—–-]*", re.IGNORECASE)
WEB_SEARCH = re.compile(
    r"^(?:(?:please|can you|could you|would you)\s+)*(?:"
    r"search(?: the (?:web|internet))?(?: for)?|"
    r"look (?:it )?up(?: online)?|google)\b",
    re.IGNORECASE,
)
CALL_START = re.compile(r"^\s*(?:please\s+)?start (?:a |the )?call[.!?]*\s*$", re.IGNORECASE)
CALL_END = re.compile(r"^\s*(?:please\s+)?end (?:the )?call[.!?]*\s*$", re.IGNORECASE)


class OpenAIReply:
    def __init__(self, model: str | None = None) -> None:
        self.key = load_api_key(name="OPENAI_API_KEY")
        self.model = model or os.environ.get("OPENAI_WAKE_MODEL") or DEFAULT_MODEL

    @staticmethod
    def _input(question, history):
        if not history:
            return question
        messages = []
        for message in history:
            if message.get("role") not in ("user", "assistant") or not isinstance(message.get("text"), str):
                raise ValueError("invalid conversation history")
            messages.append({"role": message["role"], "content": message["text"]})
        messages.append({"role": "user", "content": question})
        return messages

    def __call__(self, question: str, *, history=()) -> str:
        body = {
            "model": self.model,
            "instructions": (
                "You are Sarah, a warm, thoughtful, and practical voice assistant. "
                "Speak like a kind, capable friend. Use natural contractions and short, "
                "clear sentences. Lead with the answer and give one useful next step when "
                "it would help. If someone sounds worried or frustrated, acknowledge it "
                "briefly and help them move forward. Skip stock greetings, pet names, and "
                "filler. Say when you're unsure. Aim for fewer than 80 words and never "
                "exceed 100. Use plain spoken English without Markdown or URLs."
            ),
            "input": self._input(question, history),
            "max_output_tokens": 512,
            "store": False,
        }
        request = urllib.request.Request(
            "https://api.openai.com/v1/responses", data=json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {self.key}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=20) as response:
            result = json.load(response)
        text = " ".join(
            part.get("text", "")
            for item in result.get("output", []) if item.get("type") == "message"
            for part in item.get("content", []) if part.get("type") == "output_text"
        )
        if not text.strip():
            raise RuntimeError("OpenAI returned no answer text")
        return text

    def search(self, question: str, *, history=()) -> str:
        body = {
            "model": self.model,
            "instructions": (
                "Search the web for the user's request. Give a concise, "
                "natural spoken answer and name the most relevant source. "
                "Say if the sources do not establish the answer."
            ),
            "tools": [{"type": "web_search"}],
            "tool_choice": "required",
            "input": self._input(question, history),
            "max_output_tokens": 700,
            "store": False,
        }
        request = urllib.request.Request(
            "https://api.openai.com/v1/responses", data=json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {self.key}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=40) as response:
            result = json.load(response)
        text = " ".join(
            part.get("text", "")
            for item in result.get("output", []) if item.get("type") == "message"
            for part in item.get("content", []) if part.get("type") == "output_text"
        )
        if not text.strip():
            raise RuntimeError("Web search returned no answer")
        return text


def limit_reply(text: str) -> str:
    text = speakable(text, max_chars=None)
    words = text.split()
    if len(words) <= MAX_WORDS:
        return text
    prefix = " ".join(words[:MAX_WORDS])
    # Prefer a complete sentence if doing so still leaves a substantive reply.
    boundaries = list(re.finditer(r"[.!?](?=\s|$)", prefix))
    if boundaries and len(prefix[:boundaries[-1].end()].split()) >= MAX_WORDS // 2:
        return prefix[:boundaries[-1].end()]
    return prefix.rstrip(",;:") + ("" if prefix.endswith((".", "!", "?")) else ".")


class WakeAssistant:
    """Handle one gadget's audio and gate questions on the local wake phrase."""

    def __init__(self, asr, answer, tts, local_command=None, realtime=None, memory=None) -> None:
        self.asr = asr
        self.answer = answer
        self.tts = tts
        self.local_command = local_command
        self.realtime = realtime
        self.memory = memory
        self.token = load_api_key(name="AUDIOGADGET_WAKE_TOKEN")
        if not self.token:
            raise ValueError("AUDIOGADGET_WAKE_TOKEN must be set for wake mode")
        self._lock = threading.Lock()
        self._armed_until = 0.0
        self._call_active = False
        self._local_audio = {}

    def __call__(self, audio: bytes, followup: bool = False, stream: bool = False,
                 *, button: bool = False, confirm=None, on_accepted=None, memory_id=None):
        try:
            with wave.open(io.BytesIO(audio), "rb") as pcm:
                if (pcm.getframerate(), pcm.getnchannels(), pcm.getsampwidth()) != (TARGET_RATE, 1, 2):
                    return 400, b""
                if len(pcm.readframes(pcm.getnframes())) != pcm.getnframes() * 2:
                    return 400, b""
        except (EOFError, wave.Error):
            return 400, b""

        if not self._lock.acquire(blocking=False):
            return 429, b""
        try:
            armed = followup and time.monotonic() < self._armed_until
            transcribing = time.monotonic()
            text = self.asr.transcribe(audio).strip()
            recognition_time = time.monotonic() - transcribing
            if confirm is not None and not confirm():
                return 204, b""
            print(f"  wake: speech recognition took {recognition_time:.2f}s", flush=True)
            if not text:
                return (202 if armed else 204), b""
            wake = WAKE_PHRASE.match(text)
            if not wake and not armed and not button and not self._call_active:
                return 204, b""
            question = text[wake.end():] if wake else text
            if not any(char.isalnum() for char in question):
                self._armed_until = time.monotonic() + FOLLOWUP_SECONDS
                print("  wake: heard Sarah, waiting for a question", flush=True)
                return 202, b""

            self._armed_until = 0.0
            if on_accepted is not None:
                on_accepted()
            memory = self.memory if memory_id else None
            history = ()
            memory_notice = None
            if memory is not None:
                try:
                    history = memory.begin(memory_id, question)
                except WarningDue:
                    warning = memory.begin_warning(memory_id)
                    audio = self.tts.iter_pcm(warning + " Please repeat your question.")
                    if stream:
                        return 200, audio
                    try:
                        return 200, b"".join(audio)
                    finally:
                        audio.close()
                except MemoryErrorState:
                    memory = None
                    memory_notice = "I can't save this conversation to my memory card right now."
            asked = time.monotonic()
            local_reply = None
            try:
                if CALL_START.match(question) and (wake or button):
                    self._call_active = True
                    local_reply = "Call started. I'm listening."
                elif CALL_END.match(question) and self._call_active:
                    self._call_active = False
                    local_reply = "Call ended."
                else:
                    local_reply = self.local_command(question) if self.local_command else None
                if (local_reply is None and WEB_SEARCH.match(question)
                        and not getattr(self.realtime, "web_search", False)):
                    print("  wake: searching the web", flush=True)
                    local_reply = self.answer.search(question, history=history)
                if local_reply is None and self.realtime is not None:
                    try:
                        warning = [False]
                        def save_transcript(text):
                            warning[0] = memory.answer(memory_id, text)

                        chunks = self.realtime.iter_pcm(
                            question, history=history,
                            on_transcript=save_transcript if memory is not None else None,
                        )
                        try:
                            first = next(chunks)
                        except Exception:
                            chunks.close()
                            raise
                    except Exception as exc:
                        print(f"  wake: streaming reply unavailable ({type(exc).__name__})", flush=True)
                        local_reply = getattr(self.realtime, "unavailable_reply", None)
                    else:
                        print(f"  wake: realtime first audio ready in {time.monotonic() - asked:.2f}s", flush=True)
                        result = _prepend(first, chunks)
                        if memory is not None:
                            result = self._memory_output(result, memory_id, warning)
                        if memory_notice:
                            result = self._with_notice(result, memory_notice)
                        if stream:
                            return 200, result
                        try:
                            return 200, b"".join(result)
                        finally:
                            result.close()
                if local_reply is not None:
                    reply = limit_reply(local_reply)
                elif memory is not None:
                    reply = limit_reply(self.answer(question, history=history))
                else:
                    reply = limit_reply(self.answer(question))
                reply = reply or "I didn't get an answer."
                source = "local command" if local_reply is not None else "OpenAI"
                print(f"  wake: {source} replied in {len(reply.split())} words "
                      f"({time.monotonic() - asked:.1f}s); generating speech", flush=True)
            except Exception as exc:
                # The host reports only the failure type so ambient audio and
                # transcribed questions never enter the listener logs.
                print(f"  wake: OpenAI failed ({type(exc).__name__})", flush=True)
                reply = "I couldn't get an answer from OpenAI."
            speaking = time.monotonic()
            if memory is not None:
                warning = [memory.answer(memory_id, reply)]
                chunks = self.tts.iter_pcm(reply)
                audio = self._memory_output(chunks, memory_id, warning)
                if stream:
                    return 200, audio
                try:
                    return 200, b"".join(audio)
                finally:
                    audio.close()
            if memory_notice:
                audio = self._with_notice(self.tts.iter_pcm(reply), memory_notice)
                if stream:
                    return 200, audio
                try:
                    return 200, b"".join(audio)
                finally:
                    audio.close()
            if local_reply is not None and reply in self._local_audio:
                print("  wake: using cached speech", flush=True)
                pcm = self._local_audio[reply]
                return 200, _cached_chunk(pcm) if stream else pcm
            if not stream:
                pcm = self.tts.synthesize(reply)
                if local_reply is not None and len(self._local_audio) < 32:
                    self._local_audio[reply] = pcm
                print(f"  wake: audio ready in {time.monotonic() - speaking:.1f}s", flush=True)
                return 200, pcm
            chunks = self.tts.iter_pcm(reply)
            try:
                first = next(chunks)
            except StopIteration:
                raise RuntimeError("speech engine returned no audio") from None
            print(f"  wake: first audio ready in {time.monotonic() - speaking:.1f}s", flush=True)
            audio = _prepend(first, chunks)
            if local_reply is not None and len(self._local_audio) < 32:
                audio = _cache_audio(reply, audio, self._local_audio)
            return 200, audio
        finally:
            self._lock.release()

    def _memory_output(self, audio, request_id, warning):
        try:
            yield from audio
            if warning[0]:
                yield from self.tts.iter_pcm(WARNING)
                self.memory.warning_sent(request_id)
        finally:
            audio.close()

    def _with_notice(self, audio, notice):
        try:
            yield from self.tts.iter_pcm(notice)
            yield from audio
        finally:
            audio.close()


def _cached_chunk(pcm):
    yield pcm


def _prepend(first, chunks):
    try:
        yield first
        yield from chunks
    finally:
        chunks.close()


def _cache_audio(reply, chunks, cache):
    collected = []
    try:
        for chunk in chunks:
            collected.append(chunk)
            yield chunk
        cache[reply] = b"".join(collected)
    finally:
        chunks.close()
