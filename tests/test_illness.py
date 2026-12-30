"""Being ill: protected days, the XP boost and its limits."""
from datetime import date, datetime, timedelta, timezone

import pytest
import pytz

from app import illness as I
from app import rest_day as R
from app import services as S
from app.extensions import db
from app.models import ActivityEvent, Notification, Player, Quest

from .utils import get_csrf_from_response, one_reset_ago

MADRID = pytz.timezone('Europe/Madrid')


def at(y, m, d, hour=12):
    return MADRID.localize(datetime(y, m, d, hour)).astimezone(timezone.utc)


def player(name='P', **kw):
    p = Player(name=name, setup_complete=True, **kw)
    p.set_password('pw'); db.session.add(p); db.session.commit()
    return p


def quest(p, title='Q', **kw):
    q = Quest(title=title, player_id=p.id, **{'rank': 'D', **kw})
    db.session.add(q); db.session.commit()
    return q


def me():
    db.session.expire_all()
    return Player.query.filter_by(name='AuthUser').first()


def post(client, url, **data):
    token = get_csrf_from_response(client.get('/'))
    return client.post(url, data={'csrf_token': token, **data}, follow_redirects=True).get_data(as_text=True)


DAY = date(2027, 2, 1)


# ---------------------------------------------------------------- declaring and recovering

def test_declare_and_recover_cover_every_day_in_between(app):
    p = player()
    ok, msg = I.declare(p, at(2027, 2, 1))
    assert ok and p.is_ill and '+50% XP for 7 days' in msg
    assert not I.covers(p, DAY - timedelta(days=1))
    assert I.covers(p, DAY) and I.covers(p, DAY + timedelta(days=40))      # open-ended while ill

    ok, msg = I.recover(p, at(2027, 2, 3))
    assert ok and not p.is_ill and '3 days ill' in msg
    assert I.covers(p, date(2027, 2, 3)) and not I.covers(p, date(2027, 2, 4))  # the day they got better counts
    assert I.recover(p) == (False, "You're not marked as ill.")


def test_before_the_reset_it_is_still_yesterday(app):
    p = player()
    I.declare(p, at(2027, 2, 2, hour=0))   # 00:00: the game day is still 1 February
    assert p.ill_since == DAY


def test_tapping_better_too_soon_can_be_undone_the_same_day(app):
    p = player()
    I.declare(p, at(2027, 2, 1))
    I.recover(p, at(2027, 2, 3))
    assert I.declare(p, at(2027, 2, 3, hour=20))[0]
    assert I.status(p, at(2027, 2, 3, hour=20))['day'] == 3
    I.recover(p, at(2027, 2, 3, hour=21))
    I.declare(p, at(2027, 2, 5))
    assert I.status(p, at(2027, 2, 5))['day'] == 1   # a new illness


def test_not_twice_nor_on_vacation(app):
    p = player()
    I.declare(p)
    assert I.declare(p) == (False, "You're already marked as ill.")
    assert not S.start_vacation(p, 5)[0] and not p.is_on_vacation
    assert not S.set_hardcore(p, True, 7)[0] and not p.hardcore
    assert not R.take_today(p)[0] and p.rest_day_date is None

    away = player('Away')
    S.start_vacation(away, 5)
    assert not I.declare(away)[0] and not away.is_ill


@pytest.mark.parametrize('days', [7, None])   # None: an open-ended run from before run lengths existed
def test_declaring_ends_a_hardcore_run_without_the_reward(app, days):
    p = player(hardcore=True, hardcore_days=days, xp_required=1000, gold=10,
               hardcore_until=datetime.now(timezone.utc) + timedelta(days=5) if days else None)
    assert S.hardcore_xp_bonus(p) > 0
    ok, msg = I.declare(p)
    assert ok and p.is_ill and 'Hardcore run is over' in msg
    assert not p.hardcore and p.hardcore_until is None and S.hardcore_xp_bonus(p) == 0
    assert (p.xp, p.gold, p.hardcore_runs, p.hardcore_best) == (0, 10, 0, 0)
    assert S.check_hardcore_end(p) == []
    assert 'Hardcore' not in I.declare(player('Normal'))[1]


# ---------------------------------------------------------------- the XP boost

def test_boost_lasts_a_week_and_recharges_after_a_month(app):
    p = player()
    I.declare(p, at(2027, 2, 1))
    assert I.xp_bonus(p, at(2027, 2, 7)) == 0.5
    assert I.xp_bonus(p, at(2027, 2, 8)) == 0 and p.is_ill       # still protected
    assert I.xp_bonus(p, at(2027, 3, 20)) == 0                   # it doesn't come back in one long illness
    I.recover(p, at(2027, 2, 9))

    ok, msg = I.declare(p, at(2027, 2, 20))                      # ill again within the month: protection only
    assert ok and 'XP' not in msg and I.xp_bonus(p, at(2027, 2, 20)) == 0
    assert I.status(p, at(2027, 2, 20))['recharges'] == 'Wed 3 Mar'
    I.recover(p, at(2027, 2, 21))
    assert I.status(p, at(2027, 3, 2))['boost_days'] == 0
    assert I.status(p, at(2027, 3, 3))['boost_days'] == 7
    I.declare(p, at(2027, 3, 3))
    assert I.xp_bonus(p, at(2027, 3, 3)) == 0.5


