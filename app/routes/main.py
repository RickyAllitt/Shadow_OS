from flask import Blueprint, render_template, request, redirect, url_for, flash, jsonify, send_from_directory
from flask_login import login_required, current_user
from sqlalchemy import or_
from app.extensions import db, csrf
from app.models import Player, Quest, RewardItem, QuestComment, PurchaseLog, Inventory, DailySnapshot, Notification, PushSubscription, Title, Raid
from app.services import (check_weekly_reset, check_daily_reset, get_categorized_quests, 
                          process_quest_completion, 
                          calculate_total_stats, extract_shadow, start_vacation, end_vacation, allocate_attributes,
                          normalize_stat, check_title_unlocks, unlocked_title_ids, title_catalog, get_arise_candidates,
                          xp_multiplier, coin_multiplier, CONDITION_WELL_RESTED, CONDITION_NORMAL,
                          CONDITION_TIRED)
from datetime import datetime, timedelta, timezone

def parse_datetime_input(dt_str):
    """A date ('2023-10-25') or datetime-local ('2023-10-25T14:30') field; None if blank or nonsense."""
    for fmt in ('%Y-%m-%dT%H:%M', '%Y-%m-%d'):
        try:
            value = datetime.strptime(dt_str or '', fmt)
        except ValueError:
            continue
        return value if 1970 <= value.year <= 2200 else None   # outside, databases and time zones give up
    return None

MAX_TEXT = 5000   # longest description or comment kept

VALID_RANKS = ('E', 'D', 'C', 'B', 'A', 'S')

def normalize_rank(rank, default='E'):
    code = str(rank or '').strip().upper()
    return code if code in VALID_RANKS else default

def parse_priority(value, default=4):
    try:
        return min(4, max(1, int(value)))
    except (TypeError, ValueError):
        return default

def parse_id(value):
    """An id sent in a form, or None if it can't be one."""
    from app import MAX_ID
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if 0 < number <= MAX_ID else None

def parse_metric_fields(form):
    """(target, unit) for a measured quest, or (None, None) when left blank / invalid."""
    raw_target = (form.get('metric_target') or '').strip()
    unit = (form.get('metric_unit') or '').strip()[:20]
    if not raw_target:
        return None, None
    try:
        target = float(raw_target)
    except ValueError:
        return None, None
    if not (0 < target <= 1_000_000):
        return None, None
    return target, unit or 'units'

def json_body():
    """Request JSON as a dict; {} for missing, malformed or non-object bodies."""
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}

def level_up_flash(player):
    """'<new level>|<levels gained>|<unlocked / next unlock>': parsed by SystemUI for the level-up overlay."""
    from app.progression import level_up_preview
    gained = max(1, getattr(player, 'levels_gained', 1))
    return f"{player.level}|{gained}|{level_up_preview(player, player.level - gained)}"


def evolution_flash(player):
    from app.progression import skill_info
    info = skill_info(player)
    msg = f"CLASS EVOLVED: You are now a {player.just_evolved}!"
    if info:
        msg += f" Skill upgraded to {info['full_name']}: {info['effect']} Cooldown {info['cooldown_days']} days."
    return msg

bp = Blueprint('main', __name__)

def _close_finished_days():
    """Judge any day that ended since the last visit, pay a Hardcore run that did, and say how it went."""
    reset_occurred, msgs = check_daily_reset(current_user) or (False, [])
    if reset_occurred:
        flash("DAILY RESET: Daily quests have been refreshed.", "system_popup")
        for msg in msgs:
            flash(msg, "system_popup")
    from app.services import check_hardcore_end
    for msg in check_hardcore_end(current_user):   # after the reset, so the run's last day is judged in Hardcore
        flash(msg, "system_popup")

@bp.route('/')
@login_required
def dashboard():
    if check_weekly_reset(current_user):
        before = getattr(current_user, 'weekly_gold_before', None)
        flash(f"WEEKLY RESET: Gold halved ({before:,} → {current_user.gold:,} G)." if before is not None
              else "WEEKLY RESET: Gold halved.", "system_popup")
    
    _close_finished_days()

    player = current_user

    # Onboarding Check
    if not player.setup_complete:
        return redirect(url_for('main.setup_page'))

    # Every query below is a round trip to the database (and is billed), so each thing is asked for
    # once and shared by the panels that need it.

    # Catch up on titles earned outside a level-up (streaks, stats, coins)
    title_ids = unlocked_title_ids(player)
    for name in check_title_unlocks(player, title_ids):
        flash(f"TITLE UNLOCKED: {name}", "system_popup")

    # Gates, Red Gates, Rank Assessments and the Second Awakening
    from app import gates as gate_engine
    msgs, gate_cards = gate_engine.refresh_with_cards(player)
    for msg in msgs:
        flash(msg, "system_popup")

    from app import league, kpi, social
    active_raids = social.active_raids()
    rivalry = player.rivalry
    week = league.week_start_for()
    tally = league.week_tally([player.id] + ([rivalry.rival_id] if rivalry else []), week)
    # Once a week: how last week's league ended
    results = league.weekly_results_message(player, seen=tally[player.id]['seen'])
    if results:
        flash(results, "system_popup")

    dailies, scheduled, backlog = get_categorized_quests(player.id)
    quests = dailies + scheduled + backlog
    open_quests = [q for q in scheduled + backlog if not q.is_penalty]

    # Calculate Total Stats (Base + Equipment + Debuffs)
    total_stats = calculate_total_stats(player)

    # Shadow extraction: candidates for the Army panel, plus the prompt right after an S-Rank clear
    arise_candidates = get_arise_candidates(player)
    arise_quest = None
    arise_id = request.args.get('arise', type=int)
    if arise_id:
        arise_quest = next((q for q in arise_candidates if q.id == arise_id), None)

    skill = progression.skill_info(player)
    from app.services import vacation_status, vacation_choices, last_vacation_summary
    return render_template('dashboard.html', player=player, stats=total_stats,
                           vacation=vacation_status(player), vacation_history=last_vacation_summary(player),
                           vacation_choices=[] if player.is_on_vacation else vacation_choices(player),
                           dailies=dailies, scheduled=scheduled, backlog=backlog,
                           arise_candidates=arise_candidates, arise_quest=arise_quest,
                           all_titles=title_catalog(), unlocked_ids=title_ids,
                           duel=league.rival_summary(player, tally=tally, my_dailies=dailies),
                           active_raids=active_raids[:3],
                           balance=kpi.life_balance(player),
                           metric_totals=kpi.metric_totals(player, quests),
                           fmt=kpi.format_amount,
                           rank_slots=league.rank_slots_left(player, tally[player.id]['claims']),
                           rank_caps=league.WEEKLY_RANK_CAPS,
                           skill=skill,
                           skill_targets=(progression.eligible_targets(player, quests=open_quests)
                                          if skill and skill['line'] == 'Assassin' and skill['ready'] else []),
                           rest=rest_day.status(player), illness=illness.status(player),
                           road=progression.next_milestone(player),
                           gate_cards=gate_cards, shadow_info=shadow_info(player, quests))

from app.ai_guardian import TheArchitect
from app import illness, progression, rest_day
from app.league import claim_rank, daily_rank

@bp.route('/add_quest', methods=['POST'])
@login_required
def add_quest():
    title = (request.form.get('title') or '').strip()
    description = (request.form.get('description') or '')[:MAX_TEXT] or None
    rank = request.form.get('rank')

    if not title:
        flash("Quest title required.", "error")
        return redirect(url_for('main.dashboard'))
    title = title[:100]

    # Optional inputs
    stat = normalize_stat(request.form.get('stat'))
    is_daily = 'is_daily' in request.form
    
    start_date = None
    due_date = None
    if request.form.get('start_date'):
        start_date = parse_datetime_input(request.form.get('start_date'))
    if request.form.get('due_date'):
        due_date = parse_datetime_input(request.form.get('due_date'))

    # Auto-Evaluation Logic
    auto_ranked = rank == 'Auto'
    if auto_ranked:
        analysis = TheArchitect.analyze_quest(title)
        rank = normalize_rank(analysis.get('rank'))
        stat = normalize_stat(analysis.get('stat'))
        offline = " (offline rules: the AI is unavailable or its daily budget is used up)" \
            if analysis.get('source') == 'rules' else ""
        flash(f"System Analysis: Rank {rank} | Stat {stat}{offline}", "info")
    else:
        rank = normalize_rank(rank)

    # One-offs: weekly A/S caps (+ Architect second opinion on hand-picked A/S).
    # Dailies: Rank B at most (+ Architect second opinion on hand-picked C/B, per-day scale).
    rank_reviewed = False
    if is_daily:
        rank, notes, rank_reviewed = daily_rank(rank, title, review=not auto_ranked)
        rank_reviewed = rank_reviewed or auto_ranked
    else:
        rank, notes = claim_rank(current_user, rank, title, review=not auto_ranked)
    for note in notes:
        flash(note, "system_popup")

    # XP comes from the rank at completion time (see RANK_XP); xp_reward is legacy and unused.
    xp = 0

    priority = parse_priority(request.form.get('priority'))
    metric_target, metric_unit = parse_metric_fields(request.form)

    quest = Quest(
        title=title, 
        description=description,
        rank=rank, 
        xp_reward=xp, 
        stat_reward=stat,
        player_id=current_user.id,
        is_daily=is_daily,
        start_date=start_date,
        due_date=due_date,
        priority=priority,
        metric_target=metric_target,
        metric_unit=metric_unit,
        rank_reviewed=rank_reviewed,
    )
    
    db.session.add(quest)
    db.session.commit()
    
    flash(f"Quest '{title}' Accepted.", "system_popup")
    return redirect(url_for('main.dashboard'))

