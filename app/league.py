"""
Weekly leagues, A/S rank caps, rivals and overtake alerts.

League points = base XP earned this week / 10 (XP before personal bonuses). Rewards are fixed per
action, so a Lv 40 and a Lv 12 hunter score the same for the same effort. The game week starts at the
Monday 01:00 reset (GAME_TIMEZONE), the same boundary as the weekly Gold reset.
"""
import os
from datetime import datetime, timedelta, timezone

from app.extensions import db
from app.models import ActivityEvent, Notification, Player, Quest, Rivalry

# League points = base XP / 10, i.e. XP before personal bonuses (INT, class, titles, sleep), so the
# same effort scores the same for every hunter. An instant-level-up S-rank counts as 1,000 XP.
LEAGUE_XP_PER_POINT = 10
S_RANK_LEAGUE_XP = 1000

# Max A/S rank quests a hunter can create (or promote to) per week. Dailies can't be A/S at all.
WEEKLY_RANK_CAPS = {'S': 1, 'A': 3}
RANK_ORDER = ['E', 'D', 'C', 'B', 'A', 'S']

# Daily quests: rank B at most (A/S are for capped one-off feats), and daily-quest XP and league
# points count up to DAILY_XP_CAP per game day (the all-dailies bonus is separate).
MAX_DAILY_RANK = 'B'
DAILY_XP_CAP = 600
DAILY_REVIEW_RANKS = ('C', 'B')   # hand-picked daily ranks the Architect double-checks


# ---------------------------------------------------------------- weeks

def week_start_for(dt=None):
    """Monday date of the game week containing dt (aware or naive-UTC datetime)."""
    from app.services import GAME_TIMEZONE, get_latest_daily_reset_time
    dt = dt or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    day = get_latest_daily_reset_time(dt.astimezone(GAME_TIMEZONE)).date()  # the "game day"
    return day - timedelta(days=day.weekday())


def week_ends_at(week_start):
    """UTC datetime of the reset that closes the week."""
    from app.services import GAME_TIMEZONE, RESET_HOUR
    nxt = week_start + timedelta(days=7)
    return GAME_TIMEZONE.localize(datetime(nxt.year, nxt.month, nxt.day, RESET_HOUR)).astimezone(timezone.utc)


# ---------------------------------------------------------------- recording

def record(player, kind, *, points=0.0, minutes=0, success=None, rank=None, when=None):
    event = ActivityEvent(player_id=player.id, kind=kind, points=round(points, 3), minutes=minutes,
                          success=success, rank=rank, week_start=week_start_for(when))
    if when is not None:
        event.occurred_at = when
    db.session.add(event)
    return event


def record_points(player, kind, base_xp, minutes=0):
    """Log league points (base XP / 10), then tell anyone this hunter just passed in the league."""
    if base_xp <= 0:
        return
    week = week_start_for()
    scores = week_scores(week)   # everyone's, in one query
    event = record(player, kind, points=base_xp / LEAGUE_XP_PER_POINT, minutes=minutes)
    mine = scores.get(player.id, 0.0)
    notify_overtaken(player, round(mine, 1), round(mine + event.points, 1), week, scores)


# ---------------------------------------------------------------- standings

def weekly_points(player_id, week):
    total = db.session.query(db.func.coalesce(db.func.sum(ActivityEvent.points), 0.0)).filter(
        ActivityEvent.player_id == player_id, ActivityEvent.week_start == week).scalar()
    return round(float(total), 1)


def week_scores(week):
    """{player_id: points} for everyone who scored in the week."""
    return {pid: float(points or 0) for pid, points in db.session.query(
        ActivityEvent.player_id, db.func.sum(ActivityEvent.points)).filter(
        ActivityEvent.week_start == week).group_by(ActivityEvent.player_id)}


def week_tally(player_ids, week):
    """
    What the dashboard needs from one week's activity log, in one query:
    {player_id: {'points', 'done' and 'days' (dailies), 'claims' {rank: n}, 'seen' (results popup shown)}}
    """
    tally = {pid: {'points': 0.0, 'done': 0, 'days': 0, 'claims': {}, 'seen': False} for pid in player_ids}
    for pid, kind, rank, success, n, points in db.session.query(
            ActivityEvent.player_id, ActivityEvent.kind, ActivityEvent.rank, ActivityEvent.success,
            db.func.count(), db.func.sum(ActivityEvent.points)).filter(
            ActivityEvent.player_id.in_(player_ids), ActivityEvent.week_start == week).group_by(
            ActivityEvent.player_id, ActivityEvent.kind, ActivityEvent.rank, ActivityEvent.success):
        t = tally[pid]
        t['points'] += float(points or 0)
        if kind == 'daily_result':
            t['days'] += n
            t['done'] += n if success else 0
        elif kind == 'rank_claim':
            t['claims'][rank] = t['claims'].get(rank, 0) + n
        elif kind == 'league_seen':
            t['seen'] = True
    for t in tally.values():
        t['points'] = round(t['points'], 1)
    return tally


