"""
Two guards that run before a request does any work.

1. One request at a time per player. The server handles several requests at once (gunicorn.conf.py),
   so one player's slow AI call never blocks another. But most actions read a value, change it and
   write it back: two at the same moment (a double tap on COMPLETE, two tabs after the daily reset)
   could pay twice. A player's own requests therefore wait for each other. Raids are shared, so
   everybody's contributions queue too. This works within one process; Render's free plan runs one.

2. A limit on sign-in and sign-up attempts per address, kept in memory. login_guard protects each
   hunter name, but every attempt still costs a password hash and wakes the database, which is billed:
   a script guessing made-up names could use up the month's quota.
"""
import os
import threading
import time
from collections import defaultdict, deque

from flask import flash, g, render_template, request, session

WAIT_SECONDS = 60
READ_ONLY = {'main.get_all_notifications', 'main.vapid_public_key'}   # safe to run alongside anything
SHARED = {'main.raid_log': 'raids', 'main.raid_cancel': 'raids', 'main.create_raid_route': 'raids'}

AUTH_ENDPOINTS = {'auth.login', 'auth.register'}
AUTH_WINDOW_SECONDS = 10 * 60
AUTH_PER_ADDRESS = 20
AUTH_TOTAL = 200          # everyone together: a backstop for attacks from many addresses


def client_address():
    """The visitor's address. Behind Render's proxy (Cloudflare) remote_addr is the proxy itself."""
    if os.environ.get('RENDER'):
        real = request.headers.get('CF-Connecting-IP') or request.headers.get('X-Forwarded-For', '').split(',')[0]
        if real.strip():
            return real.strip()[:64]
    return request.remote_addr or 'unknown'


class AttemptLimiter:
    def __init__(self):
        self._lock = threading.Lock()
        self._attempts = defaultdict(deque)

    def allow(self, address, now=None):
        """Count an attempt. False if this address, or everyone together, has made too many."""
        now = time.monotonic() if now is None else now
        with self._lock:
            for key in list(self._attempts):
                times = self._attempts[key]
                while times and now - times[0] > AUTH_WINDOW_SECONDS:
                    times.popleft()
                if not times:
                    del self._attempts[key]
            if len(self._attempts[address]) >= AUTH_PER_ADDRESS or \
                    sum(len(t) for t in self._attempts.values()) >= AUTH_TOTAL:
                return False
            self._attempts[address].append(now)
            return True


def register_request_guard(app):
    limiter = app.extensions['attempt_limiter'] = AttemptLimiter()
    locks, making = {}, threading.Lock()

    @app.before_request
    def limit_sign_in_attempts():
        if request.method == 'POST' and request.endpoint in AUTH_ENDPOINTS and not limiter.allow(client_address()):
            flash('Too many attempts. Try again in a few minutes.', 'error')
            return render_template('login.html'), 429

    @app.before_request
    def one_at_a_time_per_player():
        player = session.get('_user_id')
        if player is None or request.endpoint in READ_ONLY:
            return
        held = g.held_locks = []
        for key in filter(None, (f'player {player}', SHARED.get(request.endpoint))):
            with making:
                lock = locks.setdefault(key, threading.Lock())
            if lock.acquire(timeout=WAIT_SECONDS):
                held.append(lock)

    @app.teardown_request
    def next_in_line(_exc):
        for lock in reversed(g.pop('held_locks', [])):
            lock.release()
