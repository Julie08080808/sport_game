-- ============================================================
-- 景點外觀階段（2026-12-08）
--
-- 問題：scene_appearance_stages 是空的，App 在「換外觀」選回一階時，
--       後端找不到 Lv1 的外觀，回「尚未設定此景點外觀資產」，畫面停在二階回不去。
--
-- 這裡補上每個景點每一階的外觀資料。圖片本身在 Unity（Assets/Data/*_Data.asset 的 Stages），
-- 後端只需要知道「這個景點有哪幾階外觀」；image_key 只是對照用的檔名。
--
--   農場、池塘、森林：Lv1、Lv2（Lv3 還沒有圖，也停用了，見 schema_scene_disable_lv3.sql）
--   活動中心、商店：只有 Lv1
--
-- 之後有三階圖：在下面加 Lv3 那幾行再跑一次。
-- 可以重複執行（已經有的不會重複新增）。
-- 執行：docker compose exec -T db psql -U postgres -d sport -v ON_ERROR_STOP=1 < sport_game/recipe-app/schema_scene_appearance_stages.sql
-- ============================================================

BEGIN;

INSERT INTO scene_appearance_stages
    (scene_id, appearance_name, required_level, description, image_key, sort_order, is_default, is_active)
SELECT v.scene_id, v.appearance_name, v.required_level, v.description, v.image_key, v.sort_order, v.is_default, TRUE
FROM (VALUES
    (1, '農場一階',     1, '一開始的農場', '一階_土地.png',     1, TRUE),
    (1, '農場二階',     2, '升到 Lv2 的農場', '二階土地.png',   2, FALSE),
    (2, '池塘一階',     1, '一開始的池塘', '一階_池塘.png',     1, TRUE),
    (2, '池塘二階',     2, '升到 Lv2 的池塘', '二階_池塘.png',  2, FALSE),
    (3, '森林一階',     1, '一開始的森林', '一階_森林.png',     1, TRUE),
    (3, '森林二階',     2, '升到 Lv2 的森林', '二階森林.png',   2, FALSE),
    (4, '活動中心一階', 1, '活動中心',     '一階_活動中心.png', 1, TRUE),
    (5, '商店一階',     1, '商店',         '一階_商店.png',     1, TRUE)
) AS v(scene_id, appearance_name, required_level, description, image_key, sort_order, is_default)
WHERE EXISTS (SELECT 1 FROM scenes s WHERE s.scene_id = v.scene_id)
  AND NOT EXISTS (SELECT 1 FROM scene_appearance_stages a
                  WHERE a.scene_id = v.scene_id AND a.required_level = v.required_level)
ON CONFLICT (scene_id, appearance_name) DO NOTHING;

SELECT s.scene_name AS 景點, a.required_level AS 等級, a.appearance_name AS 外觀, a.image_key AS 圖, a.is_active AS 啟用
FROM scene_appearance_stages a JOIN scenes s USING(scene_id)
ORDER BY a.scene_id, a.required_level;

COMMIT;
