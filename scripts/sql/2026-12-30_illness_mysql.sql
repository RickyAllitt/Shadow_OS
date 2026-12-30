-- Shadow OS: being ill (protected days and the XP boost). TiDB / MariaDB syntax.
-- Only needed if the app's database user can't CREATE/ALTER; otherwise the app does this on startup.
ALTER TABLE test.player
    ADD COLUMN IF NOT EXISTS ill_since DATE NULL,
    ADD COLUMN IF NOT EXISTS ill_until DATE NULL,
    ADD COLUMN IF NOT EXISTS ill_boost_since DATE NULL;
