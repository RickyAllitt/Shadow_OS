"""Guards for phone layout fixes (the layout itself was checked in a 375px browser)."""
import re
from pathlib import Path

from app.extensions import db
from app.models import Player, Quest

CSS = Path(__file__).parent.parent / 'app' / 'static' / 'css'


def test_debuff_effect_never_targets_body():
    """A filter/transform on <body> makes popups position against the page instead of the screen."""
    css = (CSS / 'style.css').read_text()
    assert not re.search(r'body\.glitch-theme\s*\{[^}]*animation', css)
    assert 'body.glitch-theme > .system-container' in css
    keyframes = css[css.index('@keyframes sick-flicker'):]
    keyframes = keyframes[:keyframes.index('/* TOOLTIPS */')]
    assert 'transform' not in keyframes          # a sideways shift made phones scroll horizontally


def test_alerts_list_scrolls_inside_its_panel():
    css = (CSS / 'style.css').read_text()
    panel = css[css.index('.inbox-panel.inbox-panel {'):]
    assert 'display: flex' in panel[:panel.index('}')]


def test_dashboard_puts_quests_first_on_phones(auth_client):
    page = auth_client.get('/').data.decode()
    assert '<div class="dash-stack">' in page and 'dash-quests' in page
    assert '.dash-stack > .dash-quests' in (CSS / 'dashboard.css').read_text()


def test_focus_setup_keeps_navigation(auth_client):
    page = auth_client.get('/focus').data.decode()
    assert 'body.focus-running .app-nav' in page and 'BACK TO\n            DASHBOARD' in page
    assert not re.search(r'\n\s*nav \{\s*display: none', page)


def test_leaderboard_cells_are_labelled_for_phone_cards(auth_client):
    page = auth_client.get('/leaderboard').data.decode()
    assert 'lb-week' in page and 'data-label="Dailies"' in page and 'data-unit="pts"' in page
    page = auth_client.get('/leaderboard?view=all').data.decode()
    assert 'lb-alltime' in page and 'data-label="Streak"' in page


def test_calendar_has_phone_agenda(auth_client, app):
    from datetime import datetime
    p = Player.query.filter_by(name='AuthUser').first()
    now = datetime.now()
    db.session.add(Quest(title='Exam day', rank='B', player_id=p.id, due_date=datetime(now.year, now.month, 15, 9)))
    db.session.commit()
    page = auth_client.get('/calendar').data.decode()
    assert 'class="cal-agenda"' in page and 'B · Exam day' in page


def test_installed_app_uses_solid_status_bar():
    """black-translucent drew the page under the iPhone status bar, where iOS 26 adds its own shadow band."""
    layout = (CSS.parent.parent / 'templates' / 'layout.html').read_text()
    assert 'name="apple-mobile-web-app-status-bar-style" content="black"' in layout


def test_penalty_frame_stays_inside_the_safe_area():
    """Drawn at the edge of the screen, its bottom was cut off by the iPhone's rounded corners."""
    css = (CSS / 'dashboard.css').read_text()
    frame = css[css.index('.penalty-screen::before {'):]
    frame = frame[:frame.index('}')]
    assert 'inset: var(--frame-top) var(--frame-side) var(--frame-bottom)' in frame and 'border:' in frame
    assert '--frame-bottom: max(8px, env(safe-area-inset-bottom, 0px))' in css
    lockdown = css[css.index('.system-lockdown-overlay {'):]
    assert 'border' not in lockdown[:lockdown.index('}')]


def test_form_fields_never_trigger_ios_zoom():
    """iOS Safari zooms in on focus when a field's font is under 16px (the login page did)."""
    css = (CSS / 'style.css').read_text()
    block = css[css.index('@media (pointer: coarse)'):]
    assert 'font-size: max(16px, 1em) !important' in block[:block.index('}\n}')]


def test_mission_log_shows_the_xp_actually_earned(auth_client, app):
    from datetime import datetime, timezone
    from app import services as S
    with app.app_context():
        p = Player.query.filter_by(name='AuthUser').first()
        q = Quest(title='Daily run', rank='C', is_daily=True, xp_reward=0, player=p)
        old = Quest(title='Old quest', rank='D', xp_reward=0, is_completed=True,
                    completed_at=datetime.now(timezone.utc), player=p)
        db.session.add_all([q, old]); db.session.commit()
        S.process_quest_completion(p, q); db.session.commit()
        earned = q.xp_reward
    assert earned > 0                                  # was always "+0 XP" (legacy field, never set)
    html = auth_client.get('/log').get_data(as_text=True)
    assert f'+{earned} XP' in html and '+0 XP' not in html
    assert 'log-c-reward' in html                      # phone card layout hooks


def test_profile_columns_stack_on_phones(auth_client, app):
    with app.app_context():
        pid = Player.query.filter_by(name='AuthUser').first().id
    assert 'profile-columns' in auth_client.get(f'/profile/{pid}').get_data(as_text=True)
    css = (CSS / 'pages.css').read_text()
    assert '.profile-columns.profile-columns {\n        grid-template-columns: minmax(0, 1fr);' in css
