"""OpenAI Realtime audio replies for questions addressed to Sarah."""

from __future__ import annotations

import audioop
import base64
import io
import json
import os
import threading
import time
import wave

from answerer import load_api_key

DEFAULT_REALTIME_MODEL = "gpt-realtime-2.1-mini"
DEFAULT_REALTIME_VOICE = "marin"


class RealtimeReply:
    """One isolated Realtime session per question, yielding 24 kHz PCM."""

    def __init__(self, model=None, voice=None):
        self.key = load_api_key(name="OPENAI_API_KEY")
        self.model = model or os.environ.get("OPENAI_REALTIME_MODEL", DEFAULT_REALTIME_MODEL)
        self.voice = voice or os.environ.get("OPENAI_REALTIME_VOICE", DEFAULT_REALTIME_VOICE)
        self._ready = threading.Condition()
        self._standby = None
        self._closed = False
        self._worker = None

    def warm_up(self):
        if self._worker is None:
            self._worker = threading.Thread(target=self._prepare, name="realtime", daemon=True)
            self._worker.start()

    def close(self):
        with self._ready:
            self._closed = True
            self._ready.notify_all()

    def _prepare(self):
        # Hold one empty session. Only the request thread sends microphone audio.
        while not self._closed:
            try:
                ws = self._connect()
            except Exception as exc:
                print(f"  wake: Realtime warmup failed ({type(exc).__name__})", flush=True)
                with self._ready:
                    self._ready.wait_for(lambda: self._closed, timeout=15)
                continue
            expires = time.monotonic() + 45 * 60
            with self._ready:
                self._standby = ws
                self._ready.notify_all()
                while not self._closed and self._standby is ws and time.monotonic() < expires:
                    if self._ready.wait_for(lambda: self._closed or self._standby is None, 20):
                        break
                    try:
                        ws.settimeout(1)
                        ws.ping()
                        # Consume control frames while idle so a dead connection
                        # is replaced before the next question.
                        ws.recv_data_frame(control_frame=True)
                        ws.settimeout(20)
                        if not ws.connected:
                            break
                    except Exception:
                        break
                if self._standby is ws:
                    self._standby = None
                    ws.shutdown()

    def _take_session(self):
        with self._ready:
            if self._worker is not None:
                self._ready.wait_for(lambda: self._closed or self._standby is not None, 1)
            ws = self._standby
            self._standby = None
            self._ready.notify_all()
        return ws if ws is not None else self._connect()

    def _connect(self):
        from websocket import create_connection

        url = "wss://api.openai.com/v1/realtime?model=" + self.model
        ws = create_connection(url, header={"Authorization": "Bearer " + self.key}, timeout=20)
        try:
            event = json.loads(ws.recv())
            if event.get("type") != "session.created":
                raise RuntimeError("Realtime session did not start")
            ws.send(json.dumps({
                "type": "session.update",
                "session": {
                    "type": "realtime",
                    **({"reasoning": {"effort": "minimal"}} if self.model.startswith("gpt-realtime-2") else {}),
                    "output_modalities": ["audio"],
                    "instructions": (
                        "You are Sarah, a warm, practical voice assistant. "
                        "Respond to the user's question naturally and concisely. "
                        "Ignore the wake word Sarah at the start. "
                        "Speak in plain English, ideally in one or two sentences."
                    ),
                    "audio": {
                        "input": {"format": {"type": "audio/pcm", "rate": 24000},
                                  "turn_detection": None},
                        "output": {"format": {"type": "audio/pcm", "rate": 24000},
                                   "voice": self.voice},
                    },
                },
            }))
            while True:
                event = json.loads(ws.recv())
                if event.get("type") == "error":
                    raise RuntimeError("Realtime session setup failed: " + event.get("error", {}).get("message", "unknown error"))
                if event.get("type") == "session.updated":
                    return ws
        except Exception:
            ws.shutdown()
            raise

    @staticmethod
    def _send_audio(ws, wav_bytes):
        with wave.open(io.BytesIO(wav_bytes), "rb") as wav:
            if (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) != (16000, 1, 2):
                raise ValueError("Realtime input must be 16 kHz mono PCM")
            pcm = wav.readframes(wav.getnframes())
        pcm, _ = audioop.ratecv(pcm, 2, 1, 16000, 24000, None)
        ws.send(json.dumps({"type": "input_audio_buffer.append", "audio": base64.b64encode(pcm).decode("ascii")}))
        ws.send(json.dumps({"type": "input_audio_buffer.commit"}))
        ws.send(json.dumps({"type": "response.create"}))

    def iter_pcm(self, question: str | bytes, *, history=(), on_transcript=None):
        """Stream speech and report its final transcript after a completed response."""
        ws = self._take_session()
        try:
            if isinstance(question, str):
                inputs = []
                for message in history:
                    role = message["role"]
                    if role not in ("user", "assistant") or not isinstance(message["text"], str):
                        raise ValueError("invalid conversation history")
                    inputs.append({
                        "type": "message",
                        "role": role,
                        "content": [{
                            "type": "input_text" if role == "user" else "output_text",
                            "text": message["text"],
                        }],
                    })
                inputs.append({
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": question}],
                })
                ws.send(json.dumps({
                    "type": "response.create",
                    "response": {
                        "conversation": "none",
                        "input": inputs,
                    },
                }))
            else:
                if history:
                    raise ValueError("audio input with history is not supported")
                self._send_audio(ws, question)
            heard_audio = False
            transcript = None
            while True:
                event = json.loads(ws.recv())
                kind = event.get("type")
                if kind == "response.output_audio.delta":
                    chunk = base64.b64decode(event["delta"], validate=True)
                    if len(chunk) % 2:
                        raise RuntimeError("Realtime returned incomplete PCM samples")
                    if not heard_audio:
                        # Skip quiet lead-in in 10 ms steps, retaining one frame
                        # before the first audible sound for soft consonants.
                        frame = 480
                        start = 0
                        while start + frame < len(chunk) and audioop.max(chunk[start:start + frame], 2) < 50:
                            start += frame
                        chunk = chunk[max(0, start - frame):]
                    if chunk:
                        heard_audio = True
                        yield chunk
                elif kind == "response.output_audio_transcript.done":
                    transcript = event.get("transcript")
                elif kind == "error":
                    raise RuntimeError("Realtime request failed: " + event.get("error", {}).get("message", "unknown error"))
                elif kind == "response.done":
                    response = event.get("response", {})
                    if response.get("status") != "completed":
                        raise RuntimeError("Realtime response did not complete")
                    if not heard_audio:
                        raise RuntimeError("Realtime response contained no audio")
                    if on_transcript is not None:
                        if not isinstance(transcript, str) or not transcript.strip():
                            raise RuntimeError("Realtime response contained no transcript")
                        on_transcript(transcript)
                    return
        finally:
            ws.shutdown()
