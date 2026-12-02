from fastapi import APIRouter, HTTPException, BackgroundTasks
from pydantic import BaseModel
from typing import Optional
from core.db import get_db
import psycopg2
import psycopg2.errors
from services.achievement_service import update_achievement_progress_logic
from services.states_service import (check_expired_states, get_active_states)
from core.supabase_client import supabase
from services.notification_service import add_notification
from services.player_service import (
    regen_energy_if_needed,
    add_default_avatars_for_user,
    recalc_derived_stats,
    required_exp,
    apply_regen,
    get_equipment_stats
)
from services.inventory_service import (remove_item_from_inventory, add_item_to_inventory)
from services.achievement_service import grant_achievement_if_not_obtained, update_achievement_progress_logic
from datetime import date, datetime, timezone, time as dt_time, timedelta
from services.research_service import roll_event, pick_random_text, calc_research_xp

import random
import traceback

# ====== Константы для сборки URL аватара ======
SUPABASE_STORAGE_BASE = "https://onkpedemixygmtllrehp.supabase.co/storage/v1/object/public"
AVATARS_BUCKET = "avatars"

ALLOWED_LANGS = {"ru", "en"}
router = APIRouter()

# --- Модели данных ---
class PlayerUpdate(BaseModel):
    exp: Optional[int] = None
    coins: Optional[int] = None
    level: Optional[int] = None
    language: Optional[str] = None 

class StatsUpdate(BaseModel):
    body: int
    strength: int
    agility: int
    intellect: int
    free_points: int

class EquipRequest(BaseModel):
    user_id: str
    item_id: str
    slot: str

class UnequipRequest(BaseModel):
    user_id: str
    slot: str

@router.get("/check-username")
def check_username(username: str):
    """Проверка занятости ника. Публичный — вызывается до регистрации."""
    username = (username or "").strip()
    if not username:
        raise HTTPException(status_code=400, detail="Empty username")
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM players WHERE LOWER(username) = LOWER(%s) LIMIT 1",
                (username,)
            )
            exists = cur.fetchone() is not None
    return {"available": not exists, "username": username}

@router.get("/player/{user_id}")
def get_player(user_id: str):
    if user_id == "null":
        raise HTTPException(status_code=400, detail="Invalid user_id")
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                 # ОБНОВЛЯЕМ ВРЕМЯ ОНЛАЙНА
                cur.execute("UPDATE players SET last_online = NOW() WHERE id = %s", (user_id,))
                conn.commit()

                cur.execute("SELECT * FROM players WHERE id = %s", (user_id,))
                player = cur.fetchone()

                if player:
                    return player

                # username
                try:
                    user_data = supabase.auth.admin.get_user_by_id(user_id)
                    username = user_data.user.user_metadata.get('username', 'Player')
                    # Читаем язык из метаданных (который передал фронтенд)
                    new_lang = user_data.user.user_metadata.get('language', 'en')
                    if new_lang not in ('ru', 'en'):
                        new_lang = 'en'

                except Exception as e:
                    print(f"Ошибка получения username из Auth: {e}")
                    username = "Player_" + user_id[:8]
                    new_lang = 'en'
               
                # создание игрока (ДОБАВЛЕНА КОЛОНКА language)
                try:
                    cur.execute("""
                        INSERT INTO players
                        (id, username, level, exp, coins, created_at, language)
                        VALUES (%s, %s, 1, 0, 0, NOW(), %s)
                        RETURNING *
                    """, (user_id, username, new_lang))
                    player = cur.fetchone()
                    conn.commit()
                except psycopg2.errors.UniqueViolation:
                    conn.rollback()
                    traceback.print_exc()
                    print(f"⚠️ Ник '{username}' уже занят (user_id={user_id})")
                    raise HTTPException(
                        status_code=409,
                        detail=f"Nickname '{username}' is already taken"
                    )

                                # 1. Велком (самое первое уведомление)
                add_notification(user_id, 'system', key='welcome', params={'username': username})

                # 2. Достижение "Благодарность" (alpha_tester)
                grant_achievement_if_not_obtained(user_id, 'alpha_tester')

                # 3. Стартовые аватары
                add_default_avatars_for_user(user_id)
                add_notification(user_id, 'system', key='start_avatars')

                # ===== Стартовая позиция игрока =====
                cur.execute("SELECT id FROM regions WHERE is_starting = TRUE LIMIT 1")
                start_row = cur.fetchone()
                if start_row:
                    cur.execute("""
                        INSERT INTO player_positions (user_id, current_region_id)
                        VALUES (%s, %s)
                        ON CONFLICT (user_id) DO NOTHING
                    """, (user_id, start_row['id']))
                    conn.commit()
                else:
                    print(f"⚠️ Нет стартового региона (is_starting=TRUE). Игрок {user_id} создан без позиции.")
                    
                recalc_derived_stats(user_id)
                cur.execute("SELECT approved_avatars_count FROM players WHERE id = %s", (user_id,))
                count_row = cur.fetchone()
                if count_row:
                    count = count_row['approved_avatars_count']
                    for _ in range(count):
                        update_achievement_progress_logic(user_id, 'avatar_lover', 1)
                        update_achievement_progress_logic(user_id, 'avatar_lover_5', 1)
                        update_achievement_progress_logic(user_id, 'avatar_lover_10', 1)
                # -------------------------------------

                return player

    except HTTPException:
        # Уже сформированный ответ (400/404/409/…) — пробрасываем как есть
        raise
    except Exception as e:
        traceback.print_exc()
        print("❌ GET_PLAYER ERROR:", e)
        raise HTTPException(status_code=500, detail=str(e))
   

