"""Offline quest analysis (used when Gemini is unavailable or its daily budget is spent)."""
import pytest

from app.ai_guardian import TheArchitect
from app.heuristics import analyze, breakdown, normalize, rank_for_minutes


@pytest.mark.parametrize('title, rank, stat', [
    # quick habits
    ('Drink water', 'E', 'VIT'), ('Make the bed', 'E', 'AGI'), ('Floss', 'E', 'VIT'), ('Take vitamins', 'E', 'VIT'),
    ('Reply to emails', 'E', 'AGI'), ('Eat breakfast', 'E', 'VIT'), ('Pay electricity bill', 'E', 'AGI'),
    # durations win
    ('3 hours of deep work', 'B', 'INT'), ('Quick 15 min walk', 'E', 'STR'), ('Meditate 10 minutes', 'E', 'SNS'),
    ('Guitar practice 45 min', 'D', 'SNS'), ('Study 1.5h', 'C', 'INT'), ('Code for 2 hours', 'B', 'INT'),
    ('Hackathon all day', 'B', 'INT'), ('Train for 2 weeks', 'A', 'STR'),
    # amounts
    ('Run 5km', 'D', 'STR'), ('Run 10km', 'C', 'STR'), ('Ride 30km bike', 'C', 'STR'), ('Read 30 pages', 'D', 'INT'),
    ('100 pushups', 'C', 'STR'), ('10k steps', 'C', 'STR'), ('Walk 3 miles', 'D', 'STR'),
    # keyword tiers
    ('Gym session', 'C', 'STR'), ('Study algorithms', 'C', 'INT'), ('Study for the calculus exam', 'B', 'INT'),
    ('Job interview', 'B', 'INT'), ('Prepare presentation slides', 'B', 'INT'), ('Refactor auth module', 'B', 'INT'),
    ('Pay taxes', 'B', 'AGI'), ('Half marathon', 'B', 'STR'), ('Run a marathon', 'A', 'STR'),
    ('Write my thesis', 'A', 'INT'), ('Build an app', 'A', 'INT'), ('Learn Spanish', 'A', 'INT'),
    ('Call mom', 'D', 'SNS'), ('Laundry', 'D', 'AGI'), ('Meal prep for the week', 'C', 'VIT'),
    ('Clean the whole house', 'B', 'AGI'), ('Quick gym session', 'D', 'STR'),
    # sleep goals are habits, not hours of effort
    ('Sleep 8 hours', 'D', 'VIT'), ('Sleep by 11pm', 'D', 'VIT'),
    # Spanish (accents ignored)
    ('Estudiar para el examen de física', 'B', 'INT'), ('Correr 8 km', 'C', 'STR'), ('Leer 20 páginas', 'D', 'INT'),
    ('Ir al gimnasio', 'C', 'STR'), ('Dormir 8 horas', 'D', 'VIT'), ('Hacer la cama', 'E', 'AGI'),
    ('Llamar a mamá', 'D', 'SNS'), ('Media maratón', 'B', 'STR'), ('Practicar guitarra', 'D', 'SNS'),
    ('Entrega práctica de redes', 'B', 'INT'),
])
def test_analyze(title, rank, stat):
    result = analyze(title)
    assert (result['rank'], result['stat']) == (rank, stat), result


@pytest.mark.parametrize('title, stat', [
    ('Brunch with friends', 'SNS'),   # 'run' inside 'brunch' used to mean STR
    ('Decode the API docs', 'INT'),   # 'cod' inside 'decode'
    ('Create a budget', 'AGI'),       # 'eat' inside 'create' used to mean VIT
    ('Bake bread', 'INT'),            # 'read' inside 'bread' no longer counts; nothing else matches
])
def test_no_matches_inside_words(title, stat):
    assert analyze(title)['stat'] == stat


def test_never_s_and_defaults():
    assert analyze('Finish the whole entire massive thesis')['rank'] == 'A'
    assert analyze('Something unusual')  == {'rank': 'D', 'stat': 'INT', 'source': 'rules', 'why': 'default'}
    assert analyze('')['rank'] == 'D'


def test_rank_for_minutes_and_normalize():
    assert [rank_for_minutes(m) for m in (10, 15, 30, 60, 119, 120, 600, 2000)] == ['E', 'E', 'D', 'C', 'C', 'B', 'B', 'A']
    assert normalize('Correr 10km, ¡ya!') == ' correr 10 km ya '


@pytest.mark.parametrize('title, first', [
    ('Study for the networks exam', 'Gather notes and materials for Study for the networks exam'),
    ('Build the API for my app', 'Define what done looks like for Build the API for my app'),
    ('Write the lab report', 'Outline Write the lab report'),
    ('Job interview at Google', 'Research the audience and goal for Job interview at Google'),
    ('Train for the 10k race', 'Set a clear target for Train for the 10k race'),
    ('Declutter the garage', 'Gather supplies for Declutter the garage'),
    ('Renew my passport', 'Find the documents needed for Renew my passport'),
    ('Plan a surprise', 'Define what done looks like for Plan a surprise'),
])
def test_breakdown_templates(title, first):
    steps = breakdown(title)
    assert steps[0]['step'] == first and 5 <= len(steps) <= 6
    assert all(len(s['step']) <= 100 and s['rank'] in ('E', 'D') and s['priority'] in (2, 3, 4) for s in steps)
    assert len(breakdown('x' * 300)[0]['step']) <= 100


def test_architect_uses_rules_offline(monkeypatch):
    monkeypatch.delenv('GEMINI_API_KEY', raising=False)
    assert TheArchitect.analyze_quest('3 hours of deep work') == {
        'rank': 'B', 'stat': 'INT', 'source': 'rules', 'why': '180 min', 'xp': 300}
    assert TheArchitect.decompose_task('Study for finals')[0]['step'].startswith('Gather notes')


def test_auto_rank_message_says_offline(auth_client, csrf_token, monkeypatch):
    monkeypatch.delenv('GEMINI_API_KEY', raising=False)
    page = auth_client.post('/add_quest', data={'title': 'Run 10km', 'rank': 'Auto', 'csrf_token': csrf_token},
                            follow_redirects=True).data.decode()
    assert 'System Analysis: Rank C | Stat STR (offline rules' in page
