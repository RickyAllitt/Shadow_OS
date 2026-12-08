"""Shared Gemini request budget: per-minute/day limits, background share, 429 pauses."""
import io
import json
import urllib.error
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from app import llm_budget as B
from app.ai_guardian import TheArchitect
from app.extensions import db
from app.models import ApiUsage

T0 = datetime(2026, 12, 4, 18, 30, 5, tzinfo=timezone.utc)   # 10:30 in Pacific time


def test_minute_and_day_limits(app, monkeypatch):
    monkeypatch.setattr(B, 'LIMITS', {'all': {'minute': 3, 'day': 5}, 'background': {'minute': 1, 'day': 2}})
    assert [B.acquire(now=T0)[0] for _ in range(4)] == [True, True, True, False]
    assert B.last_call_refused()
    later = T0 + timedelta(minutes=1)
    assert [B.acquire(now=later)[0] for _ in range(3)] == [True, True, False]   # day limit (5) reached
    assert 'day' in B.acquire(now=later)[1]
    assert B.usage_today(T0) == 5
    # a new Pacific day starts fresh
    assert B.acquire(now=T0 + timedelta(days=1))[0]


def test_background_uses_only_its_share(app, monkeypatch):
    monkeypatch.setattr(B, 'LIMITS', {'all': {'minute': 10, 'day': 100}, 'background': {'minute': 2, 'day': 3}})
    assert [B.acquire(background=True, now=T0)[0] for _ in range(3)] == [True, True, False]
    assert B.acquire(now=T0)[0]                                       # players still get through
    nxt = T0 + timedelta(minutes=1)
    assert [B.acquire(background=True, now=nxt)[0] for _ in range(2)] == [True, False]  # bg day share (3) used
    assert B.acquire(now=nxt)[0]


def test_refusals_are_not_counted(app, monkeypatch):
    monkeypatch.setattr(B, 'LIMITS', {'all': {'minute': 5, 'day': 100}, 'background': {'minute': 1, 'day': 100}})
    B.acquire(background=True, now=T0)
    B.acquire(background=True, now=T0)            # refused by the background minute limit
    assert db.session.get(ApiUsage, 'min:2026-12-04T18:30').uses == 1


def test_quota_pauses(app):
    B.quota_exceeded(daily=False, now=T0)
    assert not B.acquire(now=T0 + timedelta(seconds=30))[0]
    assert B.acquire(now=T0 + timedelta(seconds=61))[0]
    B.quota_exceeded(daily=True, now=T0)          # until midnight Pacific = 08:00 UTC next day
    assert not B.acquire(now=T0 + timedelta(hours=13))[0]
    assert B.acquire(now=datetime(2026, 12, 5, 8, 0, 1, tzinfo=timezone.utc))[0]


def test_background_failure_pause(app):
    B.background_failed(now=T0)
    assert not B.acquire(background=True, now=T0 + timedelta(minutes=30))[0]
    assert B.acquire(now=T0 + timedelta(minutes=30))[0]        # players unaffected
    assert B.acquire(background=True, now=T0 + timedelta(minutes=61))[0]


def test_old_counters_are_pruned(app):
    B.acquire(now=T0)
    B.acquire(now=T0 + timedelta(hours=2))
    buckets = {u.bucket for u in ApiUsage.query.all()}
    assert 'min:2026-12-04T18:30' not in buckets and 'min:2026-12-04T20:30' in buckets
    assert 'day:2026-12-04' in buckets


def test_no_app_context_is_not_counted():
    assert B.acquire() == (True, None)


# ---------------------------------------------------------------- integration with the Architect

class _Resp(io.BytesIO):
    status = 200
    def __enter__(self): return self
    def __exit__(self, *a): return False


def test_call_llm_respects_budget(app, monkeypatch):
    monkeypatch.setenv('GEMINI_API_KEY', 'k')
    monkeypatch.setattr(B, 'LIMITS', {'all': {'minute': 1, 'day': 10}, 'background': {'minute': 1, 'day': 10}})
    body = json.dumps({'candidates': [{'content': {'parts': [{'text': '{"rank": "C"}'}]}}]}).encode()
    with patch('urllib.request.urlopen', side_effect=lambda *a, **k: _Resp(body)) as op:
        assert TheArchitect.assess_rank('Read') == 'C'
        assert TheArchitect.assess_rank('Read again') is None     # minute budget spent: no request made
    assert op.call_count == 1


@pytest.mark.parametrize('message, daily', [
    ('Quota exceeded for metric: generate_content_free_tier_requests, limit: 15, per minute', False),
    ('Quota exceeded for metric: generate_content_free_tier_requests, limit: 500, per day', True),
    ('quotaId: GenerateRequestsPerDayPerProjectPerModel-FreeTier', True)])
def test_429_pauses_calls(app, monkeypatch, message, daily):
    monkeypatch.setenv('GEMINI_API_KEY', 'k')
    err = urllib.error.HTTPError('u', 429, 'Too Many', {}, io.BytesIO(json.dumps({'error': {'message': message}}).encode()))
    with patch('urllib.request.urlopen', side_effect=err) as op:
        assert TheArchitect.assess_rank('X') is None
        assert TheArchitect.assess_rank('Y') is None             # paused: no second request
    assert op.call_count == 1
    pause = db.session.get(ApiUsage, 'pause:all').uses
    now = datetime.now(timezone.utc)
    if daily:   # paused until Gemini's reset at the next midnight Pacific (can be minutes away, late in the day)
        local = now.astimezone(B.QUOTA_TZ)
        reset = B.QUOTA_TZ.localize(datetime(local.year, local.month, local.day) + timedelta(days=1))
        assert pause == int(reset.timestamp())
    else:       # a minute
        assert 0 < pause - now.timestamp() <= 61


def test_daily_pause_ends_at_pacific_midnight_even_late_in_the_day(app):
    late = datetime(2026, 12, 8, 7, 40, tzinfo=timezone.utc)          # 23:40 the day before, Pacific
    B.quota_exceeded(daily=True, now=late)
    pause = db.session.get(ApiUsage, 'pause:all').uses
    assert pause == int(datetime(2026, 12, 8, 8, 0, tzinfo=timezone.utc).timestamp())   # 00:00 PST
