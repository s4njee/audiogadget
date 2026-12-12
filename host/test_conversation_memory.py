import json
import threading
import time
import unittest

from conversation_memory import (
    ConversationMemory,
    MemoryErrorState,
    MemoryEvent,
    MemoryCoordinator,
    SDConversationStore,
    WARN_AT_BYTES,
    decode_record,
)


class ConversationMemoryTests(unittest.TestCase):
    def test_turns_are_staged_then_replayed_in_order(self):
        memory = ConversationMemory()
        first = memory.turn("Remember blue", "I'll remember blue.")
        self.assertEqual(memory.messages, [])
        memory.apply(first)
        second = memory.turn("What color?", "Blue.")
        memory.apply(second)
        restored = ConversationMemory()
        restored.apply(first)
        restored.apply(second)
        self.assertEqual(restored.messages, memory.messages)
        with self.assertRaises(MemoryErrorState):
            restored.apply(first)

    def test_warning_must_be_confirmed_before_reset(self):
        memory = ConversationMemory()
        while memory.active_bytes < WARN_AT_BYTES:
            memory.apply(memory.turn("q" * 1024, "a" * 1024))
        self.assertTrue(memory.warning_due)
        with self.assertRaises(MemoryErrorState):
            memory.turn("Another", "answer")
        reset = memory.reset_after_warning()
        # Staging is not confirmation. An interrupted warning leaves this
        # event unapplied and the current conversation intact.
        self.assertTrue(memory.warning_due)
        self.assertTrue(memory.messages)
        memory.apply(reset)
        self.assertFalse(memory.warning_due)
        self.assertEqual(memory.messages, [])

    def test_interrupted_response_does_not_claim_it_was_heard(self):
        memory = ConversationMemory()
        event = memory.turn("Question", "Full generated reply", interrupted=True)
        memory.apply(event)
        self.assertEqual(memory.messages[-1]["text"], "[Reply interrupted.]")

    def test_corrupt_or_wrong_record_id_is_rejected(self):
        memory = ConversationMemory()
        event = memory.turn("Question", "Answer")
        with self.assertRaises(MemoryErrorState):
            decode_record("f" * 32, event.payload)
        record = json.loads(event.payload)
        record["previous"] = "../not-an-id"
        corrupted = MemoryEvent(event.id, "", json.dumps(record).encode())
        with self.assertRaises(MemoryErrorState):
            memory.apply(corrupted)


class FakeCard:
    def __init__(self):
        self.records = {}
        self.current = ""
        self.lose_ack = False

    def head(self):
        return self.current

    def get(self, record_id):
        return self.records[record_id]

    def put(self, record_id, payload):
        if record_id in self.records and self.records[record_id] != payload:
            raise IOError("record collision")
        self.records[record_id] = payload

    def advance(self, expected, record_id):
        if self.current != record_id:
            if self.current != expected:
                raise IOError("stale head")
            self.current = record_id
        if self.lose_ack:
            self.lose_ack = False
            raise IOError("ack lost")


class SDConversationStoreTests(unittest.TestCase):
    def test_restart_loads_turns_and_lost_ack_can_be_retried(self):
        card = FakeCard()
        store = SDConversationStore(card)
        store.load()
        first = store.memory.turn("My color is blue", "I'll remember.")
        card.lose_ack = True
        with self.assertRaises(IOError):
            store.commit(first)
        self.assertEqual(store.memory.head, "")
        store.commit(first)
        second = store.memory.turn("What color?", "Blue.")
        store.commit(second)
        restored = SDConversationStore(card)
        restored.load()
        self.assertEqual(restored.memory.messages, store.memory.messages)

    def test_reset_archives_old_chain_and_restart_starts_empty(self):
        card = FakeCard()
        store = SDConversationStore(card)
        store.load()
        while not store.memory.warning_due:
            store.commit(store.memory.turn("q" * 1024, "a" * 1024))
        old_head = store.memory.head
        reset = store.memory.reset_after_warning()
        store.commit(reset)
        self.assertIn(old_head, card.records)
        restored = SDConversationStore(card)
        restored.load()
        self.assertEqual(restored.memory.messages, [])
        self.assertEqual(restored.memory.head, reset.id)
        self.assertFalse(restored.memory.warning_due)

    def test_invalid_card_chain_does_not_replace_loaded_state(self):
        card = FakeCard()
        store = SDConversationStore(card)
        old = store.load()
        card.current = "a" * 32
        card.records[card.current] = b"corrupt"
        with self.assertRaises(MemoryErrorState):
            store.load()
        self.assertIs(store.memory, old)


