"""Void rest reminders: the page reports a rest, the server pushes when it ends and nudges once more."""
from datetime import datetime, timedelta, timezone

import pytest

from app.extensions import db
from app.models import Player
from app import tasks


@pytest.fixture
def pushes(monkeypatch):
    sent = []
    monkeypatch.setattr('app.services.trigger_push_notification',
                        lambda player_id, title, message, **kw: sent.append((player_id, title, message, kw)))
    return sent


def _player():
    db.session.expire_all()  # the task commits in its own app context's session
    return Player.query.filter_by(name='AuthUser').first()


def _post(client, url, token, body=None):
    return client.post(url, json=body or {}, headers={'X-CSRFToken': token})


def test_rest_is_recorded_and_cleared(auth_client, app, csrf_token):
    r = _post(auth_client, '/focus/rest', csrf_token, {'seconds': 300, 'next_round': 2})
    assert r.get_json()['success']
    p = _player()
    left = p.focus_rest_ends_at - datetime.now(timezone.utc).replace(tzinfo=None)
    assert timedelta(seconds=290) < left <= timedelta(seconds=300)
    assert (p.focus_next_round, p.focus_nudges) == (2, 0)

    assert _post(auth_client, '/focus/rest/clear', csrf_token).get_json()['success']
    assert _player().focus_rest_ends_at is None


@pytest.mark.parametrize('body', [{'seconds': 0, 'next_round': 2}, {'seconds': 99999, 'next_round': 2},
                                  {'seconds': 'x', 'next_round': 2}, {'seconds': 60, 'next_round': 0}])
def test_bad_rest_reports_are_rejected(auth_client, csrf_token, body):
    assert _post(auth_client, '/focus/rest', csrf_token, body).status_code == 400
    assert _player().focus_rest_ends_at is None


def test_rest_routes_need_login(client):
    assert client.post('/focus/rest', json={'seconds': 60, 'next_round': 2}).status_code in (302, 400, 401)


def test_push_when_rest_ends_then_one_nudge_then_stop(auth_client, app, csrf_token, pushes):
    _post(auth_client, '/focus/rest', csrf_token, {'seconds': 60, 'next_round': 3})
    ends = _player().focus_rest_ends_at.replace(tzinfo=timezone.utc)

    assert tasks.send_focus_rest_reminders(app, ends - timedelta(seconds=10)) == 0  # not over yet
    assert tasks.send_focus_rest_reminders(app, ends + timedelta(seconds=30)) == 1
    title, message, kw = pushes[0][1:]
    assert title == 'REST COMPLETE' and 'round 3' in message
    assert kw['url'] == '/focus' and kw['tag'] == 'focus-timer' and kw['log_failures'] is False

    assert tasks.send_focus_rest_reminders(app, ends + timedelta(minutes=1)) == 0   # no repeat
    assert tasks.send_focus_rest_reminders(app, ends + timedelta(minutes=11)) == 1  # the nudge
    assert pushes[1][1] == 'ROUND 3 IS WAITING' and '11 min ago' in pushes[1][2]
    assert tasks.send_focus_rest_reminders(app, ends + timedelta(minutes=20)) == 0
    assert _player().focus_rest_ends_at is None and len(pushes) == 2


def test_beginning_the_round_cancels_the_reminder(auth_client, app, csrf_token, pushes):
    _post(auth_client, '/focus/rest', csrf_token, {'seconds': 60, 'next_round': 2})
    ends = _player().focus_rest_ends_at.replace(tzinfo=timezone.utc)
    _post(auth_client, '/focus/rest/clear', csrf_token)
    assert tasks.send_focus_rest_reminders(app, ends + timedelta(minutes=1)) == 0
    assert pushes == []


def test_abandoned_rest_is_dropped_without_push(auth_client, app, csrf_token, pushes):
    _post(auth_client, '/focus/rest', csrf_token, {'seconds': 60, 'next_round': 2})
    ends = _player().focus_rest_ends_at.replace(tzinfo=timezone.utc)
    assert tasks.send_focus_rest_reminders(app, ends + timedelta(hours=2)) == 0
    assert pushes == [] and _player().focus_rest_ends_at is None


def test_two_ticks_at_once_send_one_push(auth_client, app, csrf_token, pushes, monkeypatch):
    # The 1-minute job and the /tasks/run cron can overlap: only one may claim each reminder
    _post(auth_client, '/focus/rest', csrf_token, {'seconds': 60, 'next_round': 2})
    p = _player()
    ends = p.focus_rest_ends_at
    assert tasks._claim_focus_nudge(p.id, ends, 0) is True
    assert tasks._claim_focus_nudge(p.id, ends, 0) is False


def test_due_tasks_include_rest_reminders(app):
    assert 'focus_rest' in tasks.run_due_tasks(app)