@router.post("/player/{user_id}")
def update_player(user_id: str, update: PlayerUpdate):
    with get_db() as conn:
        with conn.cursor() as cur:
            # Проверяем существование игрока
            cur.execute("SELECT * FROM players WHERE id = %s", (user_id,))
            player = cur.fetchone()
            if not player:
                raise HTTPException(status_code=404, detail="Player not found")

            # Текущие значения
            current_exp = player["exp"]
            current_coins = player["coins"]
            current_level = player["level"]

            # Новые монеты
            new_coins = current_coins if update.coins is None else update.coins

            # Обработка опыта (с повышением уровня)
            new_level = current_level
            new_exp = current_exp
            if update.exp is not None:
                exp_to_add = update.exp
                temp_exp = current_exp + exp_to_add
                while temp_exp >= required_exp(new_level):
                    temp_exp -= required_exp(new_level)
                    new_level += 1
                new_exp = temp_exp

            new_language = player.get("language", "en")
            if update.language is not None:
                if update.language not in ALLOWED_LANGS:
                    raise HTTPException(400, f"Unsupported language: {update.language}")
                new_language = update.language

            # Обновление в БД (добавляем language = %s и new_language в параметры!)
            cur.execute(
                "UPDATE players SET exp = %s, coins = %s, level = %s, language = %s WHERE id = %s RETURNING *",
                (new_exp, new_coins, new_level, new_language, user_id)
            )
            updated = cur.fetchone()
            conn.commit()
            

            # Если уровень повысился – обновляем характеристики
            if new_level > current_level:
                with get_db() as conn_stats:
                    with conn_stats.cursor() as cur_stats:
                        level_diff = new_level - current_level
                        cur_stats.execute("""
                            UPDATE player_stats
                            SET free_stat_points = free_stat_points + %s
                            WHERE user_id = %s
                        """, (level_diff * 2, user_id))
                        conn_stats.commit()
                        recalc_derived_stats(user_id)
                        check_expired_states(user_id)
            return updated


@router.post("/profile/update")
def update_profile(req: dict):
    user_id = req.get('user_id')
    motto = req.get('motto', '')
    bio = req.get('bio', '')
    avatar_id = req.get('avatar_id')
    conn = get_db()
    cur = conn.cursor()
    cur.execute("UPDATE players SET motto = %s, bio = %s WHERE id = %s", (motto, bio, user_id))
    if avatar_id:
        # Сбросить активный флаг у всех аватаров пользователя
        cur.execute("UPDATE user_avatars SET is_active = false WHERE user_id = %s", (user_id,))
        cur.execute("UPDATE user_avatars SET is_active = true WHERE id = %s AND user_id = %s", (avatar_id, user_id))
    conn.commit()
    cur.close()
    conn.close()
    return {"success": True}

# Админка: список всех игроков
@router.get("/admin/players")
def list_players():
    conn = get_db()
    cur = conn.cursor()
    # Добавляем last_online и считаем required_exp
    cur.execute("""
        SELECT id, serial_number, username, level, exp, coins, created_at, last_online
        FROM players
        ORDER BY created_at DESC
    """)
    players = cur.fetchall()
    
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    
    for p in players:
        # Считаем нужный опыт
        p['required_exp'] = required_exp(p['level'])
        
        # Определяем онлайн (если заходил меньше 10 минут назад)
        is_online = False
        if p.get('last_online'):
            last_online = p['last_online']
            if last_online.tzinfo is None:
                last_online = last_online.replace(tzinfo=timezone.utc)
            diff_minutes = (now - last_online).total_seconds() / 60
            if diff_minutes < 10:
                is_online = True
        p['is_online'] = is_online
        
    cur.execute("SELECT COUNT(*) FROM players")
    total = cur.fetchone()['count']
    cur.close()
    conn.close()
    
    return {"total": total, "players": players}

