"""December 2026 audit: speed (fewer round trips, nothing personal on files) and security."""
import threading
import time

import pytest
from flask import Flask, session
from sqlalchemy import event

from app import request_guard, services as S
from app.extensions import db
from app.models import (ActivityEvent, Notification, Player, PushSubscription, Quest, Raid, RaidContribution, Title)
from .utils import get_csrf_from_response


def me():
    return Player.query.filter_by(name='AuthUser').first()


@pytest.fixture
def queries(app):
    seen = []
    def count(conn, cursor, statement, *args):
        seen.append(statement)
    event.listen(db.engine, 'before_cursor_execute', count)
    yield seen
    event.remove(db.engine, 'before_cursor_execute', count)


# --- round trips to the database ---

def test_dashboard_cost_does_not_grow_with_history(auth_client, app, queries):
    p = me()
    S.seed_titles()
    p.level, p.xp_required = 32, S.calculate_xp_required(32)
    for i in range(4):
        db.session.add(Quest(title=f'Measured {i}', player_id=p.id, metric_target=10, metric_unit='km'))
    db.session.commit()
    auth_client.get('/')                      # first visit: titles, gate...
    queries.clear()
    small = auth_client.get('/')
    first = len(queries)
    db.session.add_all([Quest(title=f'Old deed {i}', player_id=p.id, is_completed=True) for i in range(300)])
    db.session.commit()
    queries.clear()
    big = auth_client.get('/')
    assert len(queries) == first <= 16
    assert b'Old deed' not in big.data and abs(len(big.data) - len(small.data)) < 500


def test_completing_a_daily_is_cheap_and_counts_right(auth_client, app, csrf_token, queries):
    p = me()
    db.session.add_all([Quest(title=f'D{i}', player_id=p.id, is_daily=True, rank='E') for i in range(3)])
    db.session.commit()
    qid = Quest.query.filter_by(title='D0').first().id
    db.session.commit()
    queries.clear()
    r = auth_client.post(f'/complete/{qid}', data={'csrf_token': csrf_token})
    assert r.status_code == 302 and len(queries) <= 20
    assert b'Dailies 1/3' in auth_client.get('/').data


def test_history_comes_in_pages(auth_client, app):
    from datetime import datetime, timedelta
    p = me()
    db.session.add_all([Quest(title=f'Deed-{i:03}', player_id=p.id, is_completed=True,
                              completed_at=datetime(2026, 1, 1) + timedelta(hours=i)) for i in range(120)])
    db.session.commit()
    first, last = auth_client.get('/log').data.decode(), auth_client.get('/log?page=3').data.decode()
    assert first.count('class="log-row"') == 50 and 'Deed-119' in first and 'Deed-069' not in first
    assert 'OLDER' in first and 'NEWER' not in first
    assert last.count('class="log-row"') == 20 and 'Deed-000' in last and 'OLDER' not in last and 'NEWER' in last
    assert auth_client.get('/log?page=99').status_code == auth_client.get('/log?page=-5').status_code == 200


def test_title_list_is_kept_but_follows_changes(app, queries):
    S.seed_titles(); db.session.commit()
    names = [t.name for t in S.title_catalog()]
    queries.clear()
    assert [t.name for t in S.title_catalog()] == names and queries == []
    db.session.add(Title(name='New One', unlock_condition='level', unlock_value=5)); db.session.commit()
    assert 'New One' in [t.name for t in S.title_catalog()]


def test_expired_raids_close_when_the_dashboard_loads(auth_client, app):
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    live = Raid(title='Live raid', unit='km', target=10, ends_at=now + timedelta(days=1))
    dead = Raid(title='Dead raid', unit='km', target=10, ends_at=now - timedelta(days=1))
    db.session.add_all([live, dead]); db.session.flush()
    db.session.add(RaidContribution(raid_id=live.id, player_id=me().id, amount=4)); db.session.commit()
    page = auth_client.get('/').data.decode()
    assert 'Live raid' in page and '4/10 km' in page and 'Dead raid' not in page
    db.session.expire_all()
    assert Raid.query.filter_by(title='Dead raid').one().status == 'failed'


def test_page_carries_its_own_alerts(auth_client, app):
    p = me()
    db.session.add_all([Notification(player_id=p.id, message='</script><b>unread', is_read=False),
                        Notification(player_id=p.id, message='already read', is_read=True)])
    db.session.commit()
    page = auth_client.get('/goals').data.decode()
    alerts = page.split('id="unreadAlerts">')[1].split('</script>')[0]
    assert 'unread' in alerts and '<' not in alerts and 'already read' not in alerts
    assert len(auth_client.get('/api/notifications/all?unread=1').get_json()) == 1
    assert len(auth_client.get('/api/notifications/all').get_json()) == 2


