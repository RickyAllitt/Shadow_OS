-- Shadow OS: Assassinate replaces Vanish as the Assassin skill. TiDB / MariaDB syntax.
-- Only needed if the app's database user can't CREATE/ALTER; otherwise the app does this on startup.
ALTER TABLE test.quest
    ADD COLUMN IF NOT EXISTS created_at DATETIME NULL;
ALTER TABLE test.player
    ADD COLUMN IF NOT EXISTS skill_target_id INTEGER NULL,
    ADD COLUMN IF NOT EXISTS skill_target_until DATETIME NULL;
