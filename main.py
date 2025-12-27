import json
import os
from datetime import datetime
from pathlib import Path
from config import ACCESS_TOKEN, PUBLIC_ID, DATABASE_PATH
import logging
from logging.handlers import RotatingFileHandler
import sqlite3
import time
from vk_api import VkApi
from vk_api.bot_longpoll import VkBotLongPoll, VkBotEventType
from enum import Enum


class UserState(Enum):
    MENU = 1
    SEARCH_QUERY = 2
    SEARCH_RESULTS = 3


LOG_DIR = Path(__file__).resolve().parent / "logs"
LOG_DIR.mkdir(exist_ok=True)

log_file = LOG_DIR / "bot.log"

handler = RotatingFileHandler(
    log_file,
    maxBytes=5 * 1024 * 1024,  # 5 MB
    backupCount=5,
    encoding="utf-8"
)

formatter = logging.Formatter(
    fmt="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)
handler.setFormatter(formatter)

console = logging.StreamHandler()
console.setFormatter(formatter)

# Настройка логирования
logging.basicConfig(level=logging.INFO, handlers=[handler, console])
logger = logging.getLogger("vkbot")

# Инициализация VK API
vk_session = VkApi(token=ACCESS_TOKEN)
vk = vk_session.get_api()
longpoll = VkBotLongPoll(vk_session, PUBLIC_ID)

user_state = {}


def get_state(user_id):
    return user_state.setdefault(user_id, {})


def keyboard_menu() -> dict:
    return {"one_time": False,
            "inline": True,
            "buttons": [
                    [{"action": {"type": "text", "label": "🔍 Поиск"}, "color": "primary"
                      #, "payload": json.dumps({"cmd": "search"}, ensure_ascii=False)
                      }],
                    [{"action": {"type": "text", "label": "🎲 Случайный пост"}, "color": "primary"
                         # , "payload": json.dumps({"cmd": "random"}, ensure_ascii=False)
                      }],
                    [{"action": {"type": "text", "label": "ℹ️ Помощь"}, "color": "secondary"}]
            ]}


def results_keyboard(results, page, total_pages):
    """
    results: список словарей вида {"post_id": int, "caption": str, ...} – максимум 5
    page: текущая страница (int)
    total_pages: общее число страниц (int)
    """

    keyboard = {
        "one_time": False,
        "inline": True,
        "buttons": []
    }

    # --- 1) Кнопки результатов ---
    row = []
    for i, item in enumerate(results, start=1):
        row.append({
            "action": {
                "type": "callback",
                "label": str(i),
                "payload": json.dumps({
                    "cmd": "open_post",
                    "post_id": item["post_id"]
                }, ensure_ascii=False)
            },
            "color": "primary"
        })
    keyboard["buttons"].append(row)

    if total_pages > 1:
        # --- 2) Кнопки навигации ---
        nav_row = []

        # кнопка НАЗАД
        nav_row.append({
            "action": {
                "type": "callback",
                "label": "◀️",
                "payload": json.dumps({
                    "cmd": "page",
                    "page": max(page - 1, 0)
                }, ensure_ascii=False)
            },
            "color": "secondary" if page == 0 else "primary"
        })

        # кнопка ВПЕРЕД
        nav_row.append({
            "action": {
                "type": "callback",
                "label": "▶️",
                "payload": json.dumps({
                    "cmd": "page",
                    "page": min(page + 1, total_pages - 1)
                }, ensure_ascii=False)
            },
            "color": "secondary" if page >= total_pages - 1 else "primary"
        })

        keyboard["buttons"].append(nav_row)

    # --- 3) Кнопка "в меню" ---
    keyboard["buttons"].append([{
        "action": {
            "type": "text",
            "label": "⬅️ Меню",
            "payload": json.dumps({
                "cmd": "menu"
            }, ensure_ascii=False)
        },
        "color": "secondary"
    }])
    return json.dumps(keyboard, ensure_ascii=False)


def db_find(key, precise: bool, limit=5, offset=0):
    asterisk = '' if precise else '*'
    conn = sqlite3.connect(DATABASE_PATH)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute('''SELECT rl.post_id, r.caption
                    FROM records_fts fts 
                    JOIN records r ON r.id = fts.record_id
                    JOIN file_data fd ON r.id = fd.record_id 
                    JOIN record_logs rl ON fd.photo_id = rl.photo_id 
                WHERE rl.post_id IS NOT NULL
                AND fts.caption MATCH ?
                GROUP BY r.id 
                ORDER BY rl.post_id DESC
                LIMIT ?
                OFFSET ?''', (f"{key}{asterisk}", limit, offset))
    rows = cur.fetchall()
    conn.close()
    return [dict(row) for row in rows]


def db_count(key, precise: bool):
    asterisk = '' if precise else '*'
    conn = sqlite3.connect(DATABASE_PATH)
    cur = conn.cursor()
    cur.execute('''SELECT COUNT(DISTINCT r.id) AS total
                    FROM records_fts fts 
                    JOIN records r ON r.id = fts.record_id
                    JOIN file_data fd ON r.id = fd.record_id 
                    JOIN record_logs rl ON fd.photo_id = rl.photo_id 
                WHERE rl.post_id IS NOT NULL
                AND fts.caption MATCH ?''', (f"{key}{asterisk}", ))
    row = cur.fetchone()
    conn.close()
    return row[0] if row else None


def db_random_post():
    conn = sqlite3.connect(DATABASE_PATH)
    cur = conn.cursor()
    cur.execute('''SELECT rl.post_id
                    FROM records r 
                    JOIN file_data fd ON r.id = fd.record_id 
                    JOIN record_logs rl ON fd.photo_id = rl.photo_id 
                    WHERE rl.post_id IS NOT NULL
                    GROUP BY r.id 
                    ORDER BY RANDOM()
                    LIMIT 1''')
    row = cur.fetchone()
    conn.close()
    return row[0] if row else None


def db_update_record_logs(photo_ids, post_id, date):
    conn = sqlite3.connect(DATABASE_PATH)
    cur = conn.cursor()

    sql = """
    INSERT INTO record_logs (photo_id, date, post_id)
    VALUES (?, ?, ?)
    ON CONFLICT(photo_id)
    DO UPDATE SET
        date = excluded.date,
        post_id = excluded.post_id;
    """

    for photo_id in photo_ids:
        cur.execute(sql, (photo_id, date, post_id))

    conn.commit()
    conn.close()


def send_message(user_id: int, text: str | None = None, attachment: str | None = None, keyboard: dict | None = None):
    params = {
        "user_id": user_id,
        "random_id": 0,
    }

    # Добавляем только непустые поля:
    if text:
        params["message"] = text

    if attachment:
        params["attachment"] = attachment

    if keyboard:
        # keyboard должен быть JSON-строкой!
        if isinstance(keyboard, dict):
            params["keyboard"] = json.dumps(keyboard, ensure_ascii=False)
        else:
            params["keyboard"] = keyboard

    try:
        return vk.messages.send(**params)
    except Exception as e:
        logger.exception("Ошибка send_message: %s", e)


def preview(text, limit=120):
    if len(text) <= limit:
        return text
    cut = text[:limit]
    cut = cut.rsplit(" ", 1)[0]  # не обрываем слово
    return cut + "…"


def format_found_results(n: int) -> str:
    # Сначала выбираем форму "найдено" / "найден"
    if n % 10 == 1 and n % 100 != 11:
        found_word = "Найден"
    else:
        found_word = "Найдено"

    if n % 10 == 1 and n % 100 != 11:
        result_word = "результат"
    elif n % 10 in (2, 3, 4) and not (12 <= n % 100 <= 14):
        result_word = "результата"
    else:
        result_word = "результатов"

    return f"{found_word} {n} {result_word}."


def handle_search_query(peer_id, query):
    if len(query) < 3:
        send_message(peer_id, text="Поисковый запрос слишком короткий.")
        return

    if len(query) > 100:
        send_message(peer_id, text="Поисковый запрос слишком длинный.")
        return

    state = get_state(peer_id)
    if not state:
        state["page"] = 0

    state["state"] = UserState.SEARCH_RESULTS
    page = state.get("page", 0)

    state["query"] = query
    precise = True

    results = db_find(query, precise=True, limit=5, offset=page * 5)
    if not results:
        precise = False
        results = db_find(query, precise=False, limit=5, offset=page * 5)

    if not results:
        send_message(peer_id, text="Ничего не найдено 😔")
        # clear_state(user_id)
        return

    total_count = state.get("total", -1)
    if total_count < 0:
        state["total"] = db_count(query, precise)

    total_count = state.get("total", -1)
    total_pages = (state.get("total") + 4) // 5

    text = f"{format_found_results(total_count)}\n"
    text += f"Страница {page+1}/{total_pages}.\n\n"

    for i, row in enumerate(results):
        text += f"{i+1}. {preview(row['caption'], 120)}\n"

    kb = results_keyboard(results, page, total_pages)

    send_message(peer_id, text=text, keyboard=kb)


def handle_message(event):
    """Пример простого парсера команд.
       Ожидает текст: '!поиск ключ'"""
    obj = event.object or {}
    message = obj.get('message', {})
    peer_id = message.get('peer_id')
    text = message.get('text', '').strip()

    logger.info("Сообщение от %s: %s", peer_id, text)

    if not text:
        return

    if text == "⬅️ Меню" or text == 'Начать' or text == '/старт':
        if user_state.get(peer_id):
            user_state.pop(peer_id)
        send_message(peer_id, text='Главное меню', keyboard=keyboard_menu())
        return

    if get_state(peer_id).get("state") == UserState.SEARCH_QUERY:
        handle_search_query(peer_id, text)
        return

    if text.startswith('🔍 Поиск'):
        if user_state.get(peer_id):
            user_state.pop(peer_id)
        send_message(peer_id, text="Введи поисковый запрос")
        user_state[peer_id] = {"state": UserState.SEARCH_QUERY}

    elif text.startswith('🎲 Случайный пост') or text.startswith('/рандом') or text.startswith('/случай'):
        if user_state.get(peer_id):
            user_state.pop(peer_id)
        value = db_random_post()
        if value:
            send_message(peer_id, attachment=f"wall-{PUBLIC_ID}_{value}")
        else:
            send_message(peer_id, text="Не удалось найти случайный пост 😔")

    # Простейшая команда
    elif text.lower().startswith("/поиск "):
        if user_state.get(peer_id):
            user_state.pop(peer_id)
        key = text[7:].strip()
        if not key:
            send_message(peer_id, text="Введи поисковый запрос: /поиск <слово>")
            return

        handle_search_query(peer_id, key)

    elif text.startswith('ℹ️ Помощь'):
        if user_state.get(peer_id):
            user_state.pop(peer_id)
        send_message(peer_id, text="Команды бота:\nГлавное меню: /старт\n"
                                   "Поиск по тексту: /поиск <запрос>\n"
                                   "Случайный пост: /рандом или /случай")


def stop_message_event(event):
    obj = event.object or {}
    vk.messages.sendMessageEventAnswer(
        user_id=obj["user_id"],
        peer_id=obj["peer_id"],
        event_id=obj["event_id"]
    )


def handle_event(event):
    obj = event.object or {}
    peer_id = obj.get('peer_id')
    payload_raw = obj.get("payload")
    logger.info(payload_raw)

    if isinstance(payload_raw, str):
        try:
            payload = json.loads(payload_raw)
        except Exception:
            payload = {}
    elif isinstance(payload_raw, dict):
        payload = payload_raw
    else:
        payload = {}

    cmd = payload.get("cmd")
    logger.info(cmd)
    if cmd == 'random':
        value = db_random_post()
        if value:
            send_message(peer_id, attachment=f"wall-{PUBLIC_ID}_{value}")
        else:
            send_message(peer_id, text="Не удалось найти случайный пост 😢")
        stop_message_event(event)
    elif cmd == 'open_post':
        post = payload.get('post_id')
        if post:
            send_message(peer_id, attachment=f"wall-{PUBLIC_ID}_{post}")
        stop_message_event(event)
    elif cmd == 'page':
        page = payload.get('page')
        state = get_state(peer_id)
        state['page'] = page
        query = state.get('query')
        handle_search_query(peer_id, query)
        stop_message_event(event)


def handle_wall_post(event):
    obj = event.object or {}
    post_id = obj.get("id")
    date_ts = obj.get("date")
    date = datetime.fromtimestamp(date_ts)
    attachments = obj.get("attachments", [])

    if not post_id or not date_ts:
        return

    photo_ids = []
    for attachment in attachments:
        if attachment.get("type") == 'photo':
            photo = attachment.get("photo", {})
            photo_id = photo.get("id")
            if photo_id:
                photo_ids.append(photo_id)

    if not photo_ids:
        return

    db_update_record_logs(photo_ids, post_id, date)
    logger.info("WALL_POST_NEW: post_id=%s, date=%s, photo_ids=%s", post_id, date, photo_ids)


def main():
    logger.info("Бот запущен, ожидание событий...")

    while True:
        try:
            for event in longpoll.listen():
                if event.type == VkBotEventType.MESSAGE_EVENT:
                    handle_event(event)
                elif event.type == VkBotEventType.MESSAGE_NEW:
                    handle_message(event)

                elif event.type == VkBotEventType.WALL_POST_NEW:
                    handle_wall_post(event)
        except Exception as e:
            logger.exception("Ошибка в longpoll, повтор через 5 сек: %s", e)
            time.sleep(5)


# Press the green button in the gutter to run the script.
if __name__ == '__main__':
    main()

# See PyCharm help at https://www.jetbrains.com/help/pycharm/