@router.get("/player/stats/{user_id}")
def get_player_stats(user_id: str):
    # 1. Применяем регенерацию HP/MP
    apply_regen(user_id)
    # 2. Применяем регенерацию энергии
    regen_energy_if_needed(user_id)

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT
                    base_body, base_strength, base_agility, base_intellect,
                    equip_body, equip_strength, equip_agility, equip_intellect,
                    mod_body, mod_strength, mod_agility, mod_intellect,
                    body_total, strength_total, agility_total, intellect_total,
                    current_hp, max_hp, current_mana, max_mana,
                    current_energy, max_energy, free_stat_points,
                    pdf, mdf, pat, mat, ddg, acc, sp, crft, spd, gat, awr,
                    fame, rep, ins, pvp, pve, defeats_pve, unic, steps, nodes_gathered, fatigue, next_step_at, cooldown_duration,
                    p.level,
                    COALESCE(p.approved_texts_count, 0) AS approved_texts_count
                FROM player_stats ps
                JOIN players p ON p.id = ps.user_id
                WHERE ps.user_id = %s
            """, (user_id,))
            row = cur.fetchone()
            if not row:
                raise HTTPException(404, "Stats not found")

            return {
                # Базовые (за уровень)
                "base_body": row['base_body'],
                "base_strength": row['base_strength'],
                "base_agility": row['base_agility'],
                "base_intellect": row['base_intellect'],
                # Бонусы экипировки
                "equip_body": row['equip_body'],
                "equip_strength": row['equip_strength'],
                "equip_agility": row['equip_agility'],
                "equip_intellect": row['equip_intellect'],
                # Модификаторы состояний
                "mod_body": row['mod_body'],
                "mod_strength": row['mod_strength'],
                "mod_agility": row['mod_agility'],
                "mod_intellect": row['mod_intellect'],
                # Итоговые атрибуты
                "body": row['body_total'],
                "strength": row['strength_total'],
                "agility": row['agility_total'],
                "intellect": row['intellect_total'],
                # HP / MP / Energy
                "current_hp": row['current_hp'],
                "max_hp": row['max_hp'],
                "current_mana": row['current_mana'],
                "max_mana": row['max_mana'],
                "current_energy": row['current_energy'],
                "max_energy": row['max_energy'],
                "free_stat_points": row['free_stat_points'],
                # Производные
                "pdf": row['pdf'], "mdf": row['mdf'],
                "pat": row['pat'], "mat": row['mat'],
                "ddg": row['ddg'], "acc": row['acc'], "sp": row['sp'],
                "crft": row['crft'] or 0,
                "spd": row['spd'], "gat": row['gat'], "awr": row['awr'],
                # Заслуги / свершения
                "approved_texts_count": row['approved_texts_count'] or 0,
                "fame": row['fame'] or 0,
                "rep": row['rep'] or 0,
                "ins": row['ins'] or 0,
                "pvp": row['pvp'] or 0,
                "pve": row['pve'] or 0,
                "defeats_pve": row['defeats_pve'] or 0,  
                "unic": row['unic'] or 0,
                "steps": row['steps'] or 0,
                "nodes_gathered": row['nodes_gathered'] or 0,
                "fatigue": row['fatigue'] or 0,
                "next_step_at": row['next_step_at'].isoformat() if row['next_step_at'] else None,
                "cooldown_duration": row['cooldown_duration'] or 0,
                "server_time": datetime.now(timezone.utc).isoformat()
            }
        
@router.post("/player/stats/update")
def update_player_stats(user_id: str, update: StatsUpdate):
    with get_db() as conn:
        with conn.cursor() as cur:
            # Уровень — источник лимита
            cur.execute("SELECT level FROM players WHERE id = %s", (user_id,))
            row = cur.fetchone()
            if not row:
                raise HTTPException(404, "Player not found")
            max_points = row['level'] * 2

            # Модификаторы активных состояний
            cur.execute("""
                SELECT parameters FROM player_states
                WHERE user_id = %s AND expires_at > NOW()
            """, (user_id,))
            states = cur.fetchall()
            mod_body = sum((s['parameters'] or {}).get('body', 0) for s in states)
            mod_str  = sum((s['parameters'] or {}).get('strength', 0) for s in states)
            mod_agi  = sum((s['parameters'] or {}).get('agility', 0) for s in states)
            mod_int  = sum((s['parameters'] or {}).get('intellect', 0) for s in states)

            new_base_body      = update.body      - mod_body
            new_base_strength  = update.strength  - mod_str
            new_base_agility   = update.agility   - mod_agi
            new_base_intellect = update.intellect - mod_int

            if min(new_base_body, new_base_strength,
                   new_base_agility, new_base_intellect) < 0:
                raise HTTPException(400, "Характеристики не могут быть отрицательными")

            total_invested = (new_base_body + new_base_strength
                              + new_base_agility + new_base_intellect)
            if total_invested > max_points:
                raise HTTPException(400, f"Максимум вложенных очков: {max_points}")

            new_free = max_points - total_invested  # считает СЕРВЕР

            cur.execute("""
                UPDATE player_stats
                SET base_body = %s, base_strength = %s,
                    base_agility = %s, base_intellect = %s,
                    free_stat_points = %s
                WHERE user_id = %s
            """, (new_base_body, new_base_strength, new_base_agility,
                  new_base_intellect, new_free, user_id))
            conn.commit()

    recalc_derived_stats(user_id)
    return {"success": True, "free_stat_points": new_free}

@router.post("/equip")
def equip_item(req: EquipRequest):
    with get_db() as conn:
        with conn.cursor() as cur:
            # 1. Проверить наличие предмета в инвентаре
            cur.execute("SELECT quantity FROM inventory WHERE user_id = %s AND item_id = %s", (req.user_id, req.item_id))
            inv_row = cur.fetchone()
            if not inv_row or inv_row['quantity'] < 1:
                raise HTTPException(400, "Предмет не найден в инвентаре")

            # 2. Проверить, что предмет экипируемый (класс в списке)
            cur.execute("SELECT class FROM items WHERE id = %s", (req.item_id,))
            item_row = cur.fetchone()
            if not item_row:
                raise HTTPException(404, "Предмет не найден")
            allowed_classes = ['weapon', 'helmet', 'armor', 'leggings', 'bracers', 'accessories', 'book', 'pets', 'boots']
            if item_row['class'] not in allowed_classes:
                raise HTTPException(400, "Этот предмет нельзя экипировать")

            # 3. Проверить, занят ли слот
            cur.execute("SELECT item_id FROM player_equipment WHERE user_id = %s AND slot = %s", (req.user_id, req.slot))
            old_item = cur.fetchone()

            # 4. Если слот занят – вернуть старый предмет в инвентарь
            if old_item:
                old_item_id = old_item['item_id']
                
                # ЗАЩИТА: если пытаемся надеть тот же самый предмет
                if old_item_id == req.item_id:
                    raise HTTPException(400, "Этот предмет уже надет")
                    
                cur.execute("""
                    INSERT INTO inventory (user_id, item_id, quantity)
                    VALUES (%s, %s, 1)
                    ON CONFLICT (user_id, item_id) DO UPDATE SET quantity = inventory.quantity + 1
                """, (req.user_id, old_item_id))
                # Удалить старую запись экипировки
                cur.execute("DELETE FROM player_equipment WHERE user_id = %s AND slot = %s", (req.user_id, req.slot))

            # 5. Удалить экипируемый предмет из инвентаря (одну штуку)
            remove_item_from_inventory(req.user_id, req.item_id, 1)

            # 6. Вставить новый предмет в экипировку
            cur.execute("INSERT INTO player_equipment (user_id, slot, item_id) VALUES (%s, %s, %s)", (req.user_id, req.slot, req.item_id))

            conn.commit()
            recalc_derived_stats(req.user_id)
            return {"success": True}

@router.get("/equipment/{user_id}")
def get_equipment(user_id: str):
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT i.*, pe.slot
                FROM player_equipment pe
                JOIN items i ON pe.item_id = i.id
                WHERE pe.user_id = %s
            """, (user_id,))
            rows = cur.fetchall()
            return {"equipment": rows}

