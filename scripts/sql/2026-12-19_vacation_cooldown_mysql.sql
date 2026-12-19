-- Shadow OS: when the last vacation ended (the next one is 30 days later). TiDB / MariaDB syntax.
-- Only needed if the app's database user can't CREATE/ALTER; otherwise the app does this on startup.
ALTER TABLE test.player ADD COLUMN IF NOT EXISTS last_vacation_end DATETIME NULL;
