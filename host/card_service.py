"""Private local socket exposing the board's SD-card operations."""

from __future__ import annotations

import base64
import binascii
import json
import os
import socket
import socketserver
import threading
from pathlib import Path

from card_transport import CardError, MAX_RECORD

SOCKET_DIR = Path.home() / "Library" / "Application Support" / "AudioGadget"
SOCKET_PATH = SOCKET_DIR / "memory.sock"
MAX_MESSAGE = 32 * 1024


class _Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(120)
        try:
            line = self.rfile.readline(MAX_MESSAGE + 1)
            if not line.endswith(b"\n") or len(line) > MAX_MESSAGE:
                raise CardError("invalid card service request")
            request = json.loads(line)
            if not isinstance(request, dict):
                raise CardError("invalid card service request")
            operation = request.get("op")
            card = self.server.card
            if operation == "head":
                result = card.head()
            elif operation == "get":
                result = base64.b64encode(card.get(request.get("id"))).decode("ascii")
            elif operation == "put":
                data = base64.b64decode(request.get("data", ""), validate=True)
                if len(data) > MAX_RECORD:
                    raise CardError("record exceeds card limit")
                card.put(request.get("id"), data)
                result = None
            elif operation == "advance":
                card.advance(request.get("expected"), request.get("id"))
                result = None
            else:
                raise CardError("unknown card operation")
            response = {"ok": True, "result": result}
        except (CardError, ValueError, TypeError, binascii.Error, OSError) as exc:
            response = {"ok": False, "error": str(exc)}
        self.wfile.write(json.dumps(response, separators=(",", ":")).encode() + b"\n")


class _Server(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True


class CardService:
    def __init__(self, card):
        self.card = card
        self.server = None

    def start(self):
        SOCKET_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(SOCKET_DIR, 0o700)
        try:
            SOCKET_PATH.unlink()
        except FileNotFoundError:
            pass
        self.server = _Server(str(SOCKET_PATH), _Handler)
        os.chmod(SOCKET_PATH, 0o600)
        self.server.card = self.card
        threading.Thread(target=self.server.serve_forever, name="card-service", daemon=True).start()

    def stop(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.server = None
        try:
            SOCKET_PATH.unlink()
        except FileNotFoundError:
            pass


class CardClient:
    def _call(self, operation, **fields):
        payload = json.dumps({"op": operation, **fields}, separators=(",", ":")).encode() + b"\n"
        if len(payload) > MAX_MESSAGE:
            raise CardError("card request exceeds limit")
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.settimeout(120)
                connection.connect(str(SOCKET_PATH))
                connection.sendall(payload)
                with connection.makefile("rb") as stream:
                    line = stream.readline(MAX_MESSAGE + 1)
            if not line.endswith(b"\n") or len(line) > MAX_MESSAGE:
                raise CardError("invalid card service response")
            response = json.loads(line)
            if not isinstance(response, dict) or not response.get("ok"):
                raise CardError(response.get("error", "card service failed") if isinstance(response, dict)
                                else "invalid card service response")
            return response.get("result")
        except (OSError, ValueError) as exc:
            raise CardError("card service unavailable") from exc

    def head(self):
        return self._call("head")

    def get(self, record_id):
        try:
            return base64.b64decode(self._call("get", id=record_id), validate=True)
        except (TypeError, ValueError, binascii.Error) as exc:
            raise CardError("invalid record returned by card service") from exc

    def put(self, record_id, data):
        return self._call("put", id=record_id, data=base64.b64encode(data).decode("ascii"))

    def advance(self, expected, record_id):
        return self._call("advance", expected=expected, id=record_id)
