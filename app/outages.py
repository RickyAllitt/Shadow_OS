"""
Days the System itself was down: dailies nobody could tick off are not held against anyone.

In December 2026 TiDB's monthly free quota ran out and the database refused every connection until the
quota was raised or the month ended. The app can't log anything while its database is away, but the
gap shows: each player gets a 'deadline_check' event every morning from 08:00 their time, so a
morning without one was a morning the System was down.

Only days inside OUTAGE_WINDOW are looked at. Never judge other days this way: on a host that
sleeps, a missing check can also just mean nobody opened the app.
"""
from datetime import date, datetime, timedelta, timezone

from app.models import ActivityEvent

OUTAGE_WINDOW = (date(2026, 12, 20), date(2026, 12, 31))
CHECKED_BY_HOUR = 9  # the check runs at 08:00-08:30; a later one means the database was away until then


def outage_days(player, tz, now):
    """
    The game days in OUTAGE_WINDOW this player lost: mornings without a check, plus the day before
    each (the database went away during it, after that morning's check).
    """
    first, last = OUTAGE_WINDOW
    start = tz.localize(datetime(first.year, first.month, first.day)).astimezone(timezone.utc)
    events = ActivityEvent.query.filter(ActivityEvent.player_id == player.id, ActivityEvent.kind == 'deadline_check',
                                        ActivityEvent.occurred_at >= start.replace(tzinfo=None)).all()
    checked = set()
    for event in events:
        at = event.occurred_at.replace(tzinfo=timezone.utc).astimezone(tz)
        if at.hour < CHECKED_BY_HOUR:
            checked.add(at.date())

    now_local = now.astimezone(tz)
    # Today's check may simply not have happened yet
    known_until = now_local.date() if now_local.hour >= CHECKED_BY_HOUR else now_local.date() - timedelta(days=1)
    lost = set()
    day = first
    while day <= min(last, known_until):
        if day not in checked:
            lost |= {day - timedelta(days=1), day}
        day += timedelta(days=1)
    return {d for d in lost if d >= first}
