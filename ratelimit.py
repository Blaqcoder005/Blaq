# ratelimit.py — keep Blaq inside each provider's limits instead of bouncing off them
#
# Limits are read from ~/.blaq/limits.json (see BLAQ_GUIDE.md), e.g.
#   {"default": {}, "Cerebras": {"rpm": 5, "tpm": 30000}, "Groq - GPT-OSS 120B": {"rpm": 30, "rpd": 1000}}
# rpm/tpm = requests / tokens per minute, rpd/tpd = per day. Anything missing = no pacing for that limit.
# Blaq uses at most 90% of every configured limit. Entries that share a key AND model share one budget.

import hashlib
import json
import os
import re
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

HOME = Path(os.getenv("BLAQ_HOME") or (Path.home() / ".blaq"))
LIMITS_FILE = HOME / "limits.json"
USAGE_FILE = HOME / "usage.json"
MAX_WAIT = float(os.getenv("BLAQ_MAX_WAIT", "300"))       # longest Blaq will sleep for ONE request
OUT_GUESS = int(os.getenv("BLAQ_OUT_GUESS", "1500"))      # expected reply size used for token budgeting
SAFETY = 0.9
KEYS = ("rpm", "tpm", "rpd", "tpd")

_lock = threading.RLock()
_buckets = {}
_limits = None
_clock = time.time      # tests replace these two
_sleep = time.sleep


class AllBusy(Exception):
    """Every candidate provider is over a limit for longer than max_wait."""
    def __init__(self, seconds):
        self.seconds = seconds
        super().__init__("all providers at their rate limit; next free slot in %ds" % seconds)


class Bucket:
    def __init__(self, bid):
        self.id = bid
        self.win = deque()          # [timestamp, tokens] for the last 60 s
        self.penalty_until = 0.0
        self.day, self.req_today, self.tok_today = None, 0, 0


