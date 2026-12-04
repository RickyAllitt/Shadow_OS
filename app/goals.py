"""
Long-term goals (Goals tab): things you work towards over weeks or months, outside the quest lists.

A goal has a title, optional description, optional life area and deadline, and progress that is
either measured (e.g. 1,250 / 5,000 EUR) or a manual percentage. Reaching a measured target marks the
goal achieved automatically; manual goals are marked achieved by hand.
"""
from datetime import date, datetime, timezone

from app.extensions import db
from app.models import Goal

MAX_ACTIVE_GOALS = 30
AREAS = ('STR', 'INT', 'AGI', 'VIT', 'SNS')


def _num(value):
    try:
        number = float(str(value).replace(',', '.'))
    except (TypeError, ValueError):
        return None
    return number if 0 <= number <= 1_000_000_000 else None


def _parse(form, goal=None):
    """Validate the add/edit form. Returns (fields, error)."""
    title = (form.get('title') or '').strip()
    if not title:
        return None, "Give your goal a name."
    fields = {
        'title': title[:100],
        'description': (form.get('description') or '').strip()[:2000] or None,
        'area': form.get('area') if form.get('area') in AREAS else None,
        'unit': (form.get('unit') or '').strip()[:20] or None,
        'deadline': None,
    }
    if form.get('deadline'):
        try:
            fields['deadline'] = date.fromisoformat(form['deadline'])
        except ValueError:
            return None, "That deadline isn't a valid date."
    target_raw = (form.get('target') or '').strip()
    if target_raw:
        target = _num(target_raw)
        if not target:
            return None, "The target must be a number above 0."
        fields['target_value'] = target
        if not fields['unit']:
            return None, "Add a unit for the target (e.g. km, EUR, books)."
    else:
        fields['target_value'] = None
        fields['unit'] = None
    return fields, None


def create(player, form):
    if player.goals.filter_by(status='active').count() >= MAX_ACTIVE_GOALS:
        return False, f"You can have up to {MAX_ACTIVE_GOALS} active goals. Achieve or delete one first."
    fields, error = _parse(form)
    if error:
        return False, error
    start = _num(form.get('current')) if fields['target_value'] else None
    goal = Goal(player_id=player.id, current_value=start or 0, progress=0, **fields)
    db.session.add(goal)
    db.session.commit()
    return True, f"GOAL SET: {goal.title}"


def _own(player, goal_id):
    goal = db.session.get(Goal, goal_id)
    return goal if goal and goal.player_id == player.id else None


def edit(player, goal_id, form):
    goal = _own(player, goal_id)
    if not goal:
        return False, "Goal not found."
    fields, error = _parse(form, goal)
    if error:
        return False, error
    for key, value in fields.items():
        setattr(goal, key, value)
    _auto_achieve(goal)
    db.session.commit()
    return True, f"Goal updated: {goal.title}"


def _auto_achieve(goal):
    if goal.status == 'active' and goal.is_measured and (goal.current_value or 0) >= goal.target_value:
        goal.status, goal.achieved_at = 'achieved', datetime.now(timezone.utc)
        return True
    return False


def update_progress(player, goal_id, form):
    """Measured goals take the new current amount; manual goals take a 0-100 percentage."""
    goal = _own(player, goal_id)
    if not goal:
        return False, "Goal not found."
    if goal.status != 'active':
        return False, "That goal is already achieved."
    if goal.is_measured:
        value = _num(form.get('value'))
        if value is None:
            return False, f"Enter how many {goal.unit} you're at now."
        goal.current_value = value
    else:
        value = _num(form.get('percent'))
        if value is None or value > 100:
            return False, "Progress must be between 0 and 100%."
        goal.progress = int(round(value))
    achieved = _auto_achieve(goal)
    db.session.commit()
    if achieved:
        return True, f"GOAL ACHIEVED: {goal.title}!"
    return True, f"Progress saved: {goal.title} is at {goal.percent}%."


def achieve(player, goal_id):
    goal = _own(player, goal_id)
    if not goal:
        return False, "Goal not found."
    if goal.status == 'achieved':
        return False, "That goal is already achieved."
    goal.status, goal.achieved_at, goal.progress = 'achieved', datetime.now(timezone.utc), 100
    if goal.is_measured:
        goal.current_value = max(goal.current_value or 0, goal.target_value)
    db.session.commit()
    return True, f"GOAL ACHIEVED: {goal.title}!"


def reopen(player, goal_id):
    goal = _own(player, goal_id)
    if not goal or goal.status != 'achieved':
        return False, "Goal not found."
    goal.status, goal.achieved_at = 'active', None
    if goal.is_measured and (goal.current_value or 0) >= goal.target_value:
        goal.current_value = 0  # otherwise it would re-achieve immediately
    elif not goal.is_measured:
        goal.progress = min(goal.progress or 0, 99)
    db.session.commit()
    return True, f"Goal reopened: {goal.title}"


def delete(player, goal_id):
    goal = _own(player, goal_id)
    if not goal:
        return False, "Goal not found."
    db.session.delete(goal)
    db.session.commit()
    return True, f"Goal deleted: {goal.title}"


def pace(goal, today=None):
    """Deadline info: days left and whether progress is keeping up with the time elapsed."""
    if not goal.deadline or goal.status != 'active':
        return None
    today = today or date.today()
    days_left = (goal.deadline - today).days
    created = (goal.created_at or datetime.now(timezone.utc)).date()
    total = max(1, (goal.deadline - created).days)
    expected = max(0, min(100, round((today - created).days / total * 100)))
    if days_left < 0:
        state = 'overdue'
    elif goal.percent >= expected:
        state = 'on-track'
    else:
        state = 'behind'
    return {'days_left': days_left, 'expected': expected, 'state': state}
