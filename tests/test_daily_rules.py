"""Daily quests: Rank B at most, the Architect's per-day review, and the 600 XP/day ceiling."""
import pytest

from app import league
from app import services as S
from app.ai_guardian import TheArchitect
from app.extensions import db
from app.models import Notification, Player, Quest


def me():
    db.session.expire_all()
    return Player.query.filter_by(name='AuthUser').first()


@pytest.fixture
def architect(monkeypatch):
    """Fake model: records calls; answers from a dict (title -> rank), None = model unavailable."""
    calls, answers = [], {}

    def assess(title, daily=False, background=False):
        calls.append((title, daily))
        return answers.get(title)
    monkeypatch.setattr(TheArchitect, 'assess_rank',
                        classmethod(lambda cls, t, daily=False, background=False: assess(t, daily, background)))
    return calls, answers


def add(client, token, title, rank, daily=True, **extra):
    data = {'title': title, 'rank': rank, 'csrf_token': token, **extra}
    if daily:
        data['is_daily'] = 'on'
    return client.post('/add_quest', data=data, follow_redirects=True).data.decode()


# ---------------------------------------------------------------- rank rules

def test_daily_rank_helper(architect):
    calls, answers = architect
    assert league.daily_rank('S', 'Drink water', review=False)[:2] == (
        'B', ['Daily quests go up to Rank B: A and S are for one-off feats. Set to Rank B.'])
    answers['3 hours of deep work'] = 'B'
    assert league.daily_rank('B', '3 hours of deep work') == ('B', [], True)
    assert calls[-1] == ('3 hours of deep work', True)   # judged on the per-day scale
    answers['Drink water'] = 'E'
    rank, notes, reviewed = league.daily_rank('C', 'Drink water')
    assert (rank, reviewed) == ('E', True) and "assessed the daily 'Drink water' as Rank E" in notes[0]
    answers['Gym'] = 'S'                                   # never raised, never above B
    assert league.daily_rank('D', 'Gym')[0] == 'D'
    assert league.daily_rank('C', 'Unknown')[:3] == ('C', [], False)   # model unavailable
    calls.clear()
    assert league.daily_rank('E', 'Make bed') == ('E', [], True) and not calls  # E/D need no review


def test_review_can_be_disabled(architect, monkeypatch):
    monkeypatch.setenv('ARCHITECT_RANK_REVIEW', '0')
    architect[1]['X'] = 'E'
    assert league.daily_rank('B', 'X')[0] == 'B' and not architect[0]


def test_add_daily_is_capped_and_reviewed(auth_client, app, csrf_token, architect):
    calls, answers = architect
    page = add(auth_client, csrf_token, 'Drink water', 'S')
    assert 'Daily quests go up to Rank B' in page
    answers['Scroll less'] = 'D'
    page = add(auth_client, csrf_token, 'Scroll less', 'B')
    assert "assessed the daily &#39;Scroll less&#39; as Rank D" in page
    quests = {q.title: q for q in Quest.query.all()}
    assert quests['Drink water'].rank == 'B' and quests['Scroll less'].rank == 'D'
    assert quests['Scroll less'].rank_reviewed and not quests['Drink water'].rank_reviewed  # model had no answer
    assert league.rank_slots_left(me()) == {'S': 1, 'A': 3}   # dailies never use weekly A/S slots

    add(auth_client, csrf_token, 'Big launch', 'A', daily=False)  # one-offs keep their rules
    assert Quest.query.filter_by(title='Big launch').one().rank == 'A'


def test_edit_rules(auth_client, app, csrf_token, architect):
    p = me(); p.coins = 1000
    one_off = Quest(title='Ship v2', rank='A', player=p)
    daily = Quest(title='Deep work', rank='C', is_daily=True, player=p)
    db.session.add_all([one_off, daily]); db.session.commit()

    page = auth_client.post(f'/edit_quest/{one_off.id}', data={'title': 'Ship v2', 'rank': 'A', 'is_daily': 'on',
                                                             'csrf_token': csrf_token}, follow_redirects=True).data.decode()
    assert 'Daily quests go up to Rank B' in page and db.session.get(Quest, one_off.id).rank == 'B'

    auth_client.post(f'/edit_quest/{daily.id}', data={'title': 'Deep work', 'rank': 'S', 'csrf_token': csrf_token})
    assert db.session.get(Quest, daily.id).rank == 'B'
    assert b'value="S"' not in auth_client.get(f'/edit_quest/{daily.id}').data


def test_setup_dailies_are_capped(client, app):
    from .utils import get_csrf_from_response
    p = Player(name='New', setup_complete=False); p.set_password('pw'); db.session.add(p); db.session.commit()
    token = get_csrf_from_response(client.get('/login'))
    client.post('/login', data={'username': 'New', 'password': 'pw', 'csrf_token': token})
    token = get_csrf_from_response(client.get('/setup'))
    assert b'<option value="S">' not in client.get('/setup').data
    form = {'csrf_token': token, 'penalty': 'Run 5k'}
    for i, rank in enumerate('SABE', start=1):
        form[f'quest{i}'] = f'Habit {i}'
        form[f'quest{i}_rank'] = rank
    client.post('/setup', data=form)
    assert sorted(q.rank for q in Quest.query.filter_by(player_id=p.id)) == ['B', 'B', 'B', 'E']