# ── configuration ───────────────────────────────────────────
def _load_limits():
    global _limits
    if _limits is None:
        try:
            _limits = json.loads(LIMITS_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _limits = {}
    return _limits


def reload_limits():
    global _limits
    _limits = None


def limits_for(p: dict) -> dict:
    """default < provider family ('Cerebras') < full name < keys set on the provider dict itself."""
    cfg, name, out = _load_limits(), p.get("name", ""), {}
    for key in ("default", name.split(" - ")[0], name):
        out.update({k: v for k, v in (cfg.get(key) or {}).items() if k in KEYS and v})
    out.update({k: p[k] for k in KEYS if p.get(k)})
    return out


def estimate(system: str, messages: list, out: int = None) -> int:
    chars = len(system) + sum(len(m.get("content", "")) for m in messages)
    return chars // 3 + (OUT_GUESS if out is None else out)


# ── state ───────────────────────────────────────────────────
def _today(now):
    return datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d")


def _seconds_to_utc_midnight(now):
    d = datetime.fromtimestamp(now, timezone.utc)
    return 86400 - (d.hour * 3600 + d.minute * 60 + d.second)


def _bucket(p: dict) -> Bucket:
    bid = hashlib.sha1((p.get("key") or "").encode()).hexdigest()[:8] + ":" + p.get("model", "")
    b = _buckets.get(bid)
    if b is None:
        b = _buckets[bid] = Bucket(bid)
        try:
            saved = json.loads(USAGE_FILE.read_text(encoding="utf-8")).get(bid)
            if saved and saved.get("day") == _today(_clock()):
                b.day, b.req_today, b.tok_today = saved["day"], saved.get("req", 0), saved.get("tok", 0)
        except (OSError, ValueError):
            pass
    return b


def _roll(b, now):
    today = _today(now)
    if b.day != today:
        b.day, b.req_today, b.tok_today = today, 0, 0


def _save():
    try:
        HOME.mkdir(parents=True, exist_ok=True)
        data = {b.id: {"day": b.day, "req": b.req_today, "tok": b.tok_today} for b in _buckets.values() if b.day}
        tmp = USAGE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        tmp.replace(USAGE_FILE)
    except OSError:
        pass


def _wait(b: Bucket, lim: dict, est: int, now: float) -> float:
    """Seconds until this bucket can take a request of ~est tokens (0 = right now)."""
    _roll(b, now)
    w = max(0.0, b.penalty_until - now)
    while b.win and now - b.win[0][0] >= 60:
        b.win.popleft()
    if lim.get("rpm"):
        cap = max(1, int(lim["rpm"] * SAFETY))
        if len(b.win) >= cap:
            w = max(w, b.win[len(b.win) - cap][0] + 60 - now)
    if lim.get("tpm") and b.win:
        cap, used = lim["tpm"] * SAFETY, sum(t for _, t in b.win)
        if used + est > cap:
            need, freed, tw = used + est - cap, 0, 60.0
            for ts, t in b.win:
                freed += t
                if freed >= need:
                    tw = max(0.0, ts + 60 - now)
                    break
            w = max(w, tw)
    if lim.get("rpd") and b.req_today >= max(1, int(lim["rpd"] * SAFETY)):
        w = max(w, _seconds_to_utc_midnight(now))
    if lim.get("tpd") and b.req_today and b.tok_today + est > lim["tpd"] * SAFETY:
        w = max(w, _seconds_to_utc_midnight(now))
    return w


# ── public API ──────────────────────────────────────────────
def pick(providers, start, candidates, est=1500, max_wait=None, say=print):
    """Choose a provider that has room NOW (rotation order from `start`), reserve a slot, and return
    (index, ticket). If none has room it sleeps for the shortest wait; if that is longer than
    max_wait it raises AllBusy so the caller can pause instead of burning quota."""
    max_wait = MAX_WAIT if max_wait is None else max_wait
    n, told = len(providers), False
    while True:
        with _lock:
            now = _clock()
            best = None
            for i in sorted(candidates, key=lambda i: (i - start) % n):
                p = providers[i]
                b, lim = _bucket(p), limits_for(providers[i])
                w = _wait(b, lim, est, now)
                if w <= 0:
                    entry = [now, est]
                    b.win.append(entry)
                    b.req_today += 1
                    b.tok_today += est
                    return i, (b, entry)
                best = w if best is None else min(best, w)
        if best > max_wait:
            raise AllBusy(best)
        if not told:
            say("\033[90m  ⏳ every provider is at its rate limit; waiting ~%ds...\033[0m" % best)
            told = True
        _sleep(min(best, 5.0) + 0.05)


def record(ticket, tokens=None, headers=None, status=200):
    """Call after a response: corrects the reservation with real usage and learns from headers."""
    b, entry = ticket
    with _lock:
        now = _clock()
        if tokens:
            b.tok_today += tokens - entry[1]
            entry[1] = tokens
        if status == 429:
            b.penalty_until = max(b.penalty_until, now + (_header_seconds(headers, "retry-after") or 20.0))
        elif status >= 500:
            b.penalty_until = max(b.penalty_until, now + 5.0)
        _learn(b, headers, now)
        _save()


def release(ticket):
    """The request never counted (connection error, 413...): give the slot back."""
    b, entry = ticket
    with _lock:
        try:
            b.win.remove(entry)
            b.req_today = max(0, b.req_today - 1)
            b.tok_today = max(0, b.tok_today - entry[1])
        except ValueError:
            pass
        _save()


def penalize(p: dict, seconds: float):
    with _lock:
        b = _bucket(p)
        b.penalty_until = max(b.penalty_until, _clock() + seconds)


def soonest(providers, est=1500):
    """Seconds until at least one provider with a key could take a request (None if no keys)."""
    with _lock:
        now = _clock()
        ws = [_wait(_bucket(p), limits_for(p), est, now) for p in providers if p.get("key")]
    return min(ws) if ws else None


def countdown(seconds, label="resuming", say=print):
    end = _clock() + seconds
    while True:
        left = end - _clock()
        if left <= 0:
            return
        say("\033[90m  ⏸  %s in %ds (Ctrl+C to stop)\033[0m" % (label, int(left)))
        _sleep(min(left, 30.0))


# ── header learning ─────────────────────────────────────────
def parse_duration(s):
    s = str(s).strip().lower()
    if re.fullmatch(r"\d+(\.\d+)?", s):
        return float(s)
    parts = re.findall(r"(\d+(?:\.\d+)?)(ms|h|m|s)", s)
    if not parts:
        return None
    return sum(float(n) * {"ms": 0.001, "s": 1, "m": 60, "h": 3600}[u] for n, u in parts)


def _header_seconds(headers, name):
    if not headers:
        return None
    v = headers.get(name)
    return parse_duration(v) if v is not None else None


def _learn(b, headers, now):
    if not headers:
        return
    for kind in ("requests", "tokens"):
        rem = headers.get("x-ratelimit-remaining-" + kind)
        try:
            empty = rem is not None and float(rem) <= 0
        except ValueError:
            empty = False
        if empty:
            secs = _header_seconds(headers, "x-ratelimit-reset-" + kind) or 60.0
            b.penalty_until = max(b.penalty_until, now + secs)


# ── `limits` command ────────────────────────────────────────
def print_status(providers, say=print):
    now = _clock()
    say("\n\033[1mRate limits\033[0m  (config: %s)" % LIMITS_FILE)
    seen = set()
    with _lock:
        for p in providers:
            if not p.get("key"):
                continue
            b, lim = _bucket(p), limits_for(p)
            if b.id in seen:
                continue
            seen.add(b.id)
            _roll(b, now)
            while b.win and now - b.win[0][0] >= 60:
                b.win.popleft()
            cfg = ", ".join("%s=%s" % (k, lim[k]) for k in KEYS if k in lim) or "no limits set"
            pen = " penalty %ds" % (b.penalty_until - now) if b.penalty_until > now else ""
            say("  %-28s %-34s last min: %d req · today: %d req%s" % (p["name"][:28], cfg, len(b.win), b.req_today, pen))
    say("")