def test_startup_checks_run_once_per_version(app, queries, monkeypatch):
    from app import schema_upgrades as U
    assert not U.database_is_set_up()
    U.mark_database_set_up()
    queries.clear()
    assert U.database_is_set_up() and len(queries) == 1
    monkeypatch.setattr(U, '_setup_mark', lambda: 'setup:another-version')
    assert not U.database_is_set_up()
    U.mark_database_set_up()
    assert U.database_is_set_up()


def test_activity_indexes_are_added_to_old_databases(app):
    from sqlalchemy import inspect, text
    from app.schema_upgrades import ACTIVITY_INDEXES, run_schema_upgrades
    with db.engine.begin() as conn:
        for name in ACTIVITY_INDEXES:
            conn.execute(text(f'DROP INDEX {name}'))
    run_schema_upgrades(); run_schema_upgrades()
    assert set(ACTIVITY_INDEXES) <= {ix['name'] for ix in inspect(db.engine).get_indexes('activity_event')}


# --- files are public, pages are personal ---

def test_files_never_carry_cookies_or_touch_the_database(auth_client, app, queries):
    page = auth_client.get('/goals')
    assert page.headers['Cache-Control'] == 'private, no-cache'
    queries.clear()
    for path in ('/static/css/style.css?v=abc', '/static/sounds/popup.mp3', '/service-worker.js',
                 '/manifest.webmanifest', '/offline'):
        r = auth_client.get(path)
        assert r.status_code == 200 and 'Set-Cookie' not in r.headers, path
        assert 'Cookie' not in r.headers.get('Vary', ''), path
        r.close()
    assert queries == []
    assert auth_client.get('/goals').status_code == 200   # and they don't sign anyone out


def test_static_version_follows_the_content(app):
    import hashlib, pathlib
    from flask import url_for
    with app.test_request_context():
        url = url_for('static', filename='css/variables.css')
    data = (pathlib.Path(app.static_folder) / 'css/variables.css').read_bytes()
    assert url.endswith('?v=' + hashlib.sha256(data).hexdigest()[:10])


# --- sign-in attempts ---

def test_sign_in_attempts_are_limited_before_the_database_is_touched(client, app, queries):
    token = get_csrf_from_response(client.get('/login'))
    def attempt(name):
        return client.post('/login', data={'username': name, 'password': 'x', 'csrf_token': token}).status_code
    assert {attempt(f'nobody{i}') for i in range(request_guard.AUTH_PER_ADDRESS)} == {200}
    queries.clear()
    assert attempt('nobody-else') == 429 and queries == []
    assert client.get('/login').status_code == 200


def test_attempt_limiter_windows_and_total():
    limiter = request_guard.AttemptLimiter()
    assert all(limiter.allow('a', now=i) for i in range(request_guard.AUTH_PER_ADDRESS))
    assert not limiter.allow('a', now=100) and limiter.allow('b', now=100)
    assert limiter.allow('a', now=request_guard.AUTH_WINDOW_SECONDS + 50)
    crowd = request_guard.AttemptLimiter()
    assert sum(crowd.allow(f'address {i}', now=1) for i in range(500)) == request_guard.AUTH_TOTAL


def test_visitor_address_behind_the_proxy(app, monkeypatch):
    headers = {'CF-Connecting-IP': '203.0.113.9', 'X-Forwarded-For': '198.51.100.1, 10.0.0.1'}
    with app.test_request_context(headers=headers, environ_base={'REMOTE_ADDR': '10.0.0.1'}):
        assert request_guard.client_address() == '10.0.0.1'       # not on Render: headers can be made up
        monkeypatch.setenv('RENDER', 'true')
        assert request_guard.client_address() == '203.0.113.9'


# --- one request at a time per player ---

def test_a_players_requests_queue_but_players_do_not_block_each_other():
    app = Flask(__name__)
    app.secret_key = 'x'
    request_guard.register_request_guard(app)
    running, overlaps = {}, []

    @app.route('/slow')
    def slow():
        who = session['_user_id']
        if running.get(who):
            overlaps.append(who)
        running[who] = True
        time.sleep(0.15)
        running[who] = False
        return 'ok'

    def visit(who):
        c = app.test_client()
        with c.session_transaction() as s:
            s['_user_id'] = who
        assert c.get('/slow').status_code == 200

    threads = [threading.Thread(target=visit, args=(who,)) for who in ('1', '1', '1', '2', '2', '3')]
    start = time.monotonic()
    [t.start() for t in threads]; [t.join() for t in threads]
    took = time.monotonic() - start
    assert overlaps == []
    assert 0.45 <= took < 0.8   # three in a row for player 1, the others meanwhile (0.9 one by one)


# --- change password ---

def _new_visit():
    """Tests share one app context, which remembers the player and form token of the last visit."""
    from flask import g
    for key in list(g):
        g.pop(key)


