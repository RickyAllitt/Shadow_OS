-- Shadow OS: daily rank reviews + shared Gemini request budget. TiDB / MariaDB syntax.
-- Only needed if the app's database user can't CREATE/ALTER; otherwise the app does this on startup.
ALTER TABLE test.quest ADD COLUMN IF NOT EXISTS rank_reviewed BOOL DEFAULT FALSE;
CREATE TABLE IF NOT EXISTS test.api_usage (bucket VARCHAR(40) NOT NULL, uses INTEGER NOT NULL, PRIMARY KEY (bucket));
UPDATE test.quest SET `rank` = 'B', rank_reviewed = FALSE WHERE is_daily = TRUE AND `rank` IN ('A', 'S');
