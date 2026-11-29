"""
阿明（長輩陪伴 AI 助手）要用的資料查詢 + 呼叫 Cloudflare Worker。

對應規格：AI助手後端說明.pdf（2026/11/07，規則版本 1104-k）、
assistant_queries.sql、recipe_filter.sql。

這一版的前提：
1. 食材過敏原補標沒做，所以有登記過敏原的長輩直接不給食譜候選，
   不跑 get_recipe_candidates()。
2. 服藥(is_on_medication)、素食(diet_type) 來自 user_profiles，
   軟質食物(need_soft) 由健康狀況「牙口不好」推導
   （schema_assistant_profile_gaps.sql，2026-11-16 補上；之前是寫死 False/'None'/False）。
"""
import logging
import os
import re
from datetime import date

import httpx
from psycopg2.extras import RealDictCursor

from config.database import get_db_conn

log = logging.getLogger(__name__)

WORKER_URL = os.getenv(
    "WORKER_URL", "https://elder-assistant.lm-foodcam-ai.workers.dev/"
)
WORKER_APP_SECRET = os.getenv("WORKER_APP_SECRET")
WORKER_TIMEOUT_SECONDS = float(os.getenv("WORKER_TIMEOUT_SECONDS", "10"))
WORKER_MODEL = "mini"

# 逾時或呼叫失敗固定回這句，不重試——長輩等不了第二輪。
FALLBACK_REPLY = "我這邊有點慢，等一下再跟我說好嗎"

DIET_LABELS = {"None": "一般", "Vegan": "全素"}
MOBILITY_LABELS = {"normal": "方便", "no_standing": "不能久站", "no_legs": "腳不方便動"}

MAX_GAMES = 3
MAX_RECIPES = 3

_PROFILE_SQL = """
    SELECT
      coalesce(p.name, u.username)                                   AS "displayName",
      coalesce(a.allergens, '')                                      AS allergies,
      coalesce(h.conditions, '')                                     AS "chronicConditions",
      coalesce(h.condition_ids, ARRAY[]::int[])                      AS condition_ids,
      coalesce(p.is_on_medication, false)                            AS is_on_medication,
      coalesce(p.diet_type, 'None')                                  AS diet_type,
      coalesce(h.need_soft, false)                                   AS need_soft,
      CASE WHEN acc.user_id IS NULL THEN 'normal'
           WHEN NOT acc.allow_leg_exercise THEN 'no_legs'
           WHEN NOT acc.allow_standing_exercise THEN 'no_standing'
           ELSE 'normal' END                                         AS mobility_level
    FROM users u
    LEFT JOIN user_profiles p ON p.user_id = u.user_id
    LEFT JOIN user_accessibility_profiles acc ON acc.user_id = u.user_id
    LEFT JOIN LATERAL (
      SELECT string_agg(allergen_name, '、' ORDER BY allergen_name) AS allergens
      FROM user_allergies
      WHERE user_id = u.user_id AND allergen_type = 'food'
    ) a ON true
    LEFT JOIN LATERAL (
      SELECT string_agg(hc.condition_name, '、' ORDER BY hc.condition_id) AS conditions,
             array_agg(hc.condition_id ORDER BY hc.condition_id)          AS condition_ids,
             bool_or(hc.condition_key = 'poor_dental_status')             AS need_soft
      FROM user_health_conditions uhc
      JOIN health_conditions hc ON hc.condition_id = uhc.condition_id
      WHERE uhc.user_id = u.user_id
    ) h ON true
    WHERE u.user_id = %s;
"""

