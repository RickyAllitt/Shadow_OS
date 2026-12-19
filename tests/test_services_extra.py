import pytest
from .utils import one_reset_ago
"""Service-layer rules not covered elsewhere: vacation, penalties, push, scheduled jobs, equipment, progression."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

from pywebpush import WebPushException

from app.extensions import db
from app.models import (Player, Quest, RewardItem, Inventory, Shadow, Title, PlayerTitle, Notification,
                        PushSubscription)
from app import services as S


def player(name='P', **kw):
    p = Player(name=name, setup_complete=True, **kw)
    db.session.add(p)
    db.session.commit()
    return p


def utc(**delta):
    return datetime.now(timezone.utc) + timedelta(**delta)


# --- vacation ---

def test_vacation_cooldown_is_30_days_from_when_the_last_one_ended(app):
    p = player()
    ok, msg = S.start_vacation(p, 5)
    assert ok and p.is_on_vacation and p.vacation_count == 1
    length = S._utc(p.vacation_end_date) - S._utc(p.vacation_start_date)
    assert timedelta(days=4) < length <= timedelta(days=5)  # today counts: ends at a daily reset
    assert 'Last day off' in msg and 'back on' in msg
    assert S.start_vacation(p, 5) == (False, "You're already on vacation.")

    ok, _ = S.end_vacation(p)
    assert ok and p.last_vacation_end is not None
    ok, msg = S.start_vacation(p, 5)
    assert not ok and 'VACATION ON COOLDOWN' in msg and '30 days after the last one ended' in msg

    p.last_vacation_end = utc(days=-29)
    assert not S.start_vacation(p, 3)[0]
    p.last_vacation_end = utc(days=-30, minutes=-1)
    assert S.start_vacation(p, 3)[0] and p.vacation_count == 2


def test_vacation_from_before_end_dates_counts_from_its_start(app):
    p = player(last_vacation_date=utc(days=-29).replace(tzinfo=None))
    assert not S.start_vacation(p, 3)[0]
    p.last_vacation_date = utc(days=-31).replace(tzinfo=None)
    assert S.start_vacation(p, 3)[0]


def test_end_vacation_stat_decay_and_vitality_mitigation(app):
    p = player(strength=10, intelligence=10, agility=10, sense=10, vitality=1,
               is_on_vacation=True, vacation_start_date=utc(days=-15))
    ok, msg = S.end_vacation(p)
    assert ok and not p.is_on_vacation and p.vacation_end_date is None and p.last_vacation_end
    assert p.strength == 9 and 'Stats reduced by 1' in msg  # 2 weeks * (1 - 0.01) -> 1

    tank = player(name='T', vitality=100, is_on_vacation=True, vacation_start_date=utc(days=-15))
    ok, msg = S.end_vacation(tank)
    assert tank.vitality == 100 and 'prevented all stat decay' in msg

    short = player(name='S', strength=5, is_on_vacation=True, vacation_start_date=utc(days=-2))
    ok, msg = S.end_vacation(short)
    assert short.strength == 5 and 'No stat reduction' in msg

    assert S.end_vacation(player(name='N')) == (False, "You are not on vacation.")


def test_days_reset_as_normal_during_a_vacation_but_misses_are_forgiven(app):
    p = player(current_streak=4, last_daily_reset=utc(days=-1), is_on_vacation=True,
               vacation_start_date=utc(days=-1), vacation_end_date=utc(days=5))
    daily = Quest(player_id=p.id, title='Read', is_daily=True, is_completed=True, progress=3)
    db.session.add(daily)
    db.session.commit()
    occurred, _ = S.check_daily_reset(p)          # a completed day: counts like any other
    assert occurred and p.current_streak == 5 and not daily.is_completed and daily.progress == 0
    assert p.is_on_vacation

    p.last_daily_reset = utc(days=-1)            # the next day: nothing done
    occurred, msgs = S.check_daily_reset(p)
    assert occurred and any(m.startswith('VACATION: 0/1 dailies done') for m in msgs)
    assert p.current_streak == 5 and not p.has_debuff and p.consecutive_missed_days == 0


def test_no_rest_day_needed_on_vacation(app):
    from app import rest_day
    p = player(is_on_vacation=True, vacation_start_date=utc(days=-1), vacation_end_date=utc(days=5))
    ok, msg = rest_day.take_today(p)
    assert not ok and 'Keep your rest day' in msg and p.rest_day_date is None


def test_weekly_reset_runs_during_a_vacation(app):
    p = player(gold=100, is_on_vacation=True, vacation_start_date=utc(days=-9), vacation_end_date=utc(days=5),
               last_weekly_reset=utc(days=-9))
    assert S.check_weekly_reset(p) and p.gold == 50


def test_coming_back_from_vacation_no_missed_days_held_against_you(app):
    end = utc(hours=-1)
    p = player(current_streak=5, last_daily_reset=utc(days=-8), is_on_vacation=True,
               vacation_start_date=utc(days=-8), vacation_end_date=end)
    db.session.add(Quest(player_id=p.id, title='Read', is_daily=True))
    db.session.commit()
    occurred, msgs = S.check_daily_reset(p)
    assert occurred and msgs[-1].startswith('VACATION OVER') and not p.is_on_vacation
    assert p.current_streak == 5 and not p.has_debuff and not p.in_penalty_zone
    assert S._utc(p.last_vacation_end) == end
    assert S.check_daily_reset(p) == (False, [])  # the next visit replays nothing


def test_days_after_the_vacation_count_as_normal(app):
    p = player(current_streak=5, last_daily_reset=utc(days=-6), is_on_vacation=True,
               vacation_start_date=utc(days=-6), vacation_end_date=utc(days=-2))
    db.session.add(Quest(player_id=p.id, title='Read', is_daily=True))
    db.session.commit()
    S.check_daily_reset(p)
    # 5 days inside the vacation forgiven, the one after it is a missed day
    assert not p.is_on_vacation and p.consecutive_missed_days == 1 and p.has_debuff and p.current_streak == 0


def test_last_vacation_summary(app):
    import pytz
    tz = pytz.timezone('Europe/Madrid')
    p = player(timezone='Europe/Madrid',
               last_vacation_date=tz.localize(datetime(2026, 12, 4, 20, 0)).astimezone(timezone.utc),
               last_vacation_end=tz.localize(datetime(2026, 12, 14, 1, 0)).astimezone(timezone.utc))
    now = tz.localize(datetime(2026, 12, 19, 12, 0)).astimezone(timezone.utc)
    assert S.last_vacation_summary(p, now) == {'last': 'Fri 4 Dec – Sun 13 Dec (10 days)',
                                               'next': 'Wed 13 Jan', 'next_in': 25}
    later = tz.localize(datetime(2027, 1, 13, 2, 0)).astimezone(timezone.utc)
    assert S.last_vacation_summary(p, later) == {'last': 'Fri 4 Dec – Sun 13 Dec (10 days)'}
    assert S.last_vacation_summary(player(name='New')) == {}


def test_vacation_ends_at_a_daily_reset_and_reports_its_dates(app):
    import pytz
    p = player(timezone='Europe/Madrid')
    tz = pytz.timezone('Europe/Madrid')
    # Friday 18 Dec 2026, 20:00 in Madrid, for 7 days: today plus 6 more
    now = tz.localize(datetime(2026, 12, 18, 20, 0)).astimezone(timezone.utc)
    end = S.vacation_end_for(p, 7, now)
    assert end.astimezone(tz) == tz.localize(datetime(2026, 12, 25, 1, 0))
    last, back = S.vacation_days(p, end)
    assert (S.fmt_day(last), S.fmt_day(back)) == ('Thu 24 Dec', 'Fri 25 Dec')
    # Just after midnight, before the 01:00 reset, the game day is still Friday: 1 day = Friday only
    early = tz.localize(datetime(2026, 12, 19, 0, 30)).astimezone(timezone.utc)
    assert S.vacation_end_for(p, 1, early).astimezone(tz) == tz.localize(datetime(2026, 12, 19, 1, 0))
    choices = S.vacation_choices(p, now)
    assert len(choices) == 30 and choices[0] == 'Fri 18 Dec' and choices[6] == 'Thu 24 Dec'

    p.is_on_vacation, p.vacation_end_date = True, end.replace(tzinfo=None)
    p.vacation_start_date = now.replace(tzinfo=None)
    assert S.vacation_status(p, now) == {'last': 'Thu 24 Dec', 'back': 'Fri 25 Dec', 'days_left': 7,
                                         'total': 7, 'day': 1, 'pct': 14}
    on_last_day = tz.localize(datetime(2026, 12, 24, 23, 0)).astimezone(timezone.utc)
    last_day = S.vacation_status(p, on_last_day)
    assert last_day['days_left'] == 1 and last_day['day'] == 7 and last_day['pct'] == 100


# --- penalty ladder ---

def test_first_reset_initializes_timestamp(app):
    p = player()
    p.last_daily_reset = None
    assert S.check_daily_reset(p) is False and p.last_daily_reset is not None


def _failed_penalty_player(**kw):
    p = player(level=10, xp=50, xp_required=S.calculate_xp_required(10), consecutive_missed_days=2,
               in_penalty_zone=True, has_debuff=True, strength=10, intelligence=10, agility=10, sense=10,
               vitality=10, last_daily_reset=one_reset_ago(), **kw)
    db.session.add(Quest(title='Daily', is_daily=True, player=p))
    db.session.add(Quest(title='PENALTY: Survive', is_penalty=True, rank='A', player=p,
                         due_date=utc(hours=-2).replace(tzinfo=None)))
    db.session.commit()
    return p


def test_failed_penalty_normal_mode_gives_xp_debt(app):
    p = _failed_penalty_player()
    occurred, msgs = S.check_daily_reset(p)
    assert occurred and any('XP DEBT 800 XP' in m for m in msgs)  # half of 1,610 = 805, rounded to 10
    assert (p.level, p.xp, p.strength, p.xp_debt) == (10, 50, 10, 800)
    assert not p.in_penalty_zone and not p.has_debuff and p.consecutive_missed_days == 0
    assert Quest.query.filter_by(is_penalty=True, is_completed=False).count() == 0


def test_failed_penalty_hardcore_loses_exactly_one_level(app):
    p = _failed_penalty_player(name='HC', hardcore=True)
    occurred, msgs = S.check_daily_reset(p)
    assert any('LEVEL LOST (now Lv 9)' in m for m in msgs)
    assert (p.level, p.xp, p.xp_required, p.strength, p.xp_debt) == (9, 0, S.calculate_xp_required(9), 10, 0)
    assert not p.in_penalty_zone


def test_no_level_down_while_penalty_deadline_pending(app):
    p = player(level=10, consecutive_missed_days=2, last_daily_reset=one_reset_ago())
    db.session.add(Quest(title='Daily', is_daily=True, player=p))
    db.session.add(Quest(title='PENALTY', is_penalty=True, player=p, due_date=utc(hours=5).replace(tzinfo=None)))
    db.session.commit()
    S.check_daily_reset(p)
    assert p.level == 10 and p.in_penalty_zone


def test_tank_gets_one_day_grace(app):
    p = player(job_class='Tank', last_daily_reset=one_reset_ago())
    db.session.add(Quest(title='Daily', is_daily=True, player=p)); db.session.commit()
    S.check_daily_reset(p)
    assert p.consecutive_missed_days == 1 and not p.has_debuff


def test_successful_day_builds_streak(app):
    p = player(current_streak=4, highest_streak=4, last_daily_reset=one_reset_ago())
    db.session.add(Quest(title='Daily', is_daily=True, is_completed=True, progress=50, player=p)); db.session.commit()
    S.check_daily_reset(p)
    q = Quest.query.one()
    assert (p.current_streak, p.highest_streak) == (5, 5)
    assert not q.is_completed and q.progress == 0


def test_long_absence_catch_up_is_capped(app):
    p = player(last_daily_reset=utc(days=-40))
    occurred, msgs = S.check_daily_reset(p)
    assert occurred and any('Hibernation' in m for m in msgs)


def test_weekly_reset_edge_cases(app):
    p = player(gold=500)
    p.last_weekly_reset = None
    assert S.check_weekly_reset(p) is False and p.last_weekly_reset is not None
    p.last_weekly_reset = utc(days=-30)
    assert S.check_weekly_reset(p) is True and p.gold == 250  # halved
    assert S.check_weekly_reset(p) is False and p.gold == 250  # once per week


# --- web push ---

def _sub(p, endpoint='https://push.example/1'):
    s = PushSubscription(player_id=p.id, endpoint=endpoint, p256dh='k', auth='a')
    db.session.add(s); db.session.commit()
    return s


def _vapid_keys():
    """A real key pair: (raw base64url private key, base64url public key)."""
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    from py_vapid import Vapid, b64urlencode
    v = Vapid(); v.generate_keys()
    priv = b64urlencode(v.private_key.private_numbers().private_value.to_bytes(32, 'big'))
    pub = b64urlencode(v.public_key.public_bytes(Encoding.X962, PublicFormat.UncompressedPoint))
    return priv, pub, v


@pytest.fixture
def vapid_env(monkeypatch):
    priv, pub, v = _vapid_keys()
    monkeypatch.setenv('VAPID_PRIVATE_KEY', priv)
    monkeypatch.delenv('VAPID_PUBLIC_KEY', raising=False)
    return priv, pub, v


def test_push_requires_key_and_subscriptions(app, monkeypatch, vapid_env):
    p = player()
    monkeypatch.delenv('VAPID_PRIVATE_KEY', raising=False)
    with patch('app.services.webpush') as wp:
        r = S.trigger_push_notification(p.id, 'T', 'M')
        assert r['sent'] == 0 and 'not configured' in r['errors'][0]
        monkeypatch.setenv('VAPID_PRIVATE_KEY', vapid_env[0])
        assert S.trigger_push_notification(p.id, 'T', 'M') == {'devices': 0, 'sent': 0, 'errors': []}
        monkeypatch.setenv('VAPID_PRIVATE_KEY', 'not-a-key')
        assert S.trigger_push_notification(p.id, 'T', 'M')['errors']
        assert not wp.called


def test_vapid_public_key_is_derived_from_private_key(app, monkeypatch, vapid_env):
    priv, pub, v = vapid_env
    assert S.vapid_public_key() == pub
    monkeypatch.setenv('VAPID_PUBLIC_KEY', 'someOtherKey')   # mismatch: the derived key still wins
    assert S.vapid_public_key() == pub
    monkeypatch.setenv('VAPID_PRIVATE_KEY', v.private_pem().decode())   # PEM works too
    assert S.vapid_public_key() == pub
    monkeypatch.setenv('VAPID_PRIVATE_KEY', v.private_pem().decode().replace('\n', '\\n'))  # one-line env var
    assert S.vapid_public_key() == pub
    monkeypatch.delenv('VAPID_PRIVATE_KEY')
    assert S.vapid_public_key() is None


def test_push_success_sends_payload(app, vapid_env, monkeypatch):
    monkeypatch.setenv('VAPID_SUBJECT', 'mailto:me@example.com')
    p = player(); _sub(p)
    with patch('app.services.webpush') as wp:
        r = S.trigger_push_notification(p.id, 'Title', 'Body', url='/x')
    assert r == {'devices': 1, 'sent': 1, 'errors': []}
    kwargs = wp.call_args.kwargs
    assert kwargs['subscription_info']['endpoint'] == 'https://push.example/1'
    assert '"title": "Title"' in kwargs['data'] and kwargs['ttl'] == 86400
    assert kwargs['vapid_claims'] == {'sub': 'mailto:me@example.com'}
    assert kwargs['timeout'] == S.PUSH_TIMEOUT_SECONDS and kwargs['requests_session'] is S._push_session()
    assert Notification.query.count() == 0


def test_push_gone_subscription_removed_and_errors_logged(app, vapid_env):
    p = player(); _sub(p, 'https://push.example/gone'); _sub(p, 'https://push.example/broken')

    def fake(subscription_info, **kw):
        if subscription_info['endpoint'].endswith('gone'):
            raise WebPushException('gone', response=SimpleNamespace(status_code=410))
        raise RuntimeError('network down')

    with patch('app.services.webpush', side_effect=fake):
        r = S.trigger_push_notification(p.id, 'T', 'M')
    assert r['sent'] == 0 and r['errors'] == ['push.example: 410', 'unexpected: RuntimeError']
    assert [s.endpoint for s in PushSubscription.query] == ['https://push.example/broken']
    log = Notification.query.one().message
    assert 'push.example: 410' in log and 'RuntimeError' in log


# --- scheduled jobs ---

# --- equipment / stats ---

def _gear(name, slot, stat, value):
    i = RewardItem(name=name, cost=1, currency='coins', item_type='equipment', slot=slot, stat_bonus=stat, stat_value=value)
    db.session.add(i); db.session.commit()
    return i


def test_total_stats_with_gear_shadows_and_debuff(app):
    p = player(strength=10, intelligence=10, agility=10, vitality=10, sense=10)
    db.session.add(Inventory(player_id=p.id, item_id=_gear('Blade', 'weapon', 'STR', 5).id, is_equipped=True))
    db.session.add(Inventory(player_id=p.id, item_id=_gear('Hood', 'head', 'SNS', 3).id, is_equipped=False))
    db.session.commit()
    assert S.calculate_total_stats(p)['strength'] == 15 and S.calculate_total_stats(p)['sense'] == 10

    db.session.add(Shadow(player_id=p.id, original_quest_name='Raid')); db.session.commit()
    assert S.calculate_total_stats(p)['strength'] == 15  # int(15 * 1.0101)

    p.has_debuff = True
    assert S.calculate_total_stats(p)['strength'] == 12  # int(15 * 0.81)


def test_equip_service_rejects_other_players_items(app):
    owner, thief = player(name='Owner'), player(name='Thief')
    inv = Inventory(player_id=owner.id, item_id=_gear('Axe', 'weapon', 'STR', 1).id)
    db.session.add(inv); db.session.commit()
    assert S.equip_item_service(thief, inv.id) == (False, 'Item not found.')
    assert S.unequip_item_service(thief, inv.id) == (False, 'Item not found.')


# --- progression ---

def test_class_evolution_chain(app):
    p = player(job_class='Assassin', level=19)
    assert S.check_class_evolution(p) == (False, None)
    p.level = 20
    assert S.check_class_evolution(p) == (True, 'Shadow Assassin')
    p.level = 100
    names = [S.check_class_evolution(p)[1] for _ in range(4)]
    assert names == ['Shadow Lord', 'Nightwalker', 'Eclipse Bringer', 'Monarch of Shadows']
    assert S.check_class_evolution(p) == (False, None)


def test_rank_up_requires_level_and_stats(app):
    p = player(rank='E', level=10, strength=10, intelligence=10, agility=10, vitality=10, sense=9)
    assert S.check_player_rank_up(p) == (False, None)  # 49 total stats
    p.sense = 10
    assert S.check_player_rank_up(p) == (True, 'D')
    p.rank = 'S'
    assert S.check_player_rank_up(p) == (False, None)


def test_level_up_grants_stats_evolves_and_ranks(app):
    p = player(job_class='Mage', level=19, xp=10_000, xp_required=100,
               strength=20, intelligence=20, agility=20, vitality=20, sense=20)
    assert S.process_level_up(p)
    assert p.level > 19 and p.strength > 20
    assert p.job_class == 'Archmage' and p.just_evolved == 'Archmage'
    assert p.rank != 'E'


def test_class_bonuses_on_rewards(app):
    assassin = player(name='A', job_class='Assassin', xp_required=10_000)
    mage = player(name='M', job_class='Mage', xp_required=10_000)
    qa = Quest(title='QA', rank='B', player=assassin)
    qm = Quest(title='QM', rank='B', player=mage)
    db.session.add_all([qa, qm]); db.session.commit()
    _, _, coins_a, *_ = S.process_quest_completion(assassin, qa)
    xp_m, *_ = S.process_quest_completion(mage, qm)
    assert coins_a == int(int(15 * 1.005) * 1.10)
    assert xp_m == int(int(300 * 1.005) * 1.10)


def test_completed_quest_is_not_rewarded_twice(app):
    p = player(xp_required=10_000)
    q = Quest(title='Once', rank='C', player=p, xp_reward=100); db.session.add(q); db.session.commit()
    S.process_quest_completion(p, q)
    xp = p.xp
    assert S.process_quest_completion(p, q) is None and p.xp == xp


def test_titles_unlock_from_stats_and_coins(app):
    S.seed_titles()
    p = player(strength=50, coins=5000)
    unlocked = S.check_title_unlocks(p)
    assert {"Titan's Grip", 'Coin Hoarder'} <= set(unlocked)


def test_title_service_and_shadow_extraction_edge_cases(app):
    p = player()
    assert S.equip_title_service(p, 9999) == (False, 'Title not unlocked.')
    assert S.extract_shadow(p, 9999) == (False, 'Quest not found.')
    q = Quest(title='Not Yet', rank='S', player=p); db.session.add(q); db.session.commit()
    assert S.extract_shadow(p, q.id) == (False, 'Quest must be completed first.')
    q.is_completed = True; db.session.commit()
    assert S.extract_shadow(p, q.id)[0]
    assert S.extract_shadow(p, q.id) == (False, 'Already Arised.')
    weak = Quest(title='Weak', rank='C', player=p, is_completed=True); db.session.add(weak); db.session.commit()
    assert S.extract_shadow(p, weak.id) == (False, 'Only S-Rank feats can be extracted.')


def test_auto_complete_dailies(app):
    p = player(xp_required=10_000)
    assert S.auto_complete_dailies(p) == (0, 'No active daily quests to complete.')
    db.session.add(Quest(title='D', is_daily=True, player=p)); db.session.commit()
    count, _ = S.auto_complete_dailies(p)
    assert count == 1 and Quest.query.one().is_completed


def test_categorized_quests(app):
    p = player()
    db.session.add_all([
        Quest(title='Daily', is_daily=True, player=p),
        Quest(title='Later', player=p, due_date=datetime(2030, 1, 2)),
        Quest(title='Sooner', player=p, due_date=datetime(2030, 1, 1)),
        Quest(title='Penalty', player=p, is_penalty=True, due_date=datetime(2031, 1, 1)),
        Quest(title='Backlog', player=p),
        Quest(title='Hidden', player=p, is_completed=True),
    ])
    db.session.commit()
    dailies, scheduled, backlog = S.get_categorized_quests(p.id)
    assert [q.title for q in dailies] == ['Daily']
    assert [q.title for q in scheduled] == ['Sooner', 'Later', 'Penalty']
    assert [q.title for q in backlog] == ['Backlog']


def test_seed_database_is_idempotent(app):
    S.seed_database()
    items, titles = RewardItem.query.count(), Title.query.count()
    S.seed_database()
    assert RewardItem.query.count() == items > 20
    assert Title.query.count() == titles == len(S.TITLE_DEFINITIONS)
    assert Player.query.count() == 0  # no stray default player


def test_create_notification(app):
    p = player()
    S.create_notification(p.id, 'hello', 'success')
    n = Notification.query.one()
    assert (n.message, n.category, n.is_read) == ('hello', 'success', False)


def test_quest_stat_rewards_scale_with_rank(app):
    p = player(xp_required=10_000, sense=1, intelligence=1)
    for rank, stat in (('B', 'SNS'), ('A', 'SNS'), ('S', 'INT'), ('C', 'INT')):
        db.session.add(Quest(title=rank, rank=rank, stat_reward=stat, player=p))
    db.session.commit()
    for q in Quest.query.order_by(Quest.id):
        S.process_quest_completion(p, q)
    # S-Rank also triggers an instant level up (+1 to every stat)
    assert p.level == 2
    assert p.sense == 1 + 1 + 2 + 1      # B +1, A +2, level up +1
    assert p.intelligence == 1 + 3 + 1   # S +3, C gives no stat, level up +1


def test_flat_stat_title_bonus(app):
    S.seed_titles()
    p = player(strength=10)
    p.current_title = Title.query.filter_by(name='Wolf Slayer').first()  # STR +3
    assert S.calculate_total_stats(p)['strength'] == 13
    assert S.coin_multiplier(p) == 1.0


def test_allocate_nothing_is_rejected(app):
    p = player(attribute_points=3)
    assert S.allocate_attributes(p, {'STR': 0}) == (False, 'No points selected.')
    assert S.allocate_attributes(p, {'SNS': 2, 'AGI': 1})[0] and (p.sense, p.agility) == (3, 2)