class MemoryCoordinatorTests(unittest.TestCase):
    def setUp(self):
        self.card = FakeCard()
        self.coordinator = MemoryCoordinator(self.card, retry_seconds=0.01)
        self.coordinator.start()
        self.wait_ready()

    def tearDown(self):
        self.coordinator.close()

    def wait_ready(self):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            with self.coordinator._lock:
                if self.coordinator._ready and self.coordinator._jobs.unfinished_tasks == 0:
                    return
            time.sleep(0.005)
        self.fail("memory did not become ready")

    def test_session_only_keeps_archive_private_and_saves_new_turns(self):
        self.coordinator.begin("old", "Earlier question")
        self.coordinator.answer("old", "Earlier reply")
        self.coordinator.playback("old", True)
        self.coordinator.close()
        self.coordinator = MemoryCoordinator(self.card, session_only=True)
        self.coordinator.start()
        self.wait_ready()
        self.assertEqual(self.coordinator.begin("new", "Current question"), [])
        self.coordinator.answer("new", "Current reply")
        self.coordinator.playback("new", True)
        self.wait_ready()
        history = self.coordinator.begin("next", "Follow up")
        self.assertEqual([m["text"] for m in history], ["Current question", "Current reply"])
        self.assertEqual(len(self.coordinator.store.memory.messages), 4)

    def test_only_played_turns_enter_context(self):
        self.assertEqual(self.coordinator.begin("one", "Remember blue"), [])
        self.assertFalse(self.coordinator.answer("one", "I'll remember blue."))
        self.assertTrue(self.coordinator.playback("one", True))
        self.assertFalse(self.coordinator.playback("one", True))
        self.wait_ready()
        history = self.coordinator.begin("two", "What color?")
        self.assertEqual(history[0]["text"], "Remember blue")
        self.coordinator.answer("two", "Blue.")
        self.assertTrue(self.coordinator.playback("two", False))
        self.wait_ready()
        self.assertEqual(self.coordinator.store.memory.messages[-1]["text"], "[Reply interrupted.]")

    def test_warning_repeats_until_played_and_then_resets(self):
        store = self.coordinator.store
        # Fill through the same event/commit path used by the worker.
        while not store.memory.warning_due:
            store.commit(store.memory.turn("q" * 1024, "a" * 1024))
        self.coordinator._preview = store.memory.copy()
        old_head = store.memory.head
        self.coordinator.begin_warning("warning-one")
        self.coordinator.playback("warning-one", False)
        self.assertEqual(store.memory.head, old_head)
        self.assertTrue(store.memory.warning_due)
        self.coordinator.begin_warning("warning-two")
        self.card.lose_ack = True
        self.coordinator.playback("warning-two", True)
        self.wait_ready()
        self.assertFalse(store.memory.warning_due)
        self.assertEqual(store.memory.messages, [])
        self.assertIn(old_head, self.card.records)

    def test_next_turn_can_start_while_previous_save_is_in_progress(self):
        entered = threading.Event()
        release = threading.Event()
        original_put = self.card.put

        def slow_put(record_id, payload):
            entered.set()
            if not release.wait(2):
                raise IOError("test timed out")
            original_put(record_id, payload)

        self.card.put = slow_put
        try:
            self.coordinator.begin("first", "Remember blue")
            self.coordinator.answer("first", "I'll remember blue.")
            self.coordinator.playback("first", True)
            self.assertTrue(entered.wait(1))
            history = self.coordinator.begin("second", "What color?")
            self.assertEqual(history[0]["text"], "Remember blue")
            self.coordinator.answer("second", "Blue.")
            self.coordinator.playback("second", True)
        finally:
            release.set()
        self.wait_ready()
        restored = SDConversationStore(self.card).load()
        self.assertEqual(len(restored.messages), 4)
        self.assertEqual(restored.messages[-1]["text"], "Blue.")

    def test_graceful_shutdown_waits_for_the_card_commit(self):
        entered = threading.Event()
        release = threading.Event()
        closed = threading.Event()
        original_put = self.card.put

        def slow_put(record_id, payload):
            entered.set()
            if not release.wait(2):
                raise IOError("test timed out")
            original_put(record_id, payload)

        self.card.put = slow_put
        self.coordinator.begin("first", "Remember blue")
        self.coordinator.answer("first", "Okay.")
        self.coordinator.playback("first", True)
        self.assertTrue(entered.wait(1))
        worker = threading.Thread(target=lambda: (self.coordinator.close(timeout=1), closed.set()))
        worker.start()
        self.assertFalse(closed.wait(0.05))
        release.set()
        worker.join(2)
        self.assertTrue(closed.is_set())
        restored = SDConversationStore(self.card).load()
        self.assertEqual(restored.messages[0]["text"], "Remember blue")


if __name__ == "__main__":
    unittest.main()
