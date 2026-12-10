from app.models import Player, Quest, RewardItem
from app.extensions import db


def test_complete_quest(auth_client, app, csrf_token):
    """Test completing a quest gives XP."""
    with app.app_context():
        # Setup quest
        auth_user = Player.query.filter_by(name="AuthUser").first()
        quest = Quest(title="Task", rank="E", player=auth_user)
        db.session.add(quest)
        db.session.commit()
        quest_id = quest.id
    
    # Action
    response = auth_client.post(f'/complete/{quest_id}', data={'csrf_token': csrf_token}, follow_redirects=True)
    assert response.status_code == 200
    
    # Assert
    with app.app_context():
        player = Player.query.filter_by(name="AuthUser").first()
        assert player.xp == 40  # E-rank = 40 XP (1 INT bonus rounds away)
        
        quest = db.session.get(Quest, quest_id)
        assert quest.is_completed

def test_buy_item_success(client, app, csrf_token):
    """Test buying an item with enough gold."""
    with app.app_context():
        user = Player(name="RichBuyer", gold=200, setup_complete=True)
        user.set_password("pass")
        db.session.add(user)
        # Stock = 1 (Finite)
        item = RewardItem(name="Potion", cost=50, stock=1)
        db.session.add(item)
        db.session.commit()
        item_id = item.id
        
    client.post('/login', data={'username': 'RichBuyer', 'password': 'pass', 'csrf_token': csrf_token})
        
    response = client.post(f'/buy/{item_id}', data={'csrf_token': csrf_token}, follow_redirects=True)
    assert response.status_code == 200
    assert b"Purchased Potion" in response.data
    
    with app.app_context():
        user = Player.query.filter_by(name="RichBuyer").first()
        assert user.gold == 150
        item = db.session.get(RewardItem, item_id)
        assert item.stock == 0


def test_abandon_page_load(auth_client, app):
    """Test accessing the abandon page."""
    with app.app_context():
        # Setup
        user = Player.query.filter_by(name="AuthUser").first()
        quest = Quest(title="To Abandon", rank="E", player=user)
        db.session.add(quest)
        db.session.commit()
        quest_id = quest.id
        
    response = auth_client.get(f'/delete_quest/{quest_id}')
    assert response.status_code == 200
    assert b"ABANDON QUEST" in response.data
