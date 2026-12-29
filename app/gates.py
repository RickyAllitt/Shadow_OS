"""
Gates: timed challenges measured from the activity log (nothing to type in, just play).

  gate       Lv 15+. One per game week. Appears on its own; you choose when to ENTER. 72 h to clear
             two objectives and a boss. Reward: bonus XP (a quarter level), Coins and a loot drop.
  red        Lv 30+. A rare surprise (about 1 day in 5, max one a week). Enter within 24 h, then 48 h
             to clear harder objectives. Reward: half a level, double Coins, Rare-or-better loot.
             Failing or declining costs nothing.
  exam       Rank Assessment. Promotions to B, A and S (Lv 40/60/80) need a 7-day exam once the level
             and stat requirements are met. Failing allows a retry 3 days later.
  awakening  Second Awakening, Lv 50 with a class. A 7-day trial; clearing it lets you pick a
             specialisation (see progression.SPECIALIZATIONS).

Gate rewards never add league points: the league only counts the work itself.
"""
import json
import random
import zlib
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, func, or_

from app.extensions import db
from app.models import ActivityEvent, Gate

RANK_ORDER = 'EDCBAS'

GATE_LEVEL, RED_GATE_LEVEL, AWAKENING_LEVEL = 15, 30, 50
GATE_HOURS, RED_GATE_HOURS, RED_ENTER_HOURS, EXAM_DAYS = 72, 48, 24, 7
RED_GATE_DAILY_CHANCE = 20   # percent
EXAM_RETRY_DAYS = 3
EXAM_RANKS = ('B', 'A', 'S')

OBJECTIVE_LABELS = {
    'quests': "Clear {target} {min_rank}-rank or higher quests",
    'boss': "BOSS: clear a {min_rank}-rank or higher quest",
    'focus': "Focus for {target} minutes",
    'perfect': "Finish all dailies on {target} day{s}",
    'sleep': "Log 7h+ of sleep on {target} night{s}",
}

GATE_NAMES = {
    'gate': ('Hollow Barracks', 'Sunken Archive', 'Ashen Quarry', 'Frostbitten Den', 'Iron Catacombs',
             'Whispering Grove', 'Drowned Cathedral', 'Ember Mines'),
    'red': ('Crimson Labyrinth', 'Bleeding Citadel', 'Red Tundra', 'Scarlet Abyss'),
}


def now_utc():
    return datetime.now(timezone.utc)


def aware(dt):
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _naive(dt):
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


# ---------------------------------------------------------------- objectives

def _grade_for(level):
    return 'C' if level < 25 else 'B' if level < 50 else 'A'


def _templates(grade, red=False):
    """Objective pool for a grade. Red gates ask for more in less time."""
    base = {
        'C': {'quests': (3, 'D'), 'focus': 60, 'perfect': 1, 'sleep': 2, 'boss': 'B'},
        'B': {'quests': (4, 'C'), 'focus': 120, 'perfect': 2, 'sleep': 2, 'boss': 'B'},
        'A': {'quests': (5, 'C'), 'focus': 180, 'perfect': 2, 'sleep': 3, 'boss': 'A'},
    }[grade]
    if red:
        base = {**base, 'quests': (base['quests'][0] + 1, base['quests'][1]),
                'focus': int(base['focus'] * 1.5), 'boss': 'A'}
        base['perfect'] = 1
    return base


def _objective(kind, spec):
    if kind == 'quests':
        return {'type': 'quests', 'target': spec[0], 'min_rank': spec[1]}
    if kind == 'boss':
        return {'type': 'boss', 'target': 1, 'min_rank': spec}
    return {'type': kind, 'target': spec}


def build_objectives(grade, rng, red=False):
    pool = _templates(grade, red)
    picks = rng.sample(['quests', 'focus', 'perfect', 'sleep'], 2)
    return [_objective(k, pool[k]) for k in picks] + [_objective('boss', pool['boss'])]


EXAM_OBJECTIVES = {
    'B': [('quests', (8, 'C')), ('focus', 300), ('perfect', 3), ('boss', 'A')],
    'A': [('quests', (10, 'C')), ('focus', 420), ('perfect', 4), ('boss', 'A')],
    'S': [('quests', (12, 'B')), ('focus', 600), ('perfect', 5), ('boss', 'S')],
}
AWAKENING_OBJECTIVES = [('quests', (10, 'C')), ('focus', 360), ('perfect', 4), ('boss', 'A')]


