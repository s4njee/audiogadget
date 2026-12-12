"""Validated conversation events for AudioGadget's SD-backed memory."""

from __future__ import annotations

import json
import queue
import threading
import time
import uuid
from dataclasses import dataclass

from card_transport import CardError

MAX_ACTIVE_BYTES = 24 * 1024
WARN_AT_BYTES = 20 * 1024
MAX_TURN_BYTES = 4 * 1024
MAX_RECORD_BYTES = 16 * 1024
WARNING = ("My conversation memory is nearly full. I'll start a new conversation "
           "after this reply. The transcript will stay on the SD card.")


class MemoryErrorState(Exception):
    """A record or proposed operation would make the conversation inconsistent."""


class WarningDue(MemoryErrorState):
    """A previously interrupted warning must be played before another turn."""


def _valid_id(value: str) -> bool:
    return isinstance(value, str) and len(value) == 32 and all(
        char in "0123456789abcdef" for char in value
    )


def encode_record(record: dict) -> bytes:
    payload = json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(payload) > MAX_RECORD_BYTES:
        raise MemoryErrorState("memory record exceeds the storage limit")
    return payload


def decode_record(expected_id: str, payload: bytes) -> dict:
    if len(payload) > MAX_RECORD_BYTES:
        raise MemoryErrorState("memory record exceeds the storage limit")
    try:
        record = json.loads(payload.decode("utf-8"))
    except (UnicodeError, ValueError) as exc:
        raise MemoryErrorState("invalid memory record") from exc
    if not isinstance(record, dict) or record.get("version") != 1:
        raise MemoryErrorState("unsupported memory record")
    if not _valid_id(expected_id) or record.get("id") != expected_id:
        raise MemoryErrorState("memory record ID mismatch")
    previous = record.get("previous")
    if not isinstance(previous, str) or (previous and not _valid_id(previous)):
        raise MemoryErrorState("invalid previous record ID")
    return record


@dataclass(frozen=True)
class MemoryEvent:
    id: str
    previous: str
    payload: bytes


class ConversationMemory:
    """Replay a validated chain and stage immutable events for the card."""

    def __init__(self):
        self.head = ""
        self.messages = []
        self.active_bytes = 0
        self.warning_due = False

    def copy(self):
        result = ConversationMemory()
        result.head = self.head
        result.messages = list(self.messages)
        result.active_bytes = self.active_bytes
        result.warning_due = self.warning_due
        return result

    def apply(self, event: MemoryEvent) -> None:
        record = decode_record(event.id, event.payload)
        if event.previous != self.head or record["previous"] != self.head:
            raise MemoryErrorState("memory chain is not contiguous")
        kind = record.get("kind")
        if kind == "turn":
            question = record.get("question")
            answer = record.get("answer")
            interrupted = record.get("interrupted")
            if (not isinstance(question, str) or not question.strip() or
                    not isinstance(answer, str) or type(interrupted) is not bool):
                raise MemoryErrorState("invalid conversation turn")
            size = len(question.encode("utf-8")) + len(answer.encode("utf-8"))
            if size > MAX_TURN_BYTES or self.warning_due or self.active_bytes + size > MAX_ACTIVE_BYTES:
                raise MemoryErrorState("conversation limit exceeded")
            self.messages.append({"role": "user", "text": question})
            if interrupted:
                self.messages.append({"role": "assistant", "text": "[Reply interrupted.]"})
            elif answer:
                self.messages.append({"role": "assistant", "text": answer})
            self.active_bytes += size
            self.warning_due = self.active_bytes >= WARN_AT_BYTES
        elif kind == "reset":
            if not self.warning_due or record.get("warning_played") is not True:
                raise MemoryErrorState("reset has no confirmed warning")
            self.messages = []
            self.active_bytes = 0
            self.warning_due = False
        else:
            raise MemoryErrorState("unknown memory event")
        self.head = event.id

    def _event(self, **fields) -> MemoryEvent:
        event_id = uuid.uuid4().hex
        record = {"version": 1, "id": event_id, "previous": self.head, **fields}
        event = MemoryEvent(event_id, self.head, encode_record(record))
        # Validate without changing this instance until the card acknowledges it.
        candidate = self.copy()
        candidate.apply(event)
        return event

    def turn(self, question: str, answer: str, *, interrupted: bool = False) -> MemoryEvent:
        return self._event(kind="turn", question=question, answer=answer, interrupted=interrupted)

    def reset_after_warning(self) -> MemoryEvent:
        return self._event(kind="reset", warning_played=True)


class SDConversationStore:
    """Load and commit the active conversation through a card client.

    An event is visible to the caller only after the card's head references it.
    The previous chain remains on the card after a reset.
    """

    def __init__(self, card):
        self.card = card
        self.memory = None
        self._lock = threading.RLock()

    def load(self):
        with self._lock:
            head = self.card.head()
            if head and not _valid_id(head):
                raise MemoryErrorState("invalid card head")
            current = head
            seen = set()
            reverse_events = []
            reset_anchor = ""
            while current:
                if current in seen or len(seen) >= 4096:
                    raise MemoryErrorState("invalid or excessively long memory chain")
                seen.add(current)
                payload = self.card.get(current)
                record = decode_record(current, payload)
                if record.get("kind") == "reset":
                    if record.get("warning_played") is not True:
                        raise MemoryErrorState("invalid reset record")
                    reset_anchor = current
                    break
                reverse_events.append(MemoryEvent(current, record["previous"], payload))
                current = record["previous"]
            restored = ConversationMemory()
            restored.head = reset_anchor
            for event in reversed(reverse_events):
                restored.apply(event)
            if restored.head != head:
                raise MemoryErrorState("memory chain did not reach card head")
            self.memory = restored
            return restored

    def commit(self, event: MemoryEvent):
        with self._lock:
            if self.memory is None:
                raise MemoryErrorState("memory is not loaded")
            if self.memory.head == event.id:
                return
            if self.memory.head != event.previous:
                raise MemoryErrorState("stale conversation event")
            # Validate the event before writing it anywhere.
            candidate = self.memory.copy()
            candidate.apply(event)
            self.card.put(event.id, event.payload)
            self.card.advance(event.previous, event.id)
            self.memory = candidate