_SUMMARY_SQL = """
    SELECT concat_ws('；',
      CASE WHEN coalesce(st.steps, 0) > 0 THEN '今天步數 ' || st.steps || ' 步' END,
      CASE WHEN ex.secs >= 60    THEN '活動 ' || (ex.secs / 60) || ' 分鐘' END,
      CASE WHEN tk.done IS NOT NULL THEN '完成了' || tk.done || '任務' END,
      CASE WHEN q.played > 0     THEN '玩了問答遊戲' END
    ) AS summary
    FROM (SELECT %s::int AS uid) base
    LEFT JOIN step_logs st
           ON st.user_id = base.uid AND st.step_date = current_date
    LEFT JOIN LATERAL (
      SELECT coalesce(sum(accepted_seconds), 0) AS secs
      FROM exercise_sessions
      WHERE user_id = base.uid
        AND status = 'completed'
        AND ended_at::date = current_date
    ) ex ON true
    LEFT JOIN LATERAL (
      -- 2026-11-29：今天做完的任務全部算（每日任務、NPC 給的都算），跟「活動紀錄」那一頁一致。
      -- 原本只算 daily_tasks，NPC 任務（清出椰子小路、搬地瓜…）都漏掉。
      -- 照完成的先後排；同一個任務做兩次就出現兩次（比魯會講「完成了 6 個任務」）。
      SELECT string_agg(t.task_name, '、' ORDER BY COALESCE(p.rewarded_at, p.completed_at)) AS done
      FROM user_task_progress p
      JOIN tasks t ON t.task_id = p.task_id
      WHERE p.user_id = base.uid
        AND p.status IN ('completed', 'claimable', 'rewarded')
        AND COALESCE(p.rewarded_at, p.completed_at)::date = current_date
    ) tk ON true
    LEFT JOIN LATERAL (
      SELECT count(*) AS played
      FROM user_question_logs
      WHERE user_id = base.uid AND answered_at::date = current_date
    ) q ON true;
"""

# games 只給還沒完成的，限制在 SQL 裡用 LIMIT 做（而不是事後字串裁切），
# 這樣排序（slot_no）跟數量限制一致。
_GAMES_SQL = """
    SELECT string_agg(task_name, '、') AS games
    FROM (
        SELECT t.task_name
        FROM daily_tasks dt
        JOIN tasks t ON t.task_id = dt.task_id
        LEFT JOIN user_accessibility_profiles acc ON acc.user_id = dt.user_id
        WHERE dt.user_id = %(user_id)s
          AND dt.task_date = current_date
          -- 跟 NPC 派任務同一套行動規則（npc_model.task_fits_mobility）：
          -- 不能久站不推要站的，腳不方便動也不推要動腳的
          AND NOT (acc.allow_standing_exercise = FALSE AND t.requires_standing)
          AND NOT (acc.allow_leg_exercise = FALSE AND t.requires_leg_movement)
          AND NOT EXISTS (
            SELECT 1 FROM user_task_progress p
            WHERE p.daily_task_id = dt.daily_task_id
              AND p.status IN ('completed', 'claimable', 'rewarded')
          )
        ORDER BY dt.slot_no
        LIMIT %(max_games)s
    ) x;
"""