def _rate(player, week, now, done, days, dailies):
    """Daily-completion % from the week's closed days, plus today if it already counts."""
    if week == week_start_for(now):
        all_done = bool(dailies) and all(q.is_completed for q in dailies)
        from app.rest_day import game_today, is_rest_day
        if all_done or not is_rest_day(player, game_today(player, now)):  # unfinished rest day: not counted
            days += 1
            done += 1 if all_done else 0
    return round(100.0 * done / days) if days else 0


def standings(week=None, now=None, players=None):
    """League table for a week: [{'player', 'points', 'daily_rate', 'focus_hours', 'position'}], best first.
    `players`: everyone who takes part, if already loaded."""
    now = now or datetime.now(timezone.utc)
    week = week or week_start_for(now)
    if players is None:
        players = Player.query.filter_by(setup_complete=True).all()
    ids = [p.id for p in players]
    # Three queries for the whole table (it was four per hunter)
    tally = {pid: {'points': 0.0, 'focus': 0, 'done': 0, 'days': 0} for pid in ids}
    for pid, kind, points, minutes, success in db.session.query(
            ActivityEvent.player_id, ActivityEvent.kind, ActivityEvent.points, ActivityEvent.minutes,
            ActivityEvent.success).filter(ActivityEvent.player_id.in_(ids), ActivityEvent.week_start == week):
        t = tally[pid]
        t['points'] += points or 0
        if kind == 'focus':
            t['focus'] += minutes or 0
        elif kind == 'daily_result':
            t['days'] += 1
            t['done'] += 1 if success else 0
    dailies = {pid: [] for pid in ids}
    if ids and week == week_start_for(now):
        for q in Quest.query.filter(Quest.player_id.in_(ids), Quest.is_daily.is_(True)):
            dailies[q.player_id].append(q)
    rows = []
    for p in players:
        t = tally[p.id]
        rows.append({
            'player': p,
            'points': round(float(t['points']), 1),
            'daily_rate': _rate(p, week, now, t['done'], t['days'], dailies[p.id]),
            'focus_hours': round(t['focus'] / 60, 1),
        })
    rows.sort(key=lambda r: (-r['points'], -r['daily_rate'], -r['focus_hours'], r['player'].name.lower()))
    for i, r in enumerate(rows, 1):
        r['position'] = i
    return rows


def notify_overtaken(player, before, after, week, scores=None):
    """Notify (and push) hunters whose weekly score this player just passed. Once per pair per week."""
    from app.services import trigger_push_notification
    scores = week_scores(week) if scores is None else scores
    passed = {pid: round(points, 1) for pid, points in scores.items()
              if pid != player.id and round(points, 1) > 0 and before <= round(points, 1) < after}
    if not passed:
        return
    for other in Player.query.filter(Player.id.in_(passed), Player.setup_complete.is_(True)).all():
        theirs = passed[other.id]
        msg = f"LEAGUE: {player.name} just overtook you this week ({after:.0f} pts vs your {theirs:.0f})."
        already = Notification.query.filter(
            Notification.player_id == other.id,
            Notification.message.like(f"LEAGUE: {player.name} just overtook you%"),
            Notification.created_at >= week_ends_at(week) - timedelta(days=7),
        ).first()
        if already:
            continue
        db.session.add(Notification(player_id=other.id, message=msg, category='warning'))
        trigger_push_notification(other.id, "OVERTAKEN", msg, url="/leaderboard")


# ---------------------------------------------------------------- rank caps & review

def rank_slots_used(player, week=None):
    week = week or week_start_for()
    used = dict.fromkeys(WEEKLY_RANK_CAPS, 0)
    for e in ActivityEvent.query.filter_by(player_id=player.id, week_start=week, kind='rank_claim'):
        if e.rank in used:
            used[e.rank] += 1
    return used


def rank_slots_left(player, used=None):
    """Free A/S slots this week. `used`: {rank: claims} if already known (week_tally)."""
    used = {**dict.fromkeys(WEEKLY_RANK_CAPS, 0), **(rank_slots_used(player) if used is None else used)}
    return {r: max(0, cap - used[r]) for r, cap in WEEKLY_RANK_CAPS.items()}


