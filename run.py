import os
import time
from dotenv import load_dotenv

# Load environment variables BEFORE importing app to ensure Config gets DATABASE_URL
load_dotenv()

# On by default for local work only: the debugger lets anyone who can open the site run code on the server
debug_mode = os.environ.get('FLASK_DEBUG', 'False' if os.environ.get('RENDER') else 'True').lower() in ['true', '1', 't']
if __name__ == '__main__' and debug_mode:
    # The debug reloader runs a watcher + a serving child; background jobs run only in the child
    os.environ['SHADOW_RELOADER'] = '1'

from app import create_app
from app.extensions import db
from app.services import seed_database
from app.schema_upgrades import (SchemaPermissionError, create_tables, database_is_set_up, mark_database_set_up,
                                 run_schema_upgrades)

# Background jobs are registered inside create_app (app/tasks.py), so they also run under gunicorn
# (wsgi.py imports this module, so the block below is skipped there).
app = create_app()


def init_database():
    """
    Create tables, apply schema upgrades and seed the shop, ONE process at a time.
    gunicorn starts several workers that each import this module; without the lock they race
    to CREATE the same new tables ("table already exists" crashes the deploy) and can insert
    duplicate shop items. Later workers wait, then find everything already in place.
    """
    import fcntl
    import tempfile
    lock_path = os.path.join(tempfile.gettempdir(), 'shadow_os_db_init.lock')
    with open(lock_path, 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # blocks until other workers finish
        try:
            with app.app_context():
                if database_is_set_up():
                    db.engine.dispose()   # see below: never share a connection with a forked worker
                    return
                create_tables()  # create_all, tolerant of users without the REFERENCES privilege
                run_schema_upgrades()
                seed_database()
                mark_database_set_up()
                # Close the startup connections: gunicorn may fork workers from this process, and a
                # connection (TLS session) shared by two processes corrupts both ("bad record mac").
                db.session.remove()
                db.engine.dispose()
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def database_quota_used_up():
    """TiDB refuses every connection once the month's free quota is spent, until it is raised or reset."""
    from sqlalchemy.exc import OperationalError
    with app.app_context():
        try:
            db.engine.connect().close()
        except OperationalError as exc:
            if 'quota' in str(exc.orig).lower():
                return True
            raise  # anything else (wrong password, wrong host): fail the deploy, as before
    return False


RETRY_SECONDS = 60
_database_ready = False
_next_try = 0.0


def prepare_database():
    """
    init_database() once the database accepts connections. With the quota used up the app still starts
    (pages say the database is unavailable) and tries again with the first request of each minute, so
    a deploy or restart during an outage works and the app recovers by itself.

    The same goes for an upgrade this database user isn't allowed to make. Exiting then made gunicorn
    restart the worker twice a second for as long as it took: every request hung (the cron that wakes
    the app included) and the restarts kept the database awake.
    """
    global _database_ready, _next_try
    if _database_ready or time.monotonic() < _next_try:
        return
    _next_try = time.monotonic() + RETRY_SECONDS
    if database_quota_used_up():
        print(">> DATABASE: usage quota used up, connections refused. Starting without it; will retry.", flush=True)
        return
    try:
        init_database()
    except SchemaPermissionError as exc:
        print("\n" + "=" * 78 + f"\n>> SCHEMA UPDATE NEEDED: {exc}\n>> The app runs meanwhile, but pages that need "
              "the update will say the database is down. It looks again every minute.\n" + "=" * 78 + "\n", flush=True)
        with app.app_context():
            db.session.remove()
            db.engine.dispose()   # never share a connection with a forked worker
        return
    _database_ready = True


app.before_request(prepare_database)
prepare_database()

if __name__ == '__main__':
    app.run(debug=debug_mode)
