-- ============================================================
-- 比魯首次歡迎（2026-11-23）
--
-- users.assistant_welcomed_at：比魯第一次跟這個人打招呼的時間。
--   NULL = 還沒歡迎過，下次打開比魯時講歡迎詞
--
-- 第一次執行時，把「當下已經存在的所有帳號」都填上現在的時間：
-- 歡迎詞只給之後新註冊的人，已經在用的帳號不要突然被歡迎一次。
-- 可以重複執行（欄位已存在就什麼都不做）。
-- 執行方式（範例）：psql -U postgres -d sport -f schema_assistant_welcome.sql
-- ============================================================

BEGIN;

DO $$
DECLARE
    marked INTEGER;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_name = 'users' AND table_schema = current_schema()
                     AND column_name = 'assistant_welcomed_at') THEN
        ALTER TABLE users ADD COLUMN assistant_welcomed_at TIMESTAMP;
        UPDATE users SET assistant_welcomed_at = now();
        GET DIAGNOSTICS marked = ROW_COUNT;
        RAISE NOTICE '[W1] 已新增 assistant_welcomed_at，現有 % 個帳號標成已歡迎', marked;
    ELSE
        RAISE NOTICE '[W1] assistant_welcomed_at 已存在，不動';
    END IF;
END $$;

COMMIT;