@bp.route('/complete/<int:id>', methods=['GET', 'POST'])
@login_required
def complete_quest(id):
    quest = db.session.get(Quest, id)
    player = current_user

    if not quest or quest.player_id != player.id:
        flash("Quest not found.", "error")
        return redirect(url_for('main.dashboard'))
        
    if quest.is_completed:
        flash(f"'{quest.title}' is already complete.", "info")
        return redirect(url_for('main.dashboard'))

    from app import kpi

    # GET: Show Verification Page (measured quests ask how much was done)
    if request.method == 'GET':
        total = kpi.metric_total(player, quest) if quest.is_measured else 0
        return render_template('verify_completion.html', quest=quest, metric_total=total,
                               fmt=kpi.format_amount)

    # Measured quest: log the amount; complete only once the target is reached
    metric_note = None
    if quest.is_measured:
        try:
            amount = float(request.form.get('amount', ''))
        except ValueError:
            amount = 0
        if not (0 < amount <= 1_000_000):
            flash(f"Enter how many {quest.metric_unit} you did.", "error")
            return redirect(url_for('main.complete_quest', id=quest.id))
        total, reached = kpi.log_metric(player, quest, amount)
        progress = f"{kpi.format_amount(total)}/{kpi.format_amount(quest.metric_target)} {quest.metric_unit}"
        if not reached:
            db.session.commit()
            flash(f"LOGGED: +{kpi.format_amount(amount)} {quest.metric_unit} · {progress}"
                  f"{' today' if quest.is_daily else ''}", "success")
            return redirect(url_for('main.dashboard'))
        metric_note = progress

    # POST: Execute Completion
    player.debt_paid = 0  # transient per-request counter (see services.add_xp)
    xp_gain, gold_gain, coin_gain, level_up, daily_bonus, can_arise = process_quest_completion(player, quest)
    
    # Feedback: only list what was actually gained
    parts = [f"COMPLETE: {quest.title}"]
    if getattr(player, 'crit_multiplier', None):
        parts.append(f"CRITICAL HIT x{player.crit_multiplier:g}"
                     + (" · CHAIN KILL: half the recharge refunded" if getattr(player, 'chain_kill', False) else ""))
    if metric_note:
        parts.append(metric_note)
    if quest.rank == 'S' and not quest.is_daily and not quest.is_penalty:
        parts.append("INSTANT LEVEL UP")
    elif xp_gain > 0:
        parts.append(f"+{xp_gain} XP{illness.xp_note(player)}")
    if getattr(player, 'debt_paid', 0):
        parts.append(f"{player.debt_paid} XP to debt ({player.xp_debt:,} left)" if player.xp_debt
                     else f"{player.debt_paid} XP to debt (DEBT CLEARED)")
    if gold_gain > 0:
        parts.append(f"+{gold_gain} G")
    if coin_gain > 0:
        parts.append(f"+{coin_gain} C")
    if quest.is_daily and getattr(player, 'daily_xp_capped', False):
        from app.league import DAILY_XP_CAP
        parts.append(f"daily XP limit reached ({DAILY_XP_CAP}/day)")
    if quest.is_daily and not daily_bonus:
        parts.append("Dailies {}/{}".format(*player.dailies_done))

    flash(" | ".join(parts), "quest_complete")
    
    if daily_bonus:
        bonus = getattr(player, 'daily_bonus_rewards', None) or {}
        flash(f"DAILY BONUS: All tasks completed! +{bonus.get('gold', 100)} Gold | "
              f"+{bonus.get('coins', 50)} Coins | +{bonus.get('xp', 0)} XP | "
              f"+{bonus.get('points', 3)} Ability Points", "system_popup")
    
    if level_up:
        flash(level_up_flash(player), "levelup")

    # Check for Evolution (Service attaches this attribute temporarily)
    if hasattr(player, 'just_evolved') and player.just_evolved:
        flash(evolution_flash(player), "system_popup")
        
    # Check for Rank Up
    if hasattr(player, 'just_ranked_up') and player.just_ranked_up:
        flash(f"RANK UP: You have reached {player.just_ranked_up}-Rank!", "system_popup")
        
    if quest.is_penalty:
        flash("PENALTY CLEARED. WELCOME BACK.", "system_popup")

    for name in getattr(player, 'new_titles', []):
        flash(f"TITLE UNLOCKED: {name}", "system_popup")

    for msg in getattr(player, 'progress_messages', []):
        flash(msg, "system_popup")

    if can_arise:
        # Trigger 'Arise' Interaction via URL Param for reliability
        return redirect(url_for('main.dashboard', arise=quest.id))
    
    return redirect(url_for('main.dashboard'))



@bp.route('/buy/<int:item_id>', methods=['POST'])
@login_required
def buy_item(item_id):
    item = db.session.get(RewardItem, item_id)
    player = current_user
    
    # PENALTY CHECK
    # Removed: Shop is no longer locked during a penalty
    
    if not item:
        return redirect(url_for('main.dashboard'))
        
    # CHECK UNIQUE OWNERSHIP (For both Gold and Coins)
    # Users can only hold ONE copy of any item (Equipment or Special)
    exists = Inventory.query.filter_by(player_id=player.id, item_id=item.id).first()
    if exists:
            flash(f"You already own {item.name}. (Limit: 1)", "error")
            if request.args.get('json'):
                return jsonify({'success': False, 'message': f"You already own {item.name}."})
            return redirect(url_for('main.dashboard'))
        
    # stock check
    if item.stock != -1 and item.stock <= 0:
        flash("Out of Stock.", "error")
        return redirect(url_for('main.dashboard'))

    # Deduct Cost & Check Funds based on Currency
    if item.currency == 'coins':
        if player.coins < item.cost:
            if request.args.get('json'):
                return jsonify({'success': False, 'message': "Not enough coins."})
            flash("Not enough coins.", "error")
            return redirect(url_for('main.dashboard'))
        player.coins -= item.cost
    else:
        # Default to Gold
        if player.gold < item.cost:
            if request.args.get('json'):
                return jsonify({'success': False, 'message': "Insufficient Funds."})
            flash("Insufficient Funds.", "error")
            return redirect(url_for('main.dashboard'))
        player.gold -= item.cost
    
    # Decrease Stock if applicable (transaction approved)
    if item.stock != -1:
        item.stock -= 1

    if item.item_type == 'equipment':
        msg_text = f"Purchased {item.name}. Added to Inventory."
    else:
        msg_text = f"Purchased {item.name}. Added to Bag."
            
    # Always add to inventory
    new_inv = Inventory(player_id=player.id, item_id=item.id)
    db.session.add(new_inv)
    
    # Log purchase
    log = PurchaseLog(player_id=player.id, item_name=item.name, cost=item.cost, is_claimed=True, claimed_at=datetime.now(timezone.utc))
        
    db.session.add(log)
    db.session.commit()
    
    if request.args.get('json'):
        response_data = {
            'success': True, 
            'message': msg_text,
            'new_gold': player.gold,
            'new_coins': player.coins
        }
        
        # Include details for UI update (All items now create inventory records)
        if 'new_inv' in locals():
            response_data['item_details'] = {
                'name': item.name,
                'type': item.item_type,
                'stat_bonus': item.stat_bonus,
                'stat_value': item.stat_value,
                'inv_id': new_inv.id
            }
            
        return jsonify(response_data)

    flash(msg_text, "success")
    return redirect(url_for('main.dashboard'))

import calendar
from datetime import timedelta

@bp.route('/calendar')
@bp.route('/calendar/<int:year>/<int:month>')
@login_required
def calendar_view(year=None, month=None):
    now = datetime.now()
    if year is None: year = now.year
    if month is None: month = now.month
    
    if not 1970 <= year <= 2200:   # beyond what the date functions (and anyone's plans) can handle
        flash("That date is out of range.", "error")
        return redirect(url_for('main.calendar_view'))

    # Adjust for month overflow/underflow (simple navigation logic)
    if month > 12:
        month = 1
        year += 1
    elif month < 1:
        month = 12
        year -= 1

    # Get Calendar Grid
    cal = calendar.monthcalendar(year, month)
    
    # Fetch Player's Active Quests with Due Dates
    # Filter: Belong to player, has due_date, due_date is in this month
    # Note: SQLite dates can be tricky. For robustness, we'll fetch all active active and filter python side
    # or simple range query.
    
    start_date = datetime(year, month, 1)
    # End date calculation
    if month == 12:
        end_date = datetime(year + 1, 1, 1)
    else:
        end_date = datetime(year, month + 1, 1)
        
    quests = Quest.query.filter(
        Quest.player_id == current_user.id,
        Quest.due_date >= start_date,
        Quest.due_date < end_date,
        Quest.is_penalty == False
    ).all()
    
    # Map Quests to Days
    quest_map = {}
    for q in quests:
        day = q.due_date.day
        if day not in quest_map:
            quest_map[day] = []
        quest_map[day].append(q)
        
    # Navigation Dates
    prev_month = month - 1
    prev_year = year
    if prev_month < 1:
        prev_month = 12
        prev_year -= 1
        
    next_month = month + 1
    next_year = year
    if next_month > 12:
        next_month = 1
        next_year += 1

    return render_template('calendar.html', 
                           calendar=cal, 
                           year=year, 
                           month=month, 
                           month_name=calendar.month_name[month],
                           quest_map=quest_map,
                           prev_year=prev_year, prev_month=prev_month,
                           next_year=next_year, next_month=next_month)

