from core.db import get_db
from fastapi import HTTPException
from datetime import datetime

from services.notification_service import add_notification
from services.player_service import recalc_derived_stats

# Словарь: что выдаёт каждый сундук (ID должны существовать в таблице items)
CHEST_ITEMS = {
    "archer_box": [
        {"id": "novice_bow", "qty": 1},
        {"id": "novice_helm", "qty": 1},
        {"id": "novice_armor1", "qty": 1},
        {"id": "novice_boots1", "qty": 1},
    ],
    "warrior_box": [
        {"id": "novice_sword", "qty": 1},
        {"id": "novice_helm", "qty": 1},
        {"id": "novice_armor1", "qty": 1},
        {"id": "novice_boots1", "qty": 1},
    ],
    "musician_box": [
        {"id": "novice_muse", "qty": 1},
        {"id": "novice_hat", "qty": 1},
        {"id": "novice_armor3", "qty": 1},
        {"id": "novice_boots3", "qty": 1},
    ],
    "mage_box": [
        {"id": "novice_staff", "qty": 1},
        {"id": "novice_hood", "qty": 1},
        {"id": "novice_armor2", "qty": 1},
        {"id": "novice_boots2", "qty": 1},
    ],
}

def add_item_to_inventory(user_id: str, item_id: str, quantity: int = 1) -> bool:
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute("""
            INSERT INTO inventory (user_id, item_id, quantity)
            VALUES (%s, %s, %s)
            ON CONFLICT (user_id, item_id)
            DO UPDATE SET quantity = inventory.quantity + EXCLUDED.quantity
        """, (user_id, item_id, quantity))
        conn.commit()
        return True
    except Exception as e:
        print(f"Ошибка добавления предмета: {e}")
        conn.rollback()
        return False
    finally:
        cur.close()
        conn.close()
        
def remove_item_from_inventory(user_id: str, item_id: str, quantity: int = 1) -> bool:
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT quantity FROM inventory WHERE user_id = %s AND item_id = %s",
            (user_id, item_id)
        )
        row = cur.fetchone()

        if not row or row['quantity'] < quantity:
            return False

        new_qty = row['quantity'] - quantity

        if new_qty == 0:
            cur.execute(
                "DELETE FROM inventory WHERE user_id = %s AND item_id = %s",
                (user_id, item_id)
            )
        else:
            cur.execute(
                "UPDATE inventory SET quantity = %s WHERE user_id = %s AND item_id = %s",
                (new_qty, user_id, item_id)
            )

        conn.commit()
        return True

    finally:
        cur.close()
        conn.close()


