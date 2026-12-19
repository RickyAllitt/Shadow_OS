"""Remaining routes: focus, setup, vacation, analytics, leaderboard/profile/log, notifications & push API,
settings, sleep tracking, class selection, auth edge cases."""
from datetime import datetime, timedelta, timezone

from app.extensions import db
from app.models import (Player, Quest, Notification, PushSubscription, DailySnapshot)

from .utils import get_csrf_from_response


def me():
    db.session.expire_all()
    return Player.query.filter_by(name="AuthUser").first()


def hdr(token):
    return {'X-CSRFToken': token}


# --- focus ---

def test_focus_page_renders(auth_client):
    assert b'CONFIGURE PROTOCOL' in auth_client.get('/focus').data


def test_focus_complete_validation(auth_client, csrf_token):
    assert auth_client.post('/focus_complete', json={'minutes': 'x'}, headers=hdr(csrf_token)).get_json()['msg'] == 'Invalid duration.'
    assert auth_client.post('/focus_complete', json={'minutes': 0}, headers=hdr(csrf_token)).get_json()['msg'] == 'Too short.'
    # Empty / non-object body must not crash
    assert auth_client.post('/focus_complete', data='[]', content_type='application/json', headers=hdr(csrf_token)).get_json()['msg'] == 'Too short.'


def test_focus_complete_rewards_and_popup(auth_client, app, csrf_token):
    p = me(); p.xp_required = 1000; db.session.commit()
    r = auth_client.post('/focus_complete', json={'minutes': 60}, headers=hdr(csrf_token)).get_json()
    assert r['success'] and r['msg'] == 'FOCUS COMPLETE: 60m. +10 Coins, +600 XP.'  # 600 XP / hour
    p = me()
    assert (p.coins, p.xp, p.daily_focus_duration) == (10, 600, 60)
    assert b'FOCUS COMPLETE: 60m' in auth_client.get('/').data  # popup on next page


def test_focus_complete_can_level_up(auth_client, app, csrf_token):
    p = me(); p.xp = 99; p.xp_required = 100; db.session.commit()
    auth_client.post('/focus_complete', json={'minutes': 10}, headers=hdr(csrf_token))  # +100 XP
    assert me().level == 2
    assert b'data-category="levelup">2|1|NEXT: Job Change Trial at LV 10 (8 levels away)<' in auth_client.get('/').data


def test_focus_rewards_are_capped_to_real_time(auth_client, app, csrf_token):
    """The timer runs in the browser: a forged request can't credit more time than has really passed."""
    from app.models import ActivityEvent
    p = me(); p.xp_required = 10**9; db.session.commit()
    r = auth_client.post('/focus_complete', json={'minutes': 100000}, headers=hdr(csrf_token)).get_json()
    assert r['msg'].startswith('FOCUS COMPLETE: 240m.')         # one round is 4 hours at most
    r = auth_client.post('/focus_complete', json={'minutes': 60}, headers=hdr(csrf_token)).get_json()
    assert r['msg'].startswith('FOCUS COMPLETE: 1m.')           # only ~a minute since the last reward

    # Two hours later, a 60-minute round is credited in full
    for ev in ActivityEvent.query.filter_by(player_id=me().id, kind='focus'):
        ev.occurred_at = datetime.now(timezone.utc) - timedelta(hours=2)
    db.session.commit()
    assert auth_client.post('/focus_complete', json={'minutes': 60}, headers=hdr(csrf_token)).get_json()['msg'] \
        .startswith('FOCUS COMPLETE: 60m.')

    # 12 hours a day at most
    p = me(); p.daily_focus_duration = 720; db.session.commit()
    ActivityEvent.query.filter_by(player_id=p.id, kind='focus').delete(); db.session.commit()
    r = auth_client.post('/focus_complete', json={'minutes': 30}, headers=hdr(csrf_token)).get_json()
    assert not r['success'] and r['msg'] == 'Focus limit reached (12h today).'
    assert me().daily_focus_duration == 720


# --- onboarding ---

