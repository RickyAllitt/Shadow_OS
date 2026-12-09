-- Shadow OS: Hardcore runs with a chosen length. TiDB / MariaDB syntax.
-- Only needed if the app's database user can't CREATE/ALTER; otherwise the app does this on startup.
ALTER TABLE test.player
    ADD COLUMN IF NOT EXISTS hardcore_until DATETIME NULL,
    ADD COLUMN IF NOT EXISTS hardcore_days INTEGER NULL,
    ADD COLUMN IF NOT EXISTS hardcore_runs INTEGER DEFAULT 0,
    ADD COLUMN IF NOT EXISTS hardcore_best INTEGER DEFAULT 0;