# 對應 recipe_filter.sql 的五層篩選；:allergies 在呼叫這支之前就已經保證是空陣列
# （有過敏原的長輩，上層根本不會呼叫這個函式），NOT EXISTS 那段留著當防線。
_RECIPE_FILTER_SQL = """
    SELECT r.id, r.title,
      -- 2026-11-29：這道菜屬不屬於長輩問的那一類（第一個符合的類別）。沒問到時三個參數都是 NULL，一律 false。
      (   (%(k1_title)s::text IS NOT NULL AND r.title ~ %(k1_title)s::text)
       OR (%(k1_ingr)s::text IS NOT NULL AND EXISTS (
             SELECT 1 FROM recipe_ingredients ri JOIN ingredients i ON i.id = ri.ingredient_id
             WHERE ri.recipe_id = r.id AND i."name" ~ %(k1_ingr)s::text))
       OR (%(k1_cat)s::text IS NOT NULL AND EXISTS (
             SELECT 1 FROM categories c WHERE c.id = r.category_id AND c."name" = %(k1_cat)s::text))
      ) AS asked_hit,
      -- 屬不屬於長輩這句話提到的任何一類（「香菇雞湯」同時提到雞和香菇）
      (   (%(any_title)s::text IS NOT NULL AND r.title ~ %(any_title)s::text)
       OR (%(any_ingr)s::text IS NOT NULL AND EXISTS (
             SELECT 1 FROM recipe_ingredients ri JOIN ingredients i ON i.id = ri.ingredient_id
             WHERE ri.recipe_id = r.id AND i."name" ~ %(any_ingr)s::text))
       OR EXISTS (
             SELECT 1 FROM categories c WHERE c.id = r.category_id AND c."name" = ANY(%(any_cat)s::text[]))
      ) AS asked_any
    FROM recipes r
    WHERE
      -- 「水果」分類是單一水果（蘋果、木瓜…），不是菜；規格要的是菜名。
      -- 水果都有當季標記，不排除的話會被當季排序擠到最前面。
      NOT EXISTS (
        SELECT 1 FROM categories c WHERE c.id = r.category_id AND c."name" = '水果'
      )
      AND NOT EXISTS (
        SELECT 1
        FROM recipe_ingredients ri
        JOIN ingredients i ON i.id = ri.ingredient_id
        WHERE ri.recipe_id = r.id
          AND (
            EXISTS (
              SELECT 1
              FROM unnest(string_to_array(coalesce(i.allergen_group, ''), '、')) AS g
              WHERE btrim(g) <> '' AND btrim(g) = ANY(%(allergies)s)
            )
            OR EXISTS (
              SELECT 1
              FROM unnest(%(allergies)s::text[]) AS a
              WHERE i."name" LIKE '%%' || a || '%%'
            )
          )
      )
      AND (
        %(diet_type)s IS DISTINCT FROM 'Vegan'
        OR EXISTS (
          SELECT 1 FROM recipe_tags rt JOIN tags t ON t.id = rt.tag_id
          WHERE rt.recipe_id = r.id AND t."name" = '全素'
        )
      )
      AND NOT EXISTS (
        SELECT 1
        FROM recipe_health_evaluations he
        WHERE he.recipe_id = r.id
          AND he.suitability = '不適合'
          AND (
            -- 優先用 condition_id 比對（病名兩邊寫法不一致，例如「冠狀動脈 / 心血管疾病」vs「心血管疾病」）
            he.condition_id = ANY(%(condition_ids)s::int[])
            OR (he.condition_id IS NULL AND EXISTS (
              SELECT 1 FROM unnest(%(conditions)s::text[]) AS c
              WHERE he.disease_name LIKE '%%' || c || '%%'
            ))
          )
      )
      AND (
        %(need_soft)s IS NOT TRUE
        OR EXISTS (
          SELECT 1 FROM recipe_tags rt JOIN tags t ON t.id = rt.tag_id
          WHERE rt.recipe_id = r.id AND t."name" = '軟質食物'
        )
      )
      AND (
        %(month)s IS NULL
        OR NOT EXISTS (SELECT 1 FROM recipe_seasons rs WHERE rs.recipe_id = r.id)
        OR EXISTS (
          SELECT 1
          FROM recipe_seasons rs JOIN seasons s ON s.id = rs.season_id
          WHERE rs.recipe_id = r.id
            AND (
              s."name" = '全年'
              OR (s."name" = '春' AND %(month)s IN (3,4,5))
              OR (s."name" = '夏' AND %(month)s IN (6,7,8))
              OR (s."name" = '秋' AND %(month)s IN (9,10,11))
              OR (s."name" = '冬' AND %(month)s IN (12,1,2))
            )
        )
      )
    ORDER BY
      asked_hit DESC,
      asked_any DESC,
      (SELECT count(*)
         FROM recipe_health_evaluations he
        WHERE he.recipe_id = r.id
          AND he.suitability = '適合'
          AND (he.condition_id = ANY(%(condition_ids)s::int[])
               OR (he.condition_id IS NULL AND EXISTS (
                     SELECT 1 FROM unnest(%(conditions)s::text[]) c
                     WHERE he.disease_name LIKE '%%' || c || '%%')))
      ) DESC,
      -- 菜名用到埔里特產的排前面（茭白筍、香菇、百香果、紅甘蔗）。
      -- 比魯回答「埔里有什麼食材」時是看菜名挑的，候選三道裡要有這幾道才報得出來；
      -- 原本最後是 random()，大約一半的機會三道都對不上。
      -- 只改排序、不改篩選：過敏原、素食、慢性病、軟質、季節的排除都照舊。
      (r.title ~ '(茭白筍|筊白筍|美人腿|香菇|百香果|紅甘蔗)') DESC,
      (EXISTS (SELECT 1
                 FROM recipe_seasons rs JOIN seasons s ON s.id = rs.season_id
                WHERE rs.recipe_id = r.id AND s."name" <> '全年')
      ) DESC,
      (%(need_soft)s IS TRUE AND EXISTS (SELECT 1
                 FROM recipe_tags rt JOIN tags t ON t.id = rt.tag_id
                WHERE rt.recipe_id = r.id AND t."name" = '軟質食物')
      ) DESC,
      random()
    LIMIT %(limit)s;
"""


