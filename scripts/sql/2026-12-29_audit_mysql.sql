-- Shadow OS: password changes sign other devices out, and indexes for the activity log. TiDB / MariaDB syntax.
-- Only needed if the app's database user can't ALTER or CREATE INDEX; otherwise the app does this on startup.
ALTER TABLE test.player ADD COLUMN IF NOT EXISTS session_version INTEGER DEFAULT 0;
CREATE INDEX IF NOT EXISTS ix_activity_player_kind_time ON test.activity_event (player_id, kind, occurred_at);
CREATE INDEX IF NOT EXISTS ix_activity_player_week ON test.activity_event (player_id, week_start);