def test_setup_flow(auth_client, app, csrf_token):
    p = me(); p.setup_complete = False; db.session.commit()
    assert auth_client.get('/').headers['Location'].endswith('/setup')
    assert b'INITIALIZE SYSTEM' in auth_client.get('/setup').data

    page = auth_client.post('/setup', data={'quest1': 'A', 'csrf_token': csrf_token}).data
    assert b'ALL PARAMETERS REQUIRED' in page

    form = {f'quest{i}': f'Daily {i}' for i in range(1, 5)}
    form.update({'quest1_rank': 'd', 'quest2_stat': 'SEN', 'penalty': '50 Burpees', 'penalty_detail': 'No breaks',
                 'csrf_token': csrf_token})
    auth_client.post('/setup', data=form)
    p = me()
    dailies = Quest.query.filter_by(player_id=p.id, is_daily=True).order_by(Quest.id).all()
    assert len(dailies) == 4 and dailies[0].rank == 'D' and dailies[1].stat_reward == 'SNS'
    assert p.setup_complete and p.penalty_description == '50 Burpees' and p.penalty_detail == 'No breaks'

    page = auth_client.get('/setup', follow_redirects=True).data
    assert b'System already initialized' in page


# --- vacation ---

def test_vacation_routes(auth_client, app, csrf_token):
    page = auth_client.post('/vacation/end', data={'csrf_token': csrf_token}, follow_redirects=True).data
    assert b'You are not on vacation' in page
    page = auth_client.post('/vacation/start', data={'days': '99', 'csrf_token': csrf_token}, follow_redirects=True).data
    assert b'1-30 days' in page
    page = auth_client.post('/vacation/start', data={'days': 'abc', 'csrf_token': csrf_token}, follow_redirects=True).data
    assert b'1-30 days' in page

    page = auth_client.get('/').data
    assert b'id="vacationLastDay"' in page and b'data-last-days="[' in page
    page = auth_client.post('/vacation/start', data={'days': '7', 'csrf_token': csrf_token}, follow_redirects=True).data
    assert b'VACATION STARTED' in page and me().is_on_vacation
    assert b'DAYS LEFT' in page and b'BACK ON' in page and b'RESUME EARLY' in page
    assert b'cmd-vacation' not in page  # no VACATION button while on one
    auth_client.post('/vacation/end', data={'csrf_token': csrf_token})
    assert not me().is_on_vacation
    page = auth_client.post('/vacation/start', data={'days': '3', 'csrf_token': csrf_token}, follow_redirects=True).data
    assert b'VACATION ON COOLDOWN' in page
    assert b'LAST VACATION' in auth_client.get('/').data


# --- read-only pages ---

def test_analytics_with_and_without_snapshots(auth_client, app):
    assert auth_client.get('/analytics').status_code == 200
    p = me()
    db.session.add(DailySnapshot(player_id=p.id, date=datetime.now(timezone.utc).date() - timedelta(days=1),
                                 level=1, xp=0, total_stats=42, quests_completed=3))
    db.session.commit()
    page = auth_client.get('/analytics').data
    yesterday = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat().encode()
    assert yesterday in page and b'42' in page


def test_leaderboard_profile_and_log(auth_client, app):
    p = me()
    db.session.add(Quest(title='Done Thing', player=p, is_completed=True, completed_at=datetime.now(timezone.utc)))
    db.session.commit()
    assert b'AuthUser' in auth_client.get('/leaderboard').data
    assert b'AuthUser' in auth_client.get(f'/profile/{p.id}').data
    assert b'Player not found' in auth_client.get('/profile/9999', follow_redirects=True).data
    assert b'Done Thing' in auth_client.get('/log').data


def test_unauthenticated_pages_redirect_to_login(client):
    for url in ('/', '/shop', '/inventory', '/analytics', '/api/notifications/all'):
        r = client.get(url)
        assert r.status_code == 302 and '/login' in r.headers['Location'], url


# --- notifications API ---