def _split_pipe(value: str):
    """assistant_queries.sql 用頓號(、)分隔多值欄位，這裡還原成陣列。"""
    if not value:
        return []
    return [v.strip() for v in value.split("、") if v.strip()]


def get_profile(user_id: int) -> dict:
    conn = get_db_conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(_PROFILE_SQL, (user_id,))
            row = cur.fetchone()
    finally:
        conn.close()

    if not row:
        return {"displayName": "", "allergies": "", "chronicConditions": "",
                "condition_ids": [], "is_on_medication": False,
                "diet_type": "None", "need_soft": False, "mobility_level": "normal"}
    return dict(row)


def get_summary(user_id: int) -> str:
    conn = get_db_conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(_SUMMARY_SQL, (user_id,))
            row = cur.fetchone()
    finally:
        conn.close()
    return (row["summary"] if row else None) or ""


def get_games(user_id: int) -> str:
    conn = get_db_conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(_GAMES_SQL, {"user_id": user_id, "max_games": MAX_GAMES})
            row = cur.fetchone()
    finally:
        conn.close()
    return (row["games"] if row else None) or ""


# 2026-11-25：比魯開場講「今天是你加入的第幾天」。註冊那天算第 1 天。
_JOIN_DAYS_SQL = """
    SELECT (current_date - created_at::date) + 1 AS join_days
    FROM users WHERE user_id = %s;
"""


def get_join_days(user_id: int) -> int:
    """查不到或算不出來就回 0，比魯收到 0 就不講天數。"""
    conn = get_db_conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(_JOIN_DAYS_SQL, (user_id,))
            row = cur.fetchone()
    finally:
        conn.close()
    if not row or row["join_days"] is None:
        return 0
    return max(int(row["join_days"]), 1)


# 2026-11-23：比魯首次歡迎。欄位由 schema_assistant_welcome.sql 建立。
_WELCOMED_SQL = """
    SELECT assistant_welcomed_at IS NOT NULL AS welcomed
    FROM users WHERE user_id = %s;
"""

_MARK_WELCOMED_SQL = """
    UPDATE users SET assistant_welcomed_at = now()
    WHERE user_id = %s AND assistant_welcomed_at IS NULL;
"""


def needs_welcome(user_id: int) -> bool:
    """這個人還沒被比魯歡迎過。查不到帳號就當作不用歡迎。"""
    conn = get_db_conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(_WELCOMED_SQL, (user_id,))
            row = cur.fetchone()
    finally:
        conn.close()
    return bool(row) and not row["welcomed"]


def mark_welcomed(user_id: int) -> None:
    conn = get_db_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(_MARK_WELCOMED_SQL, (user_id,))
        conn.commit()
    finally:
        conn.close()