def test_switching_off_and_on_does_not_extend_the_boost(app):
    p = player()
    for day in range(1, 11):
        I.declare(p, at(2027, 2, day))
        assert I.xp_bonus(p, at(2027, 2, day)) == (0.5 if day <= 7 else 0)
        I.recover(p, at(2027, 2, day))
    assert I.xp_bonus(p, at(2027, 2, 3)) == 0   # better: no boost, whatever the date


@pytest.mark.parametrize('condition,ill,expected', [
    ('NORMAL', False, 1.0), ('NORMAL', True, 1.5), ('TIRED', False, 0.5), ('TIRED', True, 1.5),
    ('WELL RESTED', True, 1.65)])
def test_boost_and_sleep(app, condition, ill, expected):
    p = player(condition=condition)
    if ill:
        I.declare(p)
    assert S.xp_multiplier(p) == pytest.approx(expected)


def test_quest_pays_half_more_but_league_points_stay_the_same(app):
    paid, points = {}, {}
    for name in ('Healthy', 'Ill'):
        p = player(name, intelligence=0)
        if name == 'Ill':
            I.declare(p)
        paid[name] = S.process_quest_completion(p, quest(p))[0]
        points[name] = ActivityEvent.query.filter_by(player_id=p.id, kind='quest').one().points
    assert paid == {'Healthy': 80, 'Ill': 120}
    assert points['Healthy'] == points['Ill']


# ---------------------------------------------------------------- missed days

def test_missed_days_while_ill_cost_nothing(app):
    p = player(current_streak=9, streak_freezes=1, last_daily_reset=one_reset_ago() - timedelta(days=4))
    quest(p, is_daily=True)
    today = R.game_today(p)
    p.ill_since, p.ill_boost_since = today - timedelta(days=5), today - timedelta(days=5)
    db.session.commit()

    occurred, msgs = S.check_daily_reset(p)
    assert occurred and msgs == ["ILL: 0/1 dailies done, nothing held against you."] * 5
    assert (p.current_streak, p.streak_freezes, p.consecutive_missed_days) == (9, 1, 0)
    assert not p.has_debuff and not p.in_penalty_zone and not p.xp_debt
    assert ActivityEvent.query.filter_by(player_id=p.id, kind='daily_result').count() == 0
    assert (p.strength, p.vitality) == (1, 1) and p.is_ill    # no stat cost, and it doesn't end by itself


def test_a_full_day_while_ill_still_grows_the_streak(app):
    p = player(current_streak=3, last_daily_reset=one_reset_ago())
    quest(p, is_daily=True, is_completed=True)
    p.ill_since = R.game_today(p) - timedelta(days=1)
    db.session.commit()
    S.check_daily_reset(p)
    assert p.current_streak == 4


def test_days_after_getting_better_count_again(app):
    p = player(current_streak=9, last_daily_reset=one_reset_ago() - timedelta(days=2))
    quest(p, is_daily=True)
    today = R.game_today(p)
    p.ill_since, p.ill_until = today - timedelta(days=6), today - timedelta(days=2)
    db.session.commit()
    _, msgs = S.check_daily_reset(p)
    assert sum(m.startswith('ILL:') for m in msgs) == 2     # three and two days ago
    assert p.current_streak == 0 and p.consecutive_missed_days == 1


def test_being_ill_does_not_undo_an_earlier_miss(app):
    p = player(consecutive_missed_days=1, has_debuff=True, last_daily_reset=one_reset_ago())
    quest(p, is_daily=True)
    p.ill_since = R.game_today(p) - timedelta(days=1)
    db.session.commit()
    S.check_daily_reset(p)
    assert p.consecutive_missed_days == 1 and p.has_debuff and not p.in_penalty_zone


def test_no_daily_reminder_while_ill_or_on_the_day_they_get_better(app):
    now = at(2027, 2, 3, hour=20)
    for name, dates in {'Well': {}, 'Ill': {'ill_since': DAY}, 'Better': {'ill_since': DAY, 'ill_until': date(2027, 2, 3)},
                        'Before': {'ill_since': DAY, 'ill_until': date(2027, 2, 2)}}.items():
        quest(player(name, reminder_time='18:00', **dates), is_daily=True)
    S.send_due_reminders(app, now)
    nudged = {db.session.get(Player, n.player_id).name for n in Notification.query.all()}
    assert nudged == {'Well', 'Before'}