def test_notification_api(auth_client, app, csrf_token):
    p = me()
    other = Player(name='Stranger'); db.session.add(other); db.session.commit()
    n1 = Notification(player_id=p.id, message='one'); n2 = Notification(player_id=p.id, message='two')
    theirs = Notification(player_id=other.id, message='not yours')
    db.session.add_all([n1, n2, theirs]); db.session.commit()

    data = auth_client.get('/api/notifications/all').get_json()
    assert {n['message'] for n in data} == {'one', 'two'}

    auth_client.post('/api/notifications/mark_read', json={'ids': [n1.id, theirs.id, 'junk']}, headers=hdr(csrf_token))
    db.session.expire_all()
    assert n1.is_read and not n2.is_read and not theirs.is_read
    assert auth_client.post('/api/notifications/mark_read', json={'ids': 'nope'}, headers=hdr(csrf_token)).get_json()['success']

    auth_client.post('/api/notifications/mark_read_all', headers=hdr(csrf_token))
    db.session.expire_all()
    assert n2.is_read and not theirs.is_read

    auth_client.post('/api/notifications/clear', headers=hdr(csrf_token))
    assert Notification.query.filter_by(player_id=p.id).count() == 0
    assert Notification.query.filter_by(player_id=other.id).count() == 1


# --- web push API ---

SUB = {'endpoint': 'https://fcm.googleapis.com/fcm/send/abc', 'keys': {'p256dh': 'key', 'auth': 'secret'}}


def test_push_subscribe_validation(auth_client, csrf_token):
    for bad in ({}, {'endpoint': 'x'}, {'endpoint': 'x', 'keys': 'nope'}, {'endpoint': 'x', 'keys': {'p256dh': 'k'}}):
        assert auth_client.post('/api/notifications/subscribe', json=bad, headers=hdr(csrf_token)).status_code == 400


def test_push_subscribe_only_accepts_real_push_services(auth_client, csrf_token):
    """The server POSTs to the endpoint: anything but a browser push service would be an SSRF hole."""
    keys = SUB['keys']
    for url in ('http://fcm.googleapis.com/x', 'https://169.254.169.254/latest/meta-data', 'https://localhost/x',
                'https://fcm.googleapis.com.evil.example/x', 'https://evilfcm.googleapis.com.example/x',
                'https://fcm.googleapis.com:8443/x', 'https://fcm.googleapis.com:99999/x', 'https://[::1]/x',
                'https://push.example/abc'):
        r = auth_client.post('/api/notifications/subscribe', json={'endpoint': url, 'keys': keys}, headers=hdr(csrf_token))
        assert r.status_code == 400, url
    for url in ('https://fcm.googleapis.com/fcm/send/a', 'https://updates.push.services.mozilla.com/wpush/v2/b',
                'https://web.push.apple.com/c', 'https://wns2-par02p.notify.windows.com/w/?token=d'):
        r = auth_client.post('/api/notifications/subscribe', json={'endpoint': url, 'keys': keys}, headers=hdr(csrf_token))
        assert r.status_code == 200, url
    assert PushSubscription.query.count() == 4


def test_push_subscribe_and_rebind(auth_client, app, csrf_token):
    assert auth_client.post('/api/notifications/subscribe', json=SUB, headers=hdr(csrf_token)).get_json()['success']
    sub = PushSubscription.query.one()
    assert sub.player_id == me().id
    # Same device endpoint registered by another account moves to the current user
    other = Player(name='PrevOwner'); db.session.add(other); db.session.commit()
    sub.player_id = other.id; db.session.commit()
    auth_client.post('/api/notifications/subscribe', json=SUB, headers=hdr(csrf_token))
    db.session.expire_all()
    assert PushSubscription.query.one().player_id == me().id
    # The browser re-subscribed with fresh keys: they replace the stored ones
    fresh = {**SUB, 'keys': {'p256dh': 'new-p256dh', 'auth': 'new-auth'}}
    auth_client.post('/api/notifications/subscribe', json=fresh, headers=hdr(csrf_token))
    db.session.expire_all()
    assert (PushSubscription.query.one().p256dh, PushSubscription.query.one().auth) == ('new-p256dh', 'new-auth')


