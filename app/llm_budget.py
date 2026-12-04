"""
Gemini request budget, shared by every process through the database.

Free-tier limits for the model (per project): 15 requests/minute and 500/day, resetting at midnight
Pacific time. We stay under them with headroom, and background work (reviewing old dailies) only
uses spare capacity so quota is always left for things players do themselves:

              per minute   per day
  everything      12          450
  background       4          250

A 429 from Gemini pauses all calls (until the next minute, or until the Pacific midnight reset if
the daily quota is gone). Failing background calls pause background work for an hour.
Without an app context (unit tests, scripts) calls are not counted.
"""
import threading
from datetime import datetime, timedelta, timezone

import pytz
from flask import has_app_context
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

LIMITS = {'all': {'minute': 12, 'day': 450}, 'background': {'minute': 4, 'day': 250}}
QUOTA_TZ = pytz.timezone('America/Los_Angeles')   # Gemini's daily quota resets at midnight Pacific
BACKGROUND_FAILURE_PAUSE = 3600

_state = threading.local()


def last_call_refused():
    """True if the most recent acquire() on this thread was refused by the budget (not a model failure)."""
    return getattr(_state, 'refused', False)


def _windows(now=None):
    now = now or datetime.now(timezone.utc)
    day = now.astimezone(QUOTA_TZ).strftime('%Y-%m-%d')
    minute = now.strftime('%Y-%m-%dT%H:%M')
    return now, f'day:{day}', f'min:{minute}', f'bgday:{day}', f'bgmin:{minute}'


def _engine():
    from app.extensions import db
    return db.engine


def _count(conn, window):
    row = conn.execute(text("SELECT uses FROM api_usage WHERE bucket = :w"), {'w': window}).first()
    return row[0] if row else 0


def _increment(conn, window, limit):
    """Atomically add one if still under `limit`. True if the slot was taken."""
    taken = conn.execute(text("UPDATE api_usage SET uses = uses + 1 WHERE bucket = :w AND uses < :lim"),
                         {'w': window, 'lim': limit}).rowcount
    if taken:
        return True
    if _count(conn, window) >= limit:
        return False
    try:
        with conn.begin_nested():
            conn.execute(text("INSERT INTO api_usage (bucket, uses) VALUES (:w, 1)"), {'w': window})
        return True
    except IntegrityError:  # another process created it first
        return bool(conn.execute(text("UPDATE api_usage SET uses = uses + 1 WHERE bucket = :w AND uses < :lim"),
                                 {'w': window, 'lim': limit}).rowcount)


def _paused(conn, key, now):
    until = _count(conn, f'pause:{key}')
    return until > now.timestamp()


def acquire(background=False, now=None):
    """Reserve one Gemini request. Returns (ok, reason)."""
    ok, reason = _acquire(background, now)
    _state.refused = not ok
    return ok, reason


def _acquire(background, now):
    if not has_app_context():
        return True, None
    now, day, minute, bgday, bgmin = _windows(now)
    with _engine().begin() as conn:
        if _paused(conn, 'all', now):
            return False, 'paused after a quota error'
        if background and _paused(conn, 'background', now):
            return False, 'background paused after failures'
        # Check everything first so a refusal never leaves a half-counted request
        checks = [(minute, LIMITS['all']['minute']), (day, LIMITS['all']['day'])]
        if background:
            checks += [(bgmin, LIMITS['background']['minute']), (bgday, LIMITS['background']['day'])]
        for window, limit in checks:
            if _count(conn, window) >= limit:
                return False, f'budget reached ({window.split(":")[0]})'
        for window, limit in checks:
            if not _increment(conn, window, limit):
                return False, 'budget reached'
        _prune(conn, now)
    return True, None


def _set_pause(key, until):
    if not has_app_context():
        return
    window = f'pause:{key}'
    with _engine().begin() as conn:
        if not conn.execute(text("UPDATE api_usage SET uses = :u WHERE bucket = :w"),
                            {'u': int(until), 'w': window}).rowcount:
            try:
                with conn.begin_nested():
                    conn.execute(text("INSERT INTO api_usage (bucket, uses) VALUES (:w, :u)"),
                                 {'w': window, 'u': int(until)})
            except IntegrityError:
                pass


def quota_exceeded(daily, now=None):
    """Gemini answered 429: stop calling until the quota comes back."""
    now = now or datetime.now(timezone.utc)
    if daily:
        local = now.astimezone(QUOTA_TZ)
        reset = QUOTA_TZ.localize(datetime(local.year, local.month, local.day) + timedelta(days=1))
        until = reset.timestamp()
    else:
        until = now.timestamp() + 60
    _set_pause('all', until)


def background_failed(now=None):
    """A background call got no usable answer: leave the model alone for a while."""
    _set_pause('background', (now or datetime.now(timezone.utc)).timestamp() + BACKGROUND_FAILURE_PAUSE)


def background_paused(now=None):
    """True while background work is paused (quota error or recent model failures)."""
    if not has_app_context():
        return False
    now = now or datetime.now(timezone.utc)
    with _engine().connect() as conn:
        return _paused(conn, 'all', now) or _paused(conn, 'background', now)


def usage_today(now=None):
    if not has_app_context():
        return 0
    _, day, *_ = _windows(now)
    with _engine().connect() as conn:
        return _count(conn, day)


def _prune(conn, now):
    """Drop minute counters older than an hour and day counters older than a week (cheap, indexed)."""
    old_minute = (now - timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M')
    old_day = (now - timedelta(days=7)).astimezone(QUOTA_TZ).strftime('%Y-%m-%d')
    conn.execute(text("DELETE FROM api_usage WHERE (bucket LIKE 'min:%' AND bucket < :m) "
                      "OR (bucket LIKE 'bgmin:%' AND bucket < :bm) "
                      "OR (bucket LIKE 'day:%' AND bucket < :d) OR (bucket LIKE 'bgday:%' AND bucket < :bd)"),
                 {'m': f'min:{old_minute}', 'bm': f'bgmin:{old_minute}', 'd': f'day:{old_day}', 'bd': f'bgday:{old_day}'})