@router.post("/unequip")
def unequip_item(req: UnequipRequest):
    with get_db() as conn:
        with conn.cursor() as cur:
            # 1. Проверяем, что слот занят
            cur.execute("SELECT item_id FROM player_equipment WHERE user_id = %s AND slot = %s", (req.user_id, req.slot))
            row = cur.fetchone()
            if not row:
                raise HTTPException(400, "В этом слоте нет предмета")

            item_id = row['item_id']

            # 2. Удаляем запись из экипировки
            cur.execute("DELETE FROM player_equipment WHERE user_id = %s AND slot = %s", (req.user_id, req.slot))

            # 3. Добавляем предмет обратно в инвентарь
            cur.execute("""
                INSERT INTO inventory (user_id, item_id, quantity)
                VALUES (%s, %s, 1)
                ON CONFLICT (user_id, item_id) DO UPDATE SET quantity = inventory.quantity + 1
            """, (req.user_id, item_id))

            conn.commit()
            recalc_derived_stats(req.user_id)
            return {"success": True}

# ====== Хелпер для URL аватара ======
def _build_avatar_url(storage_path):
    """Возвращает публичный URL аватара так же, как /user-avatar/{user_id}."""
    if not storage_path:
        return None
    # Если в БД вдруг уже лежит полный URL — возвращаем как есть
    if isinstance(storage_path, str) and storage_path.startswith("http"):
        return storage_path
    try:
        return supabase.storage.from_("avatars").get_public_url(storage_path)
    except Exception as e:
        print(f"⚠️ Не удалось построить URL аватара ({storage_path}): {e}")
        return None


