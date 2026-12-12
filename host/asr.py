"""Speech-to-text, local and offline, via whisper.cpp.

Wake mode can keep whisper-server loaded on a private local socket.
"""

from __future__ import annotations

import atexit
import http.client
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import tempfile
import time
import wave

DEFAULT_MODEL = "models/ggml-base.en.bin"
TARGET_RATE = 16000  # whisper.cpp only accepts 16 kHz mono s16
# whisper marks non-speech as [BLANK_AUDIO], [ Silence ], (music), *coughs* ...
_NON_SPEECH = re.compile(r"\[[^\]]*\]|\([^)]*\)|\*[^*]*\*")


class _LocalWhisper(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.host)


class WhisperASR:
    name = "whisper.cpp"

    def __init__(self, model_path: str | None = None, binary: str = "whisper-cli") -> None:
        self.model_path = model_path or os.environ.get("WHISPER_MODEL", DEFAULT_MODEL)
        self._server = None
        self.binary = shutil.which(binary) or ""
        if not self.binary:
            raise FileNotFoundError(
                f"`{binary}` not on PATH (brew install whisper-cpp)"
            )
        if not os.path.exists(self.model_path):
            raise FileNotFoundError(
                f"no whisper model at {self.model_path} "
                f"(curl -L -o {self.model_path} "
                f"https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-base.en.bin)"
            )

    def warm_up(self):
        binary = shutil.which("whisper-server")
        if not binary or not hasattr(socket, "AF_UNIX") or self._server is not None:
            return
        # A short path fits the macOS Unix socket limit. Only this user can
        # access the directory, and whisper-server never sees a TCP port.
        self._folder = tempfile.TemporaryDirectory(dir="/tmp")
        self._socket = os.path.join(self._folder.name, "asr.sock")
        try:
            self._server = subprocess.Popen(
                [binary, "-m", self.model_path, "--host", self._socket, "-l", "en", "-nt",
                 "-bo", "1", "-nf"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            for _ in range(100):
                if self._server.poll() is not None:
                    break
                if os.path.exists(self._socket):
                    atexit.register(self.close)
                    return
                time.sleep(0.03)
        except OSError:
            pass
        self.close()

    def close(self):
        if self._server is not None:
            self._server.terminate()
            try:
                self._server.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self._server.kill()
                self._server.wait()
            self._server = None
        self._folder.cleanup()

    def _transcribe_local(self, audio):
        boundary = secrets.token_hex(16)
        body = (
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="in.wav"\r\n'
            'Content-Type: audio/wav\r\n\r\n'
        ).encode() + audio + f'\r\n--{boundary}--\r\n'.encode()
        client = _LocalWhisper(self._socket, timeout=5)
        try:
            client.request("POST", "/inference", body,
                           {"Content-Type": f"multipart/form-data; boundary={boundary}"})
            response = client.getresponse()
            if response.status != 200:
                raise RuntimeError("Whisper request failed")
            return json.loads(response.read())["text"]
        finally:
            client.close()

    def transcribe(self, wav_bytes: bytes) -> str:
        """Return plain text, or "" if nothing intelligible was captured."""
        if _is_silent(wav_bytes):
            # Whisper invents words ("you", "Thank you.") for pure silence;
            # don't let them reach the model as a question.
            return ""
        if self._server is not None:
            try:
                return self._clean_text(self._transcribe_local(wav_bytes))
            except (OSError, http.client.HTTPException, KeyError, ValueError, RuntimeError):
                self.close()
                print("  wake: switching to whisper-cli", flush=True)
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "in.wav")
            with open(src, "wb") as fh:
                fh.write(wav_bytes)
            clean = self._ensure_16k_mono(src, tmp)
            proc = subprocess.run(
                [
                    self.binary,
                    "-m", self.model_path,
                    "-f", clean,
                    "-l", "en",
                    "-nt",   # no timestamps
                    "-np",   # no progress chatter
                ],
                capture_output=True,
                text=True,
                timeout=120,
            )
            if proc.returncode != 0:
                raise RuntimeError(
                    f"whisper-cli failed ({proc.returncode}): {proc.stderr.strip()[:300]}"
                )
            text = " ".join(
                line.strip() for line in proc.stdout.splitlines() if line.strip()
            )
            return self._clean_text(text)

    @staticmethod
    def _clean_text(text):
        text = " ".join(_NON_SPEECH.sub(" ", text).split())
        return text if any(ch.isalnum() for ch in text) else ""

    @staticmethod
    def _ensure_16k_mono(path: str, tmp: str) -> str:
        """whisper.cpp refuses anything but 16 kHz mono s16; convert if needed."""
        with wave.open(path, "rb") as w:
            ok = w.getframerate() == TARGET_RATE and w.getnchannels() == 1 and w.getsampwidth() == 2
        if ok:
            return path
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise RuntimeError("input is not 16 kHz mono and ffmpeg is unavailable")
        out = os.path.join(tmp, "conv.wav")
        subprocess.run(
            [ffmpeg, "-y", "-loglevel", "error", "-i", path,
             "-ac", "1", "-ar", str(TARGET_RATE), "-sample_fmt", "s16", out],
            check=True,
        )
        return out


def _is_silent(wav_bytes: bytes, threshold: int = 100) -> bool:
    """True when a 16-bit WAV never rises above `threshold` (about -50 dBFS)."""
    import audioop
    import io
    import wave

    try:
        with wave.open(io.BytesIO(wav_bytes)) as w:
            if w.getsampwidth() != 2:
                return False
            frames = w.readframes(w.getnframes())
    except (wave.Error, EOFError):
        return False
    return bool(frames) and audioop.max(frames, 2) < threshold