def _login(app, password):
    _new_visit()
    c = app.test_client()
    token = get_csrf_from_response(c.get('/login'))
    _new_visit()
    c.post('/login', data={'username': 'AuthUser', 'password': password, 'csrf_token': token})
    return c


def _signed_in(client):
    _new_visit()
    return client.get('/goals').status_code == 200


def test_changing_the_password_signs_other_devices_out(auth_client, app, csrf_token):
    phone = _login(app, 'password')
    assert _signed_in(phone) and _signed_in(auth_client)

    def change(old, new, again=None):
        _new_visit()
        return auth_client.post('/change_password', follow_redirects=True, data={
            'csrf_token': csrf_token, 'password': old, 'new_password': new, 'confirm': again or new}).data
    assert b'current password is wrong' in change('nope', 'longenough')
    assert b'at least 8 characters' in change('password', 'short')
    assert b'do not match' in change('password', 'longenough', 'different1')
    assert _signed_in(phone)

    assert b'Password changed' in change('password', 'a-better-one')
    assert _signed_in(auth_client) and not _signed_in(phone)
    assert not _signed_in(_login(app, 'password')) and _signed_in(_login(app, 'a-better-one'))


def test_login_cookie_ids(app):
    from app.models import load_user
    p = Player(name='P'); db.session.add(p); db.session.commit()
    assert p.get_id() == str(p.id) and load_user(str(p.id)) is p        # cookies from before this existed
    p.session_version = 2; db.session.commit()
    assert p.get_id() == f'{p.id}.2' and load_user(p.get_id()) is p
    assert load_user(str(p.id)) is load_user(f'{p.id}.1') is load_user('x') is load_user('1.x') is None


# --- odd input ---

@pytest.mark.parametrize('path', ['/calendar/0/1', '/calendar/99999/1', '/report/0001-01-01', '/report/9999-12-31'])
def test_impossible_dates_do_not_crash(auth_client, path):
    assert auth_client.get(path).status_code == 302


def test_impossible_ids_are_not_found(auth_client, app, csrf_token):
    p = me()
    db.session.add(Quest(title='Mine', player_id=p.id)); db.session.commit()
    qid = Quest.query.filter_by(title='Mine').one().id
    for path in ('/complete/99999999999999999999', '/edit_quest/9223372036854775808', '/profile/4294967296'):
        assert auth_client.get(path).status_code == 404
    huge = '99999999999999999999'
    assert auth_client.post('/skill/use', data={'target_id': huge, 'csrf_token': csrf_token}).status_code == 302
    auth_client.post(f'/edit_quest/{qid}', data={'title': 'Mine', 'progress': huge, 'due_date': '0001-01-01',
                                                 'csrf_token': csrf_token})
    db.session.expire_all()
    q = db.session.get(Quest, qid)
    assert q.progress == 100 and q.due_date is None


def test_nobody_can_touch_another_players_things(auth_client, app, csrf_token):
    from datetime import date
    from app.models import Gate, Goal, Inventory, PersonalReward, PurchaseLog, RewardItem, Shadow
    other = Player(name='Other', setup_complete=True)
    item = RewardItem(name='Sword', cost=1, item_type='equipment', slot='weapon')
    db.session.add_all([other, item]); db.session.flush()
    things = {
        'quest': Quest(title='Theirs', rank='S', player_id=other.id), 'bag': Inventory(player_id=other.id, item_id=item.id),
        'log': PurchaseLog(player_id=other.id, item_name='x', cost=1), 'shadow': Shadow(player_id=other.id, original_quest_name='x'),
        'gate': Gate(player_id=other.id, title='g', objectives='[]', week_start=date(2026, 12, 28), status='cleared'),
        'goal': Goal(player_id=other.id, title='g', target_value=9, unit='km'),
        'reward': PersonalReward(player_id=other.id, name='r', cost=1)}
    db.session.add_all(things.values()); db.session.commit()
    ids = {k: v.id for k, v in things.items()}

    def state():
        db.session.expire_all()
        return {t: sorted(map(repr, db.session.execute(db.metadata.tables[t].select().where(
            db.metadata.tables[t].c.player_id == other.id)).all()))
            for t in ('quest', 'inventory', 'purchase_log', 'shadow', 'gate', 'goal', 'personal_reward')}
    before = state()
    form = {'csrf_token': csrf_token, 'title': 'HACKED', 'rank': 'E', 'value': '5', 'quest_id': '1', 'amount': '1'}
    for path in ('/complete/{quest}', '/delete_quest/{quest}', '/edit_quest/{quest}', '/architect/breakdown/{quest}',
                 '/arise/{quest}', '/use_item/{bag}', '/equip_item/{bag}', '/unequip_item/{bag}', '/claim_purchase/{log}',
                 '/shadows/{shadow}/assign', '/gates/{gate}/enter', '/gates/{gate}/claim', '/gates/{gate}/decline',
                 '/goals/{goal}/edit', '/goals/{goal}/progress', '/goals/{goal}/achieve', '/goals/{goal}/reopen',
                 '/goals/{goal}/delete', '/rewards/{reward}/delete', '/rewards/{reward}/buy'):
        assert auth_client.post(path.format(**ids), data=form).status_code == 302, path
    assert state() == before