def test_push_unsubscribe(auth_client, app, csrf_token):
    assert auth_client.post('/api/notifications/unsubscribe', json={}, headers=hdr(csrf_token)).status_code == 400
    assert auth_client.post('/api/notifications/unsubscribe', json={'endpoint': 'nope'}, headers=hdr(csrf_token)).status_code == 404

    other = Player(name='Owner'); db.session.add(other); db.session.commit()
    db.session.add(PushSubscription(player_id=other.id, endpoint='https://push.example/other', p256dh='k', auth='a'))
    db.session.commit()
    # Cannot remove someone else's subscription
    assert auth_client.post('/api/notifications/unsubscribe', json={'endpoint': 'https://push.example/other'},
                            headers=hdr(csrf_token)).status_code == 404

    auth_client.post('/api/notifications/subscribe', json=SUB, headers=hdr(csrf_token))
    r = auth_client.post('/api/notifications/unsubscribe', json={'endpoint': SUB['endpoint']}, headers=hdr(csrf_token))
    assert r.get_json()['success']
    assert PushSubscription.query.count() == 1


def test_service_worker_and_vapid_key(client, monkeypatch):
    r = client.get('/service-worker.js')
    assert r.status_code == 200 and r.mimetype == 'application/javascript'
    r.close()
    monkeypatch.delenv('VAPID_PRIVATE_KEY', raising=False)
    r = client.get('/api/vapid_public_key')
    assert r.status_code == 503 and 'not configured' in r.get_json()['error']
    from .test_services_extra import _vapid_keys
    priv, pub, _ = _vapid_keys()
    monkeypatch.setenv('VAPID_PRIVATE_KEY', priv)
    monkeypatch.setenv('VAPID_PUBLIC_KEY', 'stale-key')
    assert client.get('/api/vapid_public_key').get_json() == {'public_key': pub}


def test_push_test_route(auth_client, app, csrf_token, monkeypatch):
    from unittest.mock import patch
    from .test_services_extra import _vapid_keys
    monkeypatch.setenv('VAPID_PRIVATE_KEY', _vapid_keys()[0])
    post = lambda: auth_client.post('/api/notifications/test', headers={'X-CSRFToken': csrf_token})
    r = post()
    assert r.status_code == 404 and r.get_json()['devices'] == 0
    me = Player.query.filter_by(name='AuthUser').first()
    db.session.add(PushSubscription(player_id=me.id, endpoint='https://fcm.googleapis.com/x', p256dh='k', auth='a'))
    db.session.commit()
    with patch('app.services.webpush') as wp:
        r = post()
    assert r.status_code == 200 and r.get_json()['sent'] == 1
    assert 'Notifications are working' in wp.call_args.kwargs['data']
    from pywebpush import WebPushException
    from types import SimpleNamespace
    with patch('app.services.webpush', side_effect=WebPushException('x', response=SimpleNamespace(status_code=403))):
        r = post()
    assert r.status_code == 502 and r.get_json()['errors'] == ['fcm.googleapis.com: 403']
    from app.models import Notification
    assert Notification.query.count() == 0  # test sends don't spam the inbox


def test_settings_has_push_controls(auth_client):
    page = auth_client.get('/').data.decode()
    assert 'id="btnTestNotifications"' in page and 'id="notifyHelp"' in page and 'js/push.js' in page
    assert 'subscribeUser' not in page


# --- settings & sleep ---

def test_update_settings(auth_client, app, csrf_token):
    r = auth_client.post('/update_settings', json={'audio': False, 'music': False, 'volume': '0.2', 'popups': 0},
                         headers=hdr(csrf_token))
    assert r.get_json()['success']
    p = me()
    assert (p.settings_audio, p.settings_music, p.settings_volume, p.settings_popups) == (False, False, 0.2, False)


def test_update_settings_rejects_bad_values(auth_client, app, csrf_token):
    for bad in ('loud', 'nan', [1]):
        r = auth_client.post('/update_settings', json={'volume': bad}, headers=hdr(csrf_token))
        assert r.status_code == 400
    auth_client.post('/update_settings', json={'volume': 7, 'audio': 'yes'}, headers=hdr(csrf_token))
    p = me()
    assert (p.settings_volume, p.settings_audio) == (1.0, True)   # clamped / coerced, no 500


