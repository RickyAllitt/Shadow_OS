import os
from datetime import timedelta

# Handle Render's Postgres URL format and TiDB's MySQL format
database_url = os.environ.get('DATABASE_URL')

if database_url:
    # Render Postgres fix
    if database_url.startswith("postgres://"):
        database_url = database_url.replace("postgres://", "postgresql://", 1)
    
    # TiDB / MySQL fix: Ensure we use the pymysql driver
    # Handle "mysql://" (default) and "mysql+mysqldb://" (often provided by dashboards)
    elif "mysql://" in database_url:
        database_url = database_url.replace("mysql://", "mysql+pymysql://", 1)
    elif "mysql+mysqldb://" in database_url:
        database_url = database_url.replace("mysql+mysqldb://", "mysql+pymysql://", 1)

    # Clean up unsupported SSL arguments for pymysql
    if "ssl_mode=" in database_url:
        import re
        database_url = re.sub(r'ssl_mode=[^&]+&?', '', database_url)
        if database_url.endswith('?'): database_url = database_url[:-1]


_secret_key = os.environ.get('SECRET_KEY')
if not _secret_key:
    # Never fall back to a key committed to the repo. A random key keeps the app
    # running locally, but sessions are invalidated on every restart and are not
    # shared between gunicorn workers — always set SECRET_KEY in production.
    import secrets
    _secret_key = secrets.token_hex(32)
    print(">> WARNING: SECRET_KEY not set. Using a random per-process key; sessions will not persist.")


# Served over HTTPS (Render sets RENDER=true; COOKIE_SECURE=1/0 overrides): cookies are only ever sent
# over HTTPS, and browsers are told to always use HTTPS (HSTS). Off for local http:// development.
HTTPS_ONLY = (os.environ.get('COOKIE_SECURE') or ('1' if os.environ.get('RENDER') else '0')).lower() in ('1', 'true', 'yes')


def engine_options(url):
    """
    Hosted databases silently drop idle connections, so they're tested before use and recycled before
    the server's idle timeout. On MySQL/TiDB app/db_idle.py does the testing (only after a pause).
    """
    if not url:
        return {}
    options = {'pool_recycle': 280}
    if not url.startswith('mysql'):
        return {**options, 'pool_pre_ping': True}
    from urllib.parse import urlsplit
    if (urlsplit(url).hostname or '').endswith('.tidbcloud.com'):
        # Encrypt AND check who's answering. Without a CA, PyMySQL encrypts but accepts any certificate, so
        # someone in between could pose as the database and collect its password and everybody's data.
        import certifi
        options['connect_args'] = {'ssl_ca': certifi.where(), 'ssl_verify_cert': True, 'ssl_verify_identity': True}
    return options


class Config:
    SECRET_KEY = _secret_key
    SQLALCHEMY_DATABASE_URI = database_url or 'sqlite:///system.db'
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLALCHEMY_ENGINE_OPTIONS = engine_options(database_url)

    # Stay logged in on phones. Without an expiry the login cookie only lives for the "browser session",
    # which iOS ends every time the home-screen app is closed. Both cookies renew on each visit,
    # so you're only logged out after LOGIN_DAYS without opening the app (or by pressing logout).
    LOGIN_DAYS = 90
    PERMANENT_SESSION_LIFETIME = timedelta(days=LOGIN_DAYS)
    REMEMBER_COOKIE_DURATION = timedelta(days=LOGIN_DAYS)
    REMEMBER_COOKIE_REFRESH_EACH_REQUEST = True
    REMEMBER_COOKIE_HTTPONLY = True
    REMEMBER_COOKIE_SAMESITE = 'Lax'
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = 'Lax'
    SESSION_COOKIE_SECURE = HTTPS_ONLY
    REMEMBER_COOKIE_SECURE = HTTPS_ONLY
    HTTPS_ONLY = HTTPS_ONLY
    # No legitimate form or JSON body comes close; caps memory use and the size of stored text
    MAX_CONTENT_LENGTH = 1024 * 1024
    # Form tokens last as long as the login instead of 1 hour (a page left open would fail to submit)
    WTF_CSRF_TIME_LIMIT = None