@bp.route('/leaderboard')
@login_required
def leaderboard():
    from app import league, social
    view = 'all' if request.args.get('view') == 'all' else 'week'
    week = league.week_start_for()
    all_time, weekly, last_week = [], [], []
    if view == 'all':   # each tab only loads its own table
        all_time = Player.query.order_by(Player.level.desc(), Player.xp.desc()).limit(20).all()
    else:
        hunters = Player.query.filter_by(setup_complete=True).all()
        weekly = league.standings(week, players=hunters)
        last_week = [r for r in league.standings(week - timedelta(days=7), players=hunters) if r['points'] > 0]
    return render_template('leaderboard.html', view=view, leaderboard=all_time, weekly=weekly, week_start=week,
                           week_ends=league.week_ends_at(week),
                           last_champion=last_week[0] if last_week else None,
                           rival_id=current_user.rivalry.rival_id if current_user.rivalry else None,
                           feats=social.recent_feats(), kudos_emoji=social.KUDOS_EMOJI)


# --- Raids (shared goals) ---

@bp.route('/raids')
@login_required
def raids():
    from app import social
    from app.models import Raid
    from sqlalchemy.orm import selectinload
    active = social.active_raids()
    past = Raid.query.options(selectinload(Raid.contributions)).filter(Raid.status != 'active') \
        .order_by(Raid.created_at.desc()).limit(20).all()
    return render_template('raids.html', active=active, past=past, max_active=social.MAX_ACTIVE_RAIDS,
                           max_days=social.MAX_RAID_DAYS, reward_xp=social.RAID_REWARD_XP,
                           reward_coins=social.RAID_REWARD_COINS, rewards_per_week=social.RAID_REWARDS_PER_WEEK)


@bp.route('/raids/new', methods=['POST'])
@login_required
def create_raid_route():
    from app import social
    try:
        target = float(request.form.get('target', ''))
        days = int(request.form.get('days', ''))
    except ValueError:
        flash("Target and duration must be numbers.", "error")
        return redirect(url_for('main.raids'))
    raid, msg = social.create_raid(current_user, request.form.get('title'), request.form.get('unit'),
                                   target, days, request.form.get('stat', 'STR'))
    flash(msg, "system_popup" if raid else "error")
    return redirect(url_for('main.raid_detail', raid_id=raid.id) if raid else url_for('main.raids'))


@bp.route('/raids/<int:raid_id>')
@login_required
def raid_detail(raid_id):
    from app import social
    from app.models import Raid
    social.finalize_expired_raids()
    raid = db.session.get(Raid, raid_id)
    if not raid:
        flash("Raid not found.", "error")
        return redirect(url_for('main.raids'))
    return render_template('raid_detail.html', raid=raid, ranking=social.raid_leaderboard(raid),
                           reward_xp=social.RAID_REWARD_XP, reward_coins=social.RAID_REWARD_COINS)


@bp.route('/raids/<int:raid_id>/log', methods=['POST'])
@login_required
def raid_log(raid_id):
    from app import social
    from app.models import Raid
    raid = db.session.get(Raid, raid_id)
    if not raid:
        flash("Raid not found.", "error")
        return redirect(url_for('main.raids'))
    try:
        amount = float(request.form.get('amount', ''))
    except ValueError:
        amount = 0
    ok, msg = social.contribute(current_user, raid, amount)
    flash(msg, ("system_popup" if raid.status == 'completed' else "success") if ok else "error")
    return redirect(url_for('main.raid_detail', raid_id=raid.id))


@bp.route('/raids/<int:raid_id>/cancel', methods=['POST'])
@login_required
def raid_cancel(raid_id):
    from app import social
    from app.models import Raid
    raid = db.session.get(Raid, raid_id)
    if not raid:
        flash("Raid not found.", "error")
        return redirect(url_for('main.raids'))
    ok, msg = social.cancel_raid(current_user, raid)
    flash(msg, "info" if ok else "error")
    return redirect(url_for('main.raids') if ok else url_for('main.raid_detail', raid_id=raid.id))


# --- Kudos on S-rank clears ---

@bp.route('/kudos/<int:event_id>', methods=['POST'])
@login_required
def give_kudos_route(event_id):
    from app import social
    from app.models import ActivityEvent
    ok, msg = social.give_kudos(current_user, db.session.get(ActivityEvent, event_id), request.form.get('emoji', ''))
    flash(msg, "success" if ok else "error")
    return redirect(url_for('main.leaderboard') + '#feats')


@bp.route('/rival/<int:player_id>', methods=['POST'])
@login_required
def set_rival_route(player_id):
    from app.league import set_rival
    ok, msg = set_rival(current_user, db.session.get(Player, player_id))
    flash(msg, "system_popup" if ok else "error")
    return _back('main.leaderboard')


@bp.route('/rival/clear', methods=['POST'])
@login_required
def clear_rival_route():
    from app.league import clear_rival
    _, msg = clear_rival(current_user)
    flash(msg, "info")
    return _back('main.leaderboard')

@bp.route('/profile/<int:player_id>')
@login_required
def public_profile(player_id):
    player = db.session.get(Player, player_id)
    if not player:
        flash("Player not found.", "error")
        return redirect(url_for('main.leaderboard'))
        
    return render_template('public_profile.html', player=player)

LOG_PAGE_SIZE = 50


@bp.route('/log')
@login_required
def history_log():
    """Completed quests, newest first, a page at a time (a year of dailies is hundreds of rows)."""
    page = max(1, min(request.args.get('page', 1, type=int), 100_000))
    history = Quest.query.filter_by(player_id=current_user.id, is_completed=True).order_by(
        Quest.completed_at.desc(), Quest.id.desc()).offset((page - 1) * LOG_PAGE_SIZE).limit(LOG_PAGE_SIZE + 1).all()
    return render_template('log.html', history=history[:LOG_PAGE_SIZE], page=page,
                           has_older=len(history) > LOG_PAGE_SIZE)

@bp.route('/track_sleep', methods=['POST'])
@login_required
def track_sleep():
    player = current_user
    try:
        hours = float(request.form.get('hours'))
    except (TypeError, ValueError):
        flash("Invalid sleep duration.", "error")
        return redirect(url_for('main.dashboard'))
    if not (0 <= hours <= 24):
        flash("Sleep duration must be between 0 and 24 hours.", "error")
        return redirect(url_for('main.dashboard'))

    # One log per game day (01:00-01:00 in the player's timezone)
    from app.services import get_latest_daily_reset_time, player_tz
    today = get_latest_daily_reset_time(tz=player_tz(player)).date()
    if player.last_sleep_log_date == today:
        flash("You have already logged sleep for today.", "system_popup")
        return redirect(url_for('main.dashboard'))

    player.last_sleep_duration = hours
    player.last_sleep_log_date = today
    from app.kpi import record_sleep
    record_sleep(player, hours)
    
    # --- THE SYSTEM LOGIC ---
    if hours >= 7.5:
        player.condition = CONDITION_WELL_RESTED
        player.sleep_streak += 1
        # Buff: Restores HP/MP (Visual)
        flash(f"SLEEP: {hours}h. CONDITION: BEST. (XP GAIN +10%)", "system_popup")
        
    elif hours >= 6:
        player.condition = CONDITION_NORMAL
        flash(f"SLEEP: {hours}h. CONDITION: NORMAL.", "system_popup")
        
    else:
        player.condition = CONDITION_TIRED
        player.sleep_streak = 0
        # Debuff: Warning
        flash(f"SLEEP: {hours}h. WARNING: RECOVERY INCOMPLETE. (XP GAIN -50%)", "system_popup")
        
    db.session.commit()
    return redirect(url_for('main.dashboard'))

@bp.route('/delete_quest/<int:id>', methods=['GET', 'POST'])
@login_required
def delete_quest(id):
    quest = db.session.get(Quest, id)
    if not quest:
        return redirect(url_for('main.dashboard'))
    
    if quest.player_id != current_user.id:
        flash("Unauthorized.", "error")
        return redirect(url_for('main.dashboard'))
        
    # Calculate Cost
    # DAILY/PENALTY: 500 Coins
    # NORMAL: Free
    
    cost = 0
    currency = 'gold' # Default for template compatibility, though we switch to coins/free

    if quest.is_daily or quest.is_penalty:
        cost = 500
        currency = 'coins'
    
    if request.method == 'POST':
        if currency == 'coins':
            if current_user.coins >= cost:
                current_user.coins -= cost
                db.session.delete(quest)
                db.session.commit()
                flash(f"Quest Abandoned. You paid {cost} Coins to break your oath.", "system_popup")
                return redirect(url_for('main.dashboard'))
            else:
                flash(f"Insufficient Coins. You need {cost} C to abandon this duty.", "error_modal")
                return redirect(url_for('main.dashboard'))
        else:
            # Free
            db.session.delete(quest)
            db.session.commit()
            flash("Quest Abandoned.", "system_popup")
            return redirect(url_for('main.dashboard'))
    
    # GET: Pre-screen funds
    if currency == 'coins' and current_user.coins < cost:
         flash(f"INSUFFICIENT FUNDS: You need {cost} Coins to abandon this quest.", "error_modal")
         return redirect(url_for('main.dashboard'))
    
    return render_template('abandon_quest.html', quest=quest, cost=cost, currency=currency)