@router.get("/rating/all")
def get_rating():
    """Отдаёт сводные данные по всем игрокам для вкладки Рейтинг."""
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT
                    p.id,
                    p.username,
                    p.level,
                    COALESCE(ps.body_total, 0)      AS body_total,
                    COALESCE(ps.strength_total, 0)  AS strength_total,
                    COALESCE(ps.agility_total, 0)   AS agility_total,
                    COALESCE(ps.intellect_total, 0) AS intellect_total,
                    COALESCE(ps.max_hp, 0)   AS max_hp,
                    COALESCE(ps.max_mana, 0) AS max_mana,
                    COALESCE(ps.pat, 0)      AS pat,
                    COALESCE(ps.mat, 0)      AS mat,
                    COALESCE(ps.pdf, 0)      AS pdf,
                    COALESCE(ps.mdf, 0)      AS mdf,
                    COALESCE(ps.ddg, 0)      AS ddg,
                    COALESCE(ps.acc, 0)      AS acc,
                    COALESCE(ps.sp, 0)       AS sp,
                    COALESCE(ps.crft, 0)     AS crft,
                    COALESCE(ps.spd, 0)      AS spd,
                    COALESCE(ps.gat, 0)      AS gat,
                    COALESCE(ps.awr, 0)      AS awr,
                    COALESCE(p.approved_texts_count, 0) AS notes,
                    COALESCE(ps.fame, 0)     AS fame,
                    COALESCE(ps.rep, 0)      AS rep,
                    COALESCE(ps.ins, 0)      AS ins,
                    COALESCE(ps.pvp, 0)      AS pvp,
                    COALESCE(ps.pve, 0)      AS pve_common,
                    0                        AS pve_rare,
                    0                        AS pve_epic,
                    COALESCE(ps.unic, 0)     AS unic,
                    COALESCE(ps.steps, 0)     AS steps,
                    COALESCE(ps.nodes_gathered, 0) AS nodes_gathered,
                    COALESCE((
                        SELECT COUNT(*) FROM user_achievements ua
                        WHERE ua.user_id = p.id AND ua.is_unlocked = true
                    ), 0) AS ach_count,
                    -- Активный аватар
                    (
                        SELECT ua.storage_path FROM user_avatars ua
                        WHERE ua.user_id = p.id AND ua.is_active = true
                        LIMIT 1
                    ) AS avatar_path,
                    -- Заглушки под поражения (добавишь колонки — заменишь на реальные поля)
                    0 AS defeats_pve,
                    0 AS defeats_pvp
                FROM players p
                LEFT JOIN player_stats ps ON ps.user_id = p.id
                WHERE p.username IS NOT NULL
            """)
            rows = cur.fetchall()

            for row in rows:
                # Приведение None → 0
                for k, v in list(row.items()):
                    if v is None and k != 'avatar_path':
                        row[k] = 0
                # Собираем полный URL аватара
                row['avatar_url'] = _build_avatar_url(row.pop('avatar_path', None)) or 'images/avatar.webp'

            return {"players": rows}

def process_research_achievements(user_id: str):
    """Фоновая задача для обновления ачивок за шаги"""
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE user_achievements ua
                SET current_progress = LEAST(ua.current_progress + 1, a.max_progress)
                FROM achievements a
                WHERE ua.user_id = %s 
                  AND ua.achievement_id = a.id
                  AND ua.achievement_id IN ('research_10', 'research_100', 'research_500', 'research_1000', 'research_5000', 'research_10000')
                  AND ua.is_unlocked = false;
            """, (user_id,))

            cur.execute("""
                SELECT ua.achievement_id 
                FROM user_achievements ua
                JOIN achievements a ON ua.achievement_id = a.id
                WHERE ua.user_id = %s 
                  AND ua.achievement_id IN ('research_10', 'research_100', 'research_500', 'research_1000', 'research_5000', 'research_10000')
                  AND ua.is_unlocked = false 
                  AND ua.current_progress >= a.max_progress;
            """, (user_id,))
            unlocked_now = cur.fetchall()
            
    # Вызываем вне транзакции, чтобы не было дедлоков
    for ach in unlocked_now:
        update_achievement_progress_logic(user_id, ach['achievement_id'], 0)

