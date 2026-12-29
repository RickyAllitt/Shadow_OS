"""
Background tasks, written as idempotent "catch-up" checks.

Instead of firing at exact clock times (which silently never happen if the process is asleep or
wasn't running), one tick asks "what is due right now that hasn't been sent yet?" and records what
it sent. The tick runs every 5 minutes in-process (see register_background_jobs) and can also be
triggered over HTTP by an external cron (/tasks/run), which wakes sleeping free-tier hosts.

    Reminders        each player's own reminder time, once per game day     services.send_due_reminders
    Deadline nudges  08:00 in each player's timezone, once per local day    send_due_deadline_reminders
    Weekly Report    any time after Monday 08:00 Madrid, once per week      send_weekly_reports_if_due
    Void rest over   push when a rest ends, a nudge 10 min later            send_focus_rest_reminders
                     (also its own 1-minute job, so the first push is on time)

The database is billed for every minute it is awake (see app/db_idle.py), so ticks avoid waking it:
a tick only asks it something when a reminder falls due or SLOW_TASK_MINUTES have passed, the
1-minute job only around the end of a rest, overlapping ticks (in-process + cron) run once, and
ticks stop overnight (QUIET_HOURS). Whatever came due meanwhile is sent by the first morning tick.
"""
import fcntl
import os
import tempfile
import time
from datetime import datetime, timedelta, timezone

from app.extensions import db
from app.models import ActivityEvent, Notification, Player, Quest

TICK_MINUTES = 5
SLOW_TASK_MINUTES = 60          # everything that doesn't need to be on time to the minute
DEFAULT_QUIET_HOURS = '1-7'      # 01:00 (the daily reset) to 07:00, GAME_TIMEZONE: nothing falls due
DEADLINE_HOUR = 8
WEEKLY_REPORT_HOUR = 8          # Monday, GAME_TIMEZONE (the league's shared week)
READ_NOTIFICATION_TTL_DAYS = 7


# Small files shared by the server's processes (gunicorn master and workers): they answer "is there
# anything to do?" without asking the database. Losing them (restart) only means one extra check.

def _state_file(name):
    return os.path.join(os.environ.get('TASK_STATE_DIR') or tempfile.gettempdir(), f'shadow_os_{name}')


def _touch(name, at=None):
    """Set the file's time to now, or to the timestamp `at`."""
    path = _state_file(name)
    with open(path, 'a'):
        os.utime(path, None if at is None else (at, at))


def _forget(name):
    try:
        os.remove(_state_file(name))
    except FileNotFoundError:
        pass


def _is_due(name, if_missing):
    """Has the time stored in the file come?"""
    try:
        return os.path.getmtime(_state_file(name)) <= time.time()
    except FileNotFoundError:
        return if_missing


def _claim_turn(name, minutes):
    """True (and the clock restarts) if `name` last ran at least `minutes` ago."""
    try:
        if 0 <= time.time() - os.path.getmtime(_state_file(name)) < minutes * 60:
            return False
    except FileNotFoundError:
        pass
    _touch(name)
    return True


def _sent_since(player_id, kind, since_utc):
    return ActivityEvent.query.filter(
        ActivityEvent.player_id == player_id, ActivityEvent.kind == kind,
        ActivityEvent.occurred_at >= since_utc.replace(tzinfo=None)).first() is not None


# ---------------------------------------------------------------- deadline nudges