def objective_label(o):
    return OBJECTIVE_LABELS[o['type']].format(target=o['target'], min_rank=o.get('min_rank', ''),
                                              s='s' if o['target'] != 1 else '')


def _window(gate):
    return _naive(aware(gate.entered_at)), _naive(aware(gate.expires_at))


def _window_events(gate):
    """Everything in the gate's window that can count, in one query (it was one per objective)."""
    if not gate.entered_at:
        return []
    start, end = _window(gate)
    return db.session.query(ActivityEvent.kind, ActivityEvent.rank, ActivityEvent.quest_id, ActivityEvent.minutes,
                            ActivityEvent.success, ActivityEvent.value).filter(
        ActivityEvent.player_id == gate.player_id,
        ActivityEvent.kind.in_(('effort', 'focus', 'daily_result', 'sleep')),
        ActivityEvent.occurred_at >= start, ActivityEvent.occurred_at <= end).all()


def measure(events, objective):
    """Progress of one objective, from the events of the gate's window."""
    kind = objective['type']
    if kind in ('quests', 'boss'):
        ranks = RANK_ORDER[RANK_ORDER.index(objective['min_rank']):]
        return sum(1 for e in events if e.kind == 'effort' and e.quest_id is not None and e.rank and e.rank in ranks)
    if kind == 'focus':
        return sum(e.minutes or 0 for e in events if e.kind == 'focus')
    if kind == 'perfect':
        return sum(1 for e in events if e.kind == 'daily_result' and e.success)
    if kind == 'sleep':
        return sum(1 for e in events if e.kind == 'sleep' and (e.value or 0) >= 7)
    return 0


def progress(gate):
    """[{'label', 'done', 'target', 'pct', 'complete', 'boss'}] for each objective."""
    rows = []
    events = _window_events(gate)
    for o in json.loads(gate.objectives):
        done = measure(events, o)
        rows.append({'label': objective_label(o), 'done': min(done, o['target']), 'target': o['target'],
                     'pct': min(100, round(done / o['target'] * 100)), 'complete': done >= o['target'],
                     'boss': o['type'] == 'boss'})
    return rows


# ---------------------------------------------------------------- creation

def _rng(*parts):
    return random.Random(zlib.crc32('-'.join(str(p) for p in parts).encode()))


def _week():
    from app.league import week_start_for
    return week_start_for()


def _new_gate(player, kind, title, objectives, grade, enter_by=None, target_rank=None):
    gate = Gate(player_id=player.id, kind=kind, grade=grade, title=title, objectives=json.dumps(objectives),
                week_start=_week(), enter_by=_naive(enter_by) if enter_by else None, target_rank=target_rank,
                appeared_at=_naive(now_utc()), status='waiting')
    db.session.add(gate)
    return gate


def _notify(player, title, body):
    from app.services import trigger_push_notification
    trigger_push_notification(player.id, title, body)


OPEN = ('waiting', 'active', 'cleared')   # not finished yet: shown on the dashboard


def _relevant_gates(player):
    """
    The gates every check below looks at, in one query: open ones, this week's, and failed exams (for
    the retry wait). The ensure_* functions take this list and add the gates they create to it.
    """
    return player.gates.filter(or_(Gate.status.in_(OPEN), Gate.week_start == _week(),
                                   and_(Gate.kind == 'exam', Gate.status == 'failed'))).order_by(Gate.id).all()


def ensure_weekly_gate(player, gates=None):
    from app.progression import effective_level
    if effective_level(player) < GATE_LEVEL:
        return None
    gates = _relevant_gates(player) if gates is None else gates
    week = _week()
    if any(g.kind == 'gate' and g.week_start == week for g in gates):
        return None
    rng = _rng(player.id, week, 'gate')
    grade = _grade_for(player.level)
    title = f"{grade}-Rank Gate: {rng.choice(GATE_NAMES['gate'])}"
    from app.league import week_ends_at
    enter_by = week_ends_at(week)
    gate = _new_gate(player, 'gate', title, build_objectives(grade, rng), grade, enter_by=enter_by)
    gates.append(gate)
    _notify(player, "A GATE HAS APPEARED", f"{title}. Enter it this week.")
    return gate


