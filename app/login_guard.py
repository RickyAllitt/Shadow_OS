"""
Brute-force protection for /login, shared by every gunicorn worker through the api_usage table.

Each hunter name gets MAX_FAILURES wrong passwords per WINDOW_MINUTES; after that, logins for that
name are refused until the window ends (the right password included, so guessing can't continue).
Names are stored hashed. A successful login clears the count.
"""
import hashlib
from datetime import datetime, timedelta, timezone

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

MAX_FAILURES = 10
WINDOW_MINUTES = 15


def _window(now):
    return f"{now:%Y%m%d%H}:{now.minute // WINDOW_MINUTES}"


def _bucket(name, now):
    digest = hashlib.sha256((name or '').strip().lower().encode()).hexdigest()[:16]
    return f"login:{_window(now)}:{digest}"   # <= 40 chars (ApiUsage.bucket)


def _engine():
    from app.extensions import db
    return db.engine


def _now(now):
    return now or datetime.now(timezone.utc)


def is_blocked(name, now=None):
    with _engine().connect() as conn:
        row = conn.execute(text("SELECT uses FROM api_usage WHERE bucket = :b"),
                           {'b': _bucket(name, _now(now))}).first()
    return bool(row and row[0] >= MAX_FAILURES)


def record_failure(name, now=None):
    now = _now(now)
    bucket = _bucket(name, now)
    with _engine().begin() as conn:
        if not conn.execute(text("UPDATE api_usage SET uses = uses + 1 WHERE bucket = :b"), {'b': bucket}).rowcount:
            try:
                with conn.begin_nested():
                    conn.execute(text("INSERT INTO api_usage (bucket, uses) VALUES (:b, 1)"), {'b': bucket})
            except IntegrityError:   # another worker created it first
                conn.execute(text("UPDATE api_usage SET uses = uses + 1 WHERE bucket = :b"), {'b': bucket})
        # Old windows are useless: drop anything from before the previous window
        oldest = f"login:{_window(now - timedelta(minutes=WINDOW_MINUTES))}"
        conn.execute(text("DELETE FROM api_usage WHERE bucket LIKE 'login:%' AND bucket < :o"), {'o': oldest})


def clear(name, now=None):
    with _engine().begin() as conn:
        conn.execute(text("DELETE FROM api_usage WHERE bucket = :b"), {'b': _bucket(name, _now(now))})