def send_due_deadline_reminders(app_instance, now=None):
    """
    From 08:00 in each player's timezone, once per local day: quests due today / tomorrow.
    Quest due dates are stored as the local wall-clock time the player entered, so they're
    compared with the player's local time (not UTC).
    """
    from app.league import record
    from app.services import create_notification, player_tz
    with app_instance.app_context():
        now = now or datetime.now(timezone.utc)
        sent = 0
        for player in Player.query.filter_by(setup_complete=True).all():
            # Quests keep their deadlines on vacation, so these reminders still come
            tz = player_tz(player)
            local_now = now.astimezone(tz)
            if local_now.hour < DEADLINE_HOUR:
                continue
            local_midnight_utc = tz.localize(datetime(local_now.year, local_now.month, local_now.day)).astimezone(timezone.utc)
            if _sent_since(player.id, 'deadline_check', local_midnight_utc):
                continue

            wall_now = local_now.replace(tzinfo=None)
            today_end = wall_now.replace(hour=23, minute=59, second=59, microsecond=0)
            tomorrow_end = today_end + timedelta(days=1)
            open_quests = Quest.query.filter(Quest.player_id == player.id, Quest.is_completed.is_(False),
                                             Quest.is_daily.is_(False), Quest.is_penalty.is_(False),
                                             Quest.due_date.isnot(None))
            for q in open_quests.filter(Quest.due_date >= wall_now, Quest.due_date <= today_end):
                create_notification(player.id, f"REMINDER: '{q.title}' is due TODAY.", "warning")
            for q in open_quests.filter(Quest.due_date > today_end, Quest.due_date <= tomorrow_end):
                create_notification(player.id, f"HEADS UP: '{q.title}' is due tomorrow.", "info")
            record(player, 'deadline_check', when=now)
            db.session.commit()
            sent += 1
        return sent


# ---------------------------------------------------------------- Void rest reminders

FOCUS_NUDGE_AFTER = timedelta(minutes=10)   # second reminder if BEGIN ROUND still hasn't been tapped
FOCUS_REMINDER_EXPIRY = timedelta(hours=1)  # a rest left this long is abandoned: stop tracking it


def _claim_focus_nudge(player_id, ends_at, nudges):
    """Atomically move a rest from `nudges` to `nudges + 1`; False if another tick got there first."""
    claimed = Player.query.filter(Player.id == player_id, Player.focus_rest_ends_at == ends_at,
                                  Player.focus_nudges == nudges
                                  ).update({Player.focus_nudges: nudges + 1}, synchronize_session=False)
    db.session.commit()
    return claimed == 1


def focus_rest_started():
    """A rest was just saved: the 1-minute job has something to watch."""
    _touch('focus_rest')


def watch_focus_rests(app_instance):
    """1-minute job: no database query unless a rest is (about to be) over."""
    if not _is_due('focus_rest', if_missing=False):
        return 0
    return send_focus_rest_reminders(app_instance)