@router.post("/research/step")
def do_research_step(user_id: str, background_tasks: BackgroundTasks):
    with get_db() as conn:
        with conn.cursor() as cur:
            # 1. Получаем данные игрока
            cur.execute("""
                SELECT steps, spd, next_step_at, current_region_id
                FROM player_stats ps
                LEFT JOIN player_positions pp ON pp.user_id = ps.user_id
                WHERE ps.user_id = %s
            """, (user_id,))
            row = cur.fetchone()
            
            if not row:
                raise HTTPException(404, "Stats not found")

            now = datetime.now(timezone.utc)
            next_at = row['next_step_at']
            if next_at and next_at.tzinfo is None:
                next_at = next_at.replace(tzinfo=timezone.utc)

            # 2. Проверка кулдауна. Если КД еще идет — выходим с ошибкой 429
            if next_at and next_at > now:
                remaining = int((next_at - now).total_seconds())
                raise HTTPException(429, f"Идёт исследование — осталось {remaining} сек")

             # 3. Обработка ежедневных шагов и усталости
            today = now.date()
            cur.execute("SELECT fatigue, last_step_date FROM player_stats WHERE user_id = %s", (user_id,))
            st_row = cur.fetchone()

            prev_fatigue = 0
            if st_row and st_row['last_step_date'] == today:
                prev_fatigue = int(st_row['fatigue'] or 0)

            new_fatigue = prev_fatigue + 1

            # 4. Определяем минимальный КД с учетом усталости
            min_cd = 5
            if new_fatigue >= 1000:
                min_cd = 10
            elif new_fatigue >= 500:
                min_cd = 8
            elif new_fatigue >= 300:
                min_cd = 6

            # 5. Расчет нового кулдауна
            base = random.randint(5, 30) # Разброс от 5 до 30 секунд
            spd_raw = row['spd'] or 0
            factor = max(0.1, 1 - (spd_raw / 2000))
            
            cooldown = max(min_cd, int(base * factor))
            new_next_at = now + timedelta(seconds=cooldown)

            # 6. Обновляем шаги, кулдаун и УСТАЛОСТЬ
            cur.execute("""
                UPDATE player_stats
                SET steps = steps + 1,
                    next_step_at = %s,
                    cooldown_duration = %s,
                    fatigue = %s,
                    last_step_date = %s
                WHERE user_id = %s
                RETURNING steps
            """, (new_next_at, cooldown, new_fatigue, today, user_id))
            new_steps = cur.fetchone()['steps']

            # Синхронизируем ступень усталости с текущим fatigue
            from services.research_service import sync_fatigue_state
            sync_fatigue_state(cur, user_id)

            # ===== Начисление прогресса ачивок (В ФОНЕ) =====
            background_tasks.add_task(process_research_achievements, user_id)

            # 7. Ролл события
            region_id = row['current_region_id']
            encounters = {}
            if region_id:
                cur.execute("SELECT encounters FROM regions WHERE id = %s", (region_id,))
                r = cur.fetchone()
                if r and r['encounters']:
                    encounters = r['encounters']

            event_key = roll_event(encounters)

            # 8. Начисление опыта
            cur.execute("SELECT level, exp FROM players WHERE id = %s", (user_id,))
            p_row = cur.fetchone()
            p_level = p_row['level']
            p_exp = p_row['exp']

            xp_gained = 0
            if event_key != 'combat':
                xp_gained = calc_research_xp(p_level, event_key)
            
            new_exp = p_exp + xp_gained
            new_level = p_level
            level_up_data = None

            # Проверка на повышение уровня
            while new_exp >= required_exp(new_level):
                new_exp -= required_exp(new_level)
                new_level += 1

                        if new_level > p_level:
                # Игрок апнул уровень!
                cur.execute("SELECT steps_on_level_start, pve_on_level_start FROM player_stats WHERE user_id = %s", (user_id,))
                start_stats = cur.fetchone()
                start_steps = start_stats['steps_on_level_start'] or 0
                start_pve = start_stats['pve_on_level_start'] or 0

                # Получаем текущее значение pve (оно могло измениться из-за боев)
                cur.execute("SELECT pve FROM player_stats WHERE user_id = %s", (user_id,))
                current_pve = cur.fetchone()['pve'] or 0

                # Считаем, сколько шагов и побед сделано за этот уровень
                steps_this_level = new_steps - start_steps
                if steps_this_level < 0: steps_this_level = new_steps
                
                pve_this_level = current_pve - start_pve
                if pve_this_level < 0: pve_this_level = current_pve

                # Выдаем очки и обновляем метки шагов и pve побед
                cur.execute("""
                    UPDATE player_stats
                    SET free_stat_points = free_stat_points + %s,
                        steps_on_level_start = %s,
                        pve_on_level_start = %s
                    WHERE user_id = %s
                """, ((new_level - p_level) * 2, new_steps, current_pve, user_id))

                level_up_data = {
                    "from_level": p_level,
                    "to_level": new_level,
                    "steps_this_level": steps_this_level,
                    "pve_this_level": pve_this_level, # <-- Передаем на фронт
                    "free_points_gained": (new_level - p_level) * 2
                }

            # Обновляем игрока (опыт и уровень)
            cur.execute("UPDATE players SET exp = %s, level = %s WHERE id = %s", (new_exp, new_level, user_id))

            # 9. Формируем событие
            event = {"type": event_key, "xp_gained": xp_gained}
            
            if event_key == 'text':
                text_data = pick_random_text(cur, user_id)
                if text_data:
                    event.update(text_data)
                else:
                    event['content'] = 'Пока ни одного текста не одобрено. Загляни позже.'
            
            elif event_key == 'item':
                # Импортируем функции (если не импортированы в начале файла, добавь их)
                from services.research_service import roll_loot_item
                from services.inventory_service import add_item_to_inventory
                
                loot_item = roll_loot_item(cur, region_id)
                if loot_item:
                    add_item_to_inventory(user_id, loot_item['id'], loot_item['quantity'])
                    event.update(loot_item)
                else:
                    event['content'] = 'Вы ничего не нашли.'
                    event['type'] = 'text' # Меняем тип, чтобы UI не пытался рисовать пустой лут

            elif event_key == 'resource':
                from services.research_service import roll_gathering_node
                node_data = roll_gathering_node(cur, region_id)
                
                if node_data:
                    event.update(node_data)
                    event['content'] = 'Вы нашли место для сбора.'
                    cur.execute("UPDATE player_stats SET active_node_id = %s WHERE user_id = %s", 
                                (node_data['node_id'], user_id))
                else:                                     # ← 16 пробелов (внутри elif resource)
                    event['content'] = 'Вы ничего не нашли.'
                    event['type'] = 'text'

            elif event_key == 'trap':
                from services.research_service import handle_trap_event
                trap_data = handle_trap_event(cur, user_id, region_id)
                event.update(trap_data)
            
            elif event_key == 'combat':
                from services.combat_service import roll_enemy_for_region
                enemy = roll_enemy_for_region(cur, region_id)
                if enemy:
                    cur.execute("UPDATE player_stats SET active_enemy_id = %s, enemy_current_hp = %s WHERE user_id = %s", 
                                (enemy['id'], enemy['max_hp'], user_id))
                    
                    event['enemy'] = {
                        "id": enemy['id'],
                        "name_ru": enemy['name_ru'],
                        "name_en": enemy['name_en'],
                        "icon": enemy['icon'],
                        "level": enemy['level'],
                        "max_hp": enemy['max_hp'],
                        "current_hp": enemy['max_hp']
                    }
                else:
                    event['type'] = 'text'
                    event['content'] = 'Вы никого не встретили.'
            
            else:
                placeholders = {
                    'secret': 'Вы нашли секрет (скоро)'
                }
                event['content'] = placeholders.get(event_key, 'Событие (скоро)')

            conn.commit()

            return {
                "steps": new_steps,
                "cooldown_seconds": cooldown,
                "next_step_at": new_next_at.isoformat(),
                "event": event,
                "level_up": level_up_data,
                "server_time": datetime.now(timezone.utc).isoformat()
            }

