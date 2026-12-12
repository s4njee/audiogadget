"""HTTP server that streams raw PCM to the gadget.

The ESP32 opens `GET /stream?token=...` once at boot and never closes it. Audio
arrives as HTTP/1.1 chunked transfer-encoding and goes straight into the I2S
DMA ring, so the firmware never needs a filesystem, a decoder, or a full clip
in RAM before it starts playing.

Design notes:
  * N listeners are supported, each with its own bounded queue. Slow or dead
    listeners drop the *oldest* audio instead of stalling the producer, so a
    forgotten `curl` cannot back-pressure the pipeline.
  * No Content-Length, no keepalives. Silence is simply the absence of chunks;
    the gadget's DMA buffer supplies continuity.
  * Header `X-Sample-Rate` tells the firmware what to configure I2S to.
"""

from __future__ import annotations

import http.server
import hmac
import json
import queue
import socketserver
import threading

from wake import MAX_BUTTON_UTTERANCE, MAX_UTTERANCE
from conversation_memory import MemoryErrorState

QUEUE_DEPTH = 128  # ~2.5 s of 20 ms chunks, absorbed as jitter buffer
PULL_TIMEOUT = 1.0


class _Listener:
    __slots__ = ("q", "closed")

    def __init__(self) -> None:
        self.q = queue.Queue(maxsize=QUEUE_DEPTH)
        self.closed = False

    def drain(self) -> None:
        """Discard everything queued: used when the user interrupts an answer."""
        while True:
            try:
                self.q.get_nowait()
            except queue.Empty:
                return

    def push(self, data: bytes) -> None:
        if self.closed:
            return
        try:
            self.q.put_nowait(data)
        except queue.Full:
            try:
                self.q.get_nowait()
            except queue.Empty:
                pass
            try:
                self.q.put_nowait(data)
            except queue.Full:
                pass


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "audiogadget/0.1"
    # 20 ms audio slices are smaller than the Nagle threshold; without this the
    # stack can hold each chunk up to ~40 ms waiting for more data.
    disable_nagle_algorithm = True

    # Silence the default stderr logging; the CLI already reports state.
    def log_message(self, fmt, *args):  # noqa: A003
        return

    def do_GET(self):  # noqa: N802
        if not self.server.authorized(self):
            self._plain(401, "unauthorized\n")
            return
        path = self.path.split("?", 1)[0]
        if path == "/health":
            with self.server.lock:
                count = len(self.server.listeners)
            self._plain(200, f"ok listeners={count}\n")
        elif path == "/stream":
            self._stream()
        else:
            self._plain(404, "not found\n")

    def do_POST(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/wake":
            self._wake()
            return
        if path == "/memory/playback":
            self._memory_playback()
            return
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        # /ask spends the OpenCode Go allowance, so it needs the same token as
        # /stream; without one anyone on the LAN could ask questions.
        if not self.server.authorized(self):
            self._plain(401, "unauthorized\n")
            return
        if path == "/ask":
            self._accept_question(body)
            return
        if path == "/interrupt":
            self.server.interrupts += 1  # lets a long essay notice and stop
            self.server.cancel.set()
            # Audio already queued would otherwise play after the user starts
            # talking, which sounds like the device ignoring the interruption.
            with self.server.lock:
                listeners = list(self.server.listeners)
            for listener in listeners:
                listener.drain()
            self._plain(200, "cancelled\n")
            return
        self.server.on_report(self.path, body)
        self._plain(204, "")

    def _wake(self):
        self.close_connection = True
        self.connection.settimeout(10)
        handler = self.server.on_wake
        if handler is None:
            self._plain(404, "wake mode disabled\n")
            return
        token = self.headers.get("X-Wake-Token", "")
        if not hmac.compare_digest(token.encode(), handler.token.encode()):
            self._plain(401, "unauthorized\n")
            return
        if self.headers.get("X-Playback-Rate") != str(self.server.stream_format[0]):
            self._plain(409, "playback sample rate mismatch\n")
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        button = self.headers.get("X-Wake-Button") == "1"
        # For a provisional USB utterance the last byte confirms that the
        # user finished speaking. Whisper can process the WAV in parallel.
        provisional = self.headers.get("X-Wake-Provisional") == "1"
        if provisional:
            length -= 1
        limit = MAX_BUTTON_UTTERANCE if button else MAX_UTTERANCE
        if not 44 < length <= limit:
            self._plain(400, "invalid utterance length\n")
            return
        body = self.rfile.read(length)
        if len(body) != length:
            self._plain(400, "incomplete audio\n")
            return
        streaming = self.headers.get("X-Wake-Stream") == "1"

        def confirmed():
            return self.rfile.read(1) == b"1"

        accepted = False

        def send_accepted():
            nonlocal accepted
            self._wake_stream_headers()
            accepted = True

        try:
            status, pcm = handler(body, self.headers.get("X-Wake-Followup") == "1",
                                  streaming, button=button,
                                  confirm=confirmed if provisional else None,
                                  on_accepted=send_accepted if streaming and
                                  self.headers.get("X-Wake-Early-Reply") == "1" else None,
                                  memory_id=self.headers.get("X-Wake-Memory-ID"))
        except Exception as exc:
            print(f"  wake: audio pipeline failed ({type(exc).__name__})", flush=True)
            status, pcm = 500, b""
        if status == 200 and streaming:
            try:
                if not accepted:
                    self._wake_stream_headers()
                self._wake_stream(pcm)
            except (BrokenPipeError, ConnectionResetError):
                print("  wake: the gadget disconnected during the reply", flush=True)
            except Exception as exc:
                print(f"  wake: audio stream ended early ({type(exc).__name__})", flush=True)
            finally:
                pcm.close()
            return
        if accepted:
            # Closing before the final chunk makes a failed reply detectable.
            return
        self.send_response(status)
        if status == 200:
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("X-Sample-Rate", str(self.server.stream_format[0]))
        elif status == 202:
            self.send_header("Cache-Control", "no-store")
        if status != 204:
            self.send_header("Content-Length", str(len(pcm)))
        self.send_header("Connection", "close")
        self.end_headers()
        if pcm:
            self.wfile.write(pcm)

    def _memory_playback(self):
        handler = self.server.on_wake
        token = self.headers.get("X-Wake-Token", "")
        if handler is None or not hmac.compare_digest(token.encode(), handler.token.encode()):
            self._plain(401, "unauthorized\n")
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 256:
                raise ValueError("invalid body")
            message = json.loads(self.rfile.read(length))
            request_id, played = message["id"], message["played"]
            if (not isinstance(request_id, str) or len(request_id) != 32 or
                    any(c not in "0123456789abcdef" for c in request_id) or type(played) is not bool):
                raise ValueError("invalid playback acknowledgement")
            if handler.memory is not None:
                handler.memory.playback(request_id, played)
        except (ValueError, KeyError, TypeError, MemoryErrorState):
            self._plain(400, "invalid playback acknowledgement\n")
            return
        self._plain(200, "ok\n")

    def _wake_stream_headers(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("X-Sample-Rate", str(self.server.stream_format[0]))
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Connection", "close")
        self.end_headers()

    def _wake_stream(self, chunks):
        for chunk in chunks:
            if chunk:
                self.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
        self.wfile.write(b"0\r\n\r\n")

    def _accept_question(self, body: bytes) -> None:
        """Store an uploaded question WAV and report what arrived.

        M5 only needs the file on disk to be listened to; STT comes at M6. The
        response deliberately repeats the measurements so the board's log is
        evidence, not just a 200.
        """
        import json
        import os
        import time

        if len(body) < 44 or body[:4] != b"RIFF":
            self._plain(400, "not a wav\n")
            return

        import struct

        rate = struct.unpack("<I", body[24:28])[0] or 1
        channels = struct.unpack("<H", body[22:24])[0] or 1
        bits = struct.unpack("<H", body[34:36])[0] or 16
        data = body[44:]
        seconds = len(data) / (rate * channels * bits / 8)

        samples = struct.unpack("<%dh" % (len(data) // 2), data[: len(data) // 2 * 2])
        peak = max((abs(s) for s in samples), default=0)

        os.makedirs("recordings", exist_ok=True)
        name = time.strftime("question-%Y%m%d-%H%M%S.wav")
        path = os.path.join("recordings", name)
        with open(path, "wb") as fh:
            fh.write(body)

        handler = self.server.on_question
        if handler is not None:
            try:
                extra = handler(body)
                if isinstance(extra, dict):
                    info_extra = extra
                else:
                    info_extra = {}
            except Exception as exc:  # a bad answer must not kill the server
                info_extra = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        else:
            info_extra = {"note": "no ASR/LLM pipeline attached (start with --ai)"}

        info = {
            "ok": True,
            "file": path,
            "bytes": len(body),
            "seconds": round(seconds, 2),
            "rate": rate,
            "channels": channels,
            "peak": peak,
            "silent": peak < 100,
        }
        info.update(info_extra)
        print(f"  question received: {path} {seconds:.2f}s {rate}Hz peak={peak}")
        if info.get("transcript"):
            print(f"  transcript: {info['transcript']}")
        if info.get("answer"):
            print(f"  answer:     {info['answer']}")
        if info.get("error"):
            print(f"  error:      {info['error']}")
        payload = json.dumps(info).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _plain(self, code: int, text: str) -> None:
        body = text.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _stream(self) -> None:
        rate, channels = self.server.stream_format
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Sample-Rate", str(rate))
        self.send_header("X-Channels", str(channels))
        self.end_headers()
        self.wfile.flush()

        listener = _Listener()
        self.server.add_listener(listener)
        try:
            while not self.server.stopping:
                try:
                    data = listener.q.get(timeout=PULL_TIMEOUT)
                except queue.Empty:
                    continue
                self.wfile.write(f"{len(data):x}\r\n".encode())
                self.wfile.write(data)
                self.wfile.write(b"\r\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError) as exc:
            # The gadget dropping off is normal (sleep, reboot, Wi-Fi blip).
            self.server.log_drop(exc)
        finally:
            self.server.remove_listener(listener)
            # We never sent a terminating chunk, so this connection cannot be
            # reused; tell BaseHTTPRequestHandler not to read another request.
            self.close_connection = True


class _Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, token, stream_format):
        super().__init__(address, _Handler)
        self.token = token
        self.stream_format = stream_format
        self.listeners = set()
        self.lock = threading.Lock()
        self.stopping = False
        self.on_report = lambda path, body: None
        self.on_question = None  # set by the pipeline when --ai is enabled
        self.on_wake = None
        self.interrupts = 0      # bumped by POST /interrupt

    def handle_error(self, request, client_address) -> None:
        """The gadget resetting an idle keep-alive connection is normal; only
        print tracebacks for real errors."""
        import sys

        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)

    def log_drop(self, exc) -> None:
        """Called when a listener disconnects; quiet by design."""
        if hasattr(exc, "errno") and exc.errno == 54:  # ECONNRESET on macOS
            return
        if not isinstance(exc, (BrokenPipeError, ConnectionResetError)):
            print(f"listener dropped: {exc!r}")

    def authorized(self, handler) -> bool:
        if not self.token:
            return True
        if handler.headers.get("X-Token") == self.token:
            return True
        _, _, query = handler.path.partition("?")
        for part in query.split("&"):
            key, _, value = part.partition("=")
            if key == "token" and value == self.token:
                return True
        return False

    def add_listener(self, listener: _Listener) -> None:
        with self.lock:
            self.listeners.add(listener)

    def remove_listener(self, listener: _Listener) -> None:
        listener.closed = True
        with self.lock:
            self.listeners.discard(listener)


class PCMStream:
    """Public handle: start it, feed it PCM, ask who is listening."""

    def __init__(
        self,
        sample_rate: int = 24000,
        channels: int = 1,
        host: str = "0.0.0.0",
        port: int = 8654,
        token: str | None = None,
        lead_ms: int = 400,
    ) -> None:
        self.sample_rate = sample_rate
        self.channels = channels
        self.lead_ms = lead_ms
        self._t0 = None
        self._sent_bytes = 0
        # Set by POST /interrupt when the user starts talking; aborts the answer
        # currently being streamed instead of pausing and resuming it later.
        self.cancel = threading.Event()
        self._server = _Server((host, port), token, (sample_rate, channels))
        self._server.cancel = self.cancel
        self._thread = threading.Thread(
            target=self._server.serve_forever, name="pcm-http", daemon=True
        )
        self._server.on_report = self._on_report
        self.last_report: dict = {}

    @property
    def question_handler(self):
        return self._server.on_question

    @question_handler.setter
    def question_handler(self, fn) -> None:
        self._server.on_question = fn

    @property
    def wake_handler(self):
        return self._server.on_wake

    @wake_handler.setter
    def wake_handler(self, fn) -> None:
        self._server.on_wake = fn

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        query = f"?token={self._server.token}" if self._server.token else ""
        return f"http://{host}:{port}/stream{query}"

    @property
    def interrupts(self) -> int:
        """How many times the user has interrupted; changes => stop talking."""
        return self._server.interrupts

    @property
    def listener_count(self) -> int:
        with self._server.lock:
            return len(self._server.listeners)

    def start(self) -> "PCMStream":
        self._thread.start()
        return self

    def feed(self, pcm: bytes) -> None:
        with self._server.lock:
            listeners = list(self._server.listeners)
        for listener in listeners:
            listener.push(pcm)

    def feed_paced(self, pcm: bytes, chunk_ms: int = 20, lead_ms: int | None = None) -> float:
        """Push audio at real-time rate, holding a constant lead ahead of it.

        The lead is the whole point: a jitter buffer. Pacing exactly at real time
        means any scheduling hiccup, Wi-Fi retransmission or GC pause starves the
        codec and you hear a dropout. Sending ~400 ms ahead means the gadget's
        I2S ring stays fed while the host stutters.

        The clock is persistent across calls (not per-utterance) so the lead
        doesn't reset and re-burst between sentences.
        """
        import time

        frame = 2 * self.channels
        byte_rate = self.sample_rate * frame
        lead = (self.lead_ms if lead_ms is None else lead_ms) / 1000.0
        if self._t0 is None:
            self._t0 = time.monotonic()
        step = max(frame, int(self.sample_rate * chunk_ms / 1000) * frame)

        for i in range(0, len(pcm), step):
            if self.cancel.is_set():
                return 0.0  # user started talking; drop the rest of the answer
            # _t0 + sent/byte_rate is when the gadget runs out of what we have
            # sent. If that moment has passed (idle between answers, or TTS fell
            # behind), re-anchor the clock to now. Without this the clock is
            # minutes in the past after a pause, the whole first sentence is
            # pushed at once, overflows the listener queue, and its *beginning*
            # is dropped: the answer sounds clipped.
            behind = time.monotonic() - (self._t0 + self._sent_bytes / byte_rate)
            if behind > 0:
                self._t0 += behind
            piece = pcm[i : i + step]
            self.feed(piece)
            self._sent_bytes += len(piece)
            # Stay at most `lead` seconds ahead of playback: send immediately
            # until the lead is built, then one chunk per chunk of real time.
            target = self._t0 + self._sent_bytes / byte_rate - lead
            delay = target - time.monotonic()
            if delay > 0:
                time.sleep(delay)
        return len(pcm) / byte_rate

    def drain(self, seconds: float) -> None:
        import time

        time.sleep(max(0.0, seconds))

    def stop(self) -> None:
        self._server.stopping = True
        # shutdown() blocks until serve_forever() returns, so it deadlocks if
        # start() was never called. Only shut down a server that is running.
        if self._thread.is_alive():
            self._server.shutdown()
        self._server.server_close()

    # ---- optional: gadget -> host status channel ----------------------
    def _on_report(self, path: str, body: bytes) -> None:
        self.last_report = {"path": path, "body": body.decode("utf-8", "replace")}