def send_focus_rest_reminders(app_instance, now=None):
    """
    The Void page reports when a rest ends (POST /focus/rest). The page's own notification can't fire
    while a phone sleeps, so the server pushes "rest over" and, if the next round still hasn't been
    begun 10 minutes later, one more nudge. Beginning, skipping or aborting clears it.
    """
    from app.services import trigger_push_notification
    with app_instance.app_context():
        now_naive = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(tzinfo=None)
        # Clear the flag before looking: a rest saved meanwhile sets it again and is never lost
        _forget('focus_rest')
        resting = Player.query.filter(Player.focus_rest_ends_at.isnot(None)).all()
        if resting:
            # Look again when the next one ends, needs its nudge or can be dropped
            steps = [p.focus_rest_ends_at + after for p in resting
                     for after in (timedelta(0), FOCUS_NUDGE_AFTER, FOCUS_REMINDER_EXPIRY + timedelta(seconds=1))]
            _touch('focus_rest', min((s for s in steps if s > now_naive), default=now_naive)
                   .replace(tzinfo=timezone.utc).timestamp())
        due = [p for p in resting if p.focus_rest_ends_at <= now_naive]
        sent = 0
        for player in due:
            ends_at, nudges = player.focus_rest_ends_at, player.focus_nudges or 0
            overdue = now_naive - ends_at
            round_label = f"ROUND {player.focus_next_round}" if player.focus_next_round else "YOUR NEXT ROUND"
            if overdue > FOCUS_REMINDER_EXPIRY or nudges >= 2:
                player.focus_rest_ends_at, player.focus_nudges = None, 0
                db.session.commit()
                continue
            if nudges == 0:
                title, body = "REST COMPLETE", f"Break over. Tap BEGIN to start {round_label.lower()}."
            elif overdue >= FOCUS_NUDGE_AFTER:
                minutes = int(overdue.total_seconds() // 60)
                title, body = f"{round_label} IS WAITING", f"Your rest ended {minutes} min ago. Back to the Void."
            else:
                continue
            if not _claim_focus_nudge(player.id, ends_at, nudges):
                continue
            trigger_push_notification(player.id, title, body, url='/focus', log_failures=False, tag='focus-timer')
            sent += 1
        return sent


# ---------------------------------------------------------------- weekly report

def weekly_report_due_at(now=None):
    """UTC time from which this week's report (about last week) may be sent."""
    from app.league import week_start_for
    from app.services import GAME_TIMEZONE
    week = week_start_for(now)
    return GAME_TIMEZONE.localize(datetime(week.year, week.month, week.day, WEEKLY_REPORT_HOUR)).astimezone(timezone.utc)


def send_weekly_reports_if_due(app_instance, now=None):
    """After Monday 08:00 (Madrid): each active player gets last week's report once."""
    from app.kpi import weekly_report
    from app.league import record, week_start_for
    from app.services import create_notification, trigger_push_notification
    with app_instance.app_context():
        now = now or datetime.now(timezone.utc)
        if now < weekly_report_due_at(now):
            return 0
        week = week_start_for(now)
        sent = 0
        for player in Player.query.filter_by(setup_complete=True).all():
            if ActivityEvent.query.filter_by(player_id=player.id, kind='report_sent', week_start=week).first():
                continue
            record(player, 'report_sent', when=now)  # mark first, so an error never causes repeats
            r = weekly_report(player, now=now)
            if r['has_activity']:
                placing = f" League #{r['placing']}." if r['placing'] else ""
                msg = (f"WEEKLY SYSTEM REPORT: {r['perfect_days']}/{r['days_tracked'] or 7} perfect days, "
                       f"{r['points']:.0f} pts.{placing} Focus next: {r['weakest']['name']}.")
                create_notification(player.id, msg, "info")
                trigger_push_notification(player.id, "Weekly System Report", msg, url="/report")
                sent += 1
            db.session.commit()
        return sent


# ---------------------------------------------------------------- housekeeping & tick

def purge_old_notifications(app_instance, now=None):
    with app_instance.app_context():
        cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=READ_NOTIFICATION_TTL_DAYS)
        n = Notification.query.filter(Notification.is_read.is_(True),
                                      Notification.created_at < cutoff.replace(tzinfo=None)).delete()
        db.session.commit()
        return n


def review_dailies(app_instance, now=None):
    from app.league import review_existing_dailies
    return review_existing_dailies(app_instance, now)


def refresh_gates(app_instance, now=None):
    from app.gates import refresh_all
    return refresh_all(app_instance, now)


SLOW_TASKS = {'deadlines', 'weekly_reports', 'purged', 'gates', 'daily_reviews'}


def is_quiet_time(now=None):
    """Inside QUIET_HOURS ("1-7", "23-6"; empty = never quiet), on the GAME_TIMEZONE clock."""
    from app.services import GAME_TIMEZONE
    try:
        start, end = (int(h) for h in os.environ.get('QUIET_HOURS', DEFAULT_QUIET_HOURS).split('-'))
    except ValueError:
        return False
    hour = (now or datetime.now(timezone.utc)).astimezone(GAME_TIMEZONE).hour
    return start <= hour < end if start <= end else (hour >= start or hour < end)


def tick(app_instance):
    """
    What the scheduler and the /tasks/run cron call. When both fire, the second one does nothing.
    Most ticks find nothing due and leave the database asleep: the slow tasks run every
    SLOW_TASK_MINUTES (a minute of slack absorbs timer jitter), reminders when the next one is due.
    """
    if is_quiet_time():
        return {}
    if not _claim_turn('tick', TICK_MINUTES - 1):
        return {}
    slow = _claim_turn('slow_tasks', SLOW_TASK_MINUTES - 1)
    if not slow and not _is_due('next_reminder', if_missing=True):
        return {}
    results = run_due_tasks(app_instance, skip=() if slow else SLOW_TASKS)
    try:
        _plan_next_reminder(app_instance)
    except Exception:  # no plan: the next tick simply asks again
        app_instance.logger.exception("Planning the next reminder failed")
    return results