@router.post("/research/texts/{text_id}/like")
def like_text(text_id: str, user_id: str):
    notif_data = None
    
    with get_db() as conn:
        with conn.cursor() as cur:
            # 1. Проверяем, был ли уже лайк от этого игрока
            cur.execute("SELECT 1 FROM research_text_likes WHERE user_id = %s AND text_id = %s", (user_id, text_id))
            already_liked = cur.fetchone()

            # 2. Ставим лайк
            cur.execute("""
                INSERT INTO research_text_likes (user_id, text_id)
                VALUES (%s, %s)
                ON CONFLICT (user_id, text_id) DO NOTHING
            """, (user_id, text_id))
            conn.commit()

            # 3. Считаем общее количество лайков
            cur.execute("SELECT COUNT(*) AS cnt FROM research_text_likes WHERE text_id = %s", (text_id,))
            likes = cur.fetchone()['cnt']

            # 4. Логика уведомления (если лайк поставлен впервые)
            if not already_liked:
                # Проверяем, не отправляли ли мы уже уведомление за этот лайк
                cur.execute("SELECT 1 FROM research_like_notification_log WHERE liker_id = %s AND text_id = %s", (user_id, text_id))
                if not cur.fetchone():
                    # Получаем данные автора и текст заметки
                    cur.execute("SELECT author_id, theme, theme_en FROM research_texts WHERE id = %s", (text_id,))
                    text_row = cur.fetchone()
                    
                    # Запрещаем отправлять уведомление, если автор лайкнул сам себя
                    if text_row and text_row['author_id'] and str(text_row['author_id']) != user_id:
                        # Получаем никнейм того, кто лайкнул
                        cur.execute("SELECT username FROM players WHERE id = %s", (user_id,))
                        liker_row = cur.fetchone()
                        
                        # Записываем в лог, чтобы больше никогда не спамить
                        cur.execute("INSERT INTO research_like_notification_log (liker_id, text_id) VALUES (%s, %s)", (user_id, text_id))
                        conn.commit()

                        # Собираем данные для уведомления
                        notif_data = {
                            'author_id': str(text_row['author_id']),
                            'theme': text_row['theme'] or '',
                            'theme_en': text_row['theme_en'] or '',
                            'liker_name': liker_row['username'] if liker_row and liker_row['username'] else 'Player',
                            'liker_id': str(user_id)
                        }

    # 5. Отправляем уведомление ВНЕ транзакции
    if notif_data:
        add_notification(
            notif_data['author_id'],
            'system',
            key='text_liked',
            params={
                'theme': notif_data['theme'],
                'theme_en': text_row['theme_en'] or '',
                'liker_name': notif_data['liker_name'],
                'liker_id': notif_data['liker_id']
            }
        )

    return {"likes": int(likes), "user_liked": True}