@bp.route('/edit_quest/<int:id>', methods=['GET', 'POST'])
@login_required
def edit_quest(id):
    quest = db.session.get(Quest, id)
    if not quest:
         return redirect(url_for('main.dashboard'))
    
    if quest.player_id != current_user.id:
        flash("Unauthorized.", "error")
        return redirect(url_for('main.dashboard'))
        
    if request.method == 'POST':
        new_title = request.form.get('title')
        if new_title is not None:
            new_title = new_title.strip()[:100] or None   # blank keeps the current title
        new_description = request.form.get('description')
        new_rank = request.form.get('rank')
        new_stat = request.form.get('stat')
        if new_rank is not None:
            new_rank = normalize_rank(new_rank, default=quest.rank)
        if new_stat is not None:
            new_stat = normalize_stat(new_stat, default=quest.stat_reward or 'INT')
        
        start_str = request.form.get('start_date')
        due_str = request.form.get('due_date')
        new_priority_str = request.form.get('priority')
        
        # Restriction Check for Dailies
        restricted_modified = False
        can_rewrite_reality = False
        
        if quest.is_daily:
            if new_title is not None and new_title != quest.title: restricted_modified = True
            if new_rank is not None and new_rank != quest.rank: restricted_modified = True
            if new_stat is not None and new_stat != quest.stat_reward: restricted_modified = True
            if new_priority_str is not None and parse_priority(new_priority_str, quest.priority) != quest.priority: restricted_modified = True
            
            if start_str is not None:
                new_start = parse_datetime_input(start_str)
                if new_start != quest.start_date: restricted_modified = True
            if due_str is not None:
                new_due = parse_datetime_input(due_str)
                if new_due != quest.due_date: restricted_modified = True
                
            if restricted_modified:
                cost = 250
                if current_user.coins >= cost:
                    current_user.coins -= cost
                    flash(f"Reality Rewritten. -{cost} Coins.", "system_popup")
                    can_rewrite_reality = True
                else:
                    flash(f"Insufficient Coins. Modifying a Daily Quest's core attributes requires {cost} Coins.", "error")
            
            # Apply restricted fields ONLY IF they weren't modified OR they paid for it
            if not restricted_modified or can_rewrite_reality:
                title_changed = new_title is not None and new_title != quest.title
                if new_title is not None: quest.title = new_title
                if new_rank is not None and (new_rank != quest.rank or title_changed):
                    new_rank, notes, quest.rank_reviewed = daily_rank(new_rank, quest.title)
                    for note in notes:
                        flash(note, "system_popup")
                if new_rank is not None: quest.rank = new_rank
                if new_stat is not None: quest.stat_reward = new_stat
                if new_priority_str is not None: quest.priority = parse_priority(new_priority_str, quest.priority)
                if start_str is not None: quest.start_date = parse_datetime_input(start_str)
                if due_str is not None: quest.due_date = parse_datetime_input(due_str)
        else:
            # Normal Quest Logic
            if new_title is not None: quest.title = new_title
            will_be_daily = bool(request.form.get('is_daily'))
            if will_be_daily:
                # Turning a one-off into a daily: daily rules apply (Rank B at most, per-day review)
                new_rank, notes, quest.rank_reviewed = daily_rank(new_rank or quest.rank, quest.title)
                for note in notes:
                    flash(note, "system_popup")
            elif new_rank is not None and new_rank != quest.rank:
                # Promotions to A/S use a weekly slot (and get the Architect's second opinion)
                new_rank, notes = claim_rank(current_user, new_rank, quest.title)
                for note in notes:
                    flash(note, "system_popup")
            if new_rank is not None: quest.rank = new_rank
            if new_stat is not None: quest.stat_reward = new_stat
            if new_priority_str is not None: quest.priority = parse_priority(new_priority_str, quest.priority)
            if start_str is not None: quest.start_date = parse_datetime_input(start_str)
            if due_str is not None: quest.due_date = parse_datetime_input(due_str)
            quest.is_daily = True if request.form.get('is_daily') else False

        # Non-restricted updates (ALWAYS updated, free even for dailies)
        if new_description is not None:
            quest.description = new_description[:MAX_TEXT]
        if 'metric_target' in request.form:
            quest.metric_target, quest.metric_unit = parse_metric_fields(request.form)

        try:
             # Default to current progress if not provided
             quest.progress = max(0, min(100, int(request.form.get('progress', quest.progress))))
        except (ValueError, TypeError):
             pass
             
        # New Comment
        new_comment_text = request.form.get('new_comment')
        if new_comment_text and new_comment_text.strip():
            comment = QuestComment(content=new_comment_text.strip()[:MAX_TEXT], quest_id=quest.id)
            db.session.add(comment)
        
        # XP is scaled from rank + level at completion time
        quest.xp_reward = 0
        
        db.session.commit()
        if not (quest.is_daily and restricted_modified and not can_rewrite_reality):
            flash("Quest updated.", "system_popup")
            
        return redirect(url_for('main.dashboard'))
        
    # Reuse dashboard? Or render a specific edit page?
    return render_template('edit_quest.html', quest=quest)

@bp.route('/architect/breakdown/<int:quest_id>', methods=['GET', 'POST'])
@login_required
def architect_breakdown(quest_id):
    quest = db.session.get(Quest, quest_id)
    if not quest or quest.player_id != current_user.id:
        flash("Quest not found or access denied.", "error")
        return redirect(url_for('main.dashboard'))

    # GET: Show Confirmation Page
    if request.method == 'GET':
        return render_template('confirm_breakdown.html', quest=quest)

    # POST: Execute Breakdown
    from app.ai_guardian import TheArchitect
    
    try:
        sub_tasks = TheArchitect.decompose_task(quest.title)
    except Exception as e:
        print(f"Architect breakdown exception: {e}")
        flash("The Architect encountered a critical error during task breakdown. Please try again.", "error")
        return redirect(url_for('main.dashboard'))
    
    if not sub_tasks or len(sub_tasks) == 0:
        flash("The Architect could not decompose this task.", "warning")
        return redirect(url_for('main.dashboard'))

    created_count = 0
    cap_notes = []

    for task_data in sub_tasks:
        # Extract data (handle both string list and dict list for backward compatibility)
        if isinstance(task_data, str):
            title = task_data
            rank = 'E'
            priority = 4
        else:
            title = task_data.get('step', 'Unknown Task')
            rank = normalize_rank(task_data.get('rank', 'E'))
            priority = parse_priority(task_data.get('priority', 4))
        # AI-assigned sub-quest ranks still count toward the weekly A/S caps
        rank, notes = claim_rank(current_user, rank, review=False)
        cap_notes.extend(notes)

        # Create sub-quest with explicit properties
        new_quest = Quest(
            title=str(title)[:100],
            rank=rank,
            xp_reward=0, # Scaled from rank + level at completion
            stat_reward=normalize_stat(quest.stat_reward),
            player_id=current_user.id,
            is_daily=False, # Sub-tasks are usually one-off
            priority=priority
        )
        db.session.add(new_quest)
        created_count += 1
    
    db.session.commit()
    flash(f"Decomposition Complete: {created_count} sub-quests created.", "success")
    for note in dict.fromkeys(cap_notes):  # de-duplicated, in order
        flash(note, "system_popup")
    return redirect(url_for('main.dashboard'))

@bp.route('/claim_purchase/<int:log_id>', methods=['POST'])
@login_required
def claim_purchase(log_id):
    buy_log = db.session.get(PurchaseLog, log_id)
    
    if not buy_log or buy_log.player_id != current_user.id:
        flash("Invalid item.", "error")
        return redirect(url_for('main.dashboard'))
        
    if buy_log.is_claimed:
        flash("Already claimed.", "warning")
    else:
        buy_log.is_claimed = True
        buy_log.claimed_at = datetime.now(timezone.utc)
        db.session.commit()
        flash(f"Consumed: {buy_log.item_name}", "success")

    return _back()

from app.services import equip_title_service

@bp.route('/equip_title/<int:title_id>', methods=['POST'])
@login_required
def equip_title_route(title_id):
    success, msg = equip_title_service(current_user, title_id)
    if success:
        flash(msg, "success")
    else:
        flash(msg, "error")
    return redirect(url_for('main.dashboard'))

@bp.route('/skill/use', methods=['POST'])
@login_required
def use_class_skill():
    from app.progression import use_skill
    ok, msg = use_skill(current_user, target_id=parse_id(request.form.get('target_id')))
    flash(msg, "system_popup" if ok else "error")
    return _back()


def shadow_info(player, quests):
    """Shadow Army panel data: grade, kills, next promotion and assignable quests (from the dashboard's)."""
    from app import shadows
    from app.progression import effective_level
    rows = []
    for sh in player.shadows:
        nxt = shadows.next_grade(sh)
        rows.append({'shadow': sh, 'grade': shadows.grade_name(sh), 'kills': sh.kills or 0,
                     'next': nxt, 'weight': shadows.buff_weight(sh)})
    # Open non-penalty quests (dailies first), plus completed dailies (they reopen tomorrow)
    quests = sorted((q for q in quests if q.is_daily or not q.is_penalty),
                    key=lambda q: (bool(q.is_completed), not q.is_daily, q.title.lower()))
    return {'rows': rows, 'can_command': effective_level(player) >= shadows.SHADOW_LEVEL,
            'level': shadows.SHADOW_LEVEL, 'quests': {q.id: q for q in quests}}


def _back(default='main.dashboard'):
    """Back to the page the form was on, but only if that page is on this site (never an open redirect)."""
    from urllib.parse import urlsplit
    ref = request.referrer
    # Compare the host only: behind Render's proxy the app sees http:// while the browser's Referer is https://
    same_site = ref and urlsplit(ref).netloc == request.host and urlsplit(ref).scheme in ('http', 'https')
    return redirect(ref if same_site else url_for(default))