def reminders_changed():
    """A player changed their reminder time or timezone: the next tick must look again."""
    _forget('next_reminder')


def _plan_next_reminder(app_instance, now=None):
    """Remember when the next daily reminder falls due (today's later ones; tomorrow's are planned then)."""
    from app.services import reminder_due_at
    now = now or datetime.now(timezone.utc)
    _forget('next_reminder')
    with app_instance.app_context():
        dues = [reminder_due_at(p, now) for p in Player.query.filter_by(setup_complete=True).all()]
    later = [d for d in dues if d is not None and d > now]
    _touch('next_reminder', min(later, default=now + timedelta(days=1)).timestamp())


def run_due_tasks(app_instance, now=None, skip=()):
    """Run every due task except `skip`. A failure in one task never blocks the others."""
    from app.services import send_due_reminders
    results = {}
    for name, task in (('reminders', send_due_reminders), ('deadlines', send_due_deadline_reminders),
                       ('weekly_reports', send_weekly_reports_if_due), ('purged', purge_old_notifications),
                       ('gates', refresh_gates), ('daily_reviews', review_dailies),
                       ('focus_rest', send_focus_rest_reminders)):
        if name in skip:
            continue
        try:
            results[name] = task(app_instance, now)
        except Exception as exc:  # keep ticking; surface the error in logs and the HTTP response
            with app_instance.app_context():
                db.session.rollback()
            app_instance.logger.exception("Background task %s failed", name)
            results[name] = f"error: {exc.__class__.__name__}"
    return results


# ---------------------------------------------------------------- in-process scheduler

_lock_handle = None


def acquire_scheduler_lock(path=None):
    """
    Only one process per machine runs the in-process scheduler (gunicorn starts several workers,
    each calling create_app). Returns True if this process holds the lock.
    """
    global _lock_handle
    if _lock_handle is not None:
        return True
    path = path or os.environ.get('SCHEDULER_LOCK_FILE') or os.path.join(tempfile.gettempdir(), 'shadow_os_scheduler.lock')
    handle = open(path, 'a')
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return False
    _lock_handle = handle
    return True


def register_background_jobs(app, scheduler):
    """Start the 5-minute tick, whatever way the app was started (gunicorn, run.py, flask run)."""
    if app.config.get('TESTING') or os.environ.get('SCHEDULER_ENABLED', '1') == '0':
        return False
    # Flask's debug reloader runs a watcher parent + a serving child (WERKZEUG_RUN_MAIN=true);
    # only the child should schedule. run.py marks the reloader case with SHADOW_RELOADER.
    if os.environ.get('SHADOW_RELOADER') == '1' and os.environ.get('WERKZEUG_RUN_MAIN') != 'true':
        return False
    if not acquire_scheduler_lock():
        app.logger.info("Background jobs already running in another process.")
        return False
    if not scheduler.running:
        scheduler.init_app(app)  # re-configuring a running scheduler is not allowed
    if not scheduler.get_job('due_tasks'):
        scheduler.add_job(id='due_tasks', func=tick, args=[app], trigger='interval',
                          minutes=TICK_MINUTES, coalesce=True, max_instances=1, misfire_grace_time=600,
                          next_run_time=datetime.now(timezone.utc) + timedelta(seconds=30))
    if not scheduler.get_job('focus_rest_reminders'):
        # A rest-over push should not wait up to 5 minutes
        scheduler.add_job(id='focus_rest_reminders', func=watch_focus_rests, args=[app],
                          trigger='interval', minutes=1, coalesce=True, max_instances=1, misfire_grace_time=60)
    if not scheduler.running:
        scheduler.start()
    print(f">> SYSTEM: Background jobs running (every {TICK_MINUTES} min, pid {os.getpid()}).", flush=True)
    return True