# 2026-11-29：長輩問哪一類菜，候選食譜就先挑那一類。
# 取代 2026-11-25「問哪種食材就先挑哪種」（那份沒有上線）。
#
# 每一列：(類別, 長輩的話裡要有的字, 菜名比對, 食材名稱比對, 食譜頁分類)
#   第 2 欄：Python 正規表示式，比對長輩這句話
#   第 3、4 欄：PostgreSQL 正規表示式（~），比對 recipes.title、ingredients.name；None = 不比
#   第 5 欄：categories.name；None = 不比
# 由上往下找，第一個符合的就是 askedKind。
# 前 11 列的類別名稱和順序要跟比魯（Worker safety.ts 的 RECIPE_KINDS）一樣——
# 比魯只在 askedKind 跟它自己判斷的一樣時才相信 askedRecipes。
# 後面的埔里特產比魯沒有列（它用自己的在地食材回答），這裡只用來排序。
_ASKED_KINDS = [
    ("豬肉", r"豬|排骨|五花|里肌|梅花肉|滷肉",
     "豬|排骨|五花|里肌|梅花|蹄膀|肉燥|滷肉", "豬(?!油)|排骨|五花|里肌|梅花|蹄膀|絞肉", None),
    ("牛肉", r"牛肉|牛排|牛腩|牛腱|牛筋|牛小排|牛雜",
     "牛(肉|排|腩|腱|筋|小排|雜)", "牛(肉|排|腩|腱|筋|小排|雜)", None),
    ("雞肉", r"雞(?!蛋|精|粉)", "雞(?!蛋|精|粉)", "雞(?!蛋|精|粉|高湯)", None),
    ("鴨肉", r"鴨(?!蛋)", "鴨(?!蛋)", "鴨(?!蛋)", None),
    ("羊肉", r"羊肉|羊排|羊腩", "羊(?!奶|乳)", "羊(肉|排|腩)", None),
    ("魚", r"(?<!鯛)魚(?!露|燒)|鮭魚|虱目",
     "魚(?!露|燒)|鮭|鱸|虱目|鯖|鱈", "魚(?!露)|鮭|鱸|虱目|鯖|鱈", None),
    ("海鮮", r"海鮮|蝦|蟹|蛤|蜊|蚵|花枝|透抽|魷魚|小卷|干貝",
     "蝦|蟹|蛤|蜊|蚵|花枝|透抽|魷|小卷|干貝|海鮮", "蝦|蟹|蛤|蜊|蚵|花枝|透抽|魷|小卷|干貝", None),
    ("蛋", r"蛋(?!糕|塔|捲|黃酥)", "蛋(?!糕|塔|捲)", "蛋", None),
    ("甜點", r"甜點|點心|甜的|甜食|甜湯|下午茶|蛋糕|布丁|糕點", None, None, "點心"),
    ("早餐", r"早餐|早點", None, None, "早餐"),
    # 埔里、南投特產（只用來排序）
    ("茭白筍", r"茭白筍|筊白筍|美人腿", "茭白筍|筊白筍|美人腿", "茭白筍|筊白筍|美人腿", None),
    ("百香果", r"百香果", "百香果", "百香果", None),
    ("香菇", r"香菇", "香菇", "香菇", None),
    ("紅甘蔗", r"紅甘蔗", "紅甘蔗", "紅甘蔗", None),
    ("茶", r"茶葉|烏龍茶|紅茶|凍頂|高山茶", "烏龍茶|紅茶|凍頂|茶葉", "烏龍茶|紅茶|凍頂|茶葉", None),
    ("梅子", r"梅子|青梅", "梅子|青梅|梅汁", "梅子|青梅|梅汁", None),
    ("香蕉", r"香蕉", "香蕉", "香蕉", None),
    ("葡萄", r"葡萄", "葡萄", "葡萄", None),
    ("竹筍", r"竹筍|麻竹筍|桂竹筍|冬筍|綠竹筍", "竹筍|冬筍", "竹筍|冬筍", None),
    ("草莓", r"草莓", "草莓", "草莓", None),
    ("龍眼", r"龍眼", "龍眼", "龍眼", None),
    ("山藥", r"山藥", "山藥", "山藥", None),
    # 湯放最後：「茭白筍湯的食譜」要先算茭白筍
    ("湯", r"(?<![雞魚])湯(?!圓|匙)", "湯(?!圓)", None, None),
]


def asked_recipe_kinds(message: str) -> list:
    """長輩這句話問到的類別，照 _ASKED_KINDS 的順序。沒問到回空串列。"""
    message = message or ""
    return [k for k in _ASKED_KINDS if re.search(k[1], message)]


def _any_of(patterns) -> str | None:
    """把幾個 PostgreSQL 正規表示式接成「任何一個」。全部是 None 就回 None。"""
    pats = [p for p in patterns if p]
    return "|".join("(" + p + ")" for p in pats) if pats else None


def get_recipe_candidates(profile: dict, message: str = "") -> tuple:
    """
    篩選後的候選菜名，頓號分隔，最多三道。
    回傳 (候選菜名, askedKind, askedRecipes)：
      askedKind    長輩這句話問到的類別（第一個符合的），沒問到是 ""
      askedRecipes 候選裡屬於那一類的菜名，頓號分隔；沒有是 ""

    硬性規則（見 recipe_filter.sql 開頭）：呼叫端要先確認
    profile["allergies"] 是空字串才能呼叫這支；這裡仍把 allergies
    當參數傳入當防線，但正常情況下應該永遠是空陣列。
    """
    today = date.today()
    kinds = asked_recipe_kinds(message)
    first = kinds[0] if kinds else (None, None, None, None, None)
    params = {
        "allergies": _split_pipe(profile.get("allergies", "")),
        "diet_type": profile.get("diet_type") or "None",
        "conditions": _split_pipe(profile.get("chronicConditions", "")),
        "condition_ids": list(profile.get("condition_ids") or []),
        "need_soft": bool(profile.get("need_soft")),
        "month": today.month,
        "limit": MAX_RECIPES,
        # 2026-11-29
        "k1_title": first[2],
        "k1_ingr": first[3],
        "k1_cat": first[4],
        "any_title": _any_of(k[2] for k in kinds),
        "any_ingr": _any_of(k[3] for k in kinds),
        "any_cat": [k[4] for k in kinds if k[4]],
    }

    conn = get_db_conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(_RECIPE_FILTER_SQL, params)
            rows = cur.fetchall()
    finally:
        conn.close()

    titles = "、".join(r["title"] for r in rows)
    if not kinds:
        return titles, "", ""
    return titles, first[0], "、".join(r["title"] for r in rows if r["asked_hit"])


