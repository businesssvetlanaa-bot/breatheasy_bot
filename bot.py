#!/usr/bin/env python3
"""BreatheEasy Bot — мониторинг Telegram-каналов с ИИ-дайджестом."""

import asyncio
import logging
import os
import sqlite3
from datetime import datetime, timedelta, timezone

import httpx
from anthropic import AsyncAnthropic
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

load_dotenv()

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# ── Конфигурация ──────────────────────────────────────────────────────────────

BOT_TOKEN  = os.getenv("BOT_TOKEN")
CLAUDE_KEY = os.getenv("CLAUDE_API_KEY")
DB_PATH    = "breatheasy.db"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    )
}

# Состояния диалога
(MAIN_MENU, ADDING_CHANNEL, REMOVING_CHANNEL, SEARCHING, SETTINGS_MENU) = range(5)

DEFAULT_KEYWORDS = [
    "аффирмации", "аффирмация", "медитация", "медитации",
    "мотивация", "саморазвитие", "осознанность",
    "позитивное мышление", "вдохновение", "практика",
    "дыхание", "благодарность", "mindfulness", "affirmation", "meditation",
]

PERIOD_DAYS  = {"day": 1,  "week": 7,  "month": 30}
PERIOD_LABEL = {"day": "сегодня", "week": "за неделю", "month": "за месяц"}

anthropic_client = AsyncAnthropic(api_key=CLAUDE_KEY)


# ── База данных ───────────────────────────────────────────────────────────────

