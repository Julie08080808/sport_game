-- ============================================================
-- 景點升級條件：Lv2 改成完成 3 個任務（2026-12-02）
--
-- 原本：Lv2 要累計完成 10 個該景點的任務 + 30 金幣；Lv3 20 個 + 60 金幣。
-- 改成：Lv2 要 3 個任務（金幣一樣 30）。Lv3 不動。
-- 範圍：農場(1)、池塘(2)、森林(3)。活動中心、商店沒有等級設定，不受影響。
--
-- 已經升過級的玩家不受影響；任務數是累計的，已經做過 3 個以上的人會馬上可以升 Lv2。
-- 可以重複執行。
-- 執行：docker compose exec -T db psql -U postgres -d sport -v ON_ERROR_STOP=1 < sport_game/recipe-app/schema_scene_lv2_three_tasks.sql
-- 改回來：把下面的 3 改成 10 再跑一次。
-- ============================================================

BEGIN;

UPDATE scene_level_definitions
SET required_total_tasks = 3
WHERE scene_id IN (1, 2, 3)
  AND scene_level = 2;

SELECT s.scene_name AS 景點, d.scene_level AS 等級,
       d.required_total_tasks AS 要完成任務數, d.unlock_cost AS 金幣
FROM scene_level_definitions d JOIN scenes s USING(scene_id)
ORDER BY d.scene_id, d.scene_level;

COMMIT;