def call_worker(payload: dict) -> dict:
    """POST 到阿明的 Cloudflare Worker。逾時或失敗不重試，回固定話。"""
    if not WORKER_APP_SECRET:
        log.error("WORKER_APP_SECRET 未設定，無法呼叫阿明（請在 .env 補上）")
        return {"reply": FALLBACK_REPLY, "factId": "", "safetyLevel": "none"}

    try:
        resp = httpx.post(
            WORKER_URL,
            json=payload,
            headers={
                "Content-Type": "application/json",
                "X-App-Secret": WORKER_APP_SECRET,
            },
            timeout=WORKER_TIMEOUT_SECONDS,
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception:
        log.exception("呼叫阿明 Worker 失敗")
        return {"reply": FALLBACK_REPLY, "factId": "", "safetyLevel": "none"}

    # reply 一個字都不能改，原樣轉給 App。
    return {
        "reply": data.get("reply", FALLBACK_REPLY),
        "factId": data.get("factId", ""),
        "safetyLevel": data.get("safetyLevel", "none"),
    }


def build_chat_reply(user_id: int, req: dict) -> dict:
    """
    組裝規格裡的五步驟（第 1 步 user_id 由呼叫端的 session 保證）：
    2. 查詢 profile/summary/recipes/games
    3. 組 JSON 送 Worker
    4. 把 reply 原樣轉給 App（第 5 步的逾時/失敗已經包在 call_worker 裡）
    """
    profile = get_profile(user_id)
    summary = get_summary(user_id)
    games = get_games(user_id)

    # 2026-11-23：第一次打開比魯（開場，沒有 userMessage）就請 Worker 講歡迎詞。
    is_opening = not (req.get("userMessage") or "").strip()
    first_time = is_opening and needs_welcome(user_id)

    # 硬性規則：有登記過敏原就不給食譜候選（見 recipe_filter.sql 開頭）。
    asked_kind, asked_recipes = "", ""
    if profile["allergies"]:
        recipes = ""
    else:
        recipes, asked_kind, asked_recipes = get_recipe_candidates(
            profile, req.get("userMessage", ""))

    payload = {
        "topic": req.get("topic") or "閒聊",
        "userMessage": req.get("userMessage", ""),
        "model": WORKER_MODEL,
        "summary": summary,
        "recipes": recipes,
        "askedKind": asked_kind,
        "askedRecipes": asked_recipes,
        "games": games,
        "profile": {
            "displayName": profile["displayName"],
            "allergies": profile["allergies"],
            "chronicConditions": profile["chronicConditions"],
            "isOnMedication": bool(profile.get("is_on_medication")),
            # 2026-11-20 新增，給阿明參考（Worker 要另外讀這兩個欄位才會用到；沒讀也不影響）：
            # dietType：一般 / 全素；mobility：方便 / 不能久站 / 腳不方便動
            "dietType": DIET_LABELS.get(profile.get("diet_type"), "一般"),
            "mobility": MOBILITY_LABELS.get(profile.get("mobility_level"), "方便"),
        },
        "lastUserMessage": req.get("lastUserMessage", ""),
        "lastReply": req.get("lastReply", ""),
        "history": req.get("history", []),
        "wantFact": req.get("wantFact", False),
        "toldFacts": req.get("toldFacts", ""),
        "lastFactId": req.get("lastFactId", ""),
        "firstTime": first_time,
        "joinDays": get_join_days(user_id),
    }

    result = call_worker(payload)

    # 歡迎詞真的送到長輩手上才記下來。
    # Worker 失敗回固定話的話不記，下次打開再歡迎一次。
    if first_time and result.get("reply") != FALLBACK_REPLY:
        mark_welcomed(user_id)

    return result