@bp.route('/gates/<int:gate_id>/enter', methods=['POST'])
@login_required
def enter_gate(gate_id):
    from app import gates
    ok, msg = gates.enter(current_user, gate_id)
    flash(msg, "system_popup" if ok else "error")
    return _back()


@bp.route('/gates/<int:gate_id>/decline', methods=['POST'])
@login_required
def decline_gate(gate_id):
    from app import gates
    ok, msg = gates.decline(current_user, gate_id)
    flash(msg, "info" if ok else "error")
    return _back()


@bp.route('/gates/<int:gate_id>/claim', methods=['POST'])
@login_required
def claim_gate(gate_id):
    from app import gates
    current_user.levels_gained = 0
    before = current_user.level
    ok, messages, endpoint = gates.claim(current_user, gate_id)
    if not ok:
        flash(messages[0], "error")
        return _back()
    for msg in messages:
        flash(msg, "system_popup")
    if current_user.level > before:
        flash(level_up_flash(current_user), "levelup")
    if getattr(current_user, 'just_evolved', None):
        flash(evolution_flash(current_user), "system_popup")
    for name in getattr(current_user, 'new_titles', []):
        flash(f"TITLE UNLOCKED: {name}", "system_popup")
    return redirect(url_for(endpoint)) if endpoint else _back()


@bp.route('/shadows/<int:shadow_id>/assign', methods=['POST'])
@login_required
def assign_shadow(shadow_id):
    from app import shadows
    quest_id = parse_id(request.form.get('quest_id'))
    ok, msg = shadows.assign(current_user, shadow_id, quest_id)
    flash(msg, "success" if ok else "error")
    return _back()


@bp.route('/awakening', methods=['GET', 'POST'])
@login_required
def awakening():
    from app import progression
    line = progression.base_class(current_user.job_class)
    if request.method == 'POST':
        ok, msg = progression.choose_specialization(current_user, request.form.get('specialization', ''))
        flash(msg, "system_popup" if ok else "error")
        return redirect(url_for('main.dashboard') if ok else url_for('main.awakening'))
    from app.models import Gate
    ready = bool(line and not current_user.specialization and current_user.gates.filter(
        Gate.kind == 'awakening', Gate.status == 'claimed').first())
    if not ready:
        flash("The Second Awakening isn't available right now.", "info")
        return redirect(url_for('main.dashboard'))
    return render_template('awakening.html', line=line, options=progression.SPECIALIZATIONS[line])


@bp.route('/ascend', methods=['POST'])
@login_required
def ascend():
    from app import progression
    ok, msg = progression.ascend(current_user)
    flash(msg, "system_popup" if ok else "error")
    for name in getattr(current_user, 'new_titles', []):
        flash(f"TITLE UNLOCKED: {name}", "system_popup")
    return redirect(url_for('main.dashboard') if ok else url_for('main.roadmap'))


@bp.route('/goals')
@login_required
def goals_page():
    from app import goals
    from app.kpi import AREA_NAMES, format_amount
    from app.models import Goal
    from app.services import get_latest_daily_reset_time, player_tz
    today = get_latest_daily_reset_time(tz=player_tz(current_user)).date()
    active = current_user.goals.filter_by(status='active').order_by(
        Goal.deadline.is_(None), Goal.deadline, Goal.created_at).all()
    achieved = current_user.goals.filter_by(status='achieved').order_by(Goal.achieved_at.desc()).all()
    return render_template('goals.html', active=active, achieved=achieved, areas=AREA_NAMES,
                           pace={g.id: goals.pace(g, today) for g in active}, fmt=format_amount,
                           max_active=goals.MAX_ACTIVE_GOALS, today=today)


def _goal_action(action, *args):
    ok, msg = action(current_user, *args)
    flash(msg, ("system_popup" if 'ACHIEVED' in msg else "success") if ok else "error")
    return redirect(url_for('main.goals_page'))


@bp.route('/goals/add', methods=['POST'])
@login_required
def add_goal():
    from app import goals
    return _goal_action(goals.create, request.form)


@bp.route('/goals/<int:goal_id>/edit', methods=['POST'])
@login_required
def edit_goal(goal_id):
    from app import goals
    return _goal_action(goals.edit, goal_id, request.form)


@bp.route('/goals/<int:goal_id>/progress', methods=['POST'])
@login_required
def goal_progress(goal_id):
    from app import goals
    return _goal_action(goals.update_progress, goal_id, request.form)


@bp.route('/goals/<int:goal_id>/achieve', methods=['POST'])
@login_required
def achieve_goal(goal_id):
    from app import goals
    return _goal_action(goals.achieve, goal_id)


@bp.route('/goals/<int:goal_id>/reopen', methods=['POST'])
@login_required
def reopen_goal(goal_id):
    from app import goals
    return _goal_action(goals.reopen, goal_id)


@bp.route('/goals/<int:goal_id>/delete', methods=['POST'])
@login_required
def delete_goal(goal_id):
    from app import goals
    return _goal_action(goals.delete, goal_id)


@bp.route('/roadmap')
@login_required
def roadmap():
    from app import progression
    return render_template('roadmap.html', player=current_user,
                           stones=progression.milestones(current_user),
                           upcoming=progression.next_milestone(current_user),
                           skill=progression.skill_info(current_user),
                           skills=progression.CLASS_SKILLS, roman=progression.ROMAN,
                           cooldown=progression.cooldown_days, can_ascend=progression.can_ascend(current_user))


@bp.route('/job_qualification')
@login_required
def job_qualification():
    if current_user.job_class != 'None':
        flash("You have already chosen a path.", "warning")
        return redirect(url_for('main.dashboard'))
    
    if current_user.level < 10:
        flash("You are not yet ready. (Level 10 Required)", "error")
        return redirect(url_for('main.dashboard'))
        
    return redirect(url_for('main.job_test'))

@bp.route('/job_test', methods=['GET', 'POST'])
@login_required
def job_test():
    from app.job_trial import questions_for_display, score_answers, CLASS_PROFILES
    from app.services import class_evolution_path

    if current_user.job_class != 'None':
        return redirect(url_for('main.dashboard'))
    if current_user.level < 10:
        flash("You are not yet ready. (Level 10 Required)", "error")
        return redirect(url_for('main.dashboard'))

    if request.method == 'POST':
        chosen_class, _ = score_answers(request.form)
        if chosen_class is None:
            flash("The trial is incomplete. Answer every question.", "error")
            return render_template('job_test.html', questions=questions_for_display())

        current_user.job_class = chosen_class
        db.session.commit()
        # Reveal page (not a redirect): refreshing it just returns to the dashboard via the guard above
        return render_template('job_result.html', job_class=chosen_class,
                               profile=CLASS_PROFILES[chosen_class],
                               evolution_path=class_evolution_path(chosen_class))

    return render_template('job_test.html', questions=questions_for_display())

from app.services import equip_item_service, unequip_item_service

@bp.route('/inventory')
@login_required
def inventory():
    from app.loot import set_summaries
    return render_template('inventory.html', player=current_user, sets=set_summaries(current_user))

@bp.route('/equip_item/<int:inv_id>', methods=['POST'])
@login_required
def equip_item_route(inv_id):
    success, msg = equip_item_service(current_user, inv_id)
    if success:
        flash(msg, "success")
    else:
        flash(msg, "error")
        
    if request.form.get('redirect_to') == 'inventory':
        return redirect(url_for('main.inventory'))
    return redirect(url_for('main.dashboard'))

@bp.route('/unequip_item/<int:inv_id>', methods=['POST'])
@login_required
def unequip_item_route(inv_id):
    success, msg = unequip_item_service(current_user, inv_id)
    if success:
        flash(msg, "success")
    else:
        flash(msg, "error")

    if request.form.get('redirect_to') == 'inventory':
        return redirect(url_for('main.inventory'))
    return redirect(url_for('main.dashboard'))

@bp.route('/update_penalty', methods=['POST'])
@login_required
def update_penalty():
    new_desc = request.form.get('penalty_description')
    
    if not new_desc or not new_desc.strip():
        flash("Description cannot be empty.", "error")
        return redirect(url_for('main.dashboard'))
        
    if current_user.coins < 250:
        flash("Msng. Funds. Rqd: 250 Coins.", "error") # Compact message for style
        return redirect(url_for('main.dashboard'))
        
    # Process Transaction
    current_user.coins -= 250
    current_user.penalty_description = new_desc.strip()[:255]
    db.session.commit()
    
    flash(f"PENALTY PROTOCOL REWRITTEN. -250 COINS.", "system_popup")
    return redirect(url_for('main.dashboard'))

