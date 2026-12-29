"""Weekly rest day: dailies optional one day a week, without penalties."""
from datetime import date, datetime, timedelta, timezone

import pytz

from app import league
from app import rest_day as R
from app import services as S
from app.extensions import db
from app.models import ActivityEvent, Notification, Player, Quest

from .utils import one_reset_ago

MADRID = pytz.timezone('Europe/Madrid')


def at(y, m, d, hour=12):
    """A UTC instant at `hour` local Madrid time (game day = that date when hour >= 1)."""
    return MADRID.localize(datetime(y, m, d, hour)).astimezone(timezone.utc)


def player(name='P', **kw):
    p = Player(name=name, setup_complete=True, **kw)
    p.set_password('pw'); db.session.add(p); db.session.commit()
    return p


def me():
    db.session.expire_all()
    return Player.query.filter_by(name='AuthUser').first()


# 2026-12-07 is a Monday, 2026-12-13 a Sunday
MON, WED, SUN = date(2026, 12, 7), date(2026, 12, 9), date(2026, 12, 13)


# ---------------------------------------------------------------- rules

def test_weekly_day(app):
    p = player(rest_weekday=6)
    assert R.rest_day_for_week(p, WED) == SUN
    assert R.is_rest_day(p, SUN) and not R.is_rest_day(p, WED)
    assert R.is_rest_day(p, SUN + timedelta(days=7))           # every week
    assert R.game_today(p, at(2026, 12, 13, 0)) == date(2026, 12, 12)  # before 01:00 it's still Saturday
    off = player('Off')
    assert R.rest_day_for_week(off, WED) is None and not R.is_rest_day(off, SUN)


def test_take_today_moves_this_weeks_rest(app):
    p = player(rest_weekday=6)
    s = R.status(p, at(2026, 12, 9))
    assert (s['today'], s['can_take'], s['planned'], s['weekly']) == (False, True, SUN, 'Sunday')

    ok, msg = R.take_today(p, at(2026, 12, 9))
    assert ok and '(instead of Sunday)' in msg and p.rest_day_date == WED
    assert R.is_rest_day(p, WED) and not R.is_rest_day(p, SUN)     # Sunday is no longer a rest day this week
    assert R.is_rest_day(p, SUN + timedelta(days=7))                # next week back to normal

    ok, msg = R.take_today(p, at(2026, 12, 9))
    assert not ok and 'already your rest day' in msg
    ok, msg = R.take_today(p, at(2026, 12, 11))
    assert not ok and 'already had this week' in msg and 'Wednesday' in msg
    s = R.status(p, at(2026, 12, 11))
    assert (s['today'], s['can_take'], s['used_on']) == (False, False, WED)


def test_take_today_without_weekly_setting(app):
    p = player()
    assert R.status(p, at(2026, 12, 9))['can_take']
    assert R.take_today(p, at(2026, 12, 9)) == (True, "REST DAY: today's dailies are optional. "
                                                      "Anything you finish still counts; nothing missed is held against you.")
    assert not R.take_today(p, at(2026, 12, 12))[0]
    assert R.take_today(p, at(2026, 12, 15))[0]                    # new week, new rest day


def test_changing_the_setting_cannot_add_a_second_rest(app):
    p = player(rest_weekday=0)                                      # rested Monday
    R.set_weekly(p, 6, now=at(2026, 12, 10))                        # Thursday: switch to Sunday
    assert p.rest_day_date == MON and not R.is_rest_day(p, SUN)     # this week already used
    assert R.is_rest_day(p, SUN + timedelta(days=7))
    q = player('Today', rest_weekday=2)                             # it's Wednesday, today is the rest day
    R.set_weekly(q, None, now=at(2026, 12, 9))
    assert R.is_rest_day(q, WED) and q.rest_weekday is None


# ---------------------------------------------------------------- daily reset

def _closing_day(p, done):
    """Set up one daily reset that closes yesterday's game day, with dailies done/not done."""
    for i, d in enumerate(done):
        db.session.add(Quest(title=f'Daily {i}', is_daily=True, is_completed=d, player=p))
    p.last_daily_reset = one_reset_ago()
    db.session.commit()
    return one_reset_ago().astimezone(MADRID).date()


def test_missed_rest_day_costs_nothing(app):
    p = player(current_streak=12, highest_streak=12, streak_freezes=1)
    closed = _closing_day(p, (True, False, False))
    p.rest_weekday = closed.weekday(); db.session.commit()
    _, msgs = S.check_daily_reset(p)
    assert any('REST DAY: 1/3 dailies done' in m and '12-day streak is safe' in m for m in msgs)
    assert (p.current_streak, p.streak_freezes, p.consecutive_missed_days, p.penalties_count) == (12, 1, 0, 0)
    assert not p.has_debuff and not p.in_penalty_zone
    assert ActivityEvent.query.filter_by(kind='daily_result').count() == 0   # not recorded as a missed day


def test_completed_rest_day_counts_normally(app):
    p = player(current_streak=3, highest_streak=3)
    closed = _closing_day(p, (True, True))
    p.rest_weekday = closed.weekday(); db.session.commit()
    S.check_daily_reset(p)
    assert p.current_streak == 4
    assert ActivityEvent.query.filter_by(kind='daily_result').one().success is True


