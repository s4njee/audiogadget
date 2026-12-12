"""Talk to the device like an old friend, across many recordings and days.

Two kinds of memory:

  short term  the last MAX_TURNS exchanges, sent with every message (as before)
  long term   a small notes file about you (.friend_memory.md), rewritten by the
              model every few exchanges and after a pause, and sent with every
              message. It is what lets "how did the interview go?" work a week later.

The personality lives in friend.md at the repo root: plain text, edit freely.
Notes stay on this machine (git-ignored). "Forget everything" wipes them, with
one backup kept as .friend_memory.md.bak.
"""

from __future__ import annotations

import os
import re
import sys
import threading
import time

from answerer import REPO_ROOT, OpenCodeGoAnswerer

PERSONA_FILE = os.path.join(REPO_ROOT, "friend.md")
PERSONA_FILES = {
    "friend": PERSONA_FILE,
    "girlfriend": os.path.join(REPO_ROOT, "girlfriend.md"),
}
MEMORY_FILE = os.path.join(REPO_ROOT, ".friend_memory.md")
FRIEND_HISTORY_FILE = os.path.join(REPO_ROOT, ".friend_history.json")
UPDATE_EVERY = 4          # exchanges between notes updates
PAUSE_SECONDS = 30 * 60   # a gap this long ends a "conversation"
MEMORY_WORDS = 250

SPEECH_RULES = (
    "You are speaking out loud. Reply in plain spoken English, usually one to three "
    "short sentences. Never use markdown, lists, emoji, URLs or stage directions."
)

MEMORY_INSTRUCTIONS = (
    "You keep the private memory notes of a voice companion who knows the user well "
    "(an old friend or partner). Update the notes using the new conversation below. Keep anything "
    "lasting or worth following up on: their name and how they like to be addressed, "
    "people in their life and who they are, work and projects, plans and dates, "
    "preferences, ongoing situations, how they have been feeling, running jokes, and "
    "open threads to ask about next time. Drop small talk, and remove or update "
    "anything the conversation shows is outdated. Never invent facts. Write at most "
    f"{MEMORY_WORDS} words as short lines starting with '- '. Output only the notes."
)

_FORGET = re.compile(
    r"^\W*(?:(?:please|okay|ok|hey|sarah)\W+)*"
    r"(?:forget (?:everything|all of (?:it|that)|me)|wipe your memory|erase your memory)\b",
    re.I,
)


def is_forget_request(transcript: str) -> bool:
    return bool(_FORGET.match(transcript or ""))


def _ago(seconds: float) -> str:
    minutes = seconds / 60
    if minutes < 90:
        return f"about {max(1, round(minutes))} minutes ago"
    hours = minutes / 60
    if hours < 36:
        return f"about {round(hours)} hours ago"
    days = hours / 24
    if days < 14:
        return f"{round(days)} days ago"
    return f"about {round(days / 7)} weeks ago"


class FriendAnswerer(OpenCodeGoAnswerer):
    name = "opencode-go friend"
    max_turns = 16

    def __init__(self, *args, persona_file: str = PERSONA_FILE,
                 memory_file: str = MEMORY_FILE, **kwargs) -> None:
        kwargs.setdefault("history_file", FRIEND_HISTORY_FILE)
        super().__init__(*args, **kwargs)
        self.persona_file = persona_file
        self.memory_file = memory_file
        self._notes_lock = threading.Lock()
        self._updating = threading.Lock()
        self.last_gap = None
        # Exchanges from an earlier run that never made it into the notes.
        if self.meta.get("since_memory") and self._seconds_since_last() > PAUSE_SECONDS:
            self.update_memory_async()

    # ---- prompt --------------------------------------------------------------
    def persona(self) -> str:
        try:
            with open(self.persona_file, encoding="utf-8") as fh:
                return fh.read().strip()  # re-read each time: edits apply immediately
        except OSError:
            return "You are the user's warm, curious old friend, talking out loud."

    def notes(self) -> str:
        with self._notes_lock:
            try:
                with open(self.memory_file, encoding="utf-8") as fh:
                    return fh.read().strip()
            except OSError:
                return ""

    def _seconds_since_last(self) -> float:
        last = self.meta.get("last_at")
        return time.time() - last if last else float("inf")

    def system_prompt(self) -> str:
        now = time.localtime()
        parts = [self.persona(), SPEECH_RULES,
                 time.strftime("It is %A, %d %B %Y, %H:%M local time.", now)]
        gap = self._seconds_since_last()
        self.last_gap = gap
        if gap == float("inf"):
            parts.append("This is the first time you have talked through this device.")
        elif gap > PAUSE_SECONDS:
            parts.append(f"You last talked {_ago(gap)}; this is a new conversation, "
                         "and the recent messages below are from last time.")
        notes = self.notes()
        if notes:
            parts.append("What you remember about them (your private notes, don't read "
                         "them out):\n" + notes)
        else:
            parts.append("You have no notes about them yet. If you don't know their "
                         "name, find it out naturally at some point.")
        return "\n\n".join(parts)

    # ---- long-term memory ----------------------------------------------------
    def ask(self, question: str) -> str:
        # A long pause means the previous conversation is over: fold it into the
        # notes in the background before it scrolls out of the recent history.
        if self.meta.get("since_memory") and self._seconds_since_last() > PAUSE_SECONDS:
            self.update_memory_async()
        return super().ask(question)

    def after_answer(self) -> None:
        self.meta["last_at"] = time.time()
        self.meta["since_memory"] = int(self.meta.get("since_memory", 0)) + 1
        if self.meta["since_memory"] >= UPDATE_EVERY:
            self.update_memory_async()

    def update_memory_async(self) -> None:
        threading.Thread(target=self.update_memory, name="friend-memory",
                         daemon=True).start()

    def update_memory(self) -> bool:
        """Fold the exchanges since the last update into the notes file."""
        if not self._updating.acquire(blocking=False):
            return False  # one update at a time; the next trigger catches up
        try:
            pending = int(self.meta.get("since_memory", 0))
            if not pending:
                return False
            recent = self.history[-2 * pending:]
            transcript = "\n".join(
                f"{'Them' if m['role'] == 'user' else 'You'}: {m['content']}" for m in recent)
            current = self.notes() or "(no notes yet)"
            prompt = (f"Current notes:\n{current}\n\nNew conversation "
                      f"({time.strftime('%d %B %Y')}):\n{transcript}")
            raw, _ = self.complete(MEMORY_INSTRUCTIONS,
                                   [{"role": "user", "content": prompt}], max_tokens=1500)
            notes = raw.strip()
            if not notes:
                return False
            with self._notes_lock:
                tmp = self.memory_file + ".tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    fh.write(notes + "\n")
                os.replace(tmp, self.memory_file)
            # Only count what was folded in; a message that arrived meanwhile stays pending.
            self.meta["since_memory"] = max(0, int(self.meta.get("since_memory", 0)) - pending)
            self._save()
            print(f"  friend memory updated ({len(notes.split())} words, {pending} exchange(s))")
            return True
        except Exception as exc:  # never break the conversation over notes
            sys.stderr.write(f"  friend memory update failed: {type(exc).__name__}: {exc}\n")
            return False
        finally:
            self._updating.release()

    def forget(self) -> None:
        """Wipe notes and recent history; keep one backup of the notes."""
        with self._notes_lock:
            if os.path.exists(self.memory_file):
                os.replace(self.memory_file, self.memory_file + ".bak")
        self.reset()