@bp.route('/use_item/<int:inv_id>', methods=['POST'])
@login_required
def use_item_route(inv_id):
    """ Consumes a consumable item. """
    item_record = db.session.get(Inventory, inv_id)
    if not item_record or item_record.player_id != current_user.id:
        flash("Item not found.", "error")
        return redirect(url_for('main.dashboard'))
        
    if item_record.item.item_type == 'equipment':
        flash("Cannot consume equipment.", "error")
        return redirect(url_for('main.dashboard'))
        
    # Effect Logic
    item_def = item_record.item
    
    # SPECIAL ITEMS
    if item_def.name == "Elixir of Life":
        if current_user.condition == CONDITION_WELL_RESTED:
            flash("You are already fully rested. Save the Elixir.", "error")
            return redirect(url_for('main.inventory'))
            
        current_user.condition = CONDITION_WELL_RESTED
        current_user.last_sleep_duration = max(8.0, current_user.last_sleep_duration or 0)
        current_user.sleep_streak += 1
        
        db.session.delete(item_record)
        db.session.commit()
        
        flash("ELIXIR OF LIFE CONSUMED: Fatigue cured. Condition restored to BEST.", "system_popup")
        return redirect(url_for('main.inventory'))
        
    if item_def.name == "Night Out with Friends":
        from app.services import auto_complete_dailies
        count, msg = auto_complete_dailies(current_user)
        flash(msg, "success" if count > 0 else "info")
        
        # Consume item
        db.session.delete(item_record)
        db.session.commit()
        
        return redirect(url_for('main.dashboard'))

    # Stat Boosts (Permanent)
    if item_def.stat_bonus and item_def.stat_value > 0:
        stat_map = {
            'STR': 'strength', 'INT': 'intelligence', 'AGI': 'agility', 'VIT': 'vitality', 'SNS': 'sense'
        }
        attr_name = stat_map.get(item_def.stat_bonus)
        if attr_name:
            current_val = getattr(current_user, attr_name)
            setattr(current_user, attr_name, current_val + item_def.stat_value)
            flash(f"Effect: {item_def.stat_bonus} increased by {item_def.stat_value}!", "success")
            
    item_name = item_def.name
    db.session.delete(item_record)
    db.session.commit()
    
    flash(f"Used: {item_name}", "success")
    
    if request.form.get('redirect_to') == 'inventory':
        return redirect(url_for('main.inventory'))
    return redirect(url_for('main.dashboard'))

@bp.route('/shop')
@login_required
def shop():
    player = current_user
    
    # Get shop items
    shop_items = RewardItem.query.filter(or_(RewardItem.stock == -1, RewardItem.stock > 0)).order_by(RewardItem.currency, RewardItem.item_type, RewardItem.cost).all()
    
    # Get purchase history since last reset
    purchase_history = []
    if player.last_weekly_reset:
         purchase_history = PurchaseLog.query.filter(
             PurchaseLog.player_id == player.id,
             PurchaseLog.purchased_at >= player.last_weekly_reset
         ).order_by(PurchaseLog.purchased_at.desc()).all()
         
         
    # Get IDs of owned items to handle "Sold Out" / "Owned" state
    owned_item_ids = {inv.item_id for inv in player.inventory}
         
    from app.models import PersonalReward
    personal_rewards = PersonalReward.query.filter_by(player_id=player.id).order_by(PersonalReward.cost).all()
    to_redeem = PurchaseLog.query.filter_by(player_id=player.id, is_claimed=False) \
        .order_by(PurchaseLog.purchased_at.desc()).all()

    return render_template('shop.html', player=player, shop_items=shop_items, purchase_history=purchase_history,
                           owned_item_ids=owned_item_ids, personal_rewards=personal_rewards, to_redeem=to_redeem)

@bp.route('/arise/<int:quest_id>', methods=['POST'])
@login_required
def arise_route(quest_id):
    success, msg = extract_shadow(current_user, quest_id)
    if success:
        flash(msg, "arise_trigger")  # Shown as a popup with the Arise sound/VFX
    else:
        flash(msg, "error")
    return redirect(url_for('main.dashboard'))

@bp.route('/analytics')
@login_required
def analytics():
    # Heatmap: the last 365 days, oldest first
    one_year_ago = datetime.now(timezone.utc).date() - timedelta(days=365)
    year_snapshots = db.session.query(DailySnapshot.date, DailySnapshot.quests_completed, DailySnapshot.total_stats,
                                      DailySnapshot.level).filter(
        DailySnapshot.player_id == current_user.id, DailySnapshot.date >= one_year_ago
    ).order_by(DailySnapshot.date).all()
    activity_map = {s.date.strftime('%Y-%m-%d'): s.quests_completed for s in year_snapshots}
    snapshots = year_snapshots[-30:]   # the charts: the newest 30 days
    
    # Prepare data for Chart.js
    dates = [s.date.strftime('%d/%m') for s in snapshots]
    
    # Growth metric: Total Stats (Sum of all attributes) - Shows daily effort better than Level
    growth_data = [s.total_stats for s in snapshots]

    # If no snapshots yet, provide current state as a single point
    if not snapshots:
        dates = [datetime.now().strftime('%d/%m')]
        # Calculate current total stats
        current_total = current_user.strength + current_user.intelligence + current_user.agility + current_user.vitality + current_user.sense
        growth_data = [current_total]
    
    from app import kpi
    now_utc = datetime.now(timezone.utc)
    month_ago = now_utc - timedelta(days=30)
    effort = kpi._effort_rows(current_user, month_ago - timedelta(days=kpi.WINDOW_DAYS), now_utc)  # both windows
    balance_now = kpi.area_scores(current_user, now_utc, effort)
    balance_month_ago = kpi.area_scores(current_user, month_ago, effort)
    measured = [q for q in Quest.query.filter(Quest.player_id == current_user.id, Quest.metric_target.isnot(None))
                .order_by(Quest.id) if q.is_measured]
    histories = kpi.metric_histories(current_user, measured, days=30, now=now_utc)
    measures = [{'id': q.id, 'title': q.title, 'unit': q.metric_unit, 'target': q.metric_target, 'daily': q.is_daily,
                 'labels': [d.strftime('%d/%m') for d, _ in histories[q.id]],
                 'values': [v for _, v in histories[q.id]]} for q in measured]

    return render_template('analytics.html', dates=dates, growth_data=growth_data, activity_map=activity_map,
                           areas=list(kpi.AREAS), balance_now=[balance_now[a] for a in kpi.AREAS],
                           balance_before=[balance_month_ago[a] for a in kpi.AREAS], measures=measures)


@bp.route('/report')
@bp.route('/report/<week>')
@login_required
def weekly_report(week=None):
    """Weekly System Report. Default: last completed week; /report/YYYY-MM-DD for any week."""
    from app import kpi, league
    current_week = league.week_start_for()
    try:
        week_start = league.week_start_for(datetime.strptime(week, '%Y-%m-%d') + timedelta(hours=12)) if week \
            else current_week - timedelta(days=7)
        if not 1970 < week_start.year < 2200:
            raise ValueError(week)
    except ValueError:
        flash("Unknown week.", "error")
        return redirect(url_for('main.weekly_report'))
    report = kpi.weekly_report(current_user, week_start)
    return render_template('report.html', r=report,
                           prev_week=week_start - timedelta(days=7),
                           next_week=week_start + timedelta(days=7) if week_start < current_week else None,
                           fmt=kpi.format_amount)

@bp.route('/focus')
@login_required
def focus_mode():
    return render_template('focus.html')


@bp.route('/rest_day/today', methods=['POST'])
@login_required
def rest_today():
    from app.rest_day import take_today
    ok, msg = take_today(current_user)
    flash(msg, "system_popup" if ok else "error")
    return redirect(url_for('main.dashboard'))


@bp.route('/settings/locale', methods=['POST'])
@login_required
def update_locale():
    """Timezone (daily reset is 01:00 there) and daily reminder time."""
    from app.services import is_valid_timezone
    tz_name = (request.form.get('timezone') or '').strip()
    reminder = (request.form.get('reminder_time') or '').strip()
    if tz_name and not is_valid_timezone(tz_name):
        flash(f"Unknown timezone: {tz_name}", "error")
        return _back()
    if reminder:
        try:
            datetime.strptime(reminder, '%H:%M')
        except ValueError:
            flash("Reminder time must look like 21:00.", "error")
            return _back()
    if tz_name:
        current_user.timezone = tz_name
    current_user.reminder_time = reminder or None
    rest_note = ""
    if 'rest_weekday' in request.form:
        from app.rest_day import WEEKDAYS, set_weekly
        raw = request.form.get('rest_weekday', '')
        weekday = int(raw) if raw.isdigit() and 0 <= int(raw) <= 6 else None
        set_weekly(current_user, weekday)
        rest_note = f" Weekly rest day: {WEEKDAYS[weekday]}." if weekday is not None else " Weekly rest day off."
    db.session.commit()
    from app.tasks import reminders_changed
    reminders_changed()
    flash(f"Saved: timezone {current_user.timezone}, "
          + (f"daily reminder at {reminder}." if reminder else "daily reminder off.") + rest_note, "success")
    return _back()


@bp.route('/settings/hardcore', methods=['POST'])
@login_required
def toggle_hardcore():
    from app.services import set_hardcore
    days = request.form.get('days', type=int)
    ok, msg = set_hardcore(current_user, request.form.get('enable') == '1', days=days)
    flash(msg, "system_popup" if ok else "error")
    return _back()


# --- Personal real-life rewards (priced in Gold by the player) ---

@bp.route('/rewards/add', methods=['POST'])
@login_required
def add_personal_reward():
    from app.models import PersonalReward
    name = (request.form.get('name') or '').strip()[:60]
    try:
        cost = int(request.form.get('cost', ''))
    except ValueError:
        cost = 0
    if not name or not (1 <= cost <= 1_000_000):
        flash("Give your reward a name and a Gold price (1 - 1,000,000).", "error")
    elif len(current_user.personal_rewards) >= 30:
        flash("You can have up to 30 personal rewards.", "error")
    else:
        db.session.add(PersonalReward(player_id=current_user.id, name=name, cost=cost))
        db.session.commit()
        flash(f"Reward added: {name} ({cost:,} G).", "success")
    return redirect(url_for('main.shop') + '#my-rewards')


@bp.route('/rewards/<int:reward_id>/delete', methods=['POST'])
@login_required
def delete_personal_reward(reward_id):
    from app.models import PersonalReward
    reward = db.session.get(PersonalReward, reward_id)
    if reward and reward.player_id == current_user.id:
        db.session.delete(reward)
        db.session.commit()
        flash(f"Removed: {reward.name}.", "info")
    return redirect(url_for('main.shop') + '#my-rewards')


