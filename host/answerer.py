"""Ask an OpenCode Go model a question and turn the reply into something worth hearing.

Two jobs, deliberately separate:

  ask()        call the OpenCode Go API, with a prompt that asks for spoken English
  speakable()  strip anything that reads badly aloud, whatever the model did

The second must not trust the first: models ignore formatting instructions
regularly, and "asterisk asterisk important asterisk asterisk" is the giveaway.

The model is called directly over HTTPS with an OpenCode Go API key, not through
`opencode run`: that CLI is a coding agent with shell and file tools running in
this repo, which is not something a spoken question should be able to reach.

Key lookup order: $OPENCODE_API_KEY, then OPENCODE_API_KEY=... in the repo's
.env (git-ignored). The key stays on the host; the board never sees it.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
import uuid

DEFAULT_MODEL = "deepseek-v4.1-flash"
DEFAULT_TIMEOUT = 20.0
DEFAULT_MAX_TOKENS = 1024  # reasoning tokens count too; the answer itself is capped by speakable()
DEFAULT_EFFORT = "low"
HISTORY_FILE = ".ask_history.json"
MAX_TURNS = 10  # question/answer pairs kept as context for follow-ups

# From https://opencode.ai/inference/go/v1/models: each model lists its native API.
OPENAI_BASE = "https://opencode.ai/inference/go/openai/v1"
ANTHROPIC_BASE = "https://opencode.ai/inference/go/anthropic/v1"
ANTHROPIC_MODELS = ("claude-", "qwen3.8-flash")  # models whose recommended API is /messages

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

INSTRUCTIONS = (
    "You are answering out loud through a small speaker. "
    "Reply in at most two short sentences of plain spoken English. "
    "No markdown, no lists, no code, no URLs, no emoji, no citations. "
    "If you are unsure, say so briefly rather than guessing."
)


class AnswerError(RuntimeError):
    """A failure with a short sentence that is safe to say out loud."""

    def __init__(self, message: str, spoken: str) -> None:
        super().__init__(message)
        self.spoken = spoken


def load_api_key(env_file: str | None = None, name: str = "OPENCODE_API_KEY") -> str:
    key = os.environ.get(name, "").strip()
    if key:
        return key
    path = env_file or os.path.join(REPO_ROOT, ".env")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                var, sep, value = line.strip().partition("=")
                if sep and var.strip().removeprefix("export ").strip() == name:
                    return value.strip().strip("'\"")
    raise FileNotFoundError(f"no API key: set {name} or add {name}=... to {path}")


_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_FENCE = re.compile(r"```.*?```", re.S)
_INLINE_CODE = re.compile(r"`([^`]*)`")
_URL = re.compile(r"https?://\S+|www\.\S+")
_MD_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s*", re.M)
_BULLET = re.compile(r"^\s{0,3}(?:[-*+]|\d+[.)])\s+", re.M)
_TABLE = re.compile(r"^\s*\|.*\|\s*$", re.M)
_EMPH = re.compile(r"(\*{1,3}|_{1,3}|~~)(\S(?:.*?\S)?)\1")
_HTML = re.compile(r"<[^>]+>")
_THINK = re.compile(r"<think>.*?</think>", re.S)
_WS = re.compile(r"[ \t]+")
_BLANK = re.compile(r"\n{2,}")


def speakable(text: str, max_chars: int | None = 400) -> str:
    """Make model output safe to read aloud."""
    text = _THINK.sub(" ", text)
    text = _ANSI.sub("", text)
    text = _FENCE.sub(" ", text)
    text = _INLINE_CODE.sub(r"\1", text)
    text = _MD_LINK.sub(r"\1", text)
    text = _URL.sub("", text)
    text = _HTML.sub(" ", text)
    text = _TABLE.sub(" ", text)
    text = _HEADING.sub("", text)
    text = _BULLET.sub("", text)
    text = _EMPH.sub(r"\2", text)
    text = text.replace("&amp;", "and").replace("&", " and ")
    text = _BLANK.sub("\n", text)
    text = _WS.sub(" ", text)
    text = "\n".join(line.strip() for line in text.splitlines())
    text = " ".join(text.split())

    if max_chars and len(text) > max_chars:
        cut = text.rfind(". ", 0, max_chars)
        text = text[: cut + 1] if cut > 40 else text[:max_chars].rsplit(" ", 1)[0] + "."
    return text.strip()


class OpenCodeGoAnswerer:
    """Chat with an OpenCode Go model, keeping recent turns for follow-ups."""

    name = "opencode-go"

    def __init__(
        self,
        model: str = DEFAULT_MODEL,
        api_key: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        effort: str | None = DEFAULT_EFFORT,
        history_file: str | None = HISTORY_FILE,
        fresh: bool = False,
        base_url: str | None = None,
    ) -> None:
        # Accept the CLI-style "opencode-go/<id>" too; the API wants the bare id.
        self.model = model.split("/", 1)[1] if model.startswith("opencode-go/") else model
        self.api_key = api_key or load_api_key()
        self.timeout = timeout
        self.max_tokens = max_tokens
        self.effort = effort or None
        self.anthropic = self.model.startswith(ANTHROPIC_MODELS)
        self.base_url = (base_url or (ANTHROPIC_BASE if self.anthropic else OPENAI_BASE)).rstrip("/")
        self.history_file = history_file
        self.meta: dict = {}  # extra state kept with the history (friend mode uses it)
        self.session, self.history = self._load(fresh)
        self.last_cost = None

    # ---- conversation memory ---------------------------------------------
    @property
    def turns(self) -> int:
        return len(self.history) // 2

    def _load(self, fresh: bool):
        if not fresh and self.history_file and os.path.exists(self.history_file):
            try:
                with open(self.history_file, encoding="utf-8") as fh:
                    data = json.load(fh)
                self.meta = dict(data.get("meta") or {})
                return data["session"], list(data["messages"])
            except (OSError, ValueError, KeyError):
                pass
        session = "ses_" + uuid.uuid4().hex
        self.session, self.history = session, []
        self._save()
        return session, []

    def _save(self) -> None:
        if not self.history_file:
            return
        # Per-thread temp name: friend mode also saves from a background thread.
        tmp = f"{self.history_file}.{threading.get_ident()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"session": self.session, "model": self.model,
                       "messages": self.history, "meta": self.meta}, fh, indent=1)
        os.replace(tmp, self.history_file)

    def reset(self) -> None:
        self.session, self.history, self.meta = "ses_" + uuid.uuid4().hex, [], {}
        self._save()

    # ---- the call ----------------------------------------------------------
    def system_prompt(self) -> str:
        """Instructions sent with every question; friend mode overrides this."""
        return INSTRUCTIONS

    def complete(self, system: str, messages: list, max_tokens: int | None = None) -> tuple:
        """One model call. Returns (raw text, response JSON)."""
        max_tokens = max_tokens or self.max_tokens
        if self.anthropic:
            url = f"{self.base_url}/messages"
            body = {"model": self.model, "system": system,
                    "messages": messages, "max_tokens": max_tokens}
        else:
            url = f"{self.base_url}/chat/completions"
            body = {"model": self.model, "max_tokens": max_tokens,
                    "messages": [{"role": "system", "content": system}] + messages}
            if self.effort:
                body["reasoning_effort"] = self.effort
        data = self._post(url, body)
        return self._extract_text(data), data

    def ask(self, question: str) -> str:
        messages = self.history + [{"role": "user", "content": question}]
        raw, data = self.complete(self.system_prompt(), messages)
        answer = speakable(raw)
        if not answer:
            raise AnswerError(f"model returned no answer text: {json.dumps(data)[:300]}",
                              "The model gave an empty answer.")

        # Go reports what each request drew from the allowance in usage.opencode.
        billing = (data.get("usage") or {}).get("opencode") or data.get("opencode") or {}
        self.last_cost = billing.get("allowance")
        self.history = (messages + [{"role": "assistant", "content": answer}])[-2 * self.max_turns:]
        self.after_answer()
        self._save()
        return answer

    max_turns = MAX_TURNS

    def after_answer(self) -> None:
        """Hook run after each answer, before the history is saved."""

    def _post(self, url: str, body: dict) -> dict:
        """Run the request with an overall deadline.

        urllib's timeout only bounds each socket read, so a server that trickles
        bytes can take far longer (seen: 28.8 s with a 20 s timeout). A late
        reply is abandoned on its daemon thread and never enters history.
        """
        result: dict = {}

        def run() -> None:
            try:
                result["data"] = self._post_once(url, body)
            except BaseException as exc:  # re-raised on the caller's thread
                result["error"] = exc

        worker = threading.Thread(target=run, name="opencode-go", daemon=True)
        worker.start()
        worker.join(self.timeout)
        if worker.is_alive():
            raise AnswerError(f"model did not answer within {self.timeout:.0f}s",
                              "The model took too long to answer.")
        if "error" in result:
            raise result["error"]
        return result["data"]

    def _post_once(self, url: str, body: dict) -> dict:
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode(),
            method="POST",
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                "User-Agent": "audiogadget/0.2",
                "x-opencode-session": self.session,
            },
        )
        if self.anthropic:
            req.add_header("x-api-key", self.api_key)
            req.add_header("anthropic-version", "2023-06-01")
        started = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            msg = f"OpenCode Go HTTP {exc.code}: {detail}"
            if exc.code in (401, 403):
                raise AnswerError(msg, "The OpenCode key was rejected.") from exc
            if exc.code == 429:
                raise AnswerError(msg, "The OpenCode usage limit has been reached.") from exc
            raise AnswerError(msg, "The model returned an error.") from exc
        except (TimeoutError, OSError) as exc:
            # urllib wraps timeouts and DNS/connection failures as URLError (an OSError).
            reason = getattr(exc, "reason", exc)
            if isinstance(reason, TimeoutError) or "timed out" in str(reason):
                raise AnswerError(
                    f"model did not answer within {self.timeout:.0f}s",
                    "The model took too long to answer.",
                ) from exc
            raise AnswerError(f"could not reach OpenCode Go: {reason}",
                              "I could not reach the model.") from exc
        except ValueError as exc:
            raise AnswerError(f"bad JSON from OpenCode Go after "
                              f"{time.monotonic() - started:.1f}s: {exc}",
                              "The model returned an error.") from exc

    def _extract_text(self, data: dict) -> str:
        if self.anthropic:
            return "".join(b.get("text", "") for b in data.get("content", [])
                           if b.get("type") == "text")
        choices = data.get("choices") or [{}]
        return (choices[0].get("message") or {}).get("content") or ""
