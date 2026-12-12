"""Text-to-speech backends.

Every backend returns *raw* audio: 16-bit signed little-endian PCM, mono, at
`sample_rate`. Callers never resample or guess.

Two engines, one interface:

  macos  - `say`. Zero install, but it writes a complete file before returning,
           so it cannot stream and costs a fixed ~1.3 s of process startup per
           utterance. Measured: 1 word = 1319 ms, 40 words = 3418 ms.
  piper  - local neural TTS, loaded *in-process* so the model stays resident.
           Measured: 58-71 ms to first audio, ~29x faster than realtime. This
           is the default for anything resembling real use.

  openai   - OpenAI's gpt-4o-mini-tts (or tts-1/-hd) with the OpenAI key; raw
           24 kHz PCM, same fallback behaviour as openrouter.
  openrouter - natural cloud voices (ElevenLabs, Gemini, OpenAI-class...) via
           OpenRouter's /api/v1/audio/speech. One HTTPS request per sentence,
           decoded with ffmpeg. Falls back to Piper per sentence on any error,
           so the speaker never goes silent because the network did.

Adding a cloud engine means one class with `name`, `sample_rate`, `synthesize`.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import wave

DEFAULT_RATE = 24000  # matches the board's firmware and the stream header
DEFAULT_PIPER_VOICE = "voices/en_US-lessac-medium.onnx"

_VOICE_CACHE: dict = {}


class TTS:
    """Interface every backend implements."""

    name = "base"
    sample_rate = DEFAULT_RATE

    def synthesize(self, text: str) -> bytes:
        raise NotImplementedError

    def iter_pcm(self, text: str):
        yield self.synthesize(text)


def _resample(pcm: bytes, src_rate: int, dst_rate: int) -> bytes:
    """Linear resample. Fine for speech; avoids a subprocess per sentence."""
    if src_rate == dst_rate or not pcm:
        return pcm
    import numpy as np

    src = np.frombuffer(pcm, dtype="<i2")
    if src.size < 2:
        return pcm
    frames = max(1, int(round(src.size * dst_rate / src_rate)))
    x_new = np.linspace(0.0, src.size - 1, frames)
    out = np.interp(x_new, np.arange(src.size), src.astype(np.float32))
    return out.astype("<i2").tobytes()


class MacSayTTS(TTS):
    """Zero-install macOS backend. Voices: `say -v '?'`."""

    name = "macos-say"

    def __init__(self, voice: str | None = None, rate: int = 180) -> None:
        self.voice = voice
        self.rate = rate

    def synthesize(self, text: str) -> bytes:
        fd, path = tempfile.mkstemp(suffix=".wav")
        os.close(fd)
        try:
            cmd = [
                "say",
                "-o", path,
                "--file-format=WAVE",
                f"--data-format=LEI16@{self.sample_rate}",
                "-r", str(self.rate),
            ]
            if self.voice:
                cmd += ["-v", self.voice]
            cmd.append(text)
            subprocess.run(cmd, check=True, capture_output=True)
            with wave.open(path, "rb") as w:
                if w.getnchannels() != 1 or w.getsampwidth() != 2:
                    raise RuntimeError(
                        f"expected mono/16-bit, got {w.getnchannels()}ch/"
                        f"{8 * w.getsampwidth()}bit"
                    )
                if w.getframerate() != self.sample_rate:
                    raise RuntimeError(
                        f"expected {self.sample_rate} Hz, got {w.getframerate()}"
                    )
                return w.readframes(w.getnframes())
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass


def _load_voice(model_path: str):
    """Load once, keep resident: model load is ~490 ms, synthesis is ~60 ms."""
    voice = _VOICE_CACHE.get(model_path)
    if voice is None:
        try:
            from piper import PiperVoice  # installed name, piper 1.9
        except ImportError:
            from piper_tts import PiperVoice  # future name after the rename
        voice = PiperVoice.load(model_path)
        _VOICE_CACHE[model_path] = voice
    return voice


class PiperTTS(TTS):
    """Local neural TTS, in-process.

    The voice model's native rate (22050 for en_US-lessac-medium) is resampled
    to `sample_rate` so the host always streams one canonical format. Piper is
    ~29x faster than realtime, so resampling cost is irrelevant.
    """

    name = "piper"

    def __init__(self, model_path: str | None = None) -> None:
        self.model_path = model_path or DEFAULT_PIPER_VOICE
        if not os.path.exists(self.model_path):
            raise FileNotFoundError(
                f"no piper voice at {self.model_path} "
                f"(download: .venv/bin/python -m piper.download_voices "
                f"en_US-lessac-medium --data-dir voices)"
            )
        # Warm the model so the first utterance isn't 500 ms slower.
        _load_voice(self.model_path)

    def synthesize(self, text: str) -> bytes:
        voice = _load_voice(self.model_path)
        pcm = bytearray()
        native_rate = 22050
        for chunk in voice.synthesize(text):
            pcm.extend(chunk.audio_int16_bytes)
            native_rate = getattr(chunk, "sample_rate", native_rate) or native_rate
        return _resample(bytes(pcm), native_rate, self.sample_rate)


OPENROUTER_SPEECH_URL = "https://openrouter.ai/api/v1/audio/speech"
DEFAULT_OR_MODEL = "elevenlabs/eleven-flash-v2.5"  # natural, built for low latency
DEFAULT_OR_VOICE = "sarah"
# Raw PCM has no header; rates the docs state per provider (default assumed 24 kHz).
_PCM_RATES = {"heygen/": 44100, "google/": 24000}


class OpenRouterTTS(TTS):
    """Cloud voices through OpenRouter, one request per sentence.

    Asks for mp3 (every model but Gemini/HeyGen offers it) and lets ffmpeg
    decode to the canonical 24 kHz mono s16, so the provider's native rate never
    matters. On any failure the sentence is spoken by `fallback` instead; auth or
    credit errors also pause OpenRouter for a while rather than failing on every
    sentence.
    """

    name = "openrouter"
    url_default = OPENROUTER_SPEECH_URL
    key_name = "OPENROUTER_API_KEY"
    env_model, env_voice = "OPENROUTER_TTS_MODEL", "OPENROUTER_VOICE"
    default_model, default_voice = DEFAULT_OR_MODEL, DEFAULT_OR_VOICE

    def __init__(
        self,
        model: str | None = None,
        voice: str | None = None,
        api_key: str | None = None,
        fallback: TTS | None = None,
        speed: float | None = None,
        timeout: float = 15.0,
        url: str | None = None,
        instructions: str | None = None,
    ) -> None:
        from answerer import load_api_key

        self.api_key = api_key or load_api_key(name=self.key_name)
        self.model = model or os.environ.get(self.env_model) or self.default_model
        try:
            configured_voice = load_api_key(name=self.env_voice)
        except FileNotFoundError:
            configured_voice = None
        self.voice = voice or configured_voice or self.default_voice
        self.speed = speed
        self.timeout = timeout
        self.url = url or self.url_default
        self.instructions = instructions
        self.fallback = fallback
        self.ffmpeg = shutil.which("ffmpeg") or ""
        self.format = self._pick_format()
        self.paused_until = 0.0
        self.last_error = ""

    def _pick_format(self) -> str:
        no_mp3 = self.model.startswith(("google/", "heygen/"))
        return "pcm" if no_mp3 or not self.ffmpeg else "mp3"

    def _pcm_rate(self, ctype: str) -> int:
        m = re.search(r"rate=(\d+)", ctype)
        if m:
            return int(m.group(1))
        return next((r for prefix, r in _PCM_RATES.items() if self.model.startswith(prefix)),
                    DEFAULT_RATE)

    def synthesize(self, text: str) -> bytes:
        if time.monotonic() < self.paused_until and self.fallback:
            return self.fallback.synthesize(text)
        try:
            try:
                return self._speech(text)
            except OSError as exc:
                # One retry for a blip (DNS hiccup, reset) so a single bad
                # request doesn't switch voices mid-answer. HTTP errors carry a
                # status code and are not retried.
                if getattr(exc, "code", None) is not None:
                    raise
                time.sleep(0.2)
                return self._speech(text)
        except Exception as exc:  # network, HTTP, decode: never go silent
            self.last_error = f"{type(exc).__name__}: {exc}"
            sys.stderr.write(f"  openrouter tts failed ({self.last_error[:200]}); using fallback\n")
            code = getattr(exc, "code", None)
            if code in (401, 402, 403):
                self.paused_until = time.monotonic() + 300  # bad key / no credit
            if self.fallback is None:
                raise
            return self.fallback.synthesize(text)

    def iter_pcm(self, text: str):
        if not self.model.startswith(("elevenlabs/eleven-flash-", "elevenlabs/eleven-multilingual-v2")):
            yield self.synthesize(text)
            return
        if time.monotonic() < self.paused_until and self.fallback:
            yield self.fallback.synthesize(text)
            return

        started = False
        try:
            request = self._speech_request(text, "pcm")
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                content_type = response.headers.get("Content-Type", "")
                if not content_type.startswith("audio/pcm") or self._pcm_rate(content_type) != self.sample_rate:
                    raise RuntimeError(f"unexpected streaming speech format: {content_type}")
                carry = b""
                while True:
                    chunk = response.read1(8192)
                    if not chunk:
                        break
                    data = carry + chunk
                    end = len(data) & ~1
                    carry = data[end:]
                    if end:
                        started = True
                        yield data[:end]
                if not started or carry:
                    raise RuntimeError("empty or incomplete streaming PCM")
        except Exception as exc:
            if started or self.fallback is None:
                raise
            self.last_error = f"{type(exc).__name__}: {exc}"
            sys.stderr.write(f"  ElevenLabs stream failed ({self.last_error[:160]}); using fallback\n")
            if getattr(exc, "code", None) in (401, 402, 403):
                self.paused_until = time.monotonic() + 300
            yield self.fallback.synthesize(text)

    def _speech_request(self, text: str, response_format: str) -> urllib.request.Request:
        body = {"model": self.model, "input": text, "voice": self.voice,
                "response_format": response_format}
        if response_format == "pcm" and self.model.startswith("elevenlabs/"):
            body["provider"] = {"options": {"elevenlabs": {"output_format": "pcm_24000"}}}
        if self.speed:
            body["speed"] = self.speed
        if self.instructions:
            body["instructions"] = self.instructions
        return urllib.request.Request(
            self.url,
            data=json.dumps(body).encode(),
            method="POST",
            headers={"Authorization": f"Bearer {self.api_key}",
                     "Content-Type": "application/json",
                     "User-Agent": "audiogadget/0.4"},
        )

    def _speech(self, text: str) -> bytes:
        req = self._speech_request(text, self.format)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                ctype = resp.headers.get("Content-Type", "")
                audio = resp.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            err = RuntimeError(f"HTTP {exc.code}: {detail}")
            err.code = exc.code
            raise err from exc
        if "json" in ctype:
            raise RuntimeError(f"expected audio, got JSON: {audio[:300]!r}")
        if not audio:
            raise RuntimeError("empty audio")
        return self._decode(audio, ctype)

    def _decode(self, audio: bytes, ctype: str) -> bytes:
        if self.format == "pcm" and "wav" not in ctype and audio[:4] != b"RIFF":
            rate = self._pcm_rate(ctype)
            return _resample(audio[: len(audio) // 2 * 2], rate, self.sample_rate)
        if not self.ffmpeg:
            raise RuntimeError("ffmpeg is needed to decode compressed audio")
        proc = subprocess.run(
            [self.ffmpeg, "-loglevel", "error", "-i", "pipe:0",
             "-f", "s16le", "-acodec", "pcm_s16le", "-ac", "1",
             "-ar", str(self.sample_rate), "pipe:1"],
            input=audio, capture_output=True, timeout=30,
        )
        if proc.returncode != 0 or not proc.stdout:
            raise RuntimeError(f"ffmpeg decode failed: {proc.stderr.decode()[:200]}")
        return proc.stdout


class OpenAITTS(OpenRouterTTS):
    """OpenAI's own speech endpoint, with the OPENAI_API_KEY already used for wiki.

    Same request shape as OpenRouter's. Its "pcm" is raw 24 kHz mono s16le,
    exactly the board's format, so no ffmpeg and no resampling are needed.
    gpt-4o-mini-tts also takes `instructions` for tone and pacing.
    """

    name = "openai"
    url_default = "https://api.openai.com/v1/audio/speech"
    key_name = "OPENAI_API_KEY"
    env_model, env_voice = "OPENAI_TTS_MODEL", "OPENAI_VOICE"
    default_model, default_voice = "gpt-4o-mini-tts", "coral"
    default_instructions = ("Speak clearly and naturally at a brisk, even pace, "
                            "like a friendly radio presenter.")

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        if self.instructions is None and self.model.startswith("gpt-"):
            self.instructions = self.default_instructions  # tts-1 rejects it

    def _pick_format(self) -> str:
        return "pcm"

    def _pcm_rate(self, ctype: str) -> int:
        return 24000


def make_tts(engine: str = "piper", **kwargs) -> TTS:
    """Factory so the pipeline never names a concrete backend.

    "auto" uses OpenRouter when OPENROUTER_API_KEY is configured, else Piper.
    """
    engine = (engine or "piper").lower()
    if engine == "openai":
        piper = None
        try:
            piper = make_tts("piper", **kwargs)
        except Exception as exc:
            sys.stderr.write(f"piper fallback unavailable: {exc}\n")
        return OpenAITTS(kwargs.get("or_model"), kwargs.get("or_voice"),
                         fallback=piper, speed=kwargs.get("or_speed"))
    if engine in ("auto", "openrouter"):
        piper = None
        try:
            piper = make_tts("piper", **kwargs)
        except Exception as exc:
            sys.stderr.write(f"piper fallback unavailable: {exc}\n")
        try:
            return OpenRouterTTS(kwargs.get("or_model"), kwargs.get("or_voice"),
                                 fallback=piper, speed=kwargs.get("or_speed"))
        except FileNotFoundError as exc:
            if engine == "openrouter" or piper is None:
                raise
            sys.stderr.write(f"openrouter voice off ({exc}); using piper\n")
            return piper
    if engine in ("macos", "say", "mac"):
        return MacSayTTS(voice=kwargs.get("voice"), rate=int(kwargs.get("rate", 180)))
    if engine == "piper":
        model = kwargs.get("piper_model") or os.environ.get("PIPER_MODEL") or None
        return PiperTTS(model)
    raise ValueError(f"unknown tts engine: {engine!r}")
