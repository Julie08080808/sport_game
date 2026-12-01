-- ============================================================
-- 景點先停用 Lv3（2026-12-02）
--
-- 原因：農場、池塘、森林目前只有一階、二階的圖，升到 Lv3 畫面不會變，玩家會以為白花金幣。
--
-- 做法：scene_level_definitions 加 is_active 欄位，Lv3 設成 FALSE。
--   後端（models/game_model.py）只看 is_active 的等級：
--   - Lv2 的玩家會顯示「已經是最高等級」，不能再升
--   - 已經升到 Lv3 的玩家（例如測試帳號）保持 Lv3，不扣也不退金幣，購買紀錄都留著
-- 不直接刪 Lv3：已經有人買過，scene_level_purchases 的外鍵不讓刪。
--
-- 之後有三階圖要重新打開：
--   UPDATE scene_level_definitions SET is_active = TRUE WHERE scene_level = 3;
-- （Unity 的 Farm/Pond/Forest_Data 也要加一筆 Unlock Level 3 的圖）
--
-- 要在重建後端之前跑（新的後端會讀 is_active，欄位不存在會出錯）；舊後端不受影響。可以重複執行。
-- 執行：docker compose exec -T db psql -U postgres -d sport -v ON_ERROR_STOP=1 < sport_game/recipe-app/schema_scene_disable_lv3.sql
-- ============================================================

BEGIN;

ALTER TABLE scene_level_definitions
    ADD COLUMN IF NOT EXISTS is_active BOOLEAN NOT NULL DEFAULT TRUE;

UPDATE scene_level_definitions
SET is_active = FALSE
WHERE scene_level >= 3;

SELECT s.scene_name AS 景點, d.scene_level AS 等級,
       d.required_total_tasks AS 要完成任務數, d.unlock_cost AS 金幣, d.is_active AS 啟用
FROM scene_level_definitions d JOIN scenes s USING(scene_id)
ORDER BY d.scene_id, d.scene_level;

COMMIT;