@bp.route('/rewards/<int:reward_id>/buy', methods=['POST'])
@login_required
def buy_personal_reward(reward_id):
    from app.models import PersonalReward
    reward = db.session.get(PersonalReward, reward_id)
    if not reward or reward.player_id != current_user.id:
        flash("Reward not found.", "error")
    elif current_user.gold < reward.cost:
        flash(f"Not enough Gold: {reward.name} costs {reward.cost:,} G (you have {current_user.gold:,}).", "error")
    else:
        current_user.gold -= reward.cost
        db.session.add(PurchaseLog(player_id=current_user.id, item_name=reward.name, cost=reward.cost, is_claimed=False))
        db.session.commit()
        flash(f"REWARD UNLOCKED: {reward.name}. Enjoy it, then tap MARK CLAIMED under Ready to Enjoy.", "system_popup")
    return redirect(url_for('main.shop') + '#my-rewards')


@bp.route('/update_settings', methods=['POST'])
@login_required
def update_settings():
    import math
    data = json_body()
    for key, column in (('audio', 'settings_audio'), ('music', 'settings_music'), ('popups', 'settings_popups')):
        if data.get(key) is not None:
            setattr(current_user, column, bool(data[key]))
    if data.get('volume') is not None:
        try:
            volume = float(data['volume'])
        except (TypeError, ValueError):
            return jsonify({'success': False, 'msg': "Invalid volume."}), 400
        if not math.isfinite(volume):
            return jsonify({'success': False, 'msg': "Invalid volume."}), 400
        current_user.settings_volume = min(1.0, max(0.0, volume))

    db.session.commit()
    return jsonify({'success': True})

MAX_FOCUS_REST_SECONDS = 2 * 60 * 60


@bp.route('/focus/rest', methods=['POST'])
@login_required
def focus_rest_started():
    """The Void page started a rest: remember when it ends, so a push can say the next round is waiting."""
    data = json_body()
    try:
        seconds = int(data.get('seconds', 0))
        next_round = int(data.get('next_round', 0))
    except (ValueError, TypeError):
        return jsonify({'success': False}), 400
    if not 0 < seconds <= MAX_FOCUS_REST_SECONDS or not 0 < next_round <= 100:
        return jsonify({'success': False}), 400
    current_user.focus_rest_ends_at = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=seconds)
    current_user.focus_next_round = next_round
    current_user.focus_nudges = 0
    db.session.commit()
    from app.tasks import focus_rest_started as watch_rest
    watch_rest()
    return jsonify({'success': True})


@bp.route('/focus/rest/clear', methods=['POST'])
@login_required
def focus_rest_cleared():
    """Next round begun, rest skipped or session over: no reminder needed."""
    if current_user.focus_rest_ends_at is not None:
        current_user.focus_rest_ends_at = None
        current_user.focus_nudges = 0
        db.session.commit()
    return jsonify({'success': True})


@bp.route('/focus_complete', methods=['POST'])
@login_required
def focus_complete():
    try:
        minutes = int(json_body().get('minutes', 0))
    except (ValueError, TypeError):
        return jsonify({'success': False, 'msg': "Invalid duration."})
        
    if minutes < 1:
        return jsonify({'success': False, 'msg': "Too short."})

    from app.services import creditable_focus_minutes, MAX_FOCUS_MINUTES_PER_DAY
    claimed, minutes = minutes, creditable_focus_minutes(current_user, minutes)
    if minutes < 1:
        limit = MAX_FOCUS_MINUTES_PER_DAY // 60
        return jsonify({'success': False, 'msg': f"Focus limit reached ({limit}h today)."
                        if (current_user.daily_focus_duration or 0) >= MAX_FOCUS_MINUTES_PER_DAY
                        else "No focus time to credit yet."})

    # Rewards: 10 Coins/hour, 600 XP/hour (before bonuses).
    coins = int(minutes / 6.0 * coin_multiplier(current_user))
    
    from app.services import FOCUS_XP_PER_MINUTE
    base_xp = minutes * FOCUS_XP_PER_MINUTE
    xp = max(1, int(base_xp * xp_multiplier(current_user)))
    
    from app.league import record_points
    from app.kpi import record_focus_effort
    record_points(current_user, 'focus', base_xp, minutes=minutes)
    record_focus_effort(current_user, minutes)

    from app.progression import insight_bonus_xp
    insight = insight_bonus_xp(current_user, minutes, FOCUS_XP_PER_MINUTE, xp_multiplier(current_user))
    xp += insight  # league points above stay on base XP

    from app.services import add_xp
    current_user.debt_paid = 0  # transient per-request counter (see services.add_xp)
    current_user.coins += coins
    add_xp(current_user, xp)
    current_user.daily_focus_duration += minutes
    
    from app.services import process_level_up
    level_up = process_level_up(current_user)
    
    db.session.commit()
    
    if level_up:
        flash(level_up_flash(current_user), "levelup")

    if hasattr(current_user, 'just_evolved') and current_user.just_evolved:
        flash(evolution_flash(current_user), "system_popup")
        
    if hasattr(current_user, 'just_ranked_up') and current_user.just_ranked_up:
        flash(f"RANK UP: You have reached {current_user.just_ranked_up}-Rank!", "system_popup")
    
    for name in getattr(current_user, 'new_titles', []):
        flash(f"TITLE UNLOCKED: {name}", "system_popup")

    msg = f"FOCUS COMPLETE: {minutes}m. +{coins} Coins, +{xp} XP{illness.xp_note(current_user)}."
    if insight:
        msg += f" (INSIGHT +{insight} XP)"
    if getattr(current_user, 'debt_paid', 0):
        msg += f" ({current_user.debt_paid} XP paid off debt)"
    flash(msg, "system_popup")  # Shown on the next page load (focus page reloads / redirects)
    return jsonify({'success': True, 'msg': msg})
@bp.route('/setup', methods=['GET', 'POST'])
@login_required
def setup_page():
    if current_user.setup_complete:
        flash("System already initialized.", "warning")
        return redirect(url_for('main.dashboard'))
        
    if request.method == 'POST':
        # 1. Create 4 Daily Quests
        q1 = request.form.get('quest1')
        q2 = request.form.get('quest2')
        q3 = request.form.get('quest3')
        q4 = request.form.get('quest4')
        
        # 2. Set Penalty Description
        penalty = request.form.get('penalty')
        
        if not all([q1, q2, q3, q4, penalty]):
            flash("ALL PARAMETERS REQUIRED FOR SYSTEM INITIALIZATION.", "error")
            return render_template('setup.html')
            
        # Create Quests
        quests_data = [
            {'title': q1, 'rank': request.form.get('quest1_rank', 'E'), 'stat': request.form.get('quest1_stat', 'STR'), 'desc': request.form.get('quest1_description')},
            {'title': q2, 'rank': request.form.get('quest2_rank', 'E'), 'stat': request.form.get('quest2_stat', 'STR'), 'desc': request.form.get('quest2_description')},
            {'title': q3, 'rank': request.form.get('quest3_rank', 'E'), 'stat': request.form.get('quest3_stat', 'STR'), 'desc': request.form.get('quest3_description')},
            {'title': q4, 'rank': request.form.get('quest4_rank', 'E'), 'stat': request.form.get('quest4_stat', 'STR'), 'desc': request.form.get('quest4_description')},
        ]

        for q_data in quests_data:
            rank, notes, reviewed = daily_rank(normalize_rank(q_data['rank']), q_data['title'][:100])
            for note in notes:
                flash(note, "system_popup")
            quest = Quest(
                title=q_data['title'][:100],
                description=(q_data['desc'] or '')[:MAX_TEXT] or None,
                rank=rank,
                rank_reviewed=reviewed,
                xp_reward=0,  # legacy field: XP comes from the rank at completion
                stat_reward=normalize_stat(q_data['stat'], default='STR'),
                player_id=current_user.id,
                is_daily=True
            )
            db.session.add(quest)
            
        # Update Player
        current_user.penalty_description = penalty.strip()[:255]
        current_user.penalty_detail = (request.form.get('penalty_detail') or '')[:MAX_TEXT] or None
        current_user.setup_complete = True
        
        db.session.commit()
        
        flash("SYSTEM INITIALIZATION COMPLETE. WELCOME, PLAYER.", "system_popup")
        return redirect(url_for('main.dashboard'))
        
    return render_template('setup.html')

@bp.route('/vacation/start', methods=['POST'])
@login_required
def start_vacation_route():
    try:
        days = int(request.form.get('days', 7))
    except (TypeError, ValueError):
        days = 0
    if not (1 <= days <= 30):
        flash("Vacation length must be 1-30 days.", "error")
        return redirect(url_for('main.dashboard'))
    success, msg = start_vacation(current_user, days)
    if success:
        flash(msg, "system_popup")
    else:
        flash(msg, "system_popup")
    return redirect(url_for('main.dashboard'))

@bp.route('/vacation/end', methods=['POST'])
@login_required
def end_vacation_route():
    success, msg = end_vacation(current_user)
    if success:
        flash(msg, "system_popup")
    else:
        flash(msg, "error")
    return redirect(url_for('main.dashboard'))

@bp.route('/illness/start', methods=['POST'])
@login_required
def start_illness_route():
    _close_finished_days()
    _, msg = illness.declare(current_user)
    flash(msg, "system_popup")
    return redirect(url_for('main.dashboard'))

@bp.route('/illness/end', methods=['POST'])
@login_required
def end_illness_route():
    _close_finished_days()
    ok, msg = illness.recover(current_user)
    flash(msg, "system_popup" if ok else "error")
    return redirect(url_for('main.dashboard'))

