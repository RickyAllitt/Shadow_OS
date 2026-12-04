-- Shadow OS: long-term Goals tab. Only needed if the app's database user can't CREATE tables;
-- otherwise the app creates this table on startup.
CREATE TABLE IF NOT EXISTS test.goal (id INTEGER NOT NULL AUTO_INCREMENT, player_id INTEGER NOT NULL, title VARCHAR(100) NOT NULL, description TEXT, area VARCHAR(3), target_value FLOAT, current_value FLOAT, unit VARCHAR(20), progress INTEGER, deadline DATE, status VARCHAR(12) NOT NULL, created_at DATETIME, achieved_at DATETIME, PRIMARY KEY (id), INDEX ix_goal_player_id (player_id), FOREIGN KEY (player_id) REFERENCES test.player (id));