def test_a_last_visit_after_midnight_belongs_to_the_day_before(app, monkeypatch):
    """Opening the app at 00:30 used to label that day with the next date, so a day that was covered
    (ill, resting, on vacation) was judged as a missed one."""
    class Noon(datetime):
        @classmethod
        def now(cls, tz=None):
            return at(2027, 2, 3).astimezone(tz)
    half_past_midnight = at(2027, 2, 3, hour=0) + timedelta(minutes=30)   # still the 2nd's game day
    covered = {'Ill': {'ill_since': DAY, 'ill_until': date(2027, 2, 2)}, 'Rest': {'rest_day_date': date(2027, 2, 2)}}
    monkeypatch.setattr(S, 'datetime', Noon)
    for name, dates in covered.items():
        p = player(name, current_streak=5, last_daily_reset=half_past_midnight, **dates)
        quest(p, is_daily=True)
        assert S.check_daily_reset(p)[0]
        assert p.current_streak == 5 and not p.has_debuff


# ---------------------------------------------------------------- on the dashboard

def test_dashboard_flow(auth_client):
    page = auth_client.get('/').get_data(as_text=True)
    assert 'cmd-ill' in page and 'action="/illness/start"' in page and 'action="/illness/end"' not in page

    page = post(auth_client, '/illness/start')
    assert me().is_ill and 'ILL · DAY 1' in page and '7 days of boost left' in page
    assert 'action="/illness/end"' in page and 'cmd-ill' not in page and 'cmd-vacation' not in page

    q = quest(me(), title='Read a page')
    page = post(auth_client, f'/complete/{q.id}')
    assert 'XP (ILL +50%)' in page

    quest(me(), title='Walk', is_daily=True)
    page = post(auth_client, '/illness/end')
    assert not me().is_ill and 'WELCOME BACK, HUNTER: 1 day ill' in page
    assert 'Dailies are still optional today' in page and 'action="/rest_today"' not in page
    assert 'cmd-ill' in page and 'action="/illness/end"' not in page


def test_dashboard_when_the_boost_is_used_up(auth_client):
    p = me()
    today = R.game_today(p)
    p.ill_since = p.ill_boost_since = today - timedelta(days=40)
    db.session.commit()
    page = auth_client.get('/').get_data(as_text=True)
    assert 'ILL · DAY 41' in page and 'XP boost used up' in page and 'days of boost left' not in page

    I.recover(p)
    assert '+50% XP</strong> on quests, dailies and focus you still finish, for' in auth_client.get('/').get_data(as_text=True)
    S.start_vacation(p, 5)
    assert 'RECOVERED' not in auth_client.get('/').get_data(as_text=True)


def test_a_page_left_open_overnight_closes_the_old_day_first(auth_client):
    p = me()
    p.last_daily_reset, p.current_streak = one_reset_ago(), 5
    quest(p, is_daily=True)
    token = get_csrf_from_response(auth_client.get('/login')) or get_csrf_from_response(auth_client.get('/analytics'))
    auth_client.post('/illness/start', data={'csrf_token': token})
    p = me()
    assert p.is_ill and p.current_streak == 0     # yesterday wasn't an ill day: declared today


def test_dashboard_warns_that_it_ends_a_hardcore_run(auth_client):
    assert 'This ends your Hardcore run' not in auth_client.get('/').get_data(as_text=True)
    S.set_hardcore(me(), True, 7)
    page = auth_client.get('/').get_data(as_text=True)
    assert 'This ends your Hardcore run' in page and '7 days to go' in page and "END RUN, I&#39;M ILL" in page
    page = post(auth_client, '/illness/start')
    assert me().is_ill and not me().hardcore and 'without the finish reward' in page


def test_a_run_that_was_already_finished_is_paid_first(auth_client):
    p = me()
    S.set_hardcore(p, True, 7)
    token = get_csrf_from_response(auth_client.get('/'))
    p = me()
    p.hardcore_until = datetime.now(timezone.utc) - timedelta(minutes=5)   # ran out with the page open
    db.session.commit()
    page = auth_client.post('/illness/start', data={'csrf_token': token}, follow_redirects=True).get_data(as_text=True)
    assert me().is_ill and me().hardcore_runs == 1
    assert 'HARDCORE RUN COMPLETE' in page and 'Your Hardcore run is over' not in page


def test_a_missed_day_is_judged_in_hardcore_before_the_run_ends(auth_client):
    """Declaring today can't undo what yesterday's miss already costs."""
    p = me()
    quest(p, is_daily=True)
    S.set_hardcore(p, True, 7)
    token = get_csrf_from_response(auth_client.get('/'))
    p = me()
    p.level, p.consecutive_missed_days, p.last_daily_reset = 5, 2, one_reset_ago()
    db.session.commit()
    auth_client.post('/illness/start', data={'csrf_token': token})
    p = me()
    assert p.is_ill and not p.hardcore and p.level == 4 and not p.xp_debt


def test_it_needs_a_login_and_a_post(client, auth_client):
    assert auth_client.get('/illness/start').status_code == 405
    assert auth_client.post('/illness/start').status_code in (302, 400) and not me().is_ill   # no token


def test_other_players_cannot_see_it(auth_client):
    sick = player('SickFriend')
    I.declare(sick)
    for url in ('/leaderboard', f'/profile/{sick.id}'):
        resp = auth_client.get(url)
        page = resp.get_data(as_text=True)
        assert resp.status_code == 200 and 'SickFriend' in page
        assert 'ILL ·' not in page and page.count('i-thermometer') == 1   # only the help guide's