def maybe_spawn_red_gate(player, now=None, gates=None):
    from app.progression import effective_level
    if effective_level(player) < RED_GATE_LEVEL:
        return None
    now = now or now_utc()
    day = now.date().isoformat()
    if _rng(player.id, day, 'red').randrange(100) >= RED_GATE_DAILY_CHANCE:
        return None
    gates = _relevant_gates(player) if gates is None else gates
    week = _week()
    if any(g.kind == 'red' and (g.week_start == week or g.status in ('waiting', 'active')) for g in gates):
        return None
    rng = _rng(player.id, day, 'red-content')
    grade = _grade_for(player.level)
    title = f"RED GATE: {rng.choice(GATE_NAMES['red'])}"
    gate = _new_gate(player, 'red', title, build_objectives(grade, rng, red=True), grade,
                     enter_by=now + timedelta(hours=RED_ENTER_HOURS))
    gates.append(gate)
    _notify(player, "WARNING: RED GATE", f"{title} opened. Enter within {RED_ENTER_HOURS}h or it closes.")
    return gate


def ensure_rank_exam(player, now=None, gates=None):
    """Open a Rank Assessment once the player qualifies for B, A or S."""
    from app.services import RANK_REQUIREMENTS, total_base_stats
    if player.rank not in RANK_REQUIREMENTS:
        return None
    next_rank, req_level, req_stats = RANK_REQUIREMENTS[player.rank]
    if next_rank not in EXAM_RANKS or player.level < req_level or total_base_stats(player) < req_stats:
        return None
    gates = _relevant_gates(player) if gates is None else gates
    exams = [g for g in gates if g.kind == 'exam' and g.target_rank == next_rank]
    if any(g.status in OPEN for g in exams):
        return None
    now = now or now_utc()
    fails = [aware(g.finished_at) for g in exams if g.status == 'failed' and g.finished_at]
    if fails and max(fails) + timedelta(days=EXAM_RETRY_DAYS) > now:
        return None
    objectives = [_objective(k, v) for k, v in EXAM_OBJECTIVES[next_rank]]
    gate = _new_gate(player, 'exam', f"RANK ASSESSMENT: {next_rank}-RANK", objectives, next_rank,
                     target_rank=next_rank)
    gates.append(gate)
    _notify(player, "RANK ASSESSMENT", f"You qualify for {next_rank}-Rank. Pass the assessment to be promoted.")
    return gate


def ensure_awakening(player, gates=None):
    from app.progression import base_class, effective_level
    if player.specialization or not base_class(player.job_class) or effective_level(player) < AWAKENING_LEVEL:
        return None
    gates = _relevant_gates(player) if gates is None else gates
    if any(g.kind == 'awakening' and g.status in OPEN for g in gates):
        return None
    objectives = [_objective(k, v) for k, v in AWAKENING_OBJECTIVES]
    gate = _new_gate(player, 'awakening', "SECOND AWAKENING TRIAL", objectives, 'S')
    gates.append(gate)
    _notify(player, "SECOND AWAKENING", "Your power has hit its limit. A trial awaits.")
    return gate


# ---------------------------------------------------------------- lifecycle

def duration(gate):
    return {'gate': timedelta(hours=GATE_HOURS), 'red': timedelta(hours=RED_GATE_HOURS)}.get(
        gate.kind, timedelta(days=EXAM_DAYS))