# --- NOTIFICATION API ---

def notifications_data(player, unread_only=False):
    rows = db.session.query(Notification.id, Notification.message, Notification.category, Notification.is_read,
                            Notification.created_at).filter_by(player_id=player.id)
    if unread_only:
        rows = rows.filter_by(is_read=False)
    return [{'id': n.id, 'message': n.message, 'category': n.category, 'is_read': n.is_read,
             'created_at': n.created_at.isoformat()}
            for n in rows.order_by(Notification.created_at.desc()).limit(50)]


@bp.app_context_processor
def _unread_alerts():
    """unread_alerts() in the layout: each page carries its own alerts, saving a request per page view."""
    return {'unread_alerts': lambda: notifications_data(current_user, unread_only=True)}


@bp.route('/api/notifications/all')
@login_required
def get_all_notifications():
    """The inbox (newest 50). ?unread=1: only the unread ones, for the badge."""
    return jsonify(notifications_data(current_user, unread_only=request.args.get('unread') == '1'))

@bp.route('/api/notifications/mark_read', methods=['POST'])
@login_required
def mark_notifications_read():
    ids = json_body().get('ids', [])
    ids = [i for i in ids if isinstance(i, int)] if isinstance(ids, list) else []
    if ids:
        Notification.query.filter(Notification.id.in_(ids), Notification.player_id == current_user.id).update({Notification.is_read: True}, synchronize_session=False)
        db.session.commit()
    return jsonify({'success': True})

@bp.route('/api/notifications/mark_read_all', methods=['POST'])
@login_required
def mark_all_notifications_read():
    Notification.query.filter_by(player_id=current_user.id, is_read=False).update({Notification.is_read: True}, synchronize_session=False)
    db.session.commit()
    return jsonify({'success': True})

@bp.route('/api/notifications/clear', methods=['POST'])
@login_required
def clear_notifications():
    Notification.query.filter_by(player_id=current_user.id).delete()
    db.session.commit()
    return jsonify({'success': True})

# --- WEB PUSH API ---

import os

@bp.route('/service-worker.js')
def service_worker():
    # Service worker needs to be at the root scope
    return send_from_directory('static', 'service-worker.js', mimetype='application/javascript')

@bp.route('/tasks/run', methods=['GET', 'POST'])
@csrf.exempt
def run_tasks_endpoint():
    """
    Wake-up hook for external cron services (free hosts sleep, and nothing runs while asleep).
    Disabled unless CRON_SECRET is set; the secret must be sent as the X-Cron-Secret header
    (or "Authorization: Bearer <secret>"), never in the URL.
    """
    import hmac
    from flask import current_app
    from app.tasks import tick
    secret = os.environ.get('CRON_SECRET', '')
    if not secret:
        return jsonify({'error': 'not found'}), 404
    sent = request.headers.get('X-Cron-Secret', '')
    auth = request.headers.get('Authorization', '')
    if not sent and auth.startswith('Bearer '):
        sent = auth[len('Bearer '):]
    if not hmac.compare_digest(sent.encode(), secret.encode()):
        return jsonify({'error': 'forbidden'}), 403
    return jsonify({'ok': True, 'results': tick(current_app._get_current_object())})


ICON_VERSION = '2'  # bump when the app icons change, so browsers and phones fetch the new files


@bp.route('/manifest.webmanifest')
def web_manifest():
    """Installable app (PWA) manifest."""
    icon = lambda name, size, purpose='any': {'src': url_for('static', filename=f'icons/{name}', v=ICON_VERSION),
                                             'sizes': f'{size}x{size}', 'type': 'image/png', 'purpose': purpose}
    manifest = {
        'name': 'Shadow OS',
        'short_name': 'Shadow OS',
        'description': 'Gamified self-improvement: quests, streaks, leagues and raids.',
        'id': '/',
        'start_url': '/',
        'scope': '/',
        'display': 'standalone',
        'background_color': '#05080c',
        'theme_color': '#05080c',
        'icons': [icon('icon-192.png', 192), icon('icon-512.png', 512), icon('maskable-512.png', 512, 'maskable')],
        'shortcuts': [
            {'name': 'Focus', 'url': '/focus', 'icons': [icon('icon-192.png', 192)]},
            {'name': 'Leaderboard', 'url': '/leaderboard', 'icons': [icon('icon-192.png', 192)]},
            {'name': 'Raids', 'url': '/raids', 'icons': [icon('icon-192.png', 192)]},
        ],
    }
    response = jsonify(manifest)
    response.mimetype = 'application/manifest+json'
    return response


@bp.route('/offline')
def offline():
    """Shown by the service worker when there is no connection."""
    return render_template('offline.html')


@bp.route('/api/vapid_public_key')
def vapid_public_key():
    from app.services import vapid_public_key as server_key
    key = server_key()
    if not key:
        return jsonify({'error': 'Push notifications are not configured on the server.'}), 503
    return jsonify({'public_key': key})


@bp.route('/api/notifications/test', methods=['POST'])
@login_required
def test_push():
    """Send a test push to every device this player has enabled, and report what happened."""
    from app.services import trigger_push_notification
    result = trigger_push_notification(current_user.id, "SYSTEM TEST",
                                       "Notifications are working on this device.", log_failures=False)
    return jsonify(result), (200 if result['sent'] else 502 if result['devices'] else 404)


# The server POSTs every push to the subscription's endpoint URL, so only accept the browsers' real push
# services: an arbitrary URL would let a player make the server send requests into private networks (SSRF).
PUSH_SERVICE_HOSTS = ('fcm.googleapis.com', 'android.googleapis.com',        # Chrome, Android, Brave, Opera
                      'push.services.mozilla.com',                          # Firefox
                      'push.apple.com',                                     # Safari / iPhone
                      'notify.windows.com')                                 # Edge on Windows


MAX_PUSH_DEVICES = 10


def is_push_service_url(url):
    from urllib.parse import urlsplit
    try:
        parts = urlsplit(url)
        host = (parts.hostname or '').lower()
        port = parts.port
    except ValueError:
        return False
    return (parts.scheme == 'https' and port in (None, 443) and len(url) <= 1000
            and any(host == h or host.endswith('.' + h) for h in PUSH_SERVICE_HOSTS))


@bp.route('/api/notifications/subscribe', methods=['POST'])
@login_required
def subscribe_push():
    sub_data = json_body()
    keys = sub_data.get('keys')
    endpoint = sub_data.get('endpoint')
    if not isinstance(endpoint, str) or not endpoint or not isinstance(keys, dict) \
            or not isinstance(keys.get('p256dh'), str) or not isinstance(keys.get('auth'), str) \
            or len(keys['p256dh']) > 255 or len(keys['auth']) > 255:
        return jsonify({'error': 'Invalid subscription data'}), 400
    if not is_push_service_url(endpoint):
        return jsonify({'error': 'Unknown push service'}), 400

    p256dh = keys['p256dh']
    auth = keys['auth']

    # Check if this endpoint is already registered
    existing_sub = PushSubscription.query.filter_by(endpoint=endpoint).first()
    
    if existing_sub:
        # Same device: keep its keys current and bind it to whoever is logged in now
        existing_sub.player_id, existing_sub.p256dh, existing_sub.auth = current_user.id, p256dh, auth
        db.session.commit()
    else:
        new_sub = PushSubscription(
            player_id=current_user.id,
            endpoint=endpoint,
            p256dh=p256dh,
            auth=auth
        )
        db.session.add(new_sub)
        # Each push goes to every device, one after the other: keep only the newest ones
        old = PushSubscription.query.filter_by(player_id=current_user.id).order_by(PushSubscription.id.desc()) \
            .offset(MAX_PUSH_DEVICES).limit(100).all()
        for sub in old:
            db.session.delete(sub)
        db.session.commit()

    return jsonify({'success': True})

@bp.route('/api/notifications/unsubscribe', methods=['POST'])
@login_required
def unsubscribe_push():
    sub_data = json_body()
    if not sub_data or 'endpoint' not in sub_data:
        return jsonify({'error': 'Invalid unsubscribe data'}), 400

    endpoint = sub_data['endpoint']
    
    # Check if this endpoint is registered and delete it
    existing_sub = PushSubscription.query.filter_by(endpoint=endpoint, player_id=current_user.id).first()
    if existing_sub:
        db.session.delete(existing_sub)
        db.session.commit()
        return jsonify({'success': True, 'msg': 'Subscription removed'})
        
    return jsonify({'success': False, 'msg': 'Subscription not found'}), 404

@bp.route('/allocate_points', methods=['POST'])
@login_required
def allocate_points():
    try:
        # Expecting JSON: {"STR": 1, "INT": 2, ...}
        # Or Form data if simpler? Let's support both but assume JSON for dynamic UI.
        data = request.get_json(silent=True) or request.form
        
        distribution = {
            'STR': int(data.get('STR', 0)),
            'INT': int(data.get('INT', 0)),
            'AGI': int(data.get('AGI', 0)),
            'VIT': int(data.get('VIT', 0)),
            'SNS': int(data.get('SNS', 0))
        }
        
    except (ValueError, TypeError):
        if request.is_json:
            return jsonify({'success': False, 'msg': "Invalid input."})
        flash("Invalid input.", "error")
        return redirect(url_for('main.dashboard'))
        
    success, msg = allocate_attributes(current_user, distribution)
    
    if request.is_json:
        return jsonify({'success': success, 'msg': msg})
        
    flash(msg, "success" if success else "error")
    return redirect(url_for('main.dashboard'))
