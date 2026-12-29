"""
Let the database sleep when nobody uses the app.

TiDB Cloud charges an instance for being awake, not only for queries: with a connection open, its own
background work used 15-30 request units per second around the clock in December 2026 (the app's
queries: about 0.1). A normal connection pool keeps connections open forever, and that alone used up
the free 50M units a month. So connections stay open while the app is in use (no reconnecting on
every page) and are closed after a minute without any.
"""
import os
import threading
import time

from sqlalchemy import event
from sqlalchemy.exc import DisconnectionError

IDLE_SECONDS = 60
PING_AFTER_SECONDS = 15


def close_when_idle(engine, idle_seconds=IDLE_SECONDS):
    """Close `engine`'s pooled connections once none has been used for `idle_seconds`."""
    lock = threading.Lock()
    state = {'last_used': 0.0, 'watcher': None}   # watcher: pid of the process whose timer is running

    def start_timer(seconds):
        timer = threading.Timer(seconds, check)
        timer.daemon = True
        timer.start()

    def check():
        with lock:
            left = state['last_used'] + idle_seconds - time.monotonic()
            if left > 0 or engine.pool.checkedout():
                start_timer(left if left > 0 else idle_seconds)
                return
            state['watcher'] = None
        engine.dispose()

    @event.listens_for(engine, 'checkout')
    def test_after_a_pause(dbapi_connection, connection_record, connection_proxy):
        # A hosted database may drop a quiet connection. pool_pre_ping tests before EVERY use, which is an
        # extra round trip on every page; one used seconds ago doesn't need it.
        used_at = connection_record.info.get('used_at')
        if used_at is not None and time.monotonic() - used_at > PING_AFTER_SECONDS:
            try:
                engine.dialect.do_ping(dbapi_connection)
            except engine.dialect.dbapi.Error as exc:
                raise DisconnectionError() from exc   # SQLAlchemy retries with a new connection

    @event.listens_for(engine, 'checkin')
    def used(dbapi_connection, connection_record):
        connection_record.info['used_at'] = time.monotonic()
        with lock:
            state['last_used'] = time.monotonic()
            if state['watcher'] != os.getpid():   # none yet, or a gunicorn fork (timers don't survive it)
                state['watcher'] = os.getpid()
                start_timer(idle_seconds)
