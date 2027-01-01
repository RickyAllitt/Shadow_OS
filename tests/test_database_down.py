"""The database refusing connections (e.g. TiDB's free quota used up) shows a clear page, not a bare 500."""
import os
import subprocess
import sys
from datetime import date, datetime, timezone

import pytest
import pytz
from sqlalchemy import event
from sqlalchemy.exc import OperationalError

from app import outages
from app import services as S
from app.extensions import db
from app.models import ActivityEvent, Player, Quest
from .utils import get_csrf_from_response


@pytest.fixture
def database_down(app):
    def refuse(conn, cursor, statement, params, context, executemany):
        raise OperationalError(statement, {}, Exception(1105, 'usage quota being exhausted'))

    event.listen(db.engine, 'before_cursor_execute', refuse)
    yield
    event.remove(db.engine, 'before_cursor_execute', refuse)


def test_login_says_the_database_is_down(client, database_down):
    page = client.get('/login')
    assert page.status_code == 200  # the login page itself needs no database
    r = client.post('/login', data={'username': 'x', 'password': 'y', 'csrf_token': get_csrf_from_response(page)})
    assert r.status_code == 503 and b'SYSTEM DOWN' in r.data and b'quota' not in r.data
    assert r.headers['Cache-Control'] == 'no-store'


def test_logged_in_pages_and_api_say_so_too(auth_client, app, request):
    from flask import g
    db.session.remove()
    g.pop('_login_user', None)   # tests share one app context; a real visit loads the player afresh
    request.getfixturevalue('database_down')
    assert b'SYSTEM DOWN' in auth_client.get('/').data
    r = auth_client.get('/api/notifications/all')
    assert r.status_code == 503 and r.get_json()['success'] is False


def test_offline_page_is_unchanged(client):
    r = client.get('/offline')
    assert b'NO SIGNAL' in r.data and b'SYSTEM DOWN' not in r.data


# --- days lost to the outage are forgiven ---

MADRID = pytz.timezone('Europe/Madrid')
REAL_WINDOW = outages.OUTAGE_WINDOW  # read at import, before conftest's fixture


def madrid(*args):
    return MADRID.localize(datetime(*args)).astimezone(timezone.utc)


def _hunter(checks, last_reset, **kw):
    """A player with one unfinished daily; `checks` are the December days with a normal morning check."""
    p = Player(name='H', setup_complete=True, timezone='Europe/Madrid', last_daily_reset=last_reset, **kw)
    db.session.add(p)
    db.session.commit()
    db.session.add(Quest(player_id=p.id, title='Read', is_daily=True))
    for day in checks:
        db.session.add(ActivityEvent(player_id=p.id, kind='deadline_check', occurred_at=madrid(2026, 12, day, 8, 3),
                                     week_start=date(2026, 12, 21)))
    db.session.commit()
    return p


def _reset_at(monkeypatch, p, now):
    monkeypatch.setattr(outages, 'OUTAGE_WINDOW', REAL_WINDOW)  # conftest switches it off
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)
    monkeypatch.setattr(S, 'datetime', Clock)
    return S.check_daily_reset(p)


def test_down_days_are_forgiven_until_the_month_ends(app, monkeypatch):
    # Went down during the 27th (after that morning's check), back on 1 January
    p = _hunter(range(20, 28), madrid(2026, 12, 27, 7, 0), current_streak=6, sleep_streak=3, streak_freezes=1)
    occurred, msgs = _reset_at(monkeypatch, p, madrid(2027, 1, 1, 9, 30))
    assert occurred and [m for m in msgs if 'OUTAGE' in m] == [
        "SYSTEM OUTAGE: the System was down for 5 days. Nothing you missed then is held against you."]
    assert p.current_streak == 6 and p.streak_freezes == 1 and p.sleep_streak == 3
    assert not p.has_debuff and not p.in_penalty_zone and p.consecutive_missed_days == 0
    assert ActivityEvent.query.filter_by(kind='daily_result').count() == 0