def test_popups_off_turns_system_popups_into_toasts(auth_client, app):
    p = me(); p.settings_popups = False; db.session.commit()
    page = auth_client.get('/').data
    assert b'window.popupsEnabled = false' in page


def test_track_sleep_conditions(auth_client, app, csrf_token):
    for hours, condition, streak in (('8', 'WELL RESTED', 1), ('6.5', 'NORMAL', 1), ('4', 'TIRED', 0)):
        p = me(); p.last_sleep_log_date = None; db.session.commit()
        auth_client.post('/track_sleep', data={'hours': hours, 'csrf_token': csrf_token})
        p = me()
        assert (p.condition, p.sleep_streak) == (condition, streak), hours


# --- class selection ---

def test_job_qualification_guards(auth_client, app):
    page = auth_client.get('/job_qualification', follow_redirects=True).data
    assert b'Level 10 Required' in page
    p = me(); p.job_class = 'Mage'; db.session.commit()
    page = auth_client.get('/job_qualification', follow_redirects=True).data
    assert b'already chosen a path' in page
    assert auth_client.get('/job_test').status_code == 302


# --- dashboard ---

def test_dashboard_runs_daily_reset(auth_client, app):
    p = me(); p.last_daily_reset = datetime.now(timezone.utc) - timedelta(days=2); db.session.commit()
    page = auth_client.get('/').data
    assert b'DAILY RESET' in page


# --- auth edge cases ---

def _register(client, token, name, pw, confirm=None):
    return client.post('/register', data={'username': name, 'password': pw, 'confirm': pw if confirm is None else confirm,
                                          'csrf_token': token}, follow_redirects=True).data


def test_register_errors(client, app, csrf_token):
    assert b'Passwords do not match' in _register(client, csrf_token, 'Hunter', 'password1', 'password2')
    assert b'at least 8 characters' in _register(client, csrf_token, 'Hunter', '')
    assert b'at least 8 characters' in _register(client, csrf_token, 'Hunter', '1234567')
    assert b'1-50 characters' in _register(client, csrf_token, 'x' * 51, 'password1')
    assert Player.query.count() == 0
    assert b'Registration Complete' in _register(client, csrf_token, '  Hunter  ', 'password1')
    assert Player.query.filter_by(name='Hunter').count() == 1  # name was trimmed
    assert b'already taken' in _register(client, csrf_token, 'Hunter', 'password1')


def test_login_errors_and_logged_in_redirects(client, app, csrf_token):
    p = Player(name='Known'); p.set_password('right'); db.session.add(p); db.session.commit()
    page = client.post('/login', data={'username': 'Known', 'password': 'wrong', 'csrf_token': csrf_token}).data
    assert b'Invalid Credentials' in page
    page = client.post('/login', data={'username': 'Nobody', 'password': 'x', 'csrf_token': csrf_token}).data
    assert b'Invalid Credentials' in page

    client.post('/login', data={'username': 'Known', 'password': 'right', 'csrf_token': csrf_token})
    assert client.get('/login').status_code == 302
    assert client.get('/register').status_code == 302


def test_login_is_throttled_after_repeated_failures(client, app, csrf_token):
    """Password guessing stops after MAX_FAILURES wrong tries for one name, even with the right password."""
    from app import login_guard
    p = Player(name='Known'); p.set_password('right'); db.session.add(p); db.session.commit()
    for _ in range(login_guard.MAX_FAILURES):
        client.post('/login', data={'username': 'Known', 'password': 'guess', 'csrf_token': csrf_token})
    r = client.post('/login', data={'username': 'known ', 'password': 'right', 'csrf_token': csrf_token})
    assert r.status_code == 429 and b'Too many failed attempts' in r.data
    assert client.get('/login').status_code == 200            # still logged out

    # Other names are unaffected, and the block lifts in the next window
    assert not login_guard.is_blocked('Someone else')
    from datetime import datetime, timedelta, timezone
    later = datetime.now(timezone.utc) + timedelta(minutes=login_guard.WINDOW_MINUTES)
    assert not login_guard.is_blocked('Known', now=later)


