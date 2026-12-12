"""Say "wiki <topic>" and hear a ~30 s encyclopedia-style summary, written by OpenAI.

Flow:  transcript -> is_wiki_request() -> WikiWriter.stream() -> paragraphs
       -> spoken one by one while the rest is still being written.

The text is streamed from the OpenAI Responses API so speech starts after the
first paragraph rather than after the whole answer.
Web search is on by default so facts are current and sourced; citations go into
the saved Markdown copy in essays/, never into speech.

Key lookup order: $OPENAI_API_KEY, then OPENAI_API_KEY=... in the repo's .env.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from typing import Callable, Iterator

from answerer import REPO_ROOT, AnswerError, load_api_key, speakable

API_BASE = "https://api.openai.com/v1"
DEFAULT_WORDS = 90  # Piper speaks ~193 wpm, so ~30 s spoken
DEFAULT_EFFORT = "low"
ESSAY_DIR = os.path.join(REPO_ROOT, "essays")

# Whisper hears "wiki" in several ways. Only a *leading* trigger counts, so
# "what is wikipedia?" stays a quick question.
_TRIGGER = re.compile(
    r"^\W*(?:(?:hey|ok|okay|so|a|uh|um)\W+)?"
    r"(?:wiki(?:pedia)?|wikki|wicky|wikey|weeky|weekie|vicky|wiki's)\b"
    r"(?:\W+(?:article|entry|page|essay))?"
    r"(?:\W+(?:on|about|for|of))?\W*",
    re.I,
)

INSTRUCTIONS = (
    "You write the opening summary of a Wikipedia-quality encyclopedia article. "
    "It will be read aloud and must take about thirty seconds, so write about "
    "{words} words and never more than {max_words}. Use one or two paragraphs of "
    "plain prose in a neutral, factual, encyclopedic tone: first define the subject, "
    "then give the most important facts, such as origin, key figures or dates, how "
    "it works, and why it matters. Use precise, well-established names, dates and "
    "figures; say briefly when something is uncertain or disputed. No headings, "
    "bullet points, lists, tables, bold, italics, emoji or code. Do not refer to "
    "yourself or the reader. Spell out symbols and unusual abbreviations so they "
    "read well aloud."
)


def is_wiki_request(transcript: str) -> str | None:
    """Return the topic if the transcript starts with the wiki trigger, else None.

    Returns "" when the trigger was said with no topic after it.
    """
    m = _TRIGGER.match(transcript or "")
    if not m:
        return None
    topic = transcript[m.end():].strip().rstrip("?.!").strip()
    return topic


def pick_model(ids: list[str]) -> str:
    """Newest flagship 'gpt-N' or 'gpt-N.M' (no -mini/-nano/-pro/dated suffix)."""
    flagship = []
    for mid in ids:
        m = re.fullmatch(r"gpt-(\d+)(?:\.(\d+))?", mid)
        if m:
            flagship.append(((int(m.group(1)), int(m.group(2) or 0)), mid))
    if not flagship:
        raise RuntimeError("no gpt-N model on this key; pass --wiki-model")
    return max(flagship)[1]


_CITE = re.compile(r"\s*\(\[[^\]]*\]\([^)]*\)\)")  # " ([site](url))" inline citations


def spoken_block(block: str) -> str:
    """One Markdown block -> what the speaker should say."""
    block = _CITE.sub("", block)
    heading = re.match(r"^\s{0,3}#{1,6}\s*(.+?)\s*#*\s*$", block)
    if heading and "\n" not in block.strip():
        title = heading.group(1).strip().rstrip(".:")
        return f"{title}." if title else ""
    return speakable(block, max_chars=None)


def trim_to_words(text: str, budget: int) -> tuple[str, int]:
    """Keep whole sentences while they fit in `budget` words.

    Returns the text to speak and the words used. A first sentence longer than
    the budget is still spoken whole, so the answer is never empty.
    """
    sentences = re.split(r"(?<=[.!?])\s+", text.strip())
    kept, used = [], 0
    for sentence in sentences:
        n = len(sentence.split())
        if kept and used + n > budget:
            break
        kept.append(sentence)
        used += n
    return " ".join(kept), used


class WikiWriter:
    name = "openai"

    def __init__(
        self,
        model: str | None = None,
        api_key: str | None = None,
        words: int = DEFAULT_WORDS,
        effort: str | None = DEFAULT_EFFORT,
        search: bool = True,
        base_url: str = API_BASE,
        read_timeout: float = 90.0,
    ) -> None:
        self.api_key = api_key or load_api_key(name="OPENAI_API_KEY")
        self.base_url = base_url.rstrip("/")
        self.words = words
        self.effort = effort or None
        self.search = search
        self.read_timeout = read_timeout
        self.model = model or os.environ.get("OPENAI_WIKI_MODEL") or pick_model(self._list_models())

    # ---- HTTP ----------------------------------------------------------------
    def _request(self, path: str, body: dict | None = None, timeout: float = 20.0):
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=json.dumps(body).encode() if body is not None else None,
            method="POST" if body is not None else "GET",
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                "User-Agent": "audiogadget/0.3",
            },
        )
        try:
            return urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:500]
            msg = f"OpenAI HTTP {exc.code}: {detail}"
            if exc.code in (401, 403):
                raise AnswerError(msg, "The OpenAI key was rejected.") from exc
            if exc.code == 429:
                raise AnswerError(msg, "OpenAI is rate limiting or out of credit.") from exc
            raise AnswerError(msg, "OpenAI returned an error.") from exc
        except OSError as exc:
            raise AnswerError(f"could not reach OpenAI: {getattr(exc, 'reason', exc)}",
                              "I could not reach OpenAI.") from exc

    def _list_models(self) -> list[str]:
        with self._request("/models") as resp:
            return [m["id"] for m in json.load(resp)["data"]]

    def _open_stream(self, topic: str):
        body = {
            "model": self.model,
            "instructions": INSTRUCTIONS.format(words=self.words,
                                                max_words=int(self.words * 1.2)),
            "input": f"Write the encyclopedia summary for: {topic}",
            "stream": True,
            # Room for reasoning + search; the answer itself is short.
            "max_output_tokens": max(2000, self.words * 8),
        }
        if self.effort:
            body["reasoning"] = {"effort": self.effort}
        if self.search:
            body["tools"] = [{"type": "web_search"}]
        # Drop an option the chosen model rejects (e.g. reasoning on a
        # non-reasoning model) rather than failing the whole essay.
        for _ in range(3):
            try:
                return self._request("/responses", body, timeout=self.read_timeout)
            except AnswerError as exc:
                text = str(exc)
                if "HTTP 400" not in text:
                    raise
                if "reasoning" in body and "reasoning" in text:
                    body.pop("reasoning")
                elif "tools" in body and ("web_search" in text or "tools" in text):
                    body.pop("tools")
                else:
                    raise
        return self._request("/responses", body, timeout=self.read_timeout)

    # ---- streaming -----------------------------------------------------------
    def stream(self, topic: str, should_stop: Callable[[], bool] = lambda: False
               ) -> Iterator[str]:
        """Yield the essay one Markdown block (heading or paragraph) at a time.

        After the generator finishes, self.last holds the full text, citations
        and timing for the saved copy.
        """
        self.last = {"topic": topic, "model": self.model, "text": "",
                     "citations": [], "status": "started"}
        started = time.monotonic()
        buf = ""
        resp = self._open_stream(topic)
        try:
            for raw in resp:
                if should_stop():
                    self.last["status"] = "interrupted"
                    return
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if not payload or payload == "[DONE]":
                    continue
                try:
                    event = json.loads(payload)
                except ValueError:
                    continue
                kind = event.get("type", "")
                if kind == "response.output_text.delta":
                    if "first_text_s" not in self.last:
                        self.last["first_text_s"] = round(time.monotonic() - started, 2)
                    delta = event.get("delta", "")
                    self.last["text"] += delta
                    buf += delta
                    while "\n\n" in buf:
                        block, buf = buf.split("\n\n", 1)
                        if block.strip():
                            yield block.strip()
                elif kind == "response.output_text.annotation.added":
                    ann = event.get("annotation") or {}
                    if ann.get("url"):
                        self.last["citations"].append((ann.get("title") or ann["url"], ann["url"]))
                elif kind in ("response.failed", "error"):
                    err = event.get("response", {}).get("error") or event.get("error") or event
                    raise AnswerError(f"OpenAI stream error: {json.dumps(err)[:300]}",
                                      "OpenAI stopped writing the article.")
                elif kind in ("response.completed", "response.incomplete"):
                    self.last["status"] = kind.split(".", 1)[1]
                    usage = (event.get("response") or {}).get("usage") or {}
                    self.last["usage"] = usage
        finally:
            resp.close()
            self.last["seconds"] = round(time.monotonic() - started, 2)
        if buf.strip():
            yield buf.strip()

    # ---- saved copy ----------------------------------------------------------
    def save(self, directory: str = ESSAY_DIR) -> str | None:
        info = getattr(self, "last", None)
        if not info or not info["text"].strip():
            return None
        os.makedirs(directory, exist_ok=True)
        slug = re.sub(r"[^a-z0-9]+", "-", info["topic"].lower()).strip("-")[:60] or "essay"
        path = os.path.join(directory, time.strftime("%Y%m%d-%H%M%S-") + slug + ".md")
        seen, refs = set(), []
        for title, url in info["citations"]:
            if url not in seen:
                seen.add(url)
                refs.append(f"- [{title}]({url})")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(f"# {info['topic'][:1].upper()}{info['topic'][1:]}\n\n")
            fh.write(info["text"].strip() + "\n")
            if refs:
                fh.write("\n## References\n\n" + "\n".join(refs) + "\n")
            fh.write(f"\n<!-- {info['model']}, {info['status']}, {info.get('seconds')} s -->\n")
        return path