def test_texts_and_devices_are_capped(auth_client, app, csrf_token):
    auth_client.post('/add_quest', data={'title': 'Long', 'rank': 'E', 'description': 'x' * 50_000, 'csrf_token': csrf_token})
    assert len(Quest.query.filter_by(title='Long').one().description) == 5000
    for i in range(12):
        r = auth_client.post('/api/notifications/subscribe', headers={'X-CSRFToken': csrf_token}, json={
            'endpoint': f'https://fcm.googleapis.com/fcm/send/{i}', 'keys': {'p256dh': 'k', 'auth': 'a'}})
        assert r.status_code == 200
    ends = sorted(int(s.endpoint.rsplit('/', 1)[1]) for s in PushSubscription.query)
    assert ends == list(range(2, 12))


def test_debugger_is_off_on_render(tmp_path):
    import os, subprocess, sys
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = {k: v for k, v in os.environ.items() if k != 'FLASK_DEBUG'}
    env.update(DATABASE_URL=f'sqlite:///{tmp_path}/x.db', SECRET_KEY='x', SCHEDULER_ENABLED='0', RENDER='true')
    r = subprocess.run([sys.executable, '-c', 'import run; print("debug", run.debug_mode)'], cwd=root, env=env,
                       capture_output=True, text=True, timeout=60)
    assert 'debug False' in r.stdout, r.stderr


@pytest.mark.parametrize('url, verified', [
    ('mysql+pymysql://u:p@gateway01.eu-central-1.prod.aws.tidbcloud.com:4000/test', True),
    ('mysql+pymysql://u:p@tidbcloud.com.evil.example/test', False),
    ('mysql+pymysql://u:p@localhost/test', False),
    ('postgresql://u:p@db.example/test', False)])
def test_tidb_connections_check_the_certificate(url, verified):
    from config import engine_options
    options = engine_options(url)
    assert options.get('connect_args', {}).get('ssl_verify_identity', False) is verified
    assert options.get('pool_pre_ping', False) is url.startswith('postgresql')


# --- libraries ---

def test_a_push_is_really_encrypted_for_the_device(app, monkeypatch):
    """The real pywebpush, http-ece, py-vapid and cryptography, up to the network: catches a bad update."""
    import json
    import http_ece
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    from py_vapid import b64urlencode
    from types import SimpleNamespace
    device, secret = ec.generate_private_key(ec.SECP256R1()), b'0123456789abcdef'
    public = device.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    server = ec.generate_private_key(ec.SECP256R1()).private_numbers().private_value.to_bytes(32, 'big')
    monkeypatch.setenv('VAPID_PRIVATE_KEY', b64urlencode(server))
    sent = {}

    def post(url, data=None, headers=None, **_):
        sent.update(url=url, data=data, headers=headers)
        return SimpleNamespace(status_code=201, text='', headers={})
    monkeypatch.setattr(S, '_push_http', SimpleNamespace(post=post))
    p = Player(name='P'); db.session.add(p); db.session.flush()
    db.session.add(PushSubscription(player_id=p.id, endpoint='https://fcm.googleapis.com/fcm/send/abc',
                                    p256dh=b64urlencode(public), auth=b64urlencode(secret)))
    db.session.commit()
    result = S.trigger_push_notification(p.id, 'RAID CLEARED', 'Well done')
    assert result == {'devices': 1, 'sent': 1, 'errors': []}
    assert b'Well done' not in sent['data'] and 'vapid' in sent['headers']['authorization'].lower()
    plain = http_ece.decrypt(sent['data'], private_key=device, auth_secret=secret, version='aes128gcm')
    assert json.loads(plain) == {'title': 'RAID CLEARED', 'message': 'Well done', 'url': '/'}


def test_dependencies_are_pinned_with_checksums():
    import pathlib, re
    root = pathlib.Path(__file__).resolve().parent.parent
    for name in ('requirements.txt', 'requirements-dev.txt'):
        text = (root / name).read_text()
        assert '--only-binary :all:' in text       # never run a package's own setup script
        for block in re.split(r'\n(?=[a-z0-9])', text)[1:]:
            assert re.match(r'[a-z0-9._-]+==[\w.]+', block) and '--hash=sha256:' in block, block[:60]
    server = (root / 'requirements.txt').read_text()
    assert 'pytest' not in server and 'coverage' not in server