def test_successful_login_clears_failures(client, app, csrf_token):
    from app import login_guard
    p = Player(name='Known'); p.set_password('right'); db.session.add(p); db.session.commit()
    for _ in range(login_guard.MAX_FAILURES - 1):
        client.post('/login', data={'username': 'Known', 'password': 'guess', 'csrf_token': csrf_token})
    client.post('/login', data={'username': 'Known', 'password': 'right', 'csrf_token': csrf_token})
    client.post('/logout', data={'csrf_token': csrf_token})
    assert client.get('/').status_code == 302                    # really logged out
    page = client.post('/login', data={'username': 'Known', 'password': 'guess', 'csrf_token': csrf_token}).data
    assert b'Invalid Credentials' in page                        # this failure counted...
    assert not login_guard.is_blocked('Known')                   # ...but the count restarted at login


def test_unknown_name_still_checks_a_password_hash(client, app, csrf_token, monkeypatch):
    """Unknown names must cost a hash check too, or response times reveal which names exist."""
    import werkzeug.security
    calls = []
    real = werkzeug.security.check_password_hash
    monkeypatch.setattr(werkzeug.security, 'check_password_hash', lambda h, pw: calls.append(1) or real(h, pw))
    client.post('/login', data={'username': 'Nobody', 'password': 'x', 'csrf_token': csrf_token})
    assert calls


def test_login_requires_csrf_token(client, app):
    p = Player(name='Known'); p.set_password('right'); db.session.add(p); db.session.commit()
    r = client.post('/login', data={'username': 'Known', 'password': 'right'})
    assert r.status_code == 400


def test_delete_account(auth_client, app):
    token = get_csrf_from_response(auth_client.get('/'))
    page = auth_client.post('/delete_account', data={'csrf_token': token, 'password': 'wrong'},
                            follow_redirects=True).data
    assert b'Account NOT deleted' in page and Player.query.filter_by(name='AuthUser').count() == 1
    page = auth_client.post('/delete_account', data={'csrf_token': token, 'password': 'password'},
                            follow_redirects=True).data
    assert b'Account Deleted' in page
    assert Player.query.filter_by(name='AuthUser').count() == 0


def test_growth_chart_shows_the_latest_30_days(auth_client, app):
    """asc + limit(30) showed the first 30 days ever, so the chart froze after a month of use."""
    import re
    p = me()
    today = datetime.now(timezone.utc).date()
    for i in range(45):
        db.session.add(DailySnapshot(player_id=p.id, date=today - timedelta(days=i), level=1, xp=0,
                                     total_stats=1000 - i, quests_completed=0))
    db.session.commit()
    page = auth_client.get('/analytics').get_data(as_text=True)
    labels = re.search(r'labels: (\[[^\]]*\])', page[page.index('new Chart(ctxGrowth'):]).group(1)
    assert today.strftime('%d/%m') in labels and (today - timedelta(days=29)).strftime('%d/%m') in labels
    assert (today - timedelta(days=30)).strftime('%d/%m') not in labels
    assert labels.index((today - timedelta(days=29)).strftime('%d/%m')) < labels.index(today.strftime('%d/%m'))


# --- security headers, cookies, redirects ---

def test_security_headers(client, app):
    r = client.get('/login')
    assert r.headers['X-Content-Type-Options'] == 'nosniff'
    assert r.headers['X-Frame-Options'] == 'DENY'
    csp = r.headers['Content-Security-Policy']
    assert "frame-ancestors 'none'" in csp and "object-src 'none'" in csp and "connect-src 'self'" in csp
    assert "script-src 'self' 'unsafe-inline';" in csp                # no CDN may run scripts here
    assert 'Strict-Transport-Security' not in r.headers          # local http: no HSTS
    assert 'Content-Security-Policy' not in client.get('/manifest.webmanifest').headers  # HTML only

    app.config['HTTPS_ONLY'] = True
    assert client.get('/login').headers['Strict-Transport-Security'].startswith('max-age=')


