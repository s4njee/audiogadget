"""Queue bounded card commands for the AudioGadget USB polling loop."""

from __future__ import annotations

import queue
import struct
import threading
from dataclasses import dataclass, field

HEAD, GET, BEGIN, CHUNK, COMMIT, ADVANCE, ABORT = range(1, 8)
MAX_RECORD = 16 * 1024
MAX_COMMAND = 1024
CHUNK_BYTES = MAX_COMMAND - 3
RESPONSE_BYTES = MAX_COMMAND - 4


class CardError(Exception):
    pass


@dataclass
class _Job:
    request: bytes
    done: threading.Event = field(default_factory=threading.Event)
    response: bytes | None = None
    cancelled: bool = False


class CardTransport:
    """A single consumer owns the serial port; callers submit from threads."""

    def __init__(self):
        self._jobs = queue.Queue(maxsize=8)
        self._operation_lock = threading.Lock()

    def take(self):
        while True:
            try:
                job = self._jobs.get_nowait()
            except queue.Empty:
                return None
            if not job.cancelled:
                return job

    @staticmethod
    def finish(job, response):
        job.response = response
        job.done.set()

    def _request(self, request: bytes, timeout: float = 12) -> bytes:
        if not request or len(request) > MAX_COMMAND:
            raise CardError("invalid card request")
        job = _Job(request)
        try:
            self._jobs.put(job, timeout=timeout)
        except queue.Full as exc:
            raise CardError("card request queue is full") from exc
        if not job.done.wait(timeout):
            job.cancelled = True
            raise CardError("card request timed out")
        if job.response is None or len(job.response) < 4:
            raise CardError("invalid card response")
        code = struct.unpack_from("<I", job.response)[0]
        if code:
            raise CardError(f"card operation failed ({code})")
        return job.response[4:]

    @staticmethod
    def _id(value: str, *, empty=False) -> bytes:
        if empty and value == "":
            return bytes(32)
        if (not isinstance(value, str) or len(value) != 32 or
                any(char not in "0123456789abcdef" for char in value)):
            raise CardError("invalid record ID")
        return value.encode("ascii")

    def head(self) -> str:
        with self._operation_lock:
            data = self._request(bytes([HEAD]))
            try:
                head = data.decode("ascii")
            except UnicodeDecodeError as exc:
                raise CardError("invalid card head") from exc
            self._id(head, empty=True)
            return head

    def get(self, record_id: str) -> bytes:
        with self._operation_lock:
            identifier = self._id(record_id)
            data = bytearray()
            while True:
                part = self._request(bytes([GET]) + identifier +
                                     struct.pack("<HH", len(data), RESPONSE_BYTES))
                if len(part) > RESPONSE_BYTES:
                    raise CardError("oversized card response")
                data.extend(part)
                if len(data) > MAX_RECORD:
                    raise CardError("oversized card record")
                if len(part) < RESPONSE_BYTES:
                    return bytes(data)

    def put(self, record_id: str, data: bytes) -> None:
        with self._operation_lock:
            identifier = self._id(record_id)
            if not isinstance(data, bytes) or not 0 < len(data) <= MAX_RECORD:
                raise CardError("invalid record payload")
            self._request(bytes([BEGIN]) + identifier + struct.pack("<H", len(data)))
            for offset in range(0, len(data), CHUNK_BYTES):
                self._request(bytes([CHUNK]) + struct.pack("<H", offset) +
                              data[offset:offset + CHUNK_BYTES])
            self._request(bytes([COMMIT]))

    def advance(self, expected: str, record_id: str) -> None:
        with self._operation_lock:
            self._request(bytes([ADVANCE]) + self._id(expected, empty=True) + self._id(record_id))