def test_other_days_still_count(app):
    p = player(current_streak=5, highest_streak=5)
    closed = _closing_day(p, (False,))
    p.rest_weekday = (closed.weekday() + 1) % 7; db.session.commit()
    S.check_daily_reset(p)
    assert p.current_streak == 0 and p.has_debuff


# ---------------------------------------------------------------- league rate & reminders

def _daily_rate(player, week, now):
    return next(r['daily_rate'] for r in league.standings(week, now) if r['player'].id == player.id)


def test_unfinished_rest_day_not_in_daily_rate(app):
    p = player()
    db.session.add(Quest(title='D', is_daily=True, player=p)); db.session.commit()
    now = datetime.now(timezone.utc)
    week = league.week_start_for(now)
    assert _daily_rate(p, week, now) == 0                   # today unfinished = 0/1
    p.rest_weekday = R.game_today(p, now).weekday(); db.session.commit()
    assert _daily_rate(p, week, now) == 0                   # today not counted at all (0 days -> 0)
    league.record(p, 'daily_result', success=True); db.session.commit()
    assert _daily_rate(p, week, now) == 100                 # 1/1, the rest day doesn't drag it down


def test_no_reminder_on_rest_day(app):
    p = player(timezone='Europe/Madrid', reminder_time='20:00', rest_weekday=SUN.weekday())
    db.session.add(Quest(title='D', is_daily=True, player=p)); db.session.commit()
    assert S.send_due_reminders(app, at(2026, 12, 13, 20) + timedelta(minutes=3)) == 0
    assert S.send_due_reminders(app, at(2026, 12, 14, 20) + timedelta(minutes=3)) == 1   # Monday: reminded


# ---------------------------------------------------------------- routes & UI

def test_settings_and_dashboard(auth_client, app, csrf_token):
    db.session.add(Quest(title='Daily', is_daily=True, player=me())); db.session.commit()
    page = auth_client.get('/').data.decode()
    assert 'id="settingRestDay"' in page and 'REST TODAY' in page and 'Rest day:</strong> once a week' in page

    page = auth_client.post('/settings/locale', data={'timezone': 'Europe/Madrid', 'reminder_time': '20:00',
                                                      'rest_weekday': '6', 'csrf_token': csrf_token},
                            follow_redirects=True).data.decode()
    assert 'Weekly rest day: Sunday.' in page and me().rest_weekday == 6
    auth_client.post('/settings/locale', data={'rest_weekday': 'x', 'csrf_token': csrf_token})
    assert me().rest_weekday is None

    page = auth_client.post('/rest_day/today', data={'csrf_token': csrf_token}, follow_redirects=True).data.decode()
    assert 'REST DAY' in page and 'Dailies are optional today' in page and 'REST TODAY</button>' not in page
    page = auth_client.post('/rest_day/today', data={'csrf_token': csrf_token}, follow_redirects=True).data.decode()
    assert 'already your rest day' in page


def test_locale_form_without_rest_field_keeps_setting(auth_client, app, csrf_token):
    p = me(); p.rest_weekday = 3; db.session.commit()
    auth_client.post('/settings/locale', data={'timezone': 'Europe/Madrid', 'csrf_token': csrf_token})
    assert me().rest_weekday == 3


# ---------------------------------------------------------------- a miss right before the rest day

def _weekend(p, days_back, rest_offset):
    """Close `days_back + 1` game days with one unfinished daily; the rest day is `rest_offset` days after the first."""
    db.session.add(Quest(title='D', is_daily=True, player=p))
    p.last_daily_reset = one_reset_ago() - timedelta(days=days_back)
    first = p.last_daily_reset.astimezone(MADRID).date()
    p.rest_weekday = (first.weekday() + rest_offset) % 7
    db.session.commit()


def test_miss_before_rest_day_carries_over(app):
    """Saturday missed, Sunday is the rest day: Saturday's debuff carries over, Sunday adds nothing."""
    p = player(current_streak=10, highest_streak=10)
    _weekend(p, days_back=1, rest_offset=1)
    _, msgs = S.check_daily_reset(p)
    assert (p.current_streak, p.consecutive_missed_days, p.penalties_count) == (0, 1, 1)
    assert p.has_debuff and not p.in_penalty_zone
    assert any('debuff from your last missed day stays' in m for m in msgs)
    assert not any('0-day streak' in m for m in msgs)
    assert ActivityEvent.query.filter_by(kind='daily_result').count() == 1   # only Saturday counts


def test_rest_day_pauses_the_chain(app):
    """Sat missed, Sun rest, Mon missed: two misses in a row (Penalty Zone), not three."""
    p = player()
    _weekend(p, days_back=2, rest_offset=1)
    _, msgs = S.check_daily_reset(p)
    assert p.consecutive_missed_days == 2 and p.in_penalty_zone and p.has_debuff
    assert (p.xp_debt or 0) == 0
    assert Quest.query.filter_by(player_id=p.id, is_penalty=True, is_completed=False).count() == 1


def test_finishing_dailies_on_the_rest_day_clears_the_debuff(app):
    p = player()
    _weekend(p, days_back=0, rest_offset=1)          # close Saturday (missed); today is the rest day
    S.check_daily_reset(p)
    assert p.has_debuff and R.is_rest_day(p)
    q = Quest.query.filter_by(player_id=p.id, is_daily=True).one()
    q.is_completed = True; db.session.commit()
    S._check_and_apply_daily_bonus(p)
    assert not p.has_debuff and p.consecutive_missed_days == 0