class MemoryCoordinator:
    """Serialize card recovery and playback-confirmed conversation commits."""

    def __init__(self, card, *, retry_seconds=3, session_only=False):
        self._session_only = session_only
        self._history_start = 0
        self.store = SDConversationStore(card)
        self.retry_seconds = retry_seconds
        self._lock = threading.Lock()
        self._jobs = queue.Queue(maxsize=32)
        self._pending = None
        self._preview = None
        self._ready = False
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="conversation-memory", daemon=True)
            self._thread.start()

    def close(self, timeout=15):
        # A normal service restart should allow already acknowledged replies
        # to reach the card before the worker stops.
        deadline = time.monotonic() + timeout
        while self._jobs.unfinished_tasks and time.monotonic() < deadline:
            time.sleep(0.05)
        if self._jobs.unfinished_tasks:
            print("  memory: shutdown with unsaved conversation", flush=True)
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1)

    def _run(self):
        while not self._stop.is_set():
            try:
                self.store.load()
            except Exception as exc:
                detail = str(exc) if isinstance(exc, CardError) else type(exc).__name__
                print(f"  memory: card unavailable ({detail})", flush=True)
                self._stop.wait(self.retry_seconds)
                continue
            with self._lock:
                self._preview = self.store.memory.copy()
                if self._session_only:
                    self._history_start = len(self._preview.messages)
                self._ready = True
            print("  memory: conversation loaded", flush=True)
            break
        while not self._stop.is_set():
            try:
                event, reset_event = self._jobs.get(timeout=0.2)
            except queue.Empty:
                continue
            while not self._stop.is_set():
                try:
                    if event is not None:
                        self.store.commit(event)
                    if reset_event is not None:
                        self.store.commit(reset_event)
                    print("  memory: conversation saved", flush=True)
                    break
                except Exception as exc:
                    with self._lock:
                        self._ready = False
                    detail = str(exc) if isinstance(exc, CardError) else type(exc).__name__
                    print(f"  memory: save failed ({detail}); retrying", flush=True)
                    self._stop.wait(self.retry_seconds)
            with self._lock:
                self._ready = not self._stop.is_set()
            self._jobs.task_done()

    def begin(self, request_id: str, question: str):
        if not isinstance(request_id, str) or not request_id:
            raise MemoryErrorState("missing playback ID")
        with self._lock:
            if not self._ready or self._pending is not None or self._jobs.full():
                raise MemoryErrorState("conversation memory is unavailable or busy")
            if self._preview.warning_due:
                raise WarningDue("memory reset warning is pending")
            if (not isinstance(question, str) or not question.strip() or
                    len(question.encode("utf-8")) > MAX_TURN_BYTES // 2):
                raise MemoryErrorState("question exceeds the memory limit")
            self._pending = {"id": request_id, "question": question, "event": None,
                             "warning": False, "warning_sent": False, "finished": False}
            return self._preview.messages[self._history_start:]

    def begin_warning(self, request_id: str):
        with self._lock:
            if not request_id or not self._ready or self._pending is not None or self._jobs.full():
                raise MemoryErrorState("conversation memory is unavailable or busy")
            if not self._preview.warning_due:
                raise MemoryErrorState("memory warning is not due")
            self._pending = {"id": request_id, "question": None, "event": None,
                             "warning": True, "warning_sent": True, "finished": False}
            return WARNING

    def answer(self, request_id: str, answer: str):
        with self._lock:
            pending = self._pending
            if not pending or pending["id"] != request_id:
                raise MemoryErrorState("unknown conversation turn")
            event = self._preview.turn(pending["question"], answer)
            size = len(pending["question"].encode("utf-8")) + len(answer.encode("utf-8"))
            pending["event"] = event
            pending["warning"] = self._preview.active_bytes + size >= WARN_AT_BYTES
            return pending["warning"]

    def warning_sent(self, request_id: str):
        with self._lock:
            pending = self._pending
            if not pending or pending["id"] != request_id or not pending["warning"]:
                raise MemoryErrorState("no memory warning is due")
            pending["warning_sent"] = True

    def playback(self, request_id: str, played: bool):
        with self._lock:
            pending = self._pending
            if not pending or pending["id"] != request_id or pending["finished"]:
                return False
            if pending["question"] is None:
                if not played:
                    self._pending = None
                    return True
                reset = self._preview.reset_after_warning()
                candidate = self._preview.copy()
                candidate.apply(reset)
                try:
                    self._jobs.put_nowait((None, reset))
                except queue.Full as exc:
                    raise MemoryErrorState("memory save queue is full") from exc
                self._preview = candidate
                self._history_start = 0
                self._pending = None
                return True
            if played and pending["event"] is None:
                raise MemoryErrorState("reply transcript is missing")
            if not played:
                event = self._preview.turn(pending["question"], "", interrupted=True)
            else:
                event = pending["event"]
            candidate = self._preview.copy()
            candidate.apply(event)
            reset = None
            if played and pending["warning_sent"]:
                reset = candidate.reset_after_warning()
                candidate.apply(reset)
            try:
                self._jobs.put_nowait((event, reset))
            except queue.Full as exc:
                raise MemoryErrorState("memory save queue is full") from exc
            self._preview = candidate
            if reset is not None:
                self._history_start = 0
            self._pending = None
            return True
