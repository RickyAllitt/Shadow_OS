"""Long-term Goals tab, and the sleep condition wearing off at the daily reset."""
from datetime import date, datetime, timedelta, timezone

from app import goals as G
from app import services as S
from app.extensions import db
from app.models import Goal, Player, Quest

from .utils import one_reset_ago


def me():
    db.session.expire_all()
    return Player.query.filter_by(name='AuthUser').first()


def post(client, url, token, **data):
    return client.post(url, data={**data, 'csrf_token': token}, follow_redirects=True).data.decode()


# ---------------------------------------------------------------- goals

def test_goals_page_and_nav(auth_client):
    page = auth_client.get('/goals').data.decode()
    assert 'LONG-TERM OBJECTIVES' in page and 'No goals yet' in page and 'NEW GOAL' in page
    assert 'href="/goals"' in auth_client.get('/').data.decode()


def test_manual_goal_lifecycle(auth_client, app, csrf_token):
    page = post(auth_client, '/goals/add', csrf_token, title='Learn Japanese',
                description='Hold a 10-minute conversation.\nN4 level.', area='INT', deadline='2099-01-01')
    assert 'GOAL SET: Learn Japanese' in page and 'Hold a 10-minute conversation.' in page
    assert 'days left' in page and 'Intelligence' in page
    goal = Goal.query.one()
    assert (goal.area, goal.is_measured, goal.percent, goal.status) == ('INT', False, 0, 'active')

    page = post(auth_client, f'/goals/{goal.id}/progress', csrf_token, percent='40')
    assert 'is at 40%' in page and Goal.query.one().percent == 40
    assert 'Progress must be between' in post(auth_client, f'/goals/{goal.id}/progress', csrf_token, percent='140')

    page = post(auth_client, f'/goals/{goal.id}/achieve', csrf_token)
    assert 'GOAL ACHIEVED: Learn Japanese' in page and 'ACHIEVED (1)' in page
    assert Goal.query.one().percent == 100
    assert 'already achieved' in post(auth_client, f'/goals/{goal.id}/progress', csrf_token, percent='50')

    post(auth_client, f'/goals/{goal.id}/reopen', csrf_token)
    goal = Goal.query.one()
    assert goal.status == 'active' and goal.progress == 99

    post(auth_client, f'/goals/{goal.id}/delete', csrf_token)
    assert Goal.query.count() == 0


def test_measured_goal_auto_achieves(auth_client, app, csrf_token):
    post(auth_client, '/goals/add', csrf_token, title='Save for a trip', target='5000', unit='EUR', current='1250')
    goal = Goal.query.one()
    assert goal.is_measured and goal.percent == 25
    page = post(auth_client, f'/goals/{goal.id}/progress', csrf_token, value='4000')
    assert 'is at 80%' in page and '4000 / 5000 EUR' in page
    assert 'Enter how many EUR' in post(auth_client, f'/goals/{goal.id}/progress', csrf_token, value='lots')
    page = post(auth_client, f'/goals/{goal.id}/progress', csrf_token, value='5200')
    assert 'GOAL ACHIEVED: Save for a trip' in page and Goal.query.one().status == 'achieved'
    post(auth_client, f'/goals/{goal.id}/reopen', csrf_token)
    assert Goal.query.one().current_value == 0  # otherwise it would complete again at once


def test_goal_validation_and_edit(auth_client, app, csrf_token):
    assert 'Give your goal a name' in post(auth_client, '/goals/add', csrf_token, title='  ')
    assert 'Add a unit' in post(auth_client, '/goals/add', csrf_token, title='Run', target='100')
    assert 'above 0' in post(auth_client, '/goals/add', csrf_token, title='Run', target='-3', unit='km')
    assert 'valid date' in post(auth_client, '/goals/add', csrf_token, title='Run', deadline='soon')
    assert Goal.query.count() == 0

    post(auth_client, '/goals/add', csrf_token, title='Run', area='XYZ')
    goal = Goal.query.one()
    assert goal.area is None
    page = post(auth_client, f'/goals/{goal.id}/edit', csrf_token, title='Run a marathon', target='42.2', unit='km')
    goal = Goal.query.one()
    assert 'Goal updated' in page and (goal.title, goal.target_value, goal.unit) == ('Run a marathon', 42.2, 'km')


