"""Market news feed: Kalshi + Polymarket public APIs -> sentences.

Neither exchange publishes a news feed; they publish market data. So "news" is
derived from three signals, in descending order of how much it matters:

  resolved  a market settled. Rare, high value, unambiguous.
  move      a tracked market's probability shifted past --move-cents.
  new       a market that did not exist at the last poll.

Everything is free and needs no API key. Poll gently (60 s) out of politeness.

Kalshi's /markets list is full of zero-volume combination products
(KXMVECROSSCATEGORY…, titles like "yes California Baptist,yes Fresno St.,…"),
so those are filtered by ticker prefix and by requiring real volume.

Standard library only, on purpose: this is the part most likely to be replaced.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass

PM_GAMMA = "https://gamma-api.polymarket.com"
KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
UA = {"User-Agent": "audiogadget/0.1"}

# Kalshi combination products carry no meaning for a listener.
KALSHI_JUNK = ("KXMVECROSS", "KXMVECROSSCATEGORY")


@dataclass
class Item:
    source: str  # "polymarket" | "kalshi"
    kind: str    # "new" | "move" | "resolved"
    key: str
    text: str
    score: float = 0.0  # for ordering; higher first


def _get(url: str, params: dict | None = None, timeout: float = 20.0):
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def _cents(p: float) -> int:
    return int(round(p * 100))


def _spoken_question(q: str, limit: int = 130) -> str:
    q = " ".join(q.replace("?", "").split())
    return q if len(q) <= limit else q[: limit - 1].rstrip() + "…"


class MarketFeed:
    def __init__(
        self,
        min_volume: float = 50_000.0,
        move_cents: int = 8,
        max_items: int = 3,
        db_path: str = "markets.sqlite3",
        new_window_s: int = 3600,
    ) -> None:
        self.min_volume = min_volume
        self.move_cents = move_cents
        self.max_items = max_items
        self.new_window_s = new_window_s
        self.db = sqlite3.connect(db_path)
        self.db.execute("CREATE TABLE IF NOT EXISTS seen(k TEXT PRIMARY KEY, ts INTEGER)")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS price(k TEXT PRIMARY KEY, cents REAL, ts INTEGER)"
        )
        self.db.commit()
        self._seeded = self._count("price") > 0

    # ------------------------------------------------------------------ utils
    def _count(self, table: str) -> int:
        return self.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

    def _seen(self, key: str) -> bool:
        try:
            self.db.execute("INSERT INTO seen(k, ts) VALUES(?,?)", (key, int(time.time())))
        except sqlite3.IntegrityError:
            return False
        self.db.commit()
        return True

    def _last_cents(self, key: str) -> float | None:
        row = self.db.execute("SELECT cents FROM price WHERE k=?", (key,)).fetchone()
        return row[0] if row else None

    def _set_cents(self, key: str, cents: float) -> None:
        self.db.execute(
            "INSERT INTO price(k, cents, ts) VALUES(?,?,?) "
            "ON CONFLICT(k) DO UPDATE SET cents=excluded.cents, ts=excluded.ts",
            (key, cents, int(time.time())),
        )
        self.db.commit()

    # ------------------------------------------------------------- polymarket
    def _polymarket(self, out: list[Item]) -> None:
        now = time.time()

        # Track price moves on the busiest open markets.
        recent = _get(
            f"{PM_GAMMA}/markets",
            {
                "limit": "60",
                "order": "volume24hr",
                "ascending": "false",
                "closed": "false",
            },
        )
        for m in recent:
            volume = float(m.get("volume24hr") or 0)
            price = m.get("lastTradePrice")
            if volume < self.min_volume or price in (None, 0, 1):
                continue
            key = f"pm:{m.get('conditionId') or m.get('slug')}"
            cents = float(price) * 100
            prev = self._last_cents(key)
            self._set_cents(key, cents)
            if prev is None or not self._seeded:
                continue
            delta = cents - prev
            if abs(delta) >= self.move_cents:
                direction = "up" if delta > 0 else "down"
                out.append(
                    Item(
                        "polymarket",
                        "move",
                        f"{key}:{int(cents)}",
                        f"Polymarket: {_spoken_question(m['question'])} is now "
                        f"{_cents(price)} cents, {direction} {abs(int(delta))} cents.",
                        score=abs(delta) * volume / 1e5,
                    )
                )

        # Newly created markets.
        fresh = _get(
            f"{PM_GAMMA}/markets",
            {
                "limit": "25",
                "order": "createdAt",
                "ascending": "false",
                "closed": "false",
            },
        )
        for m in fresh:
            created = _iso_epoch(m.get("createdAt"))
            if created is None or now - created > self.new_window_s:
                continue
            key = f"pm:new:{m.get('conditionId') or m.get('slug')}"
            if not self._seen(key):
                continue
            out.append(
                Item(
                    "polymarket",
                    "new",
                    key,
                    f"New on Polymarket: {_spoken_question(m['question'])}.",
                    score=1.0,
                )
            )

        # Settled markets.
        try:
            closed = _get(
                f"{PM_GAMMA}/markets",
                {"limit": "20", "closed": "true", "order": "closedTime", "ascending": "false"},
            )
        except Exception:
            closed = []
        for m in closed:
            # Only announce markets that settled recently: a fresh install must
            # not read out the last 20 results as if they just happened.
            closed_at = _iso_epoch(m.get("closedTime") or m.get("endDate"))
            if closed_at is None or now - closed_at > self.new_window_s:
                continue
            key = f"pm:done:{m.get('conditionId') or m.get('slug')}"
            if not self._seen(key):
                continue
            outcome = _winning_outcome(m)
            if not outcome:
                continue
            out.append(
                Item(
                    "polymarket",
                    "resolved",
                    key,
                    f"Polymarket resolved: {_spoken_question(m['question'])} — {outcome}.",
                    score=5.0,
                )
            )

    # ----------------------------------------------------------------- kalshi
    def _kalshi(self, out: list[Item]) -> None:
        payload = _get(
            f"{KALSHI}/markets",
            {"limit": "1000", "status": "open"},
        )
        for m in payload.get("markets", []):
            ticker = m.get("ticker", "")
            if any(junk in ticker for junk in KALSHI_JUNK):
                continue
            volume = float(m.get("volume_24h_fp") or 0)
            price = _first_price(m, ("last_price_dollars", "yes_bid_dollars", "yes_ask_dollars"))
            if volume < self.min_volume or price is None or price <= 0 or price >= 1:
                continue
            key = f"ks:{ticker}"
            cents = price * 100
            prev = self._last_cents(key)
            self._set_cents(key, cents)
            if prev is None or not self._seeded:
                continue
            delta = cents - prev
            if abs(delta) >= self.move_cents:
                direction = "up" if delta > 0 else "down"
                out.append(
                    Item(
                        "kalshi",
                        "move",
                        f"{key}:{int(cents)}",
                        f"Kalshi: {_spoken_question(_kalshi_title(m))} is now "
                        f"{_cents(price)} cents, {direction} {abs(int(delta))} cents.",
                        score=abs(delta) * volume / 1e5,
                    )
                )

    # ------------------------------------------------------------------- read
    def poll(self) -> list[Item]:
        items: list[Item] = []
        for attempt in ("polymarket", "kalshi"):
            try:
                getattr(self, f"_{attempt}")(items)
            except Exception as exc:  # one bad source must not kill the speaker
                print(f"  {attempt} poll failed: {type(exc).__name__}: {exc}")
        first_poll, self._seeded = self._seeded, True
        if first_poll:
            return []  # seed prices silently; no "everything moved" storm
        items.sort(key=lambda i: i.score, reverse=True)
        return items[: self.max_items]

    def close(self) -> None:
        self.db.close()


# ------------------------------------------------------------------ helpers
def _iso_epoch(value) -> float | None:
    """Parse the several ISO-8601 dialects these APIs emit.

    Polymarket returns '2026-12-10 01:05:18.744258+00' (space separator, bare
    +00) and '...Z'. Python 3.9's fromisoformat accepts neither as-is, so
    normalise before parsing rather than silently returning None and disabling
    every recency filter built on this.
    """
    if not value:
        return None
    from datetime import datetime

    text = str(value).strip().replace(" ", "T")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    elif text[-3:-2] in "+-" and len(text) >= 3 and ":" not in text[-3:]:
        text = text + ":00"
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def _first_price(market: dict, fields) -> float | None:
    for f in fields:
        v = market.get(f)
        if v in (None, ""):
            continue
        try:
            return float(v)
        except (TypeError, ValueError):
            continue
    return None


def _kalshi_title(market: dict) -> str:
    for f in ("yes_sub_title", "title", "subtitle"):
        v = market.get(f)
        if v and len(str(v)) > 3:
            return str(v)
    return market.get("ticker", "unknown market")


def _winning_outcome(market: dict) -> str:
    """Polymarket stores outcomes/prices as JSON strings."""
    try:
        outcomes = json.loads(market.get("outcomes") or "[]")
        prices = json.loads(market.get("outcomePrices") or "[]")
    except (ValueError, TypeError):
        return ""
    best, best_p = None, -1.0
    for name, p in zip(outcomes, prices):
        try:
            p = float(p)
        except (TypeError, ValueError):
            continue
        if p > best_p:
            best, best_p = name, p
    if best is None or best_p < 0.95:
        return ""
    return f"{best} won"


# --------------------------------------------------------------------- X/Twitter
class XFeed:
    """Posts from a small set of X accounts, using app-only (bearer) auth.

    Requires a paid X tier with read access (Basic and above); the free tier is
    write-only. Two accounts at ~5 posts/day is nowhere near the monthly post
    cap, so the binding constraint is the per-window rate limit, which X reports
    in response headers -- so this honours them instead of guessing:

        x-rate-limit-remaining
        x-rate-limit-reset      (unix seconds)

    When remaining hits 0, `retry_after` tells the caller when to poll again, and
    poll() returns nothing rather than hammering the API into a 429.
    """

    API = "https://api.x.com/2"

    def __init__(
        self,
        usernames,
        bearer_token: str | None = None,
        db_path: str = "markets.sqlite3",
        max_results: int = 5,
        strip_retweets: bool = True,
    ) -> None:
        self.usernames = [u.lstrip("@") for u in usernames]
        self.bearer = bearer_token or os.environ.get("X_BEARER_TOKEN", "")
        if not self.bearer:
            raise RuntimeError(
                "no X bearer token: set X_BEARER_TOKEN (Basic tier or above)"
            )
        self.max_results = max_results
        self.strip_retweets = strip_retweets
        self.retry_after = 0.0
        self._ids: dict[str, str] = {}
        self.db = sqlite3.connect(db_path)
        self.db.execute("CREATE TABLE IF NOT EXISTS seen(k TEXT PRIMARY KEY, ts INTEGER)")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS cursor(user TEXT PRIMARY KEY, since_id TEXT)"
        )
        self.db.commit()

    def _get(self, path: str, params: dict) -> dict:
        url = f"{self.API}{path}?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {self.bearer}"})
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                remaining = resp.headers.get("x-rate-limit-remaining")
                reset = resp.headers.get("x-rate-limit-reset")
                if remaining is not None and int(remaining) <= 0 and reset:
                    self.retry_after = max(self.retry_after, float(reset))
                return json.load(resp)
        except urllib.error.HTTPError as exc:
            reset = exc.headers.get("x-rate-limit-reset") if exc.headers else None
            if exc.code == 429 and reset:
                self.retry_after = float(reset)
                raise RuntimeError(
                    f"rate limited until {time.strftime('%H:%M:%S', time.localtime(float(reset)))}"
                ) from exc
            detail = exc.read().decode("utf-8", "replace")[:300]
            raise RuntimeError(f"X API {exc.code}: {detail}") from exc

    def _user_id(self, username: str) -> str:
        if username not in self._ids:
            data = self._get(f"/users/by/username/{username}", {})
            self._ids[username] = data["data"]["id"]
        return self._ids[username]

    def _since(self, username: str) -> str | None:
        row = self.db.execute(
            "SELECT since_id FROM cursor WHERE user=?", (username,)
        ).fetchone()
        return row[0] if row and row[0] else None

    def _set_since(self, username: str, tweet_id: str) -> None:
        self.db.execute(
            "INSERT INTO cursor(user, since_id) VALUES(?,?) "
            "ON CONFLICT(user) DO UPDATE SET since_id=excluded.since_id",
            (username, tweet_id),
        )
        self.db.commit()

    def _first_time(self, key: str) -> bool:
        try:
            self.db.execute("INSERT INTO seen(k, ts) VALUES(?,?)", (key, int(time.time())))
        except sqlite3.IntegrityError:
            return False
        self.db.commit()
        return True

    def poll(self) -> list[Item]:
        if time.time() < self.retry_after:
            return []
        out: list[Item] = []
        for username in self.usernames:
            uid = self._user_id(username)
            params = {
                "max_results": str(max(5, self.max_results)),
                "tweet.fields": "created_at",
                "exclude": "retweets,replies" if self.strip_retweets else "replies",
            }
            since = self._since(username)
            if since:
                params["since_id"] = since
            payload = self._get(f"/users/{uid}/tweets", params)
            tweets = payload.get("data") or []
            if not tweets:
                continue
            for tweet in sorted(tweets, key=lambda t: int(t["id"])):
                text = _clean_tweet(tweet["text"])
                if not text or not self._first_time(f"x:{tweet['id']}"):
                    continue
                out.append(
                    Item(
                        "x",
                        "post",
                        f"x:{tweet['id']}",
                        f"{username} says: {text}",
                        score=2.0,
                    )
                )
            self._set_since(username, max(t["id"] for t in tweets))
        return out

    def close(self) -> None:
        self.db.close()


_TCO = re.compile(r"https?://t\.co/\S+")
_MENTION = re.compile(r"^(@\w+\s*)+")


def _clean_tweet(text: str) -> str:
    """Strip link shorteners and leading @handles so TTS doesn't spell them out."""
    text = _TCO.sub("", text)
    text = _MENTION.sub("", text)
    return " ".join(text.split())