def test_cookies_are_https_only_on_render(monkeypatch):
    import importlib
    import config
    monkeypatch.setenv('RENDER', 'true')
    monkeypatch.delenv('COOKIE_SECURE', raising=False)
    try:
        cfg = importlib.reload(config).Config
        assert cfg.SESSION_COOKIE_SECURE and cfg.REMEMBER_COOKIE_SECURE and cfg.HTTPS_ONLY
        assert cfg.SESSION_COOKIE_SAMESITE == 'Lax'
        monkeypatch.setenv('COOKIE_SECURE', '0')
        assert not importlib.reload(config).Config.SESSION_COOKIE_SECURE
    finally:
        monkeypatch.delenv('RENDER'); monkeypatch.delenv('COOKIE_SECURE', raising=False)
        importlib.reload(config)


def test_back_redirect_works_behind_an_https_proxy(auth_client, app, csrf_token):
    """The app sees http:// behind Render's proxy while the browser's Referer is https://: same host = same site."""
    r = auth_client.post('/rival/clear', data={'csrf_token': csrf_token},
                         headers={'Referer': 'https://localhost/leaderboard?view=all'})
    assert r.headers['Location'] == 'https://localhost/leaderboard?view=all'
    for foreign in ('https://evil.example/x', 'https://localhost.evil.example/x', 'javascript://localhost/%0aalert(1)'):
        r = auth_client.post('/rival/clear', data={'csrf_token': csrf_token}, headers={'Referer': foreign})
        assert r.headers['Location'] == '/leaderboard', foreign


def test_oversized_input_is_trimmed_or_refused(auth_client, app, csrf_token):
    """Strict MySQL (TiDB) rejects text longer than its column, so trim before saving; huge bodies are refused."""
    q = Quest(title='Short', rank='E', player=me()); db.session.add(q); db.session.commit()
    auth_client.post(f'/edit_quest/{q.id}', data={'title': '  ' + 'T' * 300, 'csrf_token': csrf_token})
    assert db.session.get(Quest, q.id).title == 'T' * 100
    auth_client.post(f'/edit_quest/{q.id}', data={'title': '   ', 'csrf_token': csrf_token})
    assert db.session.get(Quest, q.id).title == 'T' * 100          # blank title ignored

    p = me(); p.coins = 1000; db.session.commit()
    auth_client.post('/update_penalty', data={'penalty_description': 'P' * 400, 'csrf_token': csrf_token})
    assert len(me().penalty_description) == 255

    n = Notification(player_id=me().id, message='M' * 400); db.session.add(n); db.session.commit()
    assert len(n.message) == 255 and n.message.endswith('…')

    r = auth_client.post('/add_quest', data={'title': 'x', 'description': 'D' * (2 * 1024 * 1024),
                                             'csrf_token': csrf_token})
    assert r.status_code == 413


def test_static_files_are_versioned_and_cached(client, app):
    import re
    page = client.get('/login').data.decode()
    css = re.search(r'href="(/static/css/style\.css\?v=[0-9a-f]+)"', page)
    assert css, 'static URLs carry a version'
    r = client.get(css.group(1))
    assert r.status_code == 200 and 'max-age=31536000' in r.headers['Cache-Control'] and 'immutable' in r.headers['Cache-Control']
    r.close()
    r = client.get('/static/css/style.css')                      # unversioned: revalidated as before
    assert 'max-age=31536000' not in r.headers.get('Cache-Control', '')
    r.close()
    r = client.get('/service-worker.js')
    assert 'max-age=31536000' not in r.headers.get('Cache-Control', '')
    r.close()


def test_templates_load_no_third_party_scripts(app):
    """Libraries live in static/vendor/: a compromised CDN can't inject code into every page."""
    import pathlib, re
    templates = pathlib.Path(app.root_path) / 'templates'
    for path in templates.rglob('*.html'):
        for src in re.findall(r'<script[^>]+src="([^"]+)"', path.read_text()):
            assert not re.match(r'(https?:)?//', src), f'{path.name}: {src}'
    vendor = pathlib.Path(app.static_folder) / 'vendor'
    assert (vendor / 'chart-4.6.3.umd.min.js').read_text().startswith('/*!\n * Chart.js v4.6.3')
    assert (vendor / 'canvas-confetti-1.6.0.js').read_text().startswith('// canvas-confetti v1.6.0')