def enter(player, gate_id, now=None):
    gate = db.session.get(Gate, gate_id)
    if not gate or gate.player_id != player.id:
        return False, "Gate not found."
    if gate.status != 'waiting':
        return False, "That gate can't be entered."
    now = now or now_utc()
    if gate.enter_by and aware(gate.enter_by) < now:
        gate.status, gate.finished_at = 'missed', _naive(now)
        db.session.commit()
        return False, "The gate has already closed."
    gate.status, gate.entered_at, gate.expires_at = 'active', _naive(now), _naive(now + duration(gate))
    db.session.commit()
    hours = int(duration(gate).total_seconds() // 3600)
    return True, f"ENTERED: {gate.title}. You have {hours} hours. Clear every objective."


def decline(player, gate_id, now=None):
    gate = db.session.get(Gate, gate_id)
    if not gate or gate.player_id != player.id or gate.status != 'waiting' or gate.kind in ('exam', 'awakening'):
        return False, "That gate can't be declined."
    gate.status, gate.finished_at = 'declined', _naive(now or now_utc())
    db.session.commit()
    return True, f"You turned away from {gate.title}."


def update_status(gate, now=None, rows=None):
    """Advance one gate's state (`rows`: its progress(), if known). Returns a message if something changed."""
    now = now or now_utc()
    if gate.status == 'waiting' and gate.enter_by and aware(gate.enter_by) < now:
        gate.status, gate.finished_at = 'missed', _naive(now)
        return None
    if gate.status != 'active':
        return None
    if all(o['complete'] for o in (progress(gate) if rows is None else rows)):
        gate.status, gate.finished_at = 'cleared', _naive(now)
        _notify(gate.player, "GATE CLEARED", f"{gate.title} cleared. Claim your rewards.")
        return f"GATE CLEARED: {gate.title}. Claim your rewards!"
    if aware(gate.expires_at) < now:
        gate.status, gate.finished_at = 'failed', _naive(now)
        if gate.kind == 'exam':
            return f"{gate.title} FAILED. You may retake it in {EXAM_RETRY_DAYS} days."
        return f"{gate.title} collapsed. Nothing was lost; another will come."
    return None


def refresh(player, now=None):
    """Spawn due gates and advance existing ones. Returns messages to show the player."""
    return refresh_with_cards(player, now)[0]


def refresh_with_cards(player, now=None):
    """refresh(), plus the gates to show on the dashboard: (messages, [(gate, progress rows), ...])."""
    now = now or now_utc()
    gates = _relevant_gates(player)
    ensure_weekly_gate(player, gates)
    maybe_spawn_red_gate(player, now, gates)
    ensure_rank_exam(player, now, gates)
    ensure_awakening(player, gates)
    messages, cards = [], []
    for gate in gates:
        if gate.status not in OPEN:
            continue
        rows = progress(gate)
        msg = update_status(gate, now, rows)
        if msg:
            messages.append(msg)
        if gate.status in OPEN:
            cards.append((gate, rows))
    if db.session.new or db.session.dirty:
        db.session.commit()
    return messages, cards


def refresh_all(app_instance, now=None):
    """Background tick: keep every player's gates current (so clears and spawns notify on time)."""
    from app.models import Player
    with app_instance.app_context():
        count = 0
        for player in Player.query.filter(Player.setup_complete.is_(True)).all():
            count += len(refresh(player, now))
        return count


# ---------------------------------------------------------------- rewards

def claim(player, gate_id, rng=random):
    """Collect a cleared gate. Returns (ok, [messages], redirect_endpoint or None)."""
    from app import loot
    from app.services import add_xp, check_title_unlocks, process_level_up
    gate = db.session.get(Gate, gate_id)
    if not gate or gate.player_id != player.id:
        return False, ["Gate not found."], None
    if gate.status != 'cleared':
        return False, ["Clear the gate before claiming it."], None

    gate.status = 'claimed'
    messages, endpoint = [], None
    if gate.kind in ('gate', 'red'):
        share = 0.5 if gate.kind == 'red' else 0.25
        xp = int(round(player.xp_required * share, -1))
        coins = {'C': 100, 'B': 200, 'A': 350}.get(gate.grade, 100) * (2 if gate.kind == 'red' else 1)
        player.debt_paid = 0
        add_xp(player, xp)
        player.coins += coins
        messages.append(f"{gate.title} REWARDS: +{xp:,} XP, +{coins} Coins.")
        floor = 'rare' if gate.kind == 'red' else 'common'
        from app.progression import effective_level
        rarity = 'legendary' if gate.kind == 'red' and effective_level(player) >= 80 else None
        messages.append(loot.grant_loot(player, rng, floor=floor, rarity=rarity))
    elif gate.kind == 'exam':
        player.rank = gate.target_rank
        player.just_ranked_up = gate.target_rank
        messages.append(f"ASSESSMENT PASSED: you are now {gate.target_rank}-Rank!")
    elif gate.kind == 'awakening':
        messages.append("TRIAL CLEARED. Choose the path of your Second Awakening.")
        endpoint = 'main.awakening'

    process_level_up(player)
    check_title_unlocks(player)
    db.session.commit()
    return True, messages, endpoint


def cleared_counts(player):
    """{kind: how many of the player's gates are cleared and claimed}"""
    return dict(db.session.query(Gate.kind, func.count()).filter(
        Gate.player_id == player.id, Gate.status == 'claimed').group_by(Gate.kind).all())
