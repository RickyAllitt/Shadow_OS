from flask import Blueprint, render_template, redirect, url_for, request, flash, session
from flask_login import login_user, logout_user, login_required, current_user
from app.models import Player
from app.extensions import db
from app.services import calculate_xp_required

bp = Blueprint('auth', __name__)

MIN_PASSWORD_LENGTH = 8
INVITE_GUARD_NAME = '#invite-code'   # wrong invite codes share one login_guard counter


def invite_code():
    """Registration needs this code when INVITE_CODE is set; without it anyone can sign up."""
    import os
    return (os.environ.get('INVITE_CODE') or '').strip()
_dummy_hash = {}


def _burn_hash_time(password):
    """Check the password against a throwaway hash, so an unknown name takes as long as a wrong password
    (otherwise the response time tells an attacker which hunter names exist)."""
    from flask import current_app
    from werkzeug.security import check_password_hash, generate_password_hash
    method = current_app.config.get('PASSWORD_HASH_METHOD') or 'scrypt'
    if method not in _dummy_hash:
        _dummy_hash[method] = generate_password_hash('not-a-real-password', method=method)
    check_password_hash(_dummy_hash[method], password or '')


@bp.route('/login', methods=['GET', 'POST'])
def login():
    if current_user.is_authenticated:
        return redirect(url_for('main.dashboard'))
        
    if request.method == 'POST':
        from app import login_guard
        username = (request.form.get('username') or '').strip()
        password = request.form.get('password')

        if login_guard.is_blocked(username):
            flash(f'Too many failed attempts. Try again in {login_guard.WINDOW_MINUTES} minutes.', 'error')
            return render_template('login.html'), 429

        user = Player.query.filter_by(name=username).first() if username else None
        if user is None:
            _burn_hash_time(password)

        if user and user.check_password(password):
            login_guard.clear(username)
            if user.needs_rehash():
                user.set_password(password)  # Upgrade legacy SHA-256 hash
                db.session.commit()
            session.permanent = True        # dated cookie: survives closing the app
            login_user(user, remember=True) # backup cookie that restores the login if the session one is lost
            flash('System Access Granted.', 'success')
            return redirect(url_for('main.dashboard'))
        else:
            login_guard.record_failure(username)
            flash('Access Denied: Invalid Credentials.', 'error')
            
    return render_template('login.html')

@bp.route('/register', methods=['GET', 'POST'])
def register():
    if current_user.is_authenticated:
        return redirect(url_for('main.dashboard'))
        
    if request.method == 'POST':
        username = (request.form.get('username') or '').strip()
        password = request.form.get('password') or ''
        confirm = request.form.get('confirm') or ''

        required = invite_code()
        if required:
            import hmac
            from app import login_guard
            if login_guard.is_blocked(INVITE_GUARD_NAME):
                flash(f'Too many wrong invite codes. Try again in {login_guard.WINDOW_MINUTES} minutes.', 'error')
                return render_template('register.html', invite_required=True), 429
            given = (request.form.get('invite_code') or '').strip()
            if not hmac.compare_digest(given.encode(), required.encode()):
                login_guard.record_failure(INVITE_GUARD_NAME)
                flash('Error: Wrong invite code. Ask the admin for one.', 'error')
                return redirect(url_for('auth.register'))

        if not username or len(username) > 50:
            flash('Error: Hunter name must be 1-50 characters.', 'error')
            return redirect(url_for('auth.register'))

        if len(password) < MIN_PASSWORD_LENGTH:
            flash(f'Error: Password must be at least {MIN_PASSWORD_LENGTH} characters.', 'error')
            return redirect(url_for('auth.register'))

        if password != confirm:
            flash('Error: Passwords do not match.', 'error')
            return redirect(url_for('auth.register'))
            
        if Player.query.filter_by(name=username).first():
            flash('Error: Hunter name already taken.', 'error')
            return redirect(url_for('auth.register'))
            
        new_user = Player(name=username)
        new_user.set_password(password)
        
        # Give starting stats
        new_user.level = 1
        new_user.xp = 0
        new_user.xp_required = calculate_xp_required(1)
        new_user.gold = 0
        # Device timezone (filled in by the browser); the daily reset is 01:00 there
        from app.services import is_valid_timezone, DEFAULT_TIMEZONE
        tz_name = (request.form.get('timezone') or '').strip()
        new_user.timezone = tz_name if is_valid_timezone(tz_name) else DEFAULT_TIMEZONE
        
        db.session.add(new_user)
        db.session.commit()
        
        flash('Registration Complete. Welcome, Hunter.', 'success')
        return redirect(url_for('auth.login'))
        
    return render_template('register.html', invite_required=bool(invite_code()))

@bp.route('/logout', methods=['POST'])   # POST + CSRF token: another site can't log you out with a link
@login_required
def logout():
    logout_user()
    flash('System Access Terminated.', 'success')
    return redirect(url_for('auth.login'))

@bp.route('/change_password', methods=['POST'])
@login_required
def change_password():
    from app import login_guard
    user = current_user._get_current_object()   # login_user() below needs the player, not the proxy to it
    new = request.form.get('new_password') or ''
    if login_guard.is_blocked(user.name):   # a borrowed phone must not become a password guesser
        flash(f'Too many wrong passwords. Try again in {login_guard.WINDOW_MINUTES} minutes.', 'error')
    elif not user.check_password(request.form.get('password')):
        login_guard.record_failure(user.name)
        flash('Password NOT changed: the current password is wrong.', 'error')
    elif len(new) < MIN_PASSWORD_LENGTH:
        flash(f'Password NOT changed: use at least {MIN_PASSWORD_LENGTH} characters.', 'error')
    elif new != (request.form.get('confirm') or ''):
        flash('Password NOT changed: the new passwords do not match.', 'error')
    else:
        user.set_password(new)
        user.session_version = (user.session_version or 0) + 1
        db.session.commit()
        login_user(user, remember=True)   # this device stays signed in; every other one is signed out
        flash('Password changed. Every other device has been signed out.', 'success')
    return redirect(url_for('main.dashboard'))

@bp.route('/delete_account', methods=['POST'])
@login_required
def delete_account():
    user = current_user
    from app import login_guard
    if login_guard.is_blocked(user.name) or not user.check_password(request.form.get('password')):
        login_guard.record_failure(user.name)
        flash('Account NOT deleted: wrong password.', 'error')
        return redirect(url_for('main.dashboard'))
    db.session.delete(user)
    db.session.commit()
    logout_user() # Ensure session is cleared
    flash('Account Deleted. Goodbye, Hunter.', 'success')
    return redirect(url_for('auth.login'))
