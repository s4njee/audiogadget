"""Hourly digest: at the top of every hour, read out the most-engaged posts
that @Kalshi and @Polymarket made in the past hour.

"Top" = likes + 2*reposts + 2*quotes + replies, from the X API's
public_metrics. Ranking is per account (default two each), because Polymarket
has far more followers and would otherwise take every slot.

Needs X_BEARER_TOKEN (env or .env) on an X API plan with read access. Uses
XFeed's request helper, so rate-limit headers are honoured the same way.
"""

from __future__ import annotations

import html
import re
import sys
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from feed import XFeed, _clean_tweet

DEFAULT_USERS = ("Kalshi", "Polymarket")
DEFAULT_PER_ACCOUNT = 2
MAX_WORDS_PER_POST = 55   # ~20 s spoken; long-form posts are cut at a sentence
LATE_LIMIT_S = 300        # woke up >5 min after the hour (laptop slept): skip it


@dataclass
class Post:
    user: str
    id: str
    text: str
    score: int
    created_at: str


def engagement(metrics: dict) -> int:
    m = metrics or {}
    return (int(m.get("like_count", 0)) + 2 * int(m.get("retweet_count", 0))
            + 2 * int(m.get("quote_count", 0)) + int(m.get("reply_count", 0)))


_CASHTAG = re.compile(r"\$([A-Za-z][A-Za-z0-9]{0,9})\b")
_HASHTAG = re.compile(r"#(\w+)")
_URL = re.compile(r"https?://\S+")
_TRAILING_MENTIONS = re.compile(r"(\s@\w+)+\s*$")
_SENT = re.compile(r"(?<=[.!?])\s+")


def speakable_post(text: str, max_words: int = MAX_WORDS_PER_POST) -> str:
    """Tweet text -> something a TTS voice can read without spelling junk."""
    text = html.unescape(text)                     # X returns &amp; &gt; …
    text = re.sub(r"\s*\n+\s*", " . ", text)       # line breaks are pauses
    text = _clean_tweet(text)                      # t.co links, leading @handles
    text = _URL.sub("", text)
    text = _TRAILING_MENTIONS.sub("", text)
    text = _CASHTAG.sub(r"\1", text)
    text = _HASHTAG.sub(r"\1", text)
    text = text.replace("@", "")
    # Emoji, flags, arrows-as-pictographs, variation selectors, zero-width joiners.
    text = "".join(
        ch for ch in text
        if unicodedata.category(ch) not in ("So", "Sk", "Cf", "Cs", "Co")
        and not 0xFE00 <= ord(ch) <= 0xFE0F
    )
    text = re.sub(r"\s+([.,!?:;])", r"\1", text)
    text = re.sub(r"([.!?:;,])(\s*\.)+", r"\1", text)
    text = " ".join(text.split()).strip(" .-:|")
    words = text.split()
    if len(words) > max_words:
        kept = ""
        for sentence in _SENT.split(text):
            candidate = f"{kept} {sentence}".strip()
            if len(candidate.split()) > max_words:
                break
            kept = candidate
        text = kept or " ".join(words[:max_words])
    if text and text[-1] not in ".!?":
        text += "."
    return text


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class HourlyDigest:
    def __init__(self, users=DEFAULT_USERS, bearer_token: str | None = None,
                 per_account: int = DEFAULT_PER_ACCOUNT, db_path: str = "markets.sqlite3",
                 feed: XFeed | None = None) -> None:
        self.users = [u.lstrip("@") for u in users]
        self.per_account = per_account
        self.feed = feed or XFeed(self.users, bearer_token=bearer_token, db_path=db_path)

    def top_posts(self, since: datetime, until: datetime | None = None) -> list[Post]:
        """Most-engaged original posts per account in [since, until)."""
        out: list[Post] = []
        for user in self.users:
            try:
                uid = self.feed._user_id(user)
                params = {
                    "start_time": _iso(since),
                    "max_results": "100",
                    "exclude": "retweets,replies",
                    "tweet.fields": "created_at,public_metrics,note_tweet",
                }
                if until is not None:
                    params["end_time"] = _iso(until)
                data = self.feed._get(f"/users/{uid}/tweets", params).get("data") or []
            except Exception as exc:  # one account failing must not silence the other
                print(f"  digest: {user} failed: {type(exc).__name__}: {exc}", file=sys.stderr)
                continue
            posts = []
            for t in data:
                raw = (t.get("note_tweet") or {}).get("text") or t.get("text", "")
                text = speakable_post(raw)
                if len(text) < 12:   # just a link or an emoji
                    continue
                posts.append(Post(user, t["id"], text, engagement(t.get("public_metrics")),
                                  t.get("created_at", "")))
            posts.sort(key=lambda p: p.score, reverse=True)
            out.extend(posts[: self.per_account])
        out.sort(key=lambda p: p.score, reverse=True)
        return out

    def script(self, posts: list[Post], at: datetime) -> list[str]:
        """Spoken lines: a one-line intro, then one line per post."""
        if not posts:
            return []
        hour = at.strftime("%I %p").lstrip("0")
        names = " and ".join(sorted({p.user for p in posts}))
        lines = [f"It's {hour}. Top posts from {names} this past hour."]
        lines += [f"{p.user}: {p.text}" for p in posts]
        return lines

    def close(self) -> None:
        self.feed.close()


def next_hour(now: datetime) -> datetime:
    return now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)


def run_hourly(digest: HourlyDigest, say, *, now_now: bool = False,
               clock=datetime.now, sleep=time.sleep, max_runs: int | None = None) -> None:
    """Every local hour on the hour: fetch the past hour's top posts and say them.

    Sleeps in short steps and compares wall-clock time, so a Mac that slept
    through the hour skips it instead of reading stale posts on wake.
    """
    runs = 0
    due = clock() if now_now else next_hour(clock())
    while max_runs is None or runs < max_runs:
        if not now_now or runs:
            print(f"  digest: next at {due:%H:%M}")
            while clock() < due:
                sleep(min(30.0, max(0.5, (due - clock()).total_seconds())))
        late = (clock() - due).total_seconds()
        if late > LATE_LIMIT_S:
            print(f"  digest: skipped {due:%H:%M} (woke {late / 60:.0f} min late)")
        else:
            posts = digest.top_posts(due - timedelta(hours=1))
            lines = digest.script(posts, due)
            if not lines:
                print(f"  digest {due:%H:%M}: no posts in the past hour; staying quiet")
            for line in lines:
                print(f"  digest {due:%H:%M}: {line}")
                say(line)
        runs += 1
        due = next_hour(max(clock(), due))