@router.delete("/research/texts/{text_id}/like")
def unlike_text(text_id: str, user_id: str):
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                DELETE FROM research_text_likes
                WHERE user_id = %s AND text_id = %s
            """, (user_id, text_id))
            conn.commit()

            cur.execute("SELECT COUNT(*) AS cnt FROM research_text_likes WHERE text_id = %s", (text_id,))
            likes = cur.fetchone()['cnt']
            return {"likes": int(likes), "user_liked": False}

@router.post("/research/gather")
def gather_node(user_id: str, node_id: str):
    with get_db() as conn:
        with conn.cursor() as cur:
            # 1. Проверяем, что игрок реально вскрыл эту ноду
            cur.execute("SELECT active_node_id, gat FROM player_stats WHERE user_id = %s", (user_id,))
            row = cur.fetchone()
            
            if not row or row['active_node_id'] != node_id:
                raise HTTPException(400, "Неверный узел сбора")

            # 2. Получаем данные ноды (чтобы узнать item_id)
            cur.execute("SELECT item_id FROM nodes WHERE id = %s", (node_id,))
            node = cur.fetchone()

            # 3. Считаем добычу по статам (Gathering Efficiency)
            gat = row['gat'] or 0
            eff = 100 + (gat / 10) # Переводим сырые статы в проценты
            
            base_qty = 1
            bonus_chance = max(0, eff - 100)
            extra_qty = 0
            
            # Пока шанс больше 100%, даем гарантированные ресурсы
            while bonus_chance >= 100:
                extra_qty += 1
                bonus_chance -= 100
            
            # Роллим остаток шанса на последнюю единицу
            if random.uniform(0, 100) <= bonus_chance:
                extra_qty += 1
                
            total_qty = int(base_qty + extra_qty)

            # 4. Выдаем ресурсы
            from services.inventory_service import add_item_to_inventory
            add_item_to_inventory(user_id, node['item_id'], total_qty)
            # Увеличиваем счетчик успешных сборов
            cur.execute("UPDATE player_stats SET nodes_gathered = nodes_gathered + 1 WHERE user_id = %s", (user_id,))

            # 5. Очищаем активный узел (нельзя собрать дважды)
            cur.execute("UPDATE player_stats SET active_node_id = NULL WHERE user_id = %s", (user_id,))
            conn.commit()

            return {"success": True, "quantity": total_qty, "item_id": node['item_id']}