def architect_review(title, requested):
    """
    Second opinion on self-assigned A/S ranks. The Architect can only LOWER a rank, and only
    when the real model answered (the keyword fallback is too crude to overrule a player).
    Disable with ARCHITECT_RANK_REVIEW=0. Returns (rank, message or None).
    """
    if requested not in WEEKLY_RANK_CAPS or os.environ.get('ARCHITECT_RANK_REVIEW', '1') == '0':
        return requested, None
    from app.ai_guardian import TheArchitect
    assessed = TheArchitect.assess_rank(title)
    if assessed and RANK_ORDER.index(assessed) < RANK_ORDER.index(requested):
        return assessed, f"The Architect assessed '{title}' as Rank {assessed} (you chose {requested})."
    return requested, None


def daily_rank(requested, title=None, review=True, background=False):
    """
    Rank for a daily quest: capped at MAX_DAILY_RANK, then (for hand-picked C/B) the Architect's
    second opinion on the per-day scale. It can only lower a rank. Returns (rank, [messages], reviewed).
    """
    messages = []
    rank = requested if requested in RANK_ORDER else 'E'
    if RANK_ORDER.index(rank) > RANK_ORDER.index(MAX_DAILY_RANK):
        messages.append(f"Daily quests go up to Rank {MAX_DAILY_RANK}: A and S are for one-off feats. "
                        f"Set to Rank {MAX_DAILY_RANK}.")
        rank = MAX_DAILY_RANK
    reviewed = rank not in DAILY_REVIEW_RANKS
    if review and title and rank in DAILY_REVIEW_RANKS and os.environ.get('ARCHITECT_RANK_REVIEW', '1') != '0':
        from app.ai_guardian import TheArchitect
        assessed = TheArchitect.assess_rank(title, daily=True, background=background)
        if assessed:
            reviewed = True
            assessed = min(assessed, MAX_DAILY_RANK, key=RANK_ORDER.index)
            if RANK_ORDER.index(assessed) < RANK_ORDER.index(rank):
                messages.append(f"The Architect assessed the daily '{title}' as Rank {assessed} (you chose {rank}).")
                rank = assessed
    return rank, messages, reviewed


def review_existing_dailies(app_instance, now=None, batch=3):
    """
    Background pass: the Architect reviews C/B dailies created before daily reviews existed
    (a few per tick, from spare Gemini budget only). Lowered ranks are announced in the player's
    inbox. If the model gives no answer, background reviews pause for an hour instead of retrying
    every tick. Returns how many were checked.
    """
    if not os.environ.get('GEMINI_API_KEY') or os.environ.get('ARCHITECT_RANK_REVIEW', '1') == '0':
        return 0
    from app import llm_budget
    from app.models import Notification, Quest
    with app_instance.app_context():
        if llm_budget.background_paused():
            return 0
        pending = Quest.query.filter(Quest.is_daily.is_(True), Quest.rank.in_(DAILY_REVIEW_RANKS),
                                     Quest.rank_reviewed.isnot(True)).limit(batch).all()
        checked = 0
        for quest in pending:
            rank, messages, reviewed = daily_rank(quest.rank, quest.title, background=True)
            if not reviewed:
                from app import llm_budget
                if not llm_budget.last_call_refused():
                    llm_budget.background_failed()  # the model itself failed: back off for an hour
                break
            checked += 1
            quest.rank_reviewed = True
            if rank != quest.rank:
                db.session.add(Notification(
                    player_id=quest.player_id, category='system_popup',
                    message=f"ARCHITECT REVIEW: your daily '{quest.title}' is now Rank {rank} (was {quest.rank})."))
                quest.rank = rank
        db.session.commit()
        return checked


def claim_rank(player, requested, title=None, review=True):
    """
    Apply the Architect review (manual picks) and the weekly A/S caps. Consumes a slot when an A/S
    rank is granted. Over-cap requests drop to the next rank with a free slot (S -> A -> B).
    Returns (granted_rank, [messages]).
    """
    messages = []
    rank = requested
    if review and title:
        rank, note = architect_review(title, rank)
        if note:
            messages.append(note)

    left = rank_slots_left(player)
    granted = rank
    while granted in WEEKLY_RANK_CAPS and left[granted] <= 0:
        granted = RANK_ORDER[RANK_ORDER.index(granted) - 1]
    if granted != rank:
        messages.append(f"Weekly Rank {rank} limit reached ({WEEKLY_RANK_CAPS[rank]}/week, resets Monday 01:00). "
                        f"Set to Rank {granted}.")
    if granted in WEEKLY_RANK_CAPS:
        record(player, 'rank_claim', rank=granted)
    return granted, messages


