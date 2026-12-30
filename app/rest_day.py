"""
Weekly rest day: one day a week when dailies are optional.

A player can pick a weekday in Settings (e.g. Sunday) that becomes their rest day every week, and/or
take this week's rest day on another day from the dashboard ("Rest today"), as long as they haven't
had one yet this week. Weeks run Monday to Sunday by the player's own game days (01:00 resets).

On a rest day, completed dailies still pay XP and the all-dailies bonus as usual; missed ones cost
nothing: no streak loss, debuff, penalty progress, streak freeze or reminder. An unfinished rest day
isn't recorded as a missed day either, so it doesn't lower completion rates.
"""
from datetime import datetime, timedelta, timezone

from app.extensions import db

WEEKDAYS = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']


def game_today(player, now=None):
    from app.services import get_latest_daily_reset_time, player_tz
    return get_latest_daily_reset_time(now or datetime.now(timezone.utc), player_tz(player)).date()


def week_monday(day):
    return day - timedelta(days=day.weekday())


def rest_day_for_week(player, day):
    """The date of the rest day in `day`'s week (Mon-Sun), or None."""
    monday = week_monday(day)
    chosen = player.rest_day_date
    if chosen and week_monday(chosen) == monday:
        return chosen
    if player.rest_weekday is not None and 0 <= player.rest_weekday <= 6:
        return monday + timedelta(days=player.rest_weekday)
    return None


def is_rest_day(player, day=None):
    day = day or game_today(player)
    return rest_day_for_week(player, day) == day


def status(player, now=None):
    """What the dashboard shows: today's state and whether today can become the rest day."""
    today = game_today(player, now)
    this_week = rest_day_for_week(player, today)
    return {
        'today': this_week == today,
        'can_take': this_week is None or this_week > today,
        'used_on': this_week if this_week and this_week < today else None,
        'planned': this_week if this_week and this_week > today else None,
        'weekly': WEEKDAYS[player.rest_weekday] if player.rest_weekday is not None else None,
    }


def take_today(player, now=None):
    """Make today this week's rest day. Returns (ok, message)."""
    if player.is_on_vacation:
        return False, "You're on vacation: missed dailies already don't count against you. Keep your rest day."
    today = game_today(player, now)
    from app.illness import covers
    if covers(player, today):
        return False, "You're covered while ill: today's dailies are already optional. Keep your rest day."
    current = rest_day_for_week(player, today)
    if current == today:
        return False, "Today is already your rest day."
    if current and current < today:
        return False, f"You already had this week's rest day on {WEEKDAYS[current.weekday()]}. Next week you get a new one."
    player.rest_day_date = today
    db.session.commit()
    moved = f" (instead of {WEEKDAYS[current.weekday()]})" if current else ""
    return True, f"REST DAY{moved}: today's dailies are optional. Anything you finish still counts; nothing missed is held against you."


def set_weekly(player, weekday, now=None):
    """Choose the recurring rest weekday (0=Monday ... 6=Sunday) or None to turn it off."""
    today = game_today(player, now)
    current = rest_day_for_week(player, today)
    if current and current <= today:
        # this week's rest day is already used (or is today): changing the setting can't add another
        player.rest_day_date = current
    player.rest_weekday = weekday
