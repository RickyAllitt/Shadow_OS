from flask import Flask
from config import Config
from .extensions import db

def create_app(config_class=Config):
    app = Flask(__name__)
    app.config.from_object(config_class)

    # Initialize extensions
    db.init_app(app)
    from .extensions import login_manager, csrf
    login_manager.init_app(app)
    csrf.init_app(app)
    if app.config['SQLALCHEMY_DATABASE_URI'].startswith('mysql'):  # TiDB: billed while a connection is open
        from .db_idle import close_when_idle
        with app.app_context():
            close_when_idle(db.engine)
    
    # Background jobs: started here so they run however the app is launched (gunicorn, run.py, flask run).
    # One process per machine runs them (file lock); disabled in tests and with SCHEDULER_ENABLED=0.
    from .extensions import scheduler
    from .tasks import register_background_jobs
    register_background_jobs(app, scheduler)

    login_manager.login_view = 'auth.login'

    register_template_filters(app)
    register_security_headers(app)
    register_static_caching(app)
    register_database_error_page(app)

    # Register Blueprints
    from .routes.main import bp as main_bp
    app.register_blueprint(main_bp)

    from .routes.auth import bp as auth_bp
    app.register_blueprint(auth_bp)

    return app


# Inline <script> blocks and onclick= handlers are used throughout, so scripts need 'unsafe-inline';
# the policy still stops scripts from any other site (third-party libraries are in static/vendor/), framing (clickjacking), plugins, <base> hijacking,
# forms posting elsewhere and data being sent to other hosts.
CONTENT_SECURITY_POLICY = "; ".join([
    "default-src 'self'",
    "script-src 'self' 'unsafe-inline'",
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
    "font-src 'self' https://fonts.gstatic.com",
    "img-src 'self' data: blob:",
    "media-src 'self'",
    "connect-src 'self'",
    "worker-src 'self' blob:",
    "manifest-src 'self'",
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'self'",
    "frame-ancestors 'none'",
])


def register_security_headers(app):
    @app.after_request
    def security_headers(response):
        h = response.headers
        h.setdefault('X-Content-Type-Options', 'nosniff')
        h.setdefault('X-Frame-Options', 'DENY')
        h.setdefault('Referrer-Policy', 'strict-origin-when-cross-origin')
        h.setdefault('Permissions-Policy', 'camera=(), microphone=(), geolocation=()')
        if response.mimetype == 'text/html':
            h.setdefault('Content-Security-Policy', CONTENT_SECURITY_POLICY)
        if app.config.get('HTTPS_ONLY'):
            h.setdefault('Strict-Transport-Security', 'max-age=31536000')
        return response


def register_database_error_page(app):
    """
    The database refuses connections (e.g. TiDB's monthly free quota is used up) or drops one: say so
    with a 503 instead of a bare "Internal Server Error". The page itself must not use the database.
    """
    from flask import jsonify, request
    from sqlalchemy.exc import OperationalError

    @app.errorhandler(OperationalError)
    def database_unavailable(exc):
        app.logger.error("Database unavailable on %s %s: %s", request.method, request.path, exc.orig)
        db.session.rollback()
        if request.is_json or request.path.startswith('/api/'):
            body = jsonify({'success': False, 'error': 'Database unavailable. Try again in a few minutes.'})
        else:
            # Not render_template(): that looks up the signed-in user, i.e. asks the database again
            body = app.jinja_env.get_template('offline.html').render(database_down=True)
        return body, 503, {'Cache-Control': 'no-store', 'Retry-After': '300'}


def register_static_caching(app):
    """
    url_for('static', ...) gets ?v=<file timestamp>, so a deploy that changes a file changes its URL.
    Versioned URLs are then cached for a year: pages stop re-checking every CSS/JS file on each load.
    Unversioned paths (sounds, the service worker) keep the default check-every-time behaviour.
    """
    import os
    versions = {}

    @app.url_defaults
    def static_version(endpoint, values):
        if endpoint != 'static' or 'v' in values or 'filename' not in values:
            return
        name = values['filename']
        if name not in versions:
            try:
                versions[name] = format(int(os.path.getmtime(os.path.join(app.static_folder, name))), 'x')
            except OSError:
                versions[name] = None
        if versions[name]:
            values['v'] = versions[name]

    @app.after_request
    def cache_versioned_static(response):
        from flask import request
        if request.endpoint == 'static' and request.args.get('v') and response.status_code == 200:
            response.cache_control.public = True
            response.cache_control.max_age = 31536000
            response.cache_control.immutable = True
            response.cache_control.no_cache = None
        return response


def _sprite_icon_names(app):
    import os
    import re
    path = os.path.join(app.static_folder, 'icons', 'sprite.svg')
    with open(path, encoding='utf-8') as f:
        return frozenset(re.findall(r'<symbol id="i-([a-z0-9-]+)"', f.read()))


def register_template_filters(app):
    """Datetime helpers for values stored as naive UTC (e.g. penalty deadlines), plus icon()."""
    from flask import url_for
    from markupsafe import Markup, escape

    icon_names = _sprite_icon_names(app)

    @app.template_global('icon')
    def icon(name, cls='', label=None):
        """
        Inline SVG icon from static/icons/sprite.svg (Lucide). Sized to the text (1em) and coloured
        with currentColor. Decorative by default; pass label= for icons that carry meaning alone.
        """
        if name not in icon_names:
            raise ValueError(f"Unknown icon '{name}'. Add it to scripts/build_icon_sprite.py and rebuild.")
        href = url_for('static', filename='icons/sprite.svg') + f'#i-{name}'
        a11y = f'role="img" aria-label="{escape(label)}"' if label else 'aria-hidden="true" focusable="false"'
        return Markup(f'<svg class="icon icon-{name} {escape(cls)}" {a11y}><use href="{href}"></use></svg>')

    from datetime import timezone
    from app.services import GAME_TIMEZONE, HARDCORE_RUNS, hardcore_days_left, hardcore_finish_reward

    app.add_template_global(HARDCORE_RUNS, 'hardcore_runs')
    app.add_template_global(hardcore_days_left)
    app.add_template_global(hardcore_finish_reward)

    def _as_utc(dt):
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)

    @app.template_filter('utc_iso')
    def utc_iso(dt):
        """ISO string with an explicit UTC offset, so browsers don't read it as local time."""
        return _as_utc(dt).isoformat() if dt else ''

    @app.template_filter('gate_time')
    def gate_time(dt, left=False):
        """Gate deadlines: 'Sun 01:00' in the viewer's timezone, or time remaining ('2d 5h')."""
        from datetime import datetime
        if not dt:
            return ''
        if left:
            from app.progression import format_wait
            delta = _as_utc(dt) - datetime.now(timezone.utc)
            return format_wait(delta) if delta.total_seconds() > 0 else '0h'
        return game_time(dt, '%a %H:%M')

    @app.template_filter('game_time')
    def game_time(dt, fmt='%d/%m %H:%M'):
        """Naive-UTC datetime shown in the viewer's timezone (GAME_TIMEZONE when logged out)."""
        from flask_login import current_user
        from app.services import player_tz
        tz = player_tz(current_user) if getattr(current_user, 'is_authenticated', False) else GAME_TIMEZONE
        return _as_utc(dt).astimezone(tz).strftime(fmt) if dt else ''