def use_item_logic(user_id: str, req, conn, cur):
    """
    Вся логика use_item сюда
    """

    cur.execute("SELECT * FROM items WHERE id = %s", (req.item_id,))
    item = cur.fetchone()

    if not item:
        raise HTTPException(status_code=404, detail="Предмет не найден")

    # Разрешаем использовать consumable и chests
    if item['class'] not in ['consumable', 'chests']:
        raise HTTPException(status_code=400, detail="Этот предмет нельзя использовать")

    # === AVATAR CERTIFICATE ===
    if req.item_id == 'avatar_certificate':
        if req.quantity > 1:
            raise HTTPException(status_code=400, detail="Можно использовать только 1 фолиант за раз")
        cur.execute("""
            SELECT id FROM avatar_requests
            WHERE user_id = %s AND status = 'pending'
        """, (user_id,))
        pending = cur.fetchone()

        if pending:
            raise HTTPException(status_code=400, detail="У вас уже есть аватар на модерации")

        removed = remove_item_from_inventory(user_id, req.item_id, req.quantity)
        if not removed:
            raise HTTPException(status_code=400, detail="Недостаточно предметов")

        cur.execute("""
            INSERT INTO avatar_requests (user_id, status)
            VALUES (%s, 'pending')
            RETURNING id
        """, (user_id,))

        new_request = cur.fetchone()
        conn.commit()

        return {"success": True, "request_id": new_request["id"]}

        # === STATS CERTIFICATE ===
    if req.item_id == 'stats_certificate':
        if req.quantity > 1:
            raise HTTPException(status_code=400, detail="Можно использовать только 1 фолиант за раз")
        cur.execute("""
            SELECT p.level
            FROM players p
            JOIN player_stats ps ON p.id = ps.user_id
            WHERE p.id = %s
        """, (user_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Player not found")

        level = row['level']
        correct_free_points = level * 2   # за каждый уровень даётся 2 очка

        # ВАЖНО: присваивание (=), а НЕ накопление (+=).
        # Обнуляем вложенные, ставим ровно level*2 свободных.
        cur.execute("""
            UPDATE player_stats
            SET base_body = 0,
                base_strength = 0,
                base_agility = 0,
                base_intellect = 0,
                free_stat_points = %s
            WHERE user_id = %s
        """, (correct_free_points, user_id))

        conn.commit()

        recalc_derived_stats(user_id)

        removed = remove_item_from_inventory(user_id, req.item_id, req.quantity)
        if not removed:
            raise HTTPException(status_code=400, detail="Недостаточно предметов")

        # Уведомление игроку о сбросе статов
        add_notification(user_id, 'system', key='stats_reset', params={'points': correct_free_points})

        return {"success": True, "message": "Stats reset"}

    # === ОБЩАЯ ЛОГИКА ДЛЯ ВСЕХ СУНДУКОВ ===
    if req.item_id in CHEST_ITEMS:
        # Проверяем наличие сундука
        cur.execute(
            "SELECT quantity FROM inventory WHERE user_id = %s AND item_id = %s",
            (user_id, req.item_id)
        )
        row = cur.fetchone()
        if not row or row['quantity'] < 1:
            raise HTTPException(status_code=400, detail="Недостаточно предметов")

        # Удаляем один сундук
        remove_item_from_inventory(user_id, req.item_id, 1)

        # Получаем список предметов для этого сундука
        items_to_give = CHEST_ITEMS[req.item_id]

        # Добавляем каждый предмет в инвентарь
        for item_data in items_to_give:
            cur.execute("""
                INSERT INTO inventory (user_id, item_id, quantity)
                VALUES (%s, %s, %s)
                ON CONFLICT (user_id, item_id)
                DO UPDATE SET quantity = inventory.quantity + %s
            """, (user_id, item_data["id"], item_data["qty"], item_data["qty"]))

        conn.commit()

        # Получаем информацию о добавленных предметах (названия и иконки)
        ids = [item["id"] for item in items_to_give]
        placeholders = ','.join(['%s'] * len(ids))
        cur.execute(f"SELECT id, name, icon FROM items WHERE id IN ({placeholders})", ids)
        rows = cur.fetchall()

        items_info = []
        for r in rows:
            qty = next((item["qty"] for item in items_to_give if item["id"] == r["id"]), 1)
            items_info.append({"id": r["id"], "name": r["name"], "icon": r["icon"], "quantity": qty})

        # Название сундука для сообщения
        chest_name = item['name']

        return {
            "success": True,
            "message": f"Вы использовали {chest_name}",
            "items": items_info
        }

        # === ОБЩАЯ ЛОГИКА ДЛЯ "съедобных" CONSUMABLES ===
    if item["class"] == "consumable" and item["effect"]:
        import json
        try:
            effect_data = json.loads(item["effect"])
        except (ValueError, TypeError):
            effect_data = {}

        # Проверяем, есть ли предмет в нужном количестве
        cur.execute("SELECT quantity FROM inventory WHERE user_id = %s AND item_id = %s", (user_id, req.item_id))
        inv_row = cur.fetchone()
        if not inv_row or inv_row["quantity"] < req.quantity:
            raise HTTPException(status_code=400, detail="Недостаточно предметов")

        healed_stats = []

                # === ВОССТАНОВЛЕНИЕ ХП ===
        if "heal_hp" in effect_data:
            heal_amount = effect_data["heal_hp"] * req.quantity
            cur.execute("UPDATE player_stats SET current_hp = LEAST(current_hp + %s, max_hp) WHERE user_id = %s", (heal_amount, user_id))
            healed_stats.append({"stat": "hp", "amount": heal_amount, "is_percent": False})

        if "heal_hp_percent" in effect_data:
            cur.execute("SELECT max_hp FROM player_stats WHERE user_id = %s", (user_id,))
            max_hp = cur.fetchone()['max_hp']
            heal_amount = int(max_hp * (effect_data["heal_hp_percent"] / 100)) * req.quantity
            cur.execute("UPDATE player_stats SET current_hp = LEAST(current_hp + %s, max_hp) WHERE user_id = %s", (heal_amount, user_id))
            healed_stats.append({"stat": "hp", "amount": effect_data["heal_hp_percent"] * req.quantity, "is_percent": True})

        # === ВОССТАНОВЛЕНИЕ МП ===
        if "heal_mp" in effect_data:
            heal_amount = effect_data["heal_mp"] * req.quantity
            cur.execute("UPDATE player_stats SET current_mana = LEAST(current_mana + %s, max_mana) WHERE user_id = %s", (heal_amount, user_id))
            healed_stats.append({"stat": "mp", "amount": heal_amount, "is_percent": False})

        if "heal_mp_percent" in effect_data:
            cur.execute("SELECT max_mana FROM player_stats WHERE user_id = %s", (user_id,))
            max_mana = cur.fetchone()['max_mana']
            heal_amount = int(max_mana * (effect_data["heal_mp_percent"] / 100)) * req.quantity
            cur.execute("UPDATE player_stats SET current_mana = LEAST(current_mana + %s, max_mana) WHERE user_id = %s", (heal_amount, user_id))
            healed_stats.append({"stat": "mp", "amount": effect_data["heal_mp_percent"] * req.quantity, "is_percent": True})

        # Восстановление Энергии (оставляем без процентов)
        if "heal_energy" in effect_data:
            heal_amount = effect_data["heal_energy"] * req.quantity
            cur.execute("UPDATE player_stats SET current_energy = LEAST(current_energy + %s, max_energy) WHERE user_id = %s", (heal_amount, user_id))
            healed_stats.append({"stat": "energy", "amount": heal_amount, "is_percent": False})

        # Удаляем предмет из инвентаря
        new_qty = inv_row["quantity"] - req.quantity
        if new_qty == 0:
            cur.execute("DELETE FROM inventory WHERE user_id = %s AND item_id = %s", (user_id, req.item_id))
        else:
            cur.execute("UPDATE inventory SET quantity = %s WHERE user_id = %s AND item_id = %s", (new_qty, user_id, req.item_id))

        conn.commit()
        return {
            "success": True, 
            "message": "Эффект применен", 
            "healed_stats": healed_stats
        }
    # Если ни одно условие не сработало
    raise HTTPException(status_code=400, detail="Не реализовано")