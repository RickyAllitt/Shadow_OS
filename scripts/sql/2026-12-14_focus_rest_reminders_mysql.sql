-- Shadow OS: Void rest reminders. TiDB / MariaDB syntax.
-- Only needed if the app's database user can't CREATE/ALTER; otherwise the app does this on startup.
ALTER TABLE test.player
    ADD COLUMN IF NOT EXISTS focus_rest_ends_at DATETIME NULL,
    ADD COLUMN IF NOT EXISTS focus_next_round INTEGER NULL,
    ADD COLUMN IF NOT EXISTS focus_nudges INTEGER DEFAULT 0;