# ---------------------------------------------------------------- 600 XP/day ceiling

def test_daily_xp_ceiling(auth_client, app, csrf_token):
    p = me(); p.xp_required = 100_000
    quests = [Quest(title=f'B{i}', rank='B', is_daily=True, player=p) for i in range(3)]
    db.session.add_all(quests); db.session.commit()
    week = league.week_start_for()

    xp = [S.process_quest_completion(p, q)[0] for q in quests[:2]]
    assert all(x >= 300 for x in xp) and league.weekly_points(p.id, week) == 60.0  # (+INT bonus)
    xp_before = p.xp
    page = auth_client.post(f'/complete/{quests[2].id}', data={'csrf_token': csrf_token}, follow_redirects=True).data.decode()
    assert 'daily XP limit reached (600/day)' in page
    p = me()
    # third daily paid no XP and no league points; the all-dailies bonus is separate and still paid
    assert league.weekly_points(p.id, week) == 60.0 + S.DAILY_BONUS_XP / 10
    assert p.xp - xp_before == int(S.DAILY_BONUS_XP * S.xp_multiplier(p)) or p.xp - xp_before == S.DAILY_BONUS_XP


def test_ceiling_counts_only_dailies_and_resets(app):
    p = Player(name='Q', setup_complete=True, xp_required=100_000); p.set_password('pw'); db.session.add(p); db.session.commit()
    one_off = Quest(title='Project', rank='A', player=p)
    d1, d2 = (Quest(title=f'D{i}', rank='B', is_daily=True, player=p) for i in range(2))
    db.session.add_all([one_off, d1, d2]); db.session.commit()
    assert S.process_quest_completion(p, one_off)[0] > 0
    assert S.process_quest_completion(p, d1)[0] >= 300 and S.process_quest_completion(p, d2)[0] >= 300
    d1.is_completed = d2.is_completed = False   # what the daily reset does
    assert S.process_quest_completion(p, d1)[0] >= 300


# ---------------------------------------------------------------- existing dailies

def test_migration_caps_old_a_s_dailies(app):
    from app.schema_upgrades import _cap_daily_ranks
    p = Player(name='Old'); db.session.add(p); db.session.commit()
    db.session.add_all([Quest(title='S daily', rank='S', is_daily=True, player=p, rank_reviewed=True),
                        Quest(title='A one-off', rank='A', player=p)])
    db.session.commit()
    _cap_daily_ranks()
    db.session.expire_all()
    ranks = {q.title: (q.rank, q.rank_reviewed) for q in Quest.query.all()}
    assert ranks == {'S daily': ('B', False), 'A one-off': ('A', None if ranks['A one-off'][1] is None else False)}


def test_background_review_of_existing_dailies(app, architect, monkeypatch):
    calls, answers = architect
    p = Player(name='Old'); db.session.add(p); db.session.commit()
    rows = {t: Quest(title=t, rank=r, is_daily=True, player=p) for t, r in
            (('Drink water', 'B'), ('3h deep work', 'B'), ('Make bed', 'E'), ('Read', 'C'))}
    db.session.add_all(rows.values()); db.session.commit()

    monkeypatch.delenv('GEMINI_API_KEY', raising=False)
    assert league.review_existing_dailies(app) == 0 and not calls      # no model configured: skip

    monkeypatch.setenv('GEMINI_API_KEY', 'test')
    answers.update({'Drink water': 'E', '3h deep work': 'B'})           # 'Read': model unavailable
    checked = league.review_existing_dailies(app, batch=10)
    db.session.expire_all()
    got = {q.title: (q.rank, bool(q.rank_reviewed)) for q in Quest.query.all()}
    assert got['Drink water'] == ('E', True) and got['3h deep work'] == ('B', True)
    assert got['Make bed'] == ('E', False) and got['Read'] == ('C', False)  # E never queued; retried later
    assert checked == 2 and all(daily for _, daily in calls)
    note = Notification.query.one().message
    assert note == "ARCHITECT REVIEW: your daily 'Drink water' is now Rank E (was B)."

    answers['Read'] = 'C'
    from app import llm_budget
    calls.clear()
    assert league.review_existing_dailies(app) == 0 and not calls   # paused for an hour after the failure
    llm_budget._set_pause('background', 0)                         # (pause over)
    league.review_existing_dailies(app)
    db.session.expire_all()
    assert Quest.query.filter_by(title='Read').one().rank_reviewed
    calls.clear()
    assert league.review_existing_dailies(app) == 0 and not calls       # everything reviewed once
