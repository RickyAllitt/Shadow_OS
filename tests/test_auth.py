from app.models import Player
from app.extensions import db

def test_password_hashing(app):
    """Test that passwords use a salted Werkzeug KDF hash."""
    with app.app_context():
        u = Player(name="SecureUser")
        u.set_password("secret")

        assert u.password_hash is not None
        assert u.password_hash != "secret"
        assert '$' in u.password_hash  # method$salt$hash format
        assert not u.needs_rehash()
        assert u.check_password("secret")
        assert not u.check_password("wrong")

def test_legacy_password_upgraded_on_login(client, app, csrf_token):
    """Accounts with the old SHA-256 hash can still log in and are rehashed."""
    import hashlib
    with app.app_context():
        u = Player(name="LegacyUser", setup_complete=True)
        u.salt = "abcd1234"
        u.password_hash = hashlib.sha256(("abcd1234" + "oldpass").encode()).hexdigest()
        db.session.add(u)
        db.session.commit()
        assert u.needs_rehash()
        assert not u.check_password("wrong")

    response = client.post('/login', data={
        'username': 'LegacyUser', 'password': 'oldpass', 'csrf_token': csrf_token
    }, follow_redirects=True)
    assert b"System Access Granted" in response.data

    with app.app_context():
        u = Player.query.filter_by(name="LegacyUser").first()
        assert u.salt is None
        assert not u.needs_rehash()
        assert u.check_password("oldpass")

def test_register_rejects_empty_credentials(client, app, csrf_token):
    response = client.post('/register', data={
        'username': '   ', 'password': '', 'confirm': '', 'csrf_token': csrf_token
    }, follow_redirects=True)
    assert b"Hunter name must be" in response.data
    with app.app_context():
        assert Player.query.count() == 0

def test_login_flow(client, app, csrf_token):
    """Test registration and login."""
    # Register
    response = client.post('/register', data={
        'username': 'NewHunter',
        'password': 'password123',
        'confirm': 'password123',
        'csrf_token': csrf_token
    }, follow_redirects=True)
    assert response.status_code == 200
    assert b"Registration Complete" in response.data
    
    # Login
    response = client.post('/login', data={
        'username': 'NewHunter',
        'password': 'password123',
        'csrf_token': csrf_token
    }, follow_redirects=True)
    assert response.status_code == 200
    assert b"System Access Granted" in response.data
    
    # Access Dashboard (Redirects to Setup)
    response = client.get('/', follow_redirects=True)
    assert response.status_code == 200
    assert b"INITIALIZE SYSTEM" in response.data
    
    # Logout
    assert client.get('/logout').status_code == 405              # a link or <img> can't log you out
    assert client.get('/', follow_redirects=True).status_code == 200
    response = client.post('/logout', data={'csrf_token': csrf_token}, follow_redirects=True)
    assert response.status_code == 200
    assert b"System Access Terminated" in response.data


def test_production_password_hashing_uses_scrypt(app):
    """Tests use a fast hash via PASSWORD_HASH_METHOD; real deployments keep Werkzeug's scrypt default."""
    app.config['PASSWORD_HASH_METHOD'] = None
    u = Player(name="ProdHash")
    u.set_password("secret")
    assert u.password_hash.startswith('scrypt:') and u.check_password("secret")


def test_login_survives_closing_the_app(client, app):
    """iOS drops undated cookies when the home-screen app closes; the login cookies must carry an expiry."""
    from datetime import datetime, timedelta, timezone
    from app.extensions import db
    from app.models import Player
    from tests.utils import get_csrf_from_response
    with app.app_context():
        u = Player(name='PhoneUser', setup_complete=True); u.set_password('pw')
        db.session.add(u); db.session.commit()
    token = get_csrf_from_response(client.get('/login'))
    resp = client.post('/login', data={'username': 'PhoneUser', 'password': 'pw', 'csrf_token': token})
    cookies = {c.split('=', 1)[0]: c for c in resp.headers.getlist('Set-Cookie')}
    assert 'Expires=' in cookies['session'] and 'Expires=' in cookies['remember_token']
    exp = client.get_cookie('remember_token').expires
    assert exp - datetime.now(timezone.utc) > timedelta(days=80)

    # Losing the session cookie (app evicted) still leaves you logged in through the remember cookie.
    # (The fixture keeps one app context for the whole test, so drop the per-context caches of the user and
    # the CSRF token: in production every request starts without them and must use the cookies.)
    from flask import g
    client.delete_cookie('session')
    g.pop('_login_user', None); g.pop('csrf_token', None)
    assert client.get('/').status_code == 200
    assert client.get_cookie('session') is not None   # a new session (and CSRF token) is issued

    # Logout clears both
    r = client.post('/logout', data={'csrf_token': get_csrf_from_response(client.get('/'))})  # token of the page shown
    assert r.status_code == 302
    assert client.get_cookie('remember_token') is None
    assert client.get('/').status_code == 302


def test_form_tokens_do_not_expire_after_an_hour(app):
    assert app.config['WTF_CSRF_TIME_LIMIT'] is None


def _register(client, token, name, invite=None):
    data = {'username': name, 'password': 'password1', 'confirm': 'password1', 'csrf_token': token}
    if invite is not None:
        data['invite_code'] = invite
    return client.post('/register', data=data, follow_redirects=True)


def test_registration_is_open_without_invite_code(client, app, csrf_token, monkeypatch):
    monkeypatch.delenv('INVITE_CODE', raising=False)
    assert b'name="invite_code"' not in client.get('/register').data
    assert b'Registration Complete' in _register(client, csrf_token, 'Open').data


def test_invite_code_required_when_set(client, app, csrf_token, monkeypatch):
    monkeypatch.setenv('INVITE_CODE', 'shadow-monarch')
    assert b'name="invite_code"' in client.get('/register').data
    for wrong in (None, '', 'guess'):
        assert b'Wrong invite code' in _register(client, csrf_token, 'Stranger', wrong).data
    assert Player.query.filter_by(name='Stranger').count() == 0
    assert b'Registration Complete' in _register(client, csrf_token, 'Friend', ' shadow-monarch ').data


def test_invite_code_guessing_is_throttled(client, app, csrf_token, monkeypatch):
    from app import login_guard
    monkeypatch.setenv('INVITE_CODE', 'shadow-monarch')
    for i in range(login_guard.MAX_FAILURES):
        _register(client, csrf_token, f'Guess{i}', f'guess{i}')
    r = _register(client, csrf_token, 'Lucky', 'shadow-monarch')
    assert r.status_code == 429 and b'Too many wrong invite codes' in r.data
    assert Player.query.filter_by(name='Lucky').count() == 0