def init_db() -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS channels (
                id        INTEGER PRIMARY KEY AUTOINCREMENT,
                username  TEXT UNIQUE NOT NULL,
                title     TEXT,
                added_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS keywords (
                id      INTEGER PRIMARY KEY AUTOINCREMENT,
                keyword TEXT UNIQUE NOT NULL
            );
            CREATE TABLE IF NOT EXISTS settings (
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
        """)
        if conn.execute("SELECT COUNT(*) FROM keywords").fetchone()[0] == 0:
            conn.executemany(
                "INSERT OR IGNORE INTO keywords (keyword) VALUES (?)",
                [(kw,) for kw in DEFAULT_KEYWORDS],
            )
        conn.execute("INSERT OR IGNORE INTO settings VALUES ('max_posts_per_channel', '10')")
        conn.commit()


def db_channels() -> list:
    with sqlite3.connect(DB_PATH) as conn:
        return conn.execute(
            "SELECT username, title FROM channels ORDER BY added_at DESC"
        ).fetchall()


def db_add_channel(username: str, title: str) -> bool:
    try:
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute("INSERT INTO channels (username, title) VALUES (?, ?)", (username, title))
        return True
    except sqlite3.IntegrityError:
        return False


def db_remove_channel(username: str) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("DELETE FROM channels WHERE username = ?", (username,))


def db_keywords() -> list:
    with sqlite3.connect(DB_PATH) as conn:
        return [r[0] for r in conn.execute("SELECT keyword FROM keywords ORDER BY keyword")]


def db_setting(key: str, default: str = "") -> str:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row[0] if row else default


# ── Парсинг Telegram-каналов ──────────────────────────────────────────────────

async def fetch_channel_info(username: str) -> tuple:
    """Проверяет канал и возвращает (существует, название)."""
    url = f"https://t.me/s/{username}"
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=15) as client:
            resp = await client.get(url, headers=HEADERS)
            if resp.status_code != 200:
                return False, ""
            soup = BeautifulSoup(resp.text, "html.parser")
            title_el = soup.select_one(".tgme_channel_info_header_title")
            if not title_el:
                return False, ""
            title = title_el.get_text(strip=True)
            return True, title
    except Exception as e:
        logger.warning("fetch_channel_info @%s: %s", username, e)
        return False, ""


async def fetch_posts(
    username: str,
    title: str,
    since: datetime,
    keywords: list,
    limit: int,
) -> list:
    """Возвращает посты канала, подходящие по дате и ключевым словам."""
    url = f"https://t.me/s/{username}"
    posts = []
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=15) as client:
            resp = await client.get(url, headers=HEADERS)
            if resp.status_code != 200:
                return []

        soup = BeautifulSoup(resp.text, "html.parser")
        messages = soup.select(".tgme_widget_message")

        for msg in reversed(messages):
            text_el = msg.select_one(".tgme_widget_message_text")
            date_el = msg.select_one(".tgme_widget_message_date time")
            link_el = msg.select_one(".tgme_widget_message_date a")

            if not text_el or not date_el:
                continue

            text = text_el.get_text(separator="\n", strip=True)
            if not text:
                continue

            date_str = date_el.get("datetime", "")
            try:
                post_dt = datetime.fromisoformat(date_str)
                if post_dt.tzinfo:
                    post_dt = post_dt.astimezone(timezone.utc).replace(tzinfo=None)
            except Exception:
                continue

            if post_dt < since:
                continue

            if keywords and not any(kw.lower() in text.lower() for kw in keywords):
                continue

            link = link_el["href"] if link_el else f"https://t.me/{username}"
            posts.append({
                "channel":       username,
                "channel_title": title or username,
                "text":          text[:1500],
                "date":          post_dt.strftime("%d.%m.%Y"),
                "link":          link,
            })

            if len(posts) >= limit:
                break

    except Exception as e:
        logger.warning("fetch_posts @%s: %s", username, e)

    return posts


async def search_posts(username: str, title: str, keyword: str, limit: int = 3) -> list:
    """Ищет посты по ключевому слову (последние ~30 постов канала)."""
    since = datetime.utcnow() - timedelta(days=365)
    return await fetch_posts(username, title, since, [keyword], limit)


# ── Клавиатуры ────────────────────────────────────────────────────────────────

def main_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📡 Каналы",   callback_data="channels"),
            InlineKeyboardButton("📰 Дайджест", callback_data="digest"),
        ],
        [
            InlineKeyboardButton("🔍 Поиск",      callback_data="search"),
            InlineKeyboardButton("⚙️ Настройки", callback_data="settings"),
        ],
    ])


def back_kb(to: str = "cancel") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("« Назад", callback_data=to)]])


# ── /start ────────────────────────────────────────────────────────────────────

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_text(
        "🌿 *BreatheEasy Bot*\n\n"
        "Слежу за Telegram-каналами об аффирмациях, медитациях и мотивации. "
        "Собираю посты и делаю краткие ИИ-саммари через Claude.\n\n"
        "Выберите действие:",
        reply_markup=main_kb(),
        parse_mode="Markdown",
    )
    return MAIN_MENU


# ── Каналы ────────────────────────────────────────────────────────────────────

async def channels_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()

    channels = db_channels()
    body = (
        "\n".join(f"• @{u} — {t or u}" for u, t in channels)
        if channels else "_Список пуст. Добавьте первый канал!_"
    )
    await query.edit_message_text(
        f"📡 *Мои каналы*\n\n{body}",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("➕ Добавить канал", callback_data="add_channel")],
            [InlineKeyboardButton("➖ Удалить канал",  callback_data="remove_menu")],
            [InlineKeyboardButton("« Назад",           callback_data="cancel")],
        ]),
        parse_mode="Markdown",
    )
    return MAIN_MENU


async def add_channel_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    await query.edit_message_text(
        "📡 Введите username канала:\n\n"
        "Например: `meditation_daily` или `@meditation_daily`\n\n"
        "_Работает только с публичными каналами._",
        reply_markup=back_kb("cancel"),
        parse_mode="Markdown",
    )
    return ADDING_CHANNEL


async def add_channel_receive(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    username = update.message.text.strip().lstrip("@")
    msg = await update.message.reply_text("⏳ Проверяю канал...")

    exists, title = await fetch_channel_info(username)

    if not exists:
        await msg.edit_text(
            f"❌ Канал `@{username}` не найден или приватный.\n\n"
            "Убедитесь, что канал публичный и username написан верно.",
            parse_mode="Markdown",
        )
    elif db_add_channel(username, title):
        await msg.edit_text(
            f"✅ Канал *{title}* (`@{username}`) добавлен!",
            parse_mode="Markdown",
        )
    else:
        await msg.edit_text(f"⚠️ Канал `@{username}` уже есть в списке.", parse_mode="Markdown")

    await update.message.reply_text("Главное меню:", reply_markup=main_kb())
    return MAIN_MENU


async def remove_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()

    channels = db_channels()
    if not channels:
        await query.edit_message_text("📡 Список пуст.", reply_markup=back_kb("channels"))
        return MAIN_MENU

    buttons = [
        [InlineKeyboardButton(f"✖ @{u} — {t or u}", callback_data=f"del_{u}")]
        for u, t in channels
    ]
    buttons.append([InlineKeyboardButton("« Назад", callback_data="channels")])
    await query.edit_message_text(
        "➖ Выберите канал для удаления:",
        reply_markup=InlineKeyboardMarkup(buttons),
    )
    return REMOVING_CHANNEL


async def remove_channel_do(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()

    username = query.data[4:]
    db_remove_channel(username)
    await query.edit_message_text(
        f"✅ Канал `@{username}` удалён.\n\nГлавное меню:",
        reply_markup=main_kb(),
        parse_mode="Markdown",
    )
    return MAIN_MENU


# ── Дайджест ──────────────────────────────────────────────────────────────────

async def digest_period_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    await query.edit_message_text(
        "📰 *Дайджест*\n\nВыберите период:",
        reply_markup=InlineKeyboardMarkup([
            [
                InlineKeyboardButton("📅 Сегодня", callback_data="digest_day"),
                InlineKeyboardButton("📅 Неделя",  callback_data="digest_week"),
            ],
            [InlineKeyboardButton("📅 Месяц", callback_data="digest_month")],
            [InlineKeyboardButton("« Назад",  callback_data="cancel")],
        ]),
        parse_mode="Markdown",
    )
    return MAIN_MENU


async def digest_generate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()

    period = query.data[7:]
    days   = PERIOD_DAYS[period]
    label  = PERIOD_LABEL[period]

    channels = db_channels()
    if not channels:
        await query.edit_message_text(
            "❌ Нет каналов. Добавьте их через 📡 Каналы.",
            reply_markup=main_kb(),
        )
        return MAIN_MENU

    await query.edit_message_text(
        f"⏳ Собираю посты {label} из {len(channels)} каналов...\nЭто займёт ~10–30 секунд."
    )

    keywords   = db_keywords()
    since      = datetime.utcnow() - timedelta(days=days)
    max_per_ch = int(db_setting("max_posts_per_channel", "10"))
    all_posts  = []

    for username, title in channels:
        posts = await fetch_posts(username, title, since, keywords, max_per_ch)
        all_posts.extend(posts)
        await asyncio.sleep(0.5)  # небольшая пауза между запросами

    if not all_posts:
        await context.bot.send_message(
            query.message.chat_id,
            f"📭 Нет подходящих постов {label}.\n\n"
            "Попробуйте другой период или добавьте больше каналов.",
            reply_markup=main_kb(),
        )
        return MAIN_MENU

    await context.bot.send_message(
        query.message.chat_id,
        f"✅ Найдено {len(all_posts)} постов. Генерирую ИИ-саммари...",
    )

    items = []
    for i, post in enumerate(all_posts[:15], 1):
        summary = await summarize_post(post["text"])
        items.append(
            f"*{i}. {post['channel_title']}* | {post['date']}\n"
            f"{summary}\n"
            f"[→ Оригинал]({post['link']})"
        )

    overall = await summarize_digest(all_posts, label)
    header  = f"📰 *Дайджест {label}*\n_{len(all_posts)} постов из {len(channels)} каналов_\n\n"
    footer  = f"\n\n---\n📊 *Итоговая сводка:*\n{overall}"

    await send_chunked(context.bot, query.message.chat_id, header, items, footer)
    await context.bot.send_message(query.message.chat_id, "Главное меню:", reply_markup=main_kb())
    return MAIN_MENU


async def summarize_post(text: str) -> str:
    try:
        resp = await anthropic_client.messages.create(
            model="claude-sonnet-4-20250514",
            max_tokens=200,
            messages=[{
                "role": "user",
                "content": (
                    "Напиши краткое резюме поста в 2–3 предложения на русском языке. "
                    "Выдели главную мысль и практическую ценность:\n\n" + text
                ),
            }],
        )
        return resp.content[0].text.strip()
    except Exception as e:
        logger.error("Claude summarize_post: %s", e)
        return text[:300] + "…"


async def summarize_digest(posts: list, period: str) -> str:
    try:
        combined = "\n---\n".join(p["text"][:400] for p in posts[:8])
        resp = await anthropic_client.messages.create(
            model="claude-sonnet-4-20250514",
            max_tokens=400,
            messages=[{
                "role": "user",
                "content": (
                    f"Ты анализируешь Telegram-посты об аффирмациях, медитациях и мотивации {period}. "
                    "Напиши итоговую сводку в 3–5 предложений: главные темы, ключевая идея, "
                    "что объединяет эти посты:\n\n" + combined
                ),
            }],
        )
        return resp.content[0].text.strip()
    except Exception as e:
        logger.error("Claude summarize_digest: %s", e)
        return "Не удалось создать итоговую сводку."


async def send_chunked(bot, chat_id: int, header: str, items: list, footer: str) -> None:
    MAX = 4000
    current = header
    for item in items:
        block = item + "\n\n"
        if len(current) + len(block) > MAX:
            await bot.send_message(
                chat_id, current,
                parse_mode="Markdown",
                disable_web_page_preview=True,
            )
            current = block
        else:
            current += block
    await bot.send_message(
        chat_id, current + footer,
        parse_mode="Markdown",
        disable_web_page_preview=True,
    )


# ── Поиск ─────────────────────────────────────────────────────────────────────

async def search_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    await query.edit_message_text(
        "🔍 Введите слово для поиска по всем каналам:",
        reply_markup=back_kb("cancel"),
    )
    return SEARCHING


async def search_do(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    keyword  = update.message.text.strip()
    channels = db_channels()

    if not channels:
        await update.message.reply_text(
            "❌ Нет каналов. Добавьте их через 📡 Каналы.",
            reply_markup=main_kb(),
        )
        return MAIN_MENU

    msg = await update.message.reply_text(f"🔍 Ищу «{keyword}» по {len(channels)} каналам...")
    results = []

    for username, title in channels:
        found = await search_posts(username, title, keyword, limit=3)
        results.extend(found)
        await asyncio.sleep(0.5)

    if not results:
        await msg.edit_text(f"📭 По запросу «{keyword}» ничего не найдено.")
    else:
        lines = []
        for r in results[:10]:
            lines.append(
                f"*{r['channel_title']}* | {r['date']}\n"
                f"{r['text'][:200]}…\n"
                f"[Читать]({r['link']})"
            )
        text = f"🔍 *«{keyword}»* — найдено {len(results)} постов:\n\n" + "\n\n".join(lines)
        await msg.edit_text(text, parse_mode="Markdown", disable_web_page_preview=True)

    await update.message.reply_text("Главное меню:", reply_markup=main_kb())
    return MAIN_MENU


# ── Настройки ─────────────────────────────────────────────────────────────────

async def settings_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()

    keywords  = db_keywords()
    max_posts = db_setting("max_posts_per_channel", "10")
    preview   = ", ".join(keywords[:8]) + ("…" if len(keywords) > 8 else "")

    await query.edit_message_text(
        f"⚙️ *Настройки*\n\n"
        f"📌 Постов на канал: `{max_posts}`\n"
        f"🔑 Ключевых слов: {len(keywords)}\n\n"
        f"_{preview}_",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("📋 Все ключевые слова", callback_data="show_keywords")],
            [InlineKeyboardButton("« Назад",               callback_data="cancel")],
        ]),
        parse_mode="Markdown",
    )
    return SETTINGS_MENU


async def show_keywords(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()

    keywords = db_keywords()
    text = "🔑 *Ключевые слова:*\n\n" + "\n".join(f"• {kw}" for kw in keywords)
    await query.edit_message_text(text, reply_markup=back_kb("settings"), parse_mode="Markdown")
    return SETTINGS_MENU


# ── Отмена ────────────────────────────────────────────────────────────────────

async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    await query.edit_message_text("Главное меню:", reply_markup=main_kb())
    return MAIN_MENU


# ── Запуск ────────────────────────────────────────────────────────────────────

async def main() -> None:
    init_db()

    print("=" * 50)
    print("🌿 BreatheEasy Bot")
    print("=" * 50)

    app = Application.builder().token(BOT_TOKEN).build()

    conv = ConversationHandler(
        entry_points=[CommandHandler("start", cmd_start)],
        states={
            MAIN_MENU: [
                CallbackQueryHandler(channels_menu,      pattern="^channels$"),
                CallbackQueryHandler(add_channel_prompt, pattern="^add_channel$"),
                CallbackQueryHandler(remove_menu,        pattern="^remove_menu$"),
                CallbackQueryHandler(remove_channel_do,  pattern="^del_"),
                CallbackQueryHandler(digest_period_menu, pattern="^digest$"),
                CallbackQueryHandler(digest_generate,    pattern="^digest_(day|week|month)$"),
                CallbackQueryHandler(search_prompt,      pattern="^search$"),
                CallbackQueryHandler(settings_menu,      pattern="^settings$"),
                CallbackQueryHandler(cancel,             pattern="^cancel$"),
            ],
            ADDING_CHANNEL: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, add_channel_receive),
                CallbackQueryHandler(cancel, pattern="^cancel$"),
            ],
            REMOVING_CHANNEL: [
                CallbackQueryHandler(remove_channel_do, pattern="^del_"),
                CallbackQueryHandler(channels_menu,     pattern="^channels$"),
                CallbackQueryHandler(cancel,            pattern="^cancel$"),
            ],
            SEARCHING: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, search_do),
                CallbackQueryHandler(cancel, pattern="^cancel$"),
            ],
            SETTINGS_MENU: [
                CallbackQueryHandler(show_keywords, pattern="^show_keywords$"),
                CallbackQueryHandler(settings_menu, pattern="^settings$"),
                CallbackQueryHandler(cancel,        pattern="^cancel$"),
            ],
        },
        fallbacks=[CommandHandler("start", cmd_start)],
        per_message=False,
    )
    app.add_handler(conv)

    print("🚀 Бот запущен! Напишите /start вашему боту в Telegram.")
    print("   Для остановки нажмите Ctrl+C\n")

    async with app:
        await app.start()
        await app.updater.start_polling()
        try:
            await asyncio.Event().wait()
        except (KeyboardInterrupt, SystemExit):
            pass
        finally:
            await app.updater.stop()
            await app.stop()

    print("\n👋 Бот остановлен.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
