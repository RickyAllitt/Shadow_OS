-- Shadow OS: index player_id on every per-player table. TiDB syntax (IF NOT EXISTS).
-- Only needed if the app's database user can't CREATE INDEX; otherwise the app does this on startup.
-- Harmless if an index already exists (e.g. one MySQL created for a foreign key): this adds a second one.
CREATE INDEX IF NOT EXISTS ix_quest_player_id ON test.quest (player_id);
CREATE INDEX IF NOT EXISTS ix_inventory_player_id ON test.inventory (player_id);
CREATE INDEX IF NOT EXISTS ix_purchase_log_player_id ON test.purchase_log (player_id);
CREATE INDEX IF NOT EXISTS ix_daily_snapshot_player_id ON test.daily_snapshot (player_id);
CREATE INDEX IF NOT EXISTS ix_player_title_player_id ON test.player_title (player_id);
CREATE INDEX IF NOT EXISTS ix_shadow_player_id ON test.shadow (player_id);
CREATE INDEX IF NOT EXISTS ix_notification_player_id ON test.notification (player_id);
CREATE INDEX IF NOT EXISTS ix_push_subscription_player_id ON test.push_subscription (player_id);
CREATE INDEX IF NOT EXISTS ix_raid_contribution_player_id ON test.raid_contribution (player_id);
