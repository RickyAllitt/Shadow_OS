"""TiDB bills while a connection is open: idle ones are closed, busy ones are left alone."""
import time

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.pool import QueuePool

from app.db_idle import close_when_idle


@pytest.fixture
def pool(tmp_path):
    """An engine that closes connections after 0.3 s idle, and how many are open right now."""
    engine = create_engine(f'sqlite:///{tmp_path}/x.db', poolclass=QueuePool,
                           connect_args={'check_same_thread': False})
    counts = {'opened': 0, 'closed': 0}
    event.listen(engine, 'connect', lambda *a: counts.update(opened=counts['opened'] + 1))
    event.listen(engine, 'close', lambda *a: counts.update(closed=counts['closed'] + 1))
    close_when_idle(engine, idle_seconds=0.3)
    yield engine, counts
    engine.dispose()


def use(engine):
    with engine.connect() as conn:
        conn.execute(text('SELECT 1'))


def test_connections_are_reused_then_closed_and_reopened(pool):
    engine, counts = pool
    for _ in range(4):
        use(engine); time.sleep(0.15)          # in use: longer than 0.3 s in total, one connection
    assert counts == {'opened': 1, 'closed': 0}
    time.sleep(0.5)
    assert counts == {'opened': 1, 'closed': 1}
    use(engine)                                # the next visitor just opens a new one...
    assert counts['opened'] == 2
    time.sleep(0.6)
    assert counts['closed'] == 2               # ...which is closed in turn


def test_a_connection_in_use_is_never_closed(pool):
    engine, counts = pool
    use(engine)
    with engine.connect() as conn:
        time.sleep(0.7)
        assert conn.execute(text('SELECT 7')).scalar() == 7 and counts['closed'] == 0
    time.sleep(0.8)
    assert counts['closed'] == counts['opened'] == 1


def test_only_mysql_gets_it(monkeypatch):
    from app import create_app
    from config import Config
    watched = []
    monkeypatch.setattr('app.db_idle.close_when_idle', watched.append)
    for uri in ('sqlite:///:memory:', 'mysql+pymysql://u:p@db.invalid/test'):
        create_app(type('C', (Config,), {'TESTING': True, 'SQLALCHEMY_DATABASE_URI': uri, 'SQLALCHEMY_ENGINE_OPTIONS': {}}))
    assert [e.dialect.name for e in watched] == ['mysql']