# ---------------------------------------------------------------- rivals

def set_rival(player, rival):
    if rival is None or rival.id == player.id:
        return False, "Choose another hunter as your rival."
    if player.rivalry:
        player.rivalry.rival_id = rival.id
        player.rivalry.created_at = datetime.now(timezone.utc)
    else:
        db.session.add(Rivalry(player_id=player.id, rival_id=rival.id))
    db.session.commit()
    return True, f"RIVAL SET: {rival.name}. May the stronger hunter win."


def clear_rival(player):
    if player.rivalry:
        db.session.delete(player.rivalry)
        db.session.commit()
    return True, "Rivalry dissolved."


def rival_summary(player, now=None, tally=None, my_dailies=None):
    """
    This week's duel plus the all-time weekly record since the rivalry started. `tally` (week_tally
    for both hunters) and `my_dailies` save queries when the caller already has them.
    """
    rivalry = player.rivalry
    if not rivalry:
        return None
    now = now or datetime.now(timezone.utc)
    week = week_start_for(now)
    rival = rivalry.rival
    record_ = {'wins': 0, 'losses': 0, 'draws': 0}
    # Every completed week since the rivalry began, both hunters, in ONE query (a query per week per
    # hunter grew by two every week the rivalry lasted, on every dashboard load)
    totals = {}
    for pid, w, pts in db.session.query(ActivityEvent.player_id, ActivityEvent.week_start,
                                        db.func.sum(ActivityEvent.points)).filter(
            ActivityEvent.player_id.in_((player.id, rival.id)),
            ActivityEvent.week_start >= week_start_for(rivalry.created_at), ActivityEvent.week_start < week
    ).group_by(ActivityEvent.player_id, ActivityEvent.week_start):
        totals[(pid, w)] = round(float(pts or 0), 1)
    for w in sorted({w for _, w in totals}):
        mine, theirs = totals.get((player.id, w), 0.0), totals.get((rival.id, w), 0.0)
        if mine or theirs:
            record_['wins' if mine > theirs else 'losses' if theirs > mine else 'draws'] += 1
    if tally is None:
        tally = week_tally((player.id, rival.id), week)
    dailies = {player.id: my_dailies, rival.id: []}
    missing = [rival.id] if my_dailies is not None else [player.id, rival.id]
    for pid in missing:
        dailies[pid] = []
    for q in db.session.query(Quest.player_id, Quest.is_completed).filter(
            Quest.player_id.in_(missing), Quest.is_daily.is_(True)):
        dailies[q.player_id].append(q)
    me_pts, rival_pts = tally[player.id]['points'], tally[rival.id]['points']

    def rate(hunter):
        t = tally[hunter.id]
        return _rate(hunter, week, now, t['done'], t['days'], dailies[hunter.id])
    return {
        'rival': rival,
        'me': {'points': me_pts, 'daily_rate': rate(player)},
        'them': {'points': rival_pts, 'daily_rate': rate(rival)},
        'leading': 'me' if me_pts > rival_pts else 'them' if rival_pts > me_pts else 'tie',
        'record': record_,
        'week_ends': week_ends_at(week),
    }


# ---------------------------------------------------------------- weekly results

def weekly_results_message(player, now=None, seen=None):
    """
    Once per week (first dashboard visit after the reset): last week's placing and winner.
    Returns the message, or None if already shown / nobody scored. `seen`: from week_tally, if known.
    """
    now = now or datetime.now(timezone.utc)
    week = week_start_for(now)
    if seen:
        return None
    if seen is None and ActivityEvent.query.filter_by(player_id=player.id, week_start=week, kind='league_seen').first():
        return None
    record(player, 'league_seen')
    db.session.commit()
    last = week - timedelta(days=7)
    table = [r for r in standings(last, now=now) if r['points'] > 0]
    if not table:
        return None
    winner = table[0]
    mine = next((r for r in table if r['player'].id == player.id), None)
    if mine is None:
        return f"LAST WEEK'S LEAGUE: {winner['player'].name} won with {winner['points']:.0f} pts. You didn't score - this week is yours."
    more = " Full breakdown: SYSTEM COMMANDS → REPORT."
    if mine['position'] == 1:
        return f"LAST WEEK'S LEAGUE: YOU WON with {mine['points']:.0f} pts! 👑" + more
    return (f"LAST WEEK'S LEAGUE: You placed #{mine['position']} of {len(table)} with {mine['points']:.0f} pts. "
            f"Winner: {winner['player'].name} ({winner['points']:.0f} pts)." + more)