def test_days_before_and_after_the_outage_still_count(app, monkeypatch):
    # Up on the 24th and 25th; down from the 26th's afternoon; paid on the 29th at 15:00; up on the 30th
    p = _hunter([20, 21, 22, 23, 24, 25, 26, 30], madrid(2026, 12, 25, 7, 0), current_streak=6)
    db.session.add(ActivityEvent(player_id=p.id, kind='deadline_check', occurred_at=madrid(2026, 12, 29, 15, 0),
                                 week_start=date(2026, 12, 28)))
    db.session.commit()
    _reset_at(monkeypatch, p, madrid(2026, 12, 31, 7, 0))  # before the 31st's own check: that's no outage
    results = ActivityEvent.query.filter_by(kind='daily_result', success=False).all()
    assert [r.occurred_at.replace(tzinfo=timezone.utc).astimezone(MADRID).day for r in results] == [25, 30]
    assert p.current_streak == 0 and p.consecutive_missed_days == 2


def test_other_missed_days_are_never_an_outage(app, monkeypatch):
    p = _hunter([], madrid(2027, 1, 5, 7, 0), current_streak=6)  # no checks at all, but outside the window
    _reset_at(monkeypatch, p, madrid(2027, 1, 6, 9, 30))
    assert p.current_streak == 0 and p.has_debuff


# --- starting while the database refuses connections ---

def test_app_starts_during_the_outage_and_recovers(tmp_path):
    code = '''
import sqlalchemy.engine as E, sys
from sqlalchemy.exc import OperationalError
real, down = E.Engine.connect, [True]
def connect(self, *a, **k):
    if down[0]:
        raise OperationalError(None, None, Exception(1105, "Due to the usage quota being exhausted, access is restricted"))
    return real(self, *a, **k)
E.Engine.connect = connect
import run
c = run.app.test_client()
print(run._database_ready, c.get('/login').status_code, c.get('/').status_code)
with c.session_transaction() as s: s['_user_id'] = '1'   # someone already signed in
r = c.get('/'); print(r.status_code, b'SYSTEM DOWN' in r.data)
down[0] = False
c.get('/login'); print(run._database_ready)          # within the minute: no new attempt
run._next_try = 0; c.get('/login'); print(run._database_ready)
from app.models import RewardItem
with run.app.app_context(): print(RewardItem.query.count() > 0)
'''
    env = dict(os.environ, DATABASE_URL=f'sqlite:///{tmp_path}/x.db', SECRET_KEY='x', SCHEDULER_ENABLED='0')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, timeout=60, env=env, cwd=root)
    lines = [l for l in r.stdout.splitlines() if not l.startswith('>>')]
    assert lines == ['False 200 302', '503 True', 'False', 'True', 'True'], r.stdout + r.stderr


def test_app_starts_without_permission_to_upgrade_and_recovers(tmp_path):
    """It used to exit, so gunicorn restarted it over and over and every request hung (1 January 2027)."""
    code = '''
import app.schema_upgrades as u
real, allowed = u.run_schema_upgrades, [False]
def upgrade():
    if not allowed[0]: raise u.SchemaPermissionError("ALTER command denied")
    real()
u.run_schema_upgrades = upgrade
import run
c = run.app.test_client()
print(run._database_ready, c.get('/login').status_code)
with run.app.app_context():     # a column this version needs is missing
    run.db.session.execute(run.db.text('ALTER TABLE player DROP COLUMN ill_since')); run.db.session.commit()
with c.session_transaction() as s: s['_user_id'] = '1'
r = c.get('/'); print(r.status_code, b'SYSTEM DOWN' in r.data)
allowed[0] = True                                    # the owner ran the SQL
run._next_try = 0; c.get('/login'); print(run._database_ready)
with c.session_transaction() as s: s['_user_id'] = '1'
print(c.get('/').status_code)                        # no such player: off to the login page, no longer down
'''
    env = dict(os.environ, DATABASE_URL=f'sqlite:///{tmp_path}/x.db', SECRET_KEY='x', SCHEDULER_ENABLED='0')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, timeout=60, env=env, cwd=root)
    assert 'SCHEMA UPDATE NEEDED: ALTER command denied' in r.stdout
    lines = [l for l in r.stdout.splitlines() if l in ('True', 'False') or l[:1].isdigit() or l.startswith('False 2')]
    assert lines == ['False 200', '503 True', 'True', '302'], r.stdout + r.stderr


def test_other_connection_errors_still_stop_the_start(tmp_path):
    env = dict(os.environ, DATABASE_URL=f'sqlite:///{tmp_path}/missing/x.db', SECRET_KEY='x', SCHEDULER_ENABLED='0')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, '-c', 'import run'], capture_output=True, text=True, timeout=60, env=env, cwd=root)
    assert r.returncode != 0 and 'unable to open database file' in r.stderr