def test_goals_are_private_and_not_quests(auth_client, app, csrf_token):
    other = Player(name='Other'); other.set_password('pw'); db.session.add(other); db.session.commit()
    theirs = Goal(player_id=other.id, title='Secret plan'); db.session.add(theirs); db.session.commit()
    assert 'Secret plan' not in auth_client.get('/goals').data.decode()
    for action, data in (('progress', {'percent': '50'}), ('achieve', {}), ('edit', {'title': 'x'}),
                         ('reopen', {}), ('delete', {})):
        assert 'Goal not found' in post(auth_client, f'/goals/{theirs.id}/{action}', csrf_token, **data)
    assert db.session.get(Goal, theirs.id).title == 'Secret plan'

    post(auth_client, '/goals/add', csrf_token, title='Write a book')
    assert Quest.query.count() == 0 and 'Write a book' not in auth_client.get('/').data.decode()


def test_goal_limit(auth_client, app, csrf_token):
    p = me()
    db.session.add_all([Goal(player_id=p.id, title=f'G{i}') for i in range(G.MAX_ACTIVE_GOALS)])
    db.session.commit()
    assert 'up to 30 active goals' in post(auth_client, '/goals/add', csrf_token, title='One more')


def test_pace(app):
    created = datetime(2026, 1, 1, tzinfo=timezone.utc)
    g = Goal(title='X', created_at=created, deadline=date(2026, 1, 11), progress=30, status='active')
    assert G.pace(g, date(2026, 1, 6)) == {'days_left': 5, 'expected': 50, 'state': 'behind'}
    g.progress = 60
    assert G.pace(g, date(2026, 1, 6))['state'] == 'on-track'
    assert G.pace(g, date(2026, 1, 13)) == {'days_left': -2, 'expected': 100, 'state': 'overdue'}
    assert G.pace(Goal(title='No deadline', status='active'), date(2026, 1, 6)) is None


# ---------------------------------------------------------------- sleep condition

def _sleeper(**kw):
    p = Player(name='Sleeper', setup_complete=True, last_daily_reset=one_reset_ago(), **kw)
    p.set_password('pw'); db.session.add(p); db.session.commit()
    return p


def test_well_rested_wears_off_at_reset_and_streak_needs_a_log(app):
    tz = S.player_tz(Player(name='tmp'))
    closed_day = one_reset_ago().astimezone(tz).date()
    p = _sleeper(condition=S.CONDITION_WELL_RESTED, sleep_streak=3, last_sleep_log_date=closed_day)
    S.check_daily_reset(p)
    assert p.condition == S.CONDITION_NORMAL and p.sleep_streak == 3   # logged that day: streak kept
    assert S.condition_xp_multiplier(p) == 1.0

    q = Player.query.filter_by(name='Sleeper').one()
    q.condition, q.sleep_streak = S.CONDITION_WELL_RESTED, 3
    q.last_sleep_log_date, q.last_daily_reset = closed_day - timedelta(days=1), one_reset_ago()
    db.session.commit()
    S.check_daily_reset(q)
    assert q.sleep_streak == 0  # a day without a sleep log ends the streak


def test_tired_also_wears_off(app):
    p = _sleeper(condition=S.CONDITION_TIRED)
    S.check_daily_reset(p)
    assert p.condition == S.CONDITION_NORMAL


def test_sleep_log_never_changes_the_vitality_stat(auth_client, app, csrf_token):
    before = me().vitality
    auth_client.post('/track_sleep', data={'hours': '8', 'csrf_token': csrf_token})
    p = me()
    assert p.vitality == before and p.condition == S.CONDITION_WELL_RESTED
    from app.kpi import life_balance
    vit = next(a for a in life_balance(p)['areas'] if a['code'] == 'VIT')
    assert vit['score'] == 11  # one good night = 3 units -> 100 * (1 - e^(-3/25))
