"""
Being ill: declared with one tap, over when the player says so.

It protects like a vacation: a day with dailies left undone is not held against the player (no lost
streak, debuff, penalty progress, streak freeze or reminder), while resets, streaks and rewards carry
on as normal. Unlike a vacation nobody plans it, so there is no length to choose, no cooldown on the
protection and no stat cost. The day the player gets better is still covered.

Whatever they do finish while ill pays BOOST more XP, and being TIRED doesn't cut it. So that being
"ill" isn't a way to farm XP, the boost lasts BOOST_DAYS from the day it starts and is available again
RECHARGE_DAYS after that day; being ill in between still protects. League points stay on base XP.

Declaring an illness ends a Hardcore run without its finish reward: the run has no protection.
"""
from datetime import timedelta

from app.extensions import db
from app.rest_day import game_today

BOOST = 0.50
BOOST_DAYS = 7
RECHARGE_DAYS = 30


def covers(player, day):
    """Is this game day inside the player's (latest) illness?"""
    return (player.ill_since is not None and player.ill_since <= day
            and (player.ill_until is None or day <= player.ill_until))


def _recharged(player, today):
    since = player.ill_boost_since
    return since is None or today >= since + timedelta(days=RECHARGE_DAYS)


def _boost_days_left(player, today):
    """Days of the current boost left, today included."""
    since = player.ill_boost_since
    return min(BOOST_DAYS, max(0, BOOST_DAYS - (today - since).days)) if since else 0


def xp_bonus(player, now=None):
    if not player.is_ill:
        return 0
    return BOOST if _boost_days_left(player, game_today(player, now)) else 0


def xp_note(player):
    """' (ILL +50%)' for reward messages, or ''."""
    bonus = xp_bonus(player)
    return f" (ILL +{bonus:.0%})" if bonus else ""


def status(player, now=None):
    """What the dashboard shows. `boost_days`: days of boost left, or, while healthy, the days a new
    illness would get."""
    from app.services import fmt_day
    today = game_today(player, now)
    fresh = not player.is_ill and _recharged(player, today)
    out = {
        'covered': covers(player, today),
        'day': (today - player.ill_since).days + 1 if player.is_ill else None,
        'boost': f"+{BOOST:.0%}",
        'boost_days': BOOST_DAYS if fresh else _boost_days_left(player, today),
        'recharges': None,
    }
    if not fresh and player.ill_boost_since:
        out['recharges'] = fmt_day(player.ill_boost_since + timedelta(days=RECHARGE_DAYS))
    return out


def declare(player, now=None):
    """Mark the player as ill from today on. Returns (ok, message). It ends a Hardcore run, unpaid."""
    from app.services import end_hardcore_run
    if player.is_ill:
        return False, "You're already marked as ill."
    if player.is_on_vacation:
        return False, "You're on vacation: missed dailies already don't count against you."
    run_ended = end_hardcore_run(player)
    today = game_today(player, now)
    if player.ill_until != today:   # same day: "I'm better" was tapped too soon, so carry on counting
        player.ill_since = today
    player.ill_until = None
    if _recharged(player, today):
        player.ill_boost_since = today
    db.session.commit()

    days = _boost_days_left(player, today)
    msg = "ILLNESS DECLARED: missed dailies won't count against you until you're better."
    if days:
        msg += f" Anything you still finish pays +{BOOST:.0%} XP for {days} day{'s' if days != 1 else ''}."
    if run_ended:
        msg += " Your Hardcore run is over, without the finish reward."
    return True, msg + " Get well soon, Hunter."


def recover(player, now=None):
    """The player is better. Returns (ok, message)."""
    if not player.is_ill:
        return False, "You're not marked as ill."
    today = game_today(player, now)
    days = (today - player.ill_since).days + 1
    player.ill_until = today
    db.session.commit()
    return True, (f"WELCOME BACK, HUNTER: {days} day{'s' if days != 1 else ''} ill and nothing held against you. "
                  "Today's dailies are still optional; normal rules return at the next reset.")
