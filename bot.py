#!/usr/bin/env python3
"""BreatheEasy Bot — мониторинг Telegram-каналов с ИИ-дайджестом."""

import asyncio
import logging
import os
import sqlite3
from datetime import datetime, timedelta

from anthropic import AsyncAnthropic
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
from telethon import TelegramClient
from telethon.errors import ChannelPrivateError, UsernameNotOccupiedError

load_dotenv()

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# ── Конфигурация ──────────────────────────────────────────────────────────────

BOT_TOKEN   = os.getenv("BOT_TOKEN")
API_ID      = int(os.getenv("TELEGRAM_API_ID", "0"))
API_HASH    = os.getenv("TELEGRAM_API_HASH", "")
CLAUDE_KEY  = os.getenv("CLAUDE_API_KEY")
DB_PATH     = "breatheasy.db"

# Состояния диалога (ConversationHandler)
(MAIN_MENU, ADDING_CHANNEL, REMOVING_CHANNEL, SEARCHING, SETTINGS_MENU) = range(5)

DEFAULT_KEYWORDS = [
    "аффирмации", "аффирмация", "медитация", "медитации",
    "мотивация", "саморазвитие", "осознанность",
    "позитивное мышление", "вдохновение", "практика",
    "дыхание", "благодарность", "mindfulness", "affirmation", "meditation",
]

PERIOD_DAYS  = {"day": 1,  "week": 7, "month": 30}
PERIOD_LABEL = {"day": "сегодня", "week": "за неделю", "month": "за месяц"}

# Глобальные клиенты
anthropic_client = AsyncAnthropic(api_key=CLAUDE_KEY)
telethon_client  = TelegramClient("breatheasy_session", API_ID, API_HASH)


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


# ── Вспомогательные функции ───────────────────────────────────────────────────

async def ensure_connected() -> None:
    if not telethon_client.is_connected():
        await telethon_client.connect()


async def send_menu(update: Update, text: str = "Главное меню:") -> int:
    if update.callback_query:
        await update.callback_query.edit_message_text(text, reply_markup=main_kb())
    else:
        await update.message.reply_text(text, reply_markup=main_kb())
    return MAIN_MENU


# ── /start ────────────────────────────────────────────────────────────────────

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_text(
        "🌿 *BreatheEasy Bot*\n\n"
        "Слежу за Telegram-каналами об аффирмациях, медитациях и мотивации. "
        "Собираю посты и делаю краткие ИИ-саммари.\n\n"
        "Выберите действие:",
        reply_markup=main_kb(),
        parse_mode="Markdown",
    )
    return MAIN_MENU


# ── Управление каналами ───────────────────────────────────────────────────────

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
            [InlineKeyboardButton("➕ Добавить канал",  callback_data="add_channel")],
            [InlineKeyboardButton("➖ Удалить канал",   callback_data="remove_menu")],
            [InlineKeyboardButton("« Назад",            callback_data="cancel")],
        ]),
        parse_mode="Markdown",
    )
    return MAIN_MENU


async def add_channel_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    await query.edit_message_text(
        "📡 Введите username канала:\n\nНапример: `meditaciya` или `@meditaciya`\n\n"
        "_Бот должен иметь доступ к каналу (публичный или вы подписаны)._",
        reply_markup=back_kb("cancel"),
        parse_mode="Markdown",
    )
    return ADDING_CHANNEL


async def add_channel_receive(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    username = update.message.text.strip().lstrip("@")
    msg = await update.message.reply_text("⏳ Проверяю канал...")

    try:
        await ensure_connected()
        entity = await telethon_client.get_entity(username)
        title = getattr(entity, "title", username)

        if db_add_channel(username, title):
            text = f"✅ Канал *{title}* (`@{username}`) добавлен!"
        else:
            text = f"⚠️ Канал `@{username}` уже есть в списке."

    except (UsernameNotOccupiedError, ValueError):
        text = f"❌ Канал `@{username}` не найден. Проверьте username."
    except ChannelPrivateError:
        text = f"❌ Канал `@{username}` приватный — доступ закрыт."
    except Exception as e:
        logger.error("add_channel error: %s", e)
        text = "❌ Не удалось добавить канал. Попробуйте ещё раз."

    await msg.edit_text(text, parse_mode="Markdown")
    await update.message.reply_text("Главное меню:", reply_markup=main_kb())
    return MAIN_MENU


async def remove_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()

    channels = db_channels()
    if not channels:
        await query.edit_message_text(
            "📡 Список каналов пуст.", reply_markup=back_kb("channels")
        )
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

    username = query.data[4:]  # убираем префикс "del_"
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
        "📰 *Дайджест*\n\nВыберите период для сбора постов:",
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

    period = query.data[7:]  # убираем "digest_"
    days   = PERIOD_DAYS[period]
    label  = PERIOD_LABEL[period]

    channels = db_channels()
    if not channels:
        await query.edit_message_text(
            "❌ Нет каналов. Добавьте их через 📡 Каналы.",
            reply_markup=main_kb(),
        )
        return MAIN_MENU

    await query.edit_message_text(f"⏳ Собираю посты {label}... Это займёт несколько секунд.")

    keywords      = db_keywords()
    since         = datetime.utcnow() - timedelta(days=days)
    max_per_ch    = int(db_setting("max_posts_per_channel", "10"))
    all_posts     = []

    try:
        await ensure_connected()
        for username, title in channels:
            posts = await fetch_posts(username, title, since, keywords, max_per_ch)
            all_posts.extend(posts)
    except Exception as e:
        logger.error("Telethon fetch error: %s", e)
        await context.bot.send_message(
            query.message.chat_id,
            "❌ Ошибка Telethon. Проверьте соединение.",
            reply_markup=main_kb(),
        )
        return MAIN_MENU

    if not all_posts:
        await context.bot.send_message(
            query.message.chat_id,
            f"📭 Нет постов по теме {label}. Попробуйте другой период.",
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
            f"[→ Читать оригинал]({post['link']})"
        )

    overall = await summarize_digest(all_posts, label)
    header  = f"📰 *Дайджест {label}*\n_{len(all_posts)} постов из {len(channels)} каналов_\n\n"
    footer  = f"\n\n---\n📊 *Итоговая сводка:*\n{overall}"

    await send_chunked(context.bot, query.message.chat_id, header, items, footer)
    await context.bot.send_message(query.message.chat_id, "Главное меню:", reply_markup=main_kb())
    return MAIN_MENU


async def fetch_posts(
    username: str,
    title: str,
    since: datetime,
    keywords: list,
    limit: int,
) -> list:
    posts = []
    try:
        entity = await telethon_client.get_entity(username)
        async for msg in telethon_client.iter_messages(entity, limit=300):
            if msg.date.replace(tzinfo=None) < since:
                break
            if not msg.message:
                continue
            if any(kw.lower() in msg.message.lower() for kw in keywords):
                posts.append({
                    "channel":       username,
                    "channel_title": title or username,
                    "text":          msg.message[:1500],
                    "date":          msg.date.strftime("%d.%m.%Y"),
                    "link":          f"https://t.me/{username}/{msg.id}",
                })
                if len(posts) >= limit:
                    break
    except Exception as e:
        logger.warning("Cannot fetch @%s: %s", username, e)
    return posts


async def summarize_post(text: str) -> str:
    try:
        resp = await anthropic_client.messages.create(
            model="claude-sonnet-4-20250514",
            max_tokens=200,
            messages=[{
                "role": "user",
                "content": (
                    "Напиши краткое резюме поста в 2–3 предложения на русском языке. "
                    "Выдели главную мысль и практическую ценность для читателя:\n\n" + text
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
                    "Напиши итоговую сводку в 3–5 предложений: какие темы были популярны, "
                    "что объединяет эти посты, главная идея периода:\n\n" + combined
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
        "🔍 Введите ключевое слово для поиска по всем каналам:",
        reply_markup=back_kb("cancel"),
    )
    return SEARCHING


async def search_do(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    keyword  = update.message.text.strip()
    channels = db_channels()

    if not channels:
        await update.message.reply_text(
            "❌ Нет каналов для поиска. Добавьте их через 📡 Каналы.",
            reply_markup=main_kb(),
        )
        return MAIN_MENU

    msg = await update.message.reply_text(f"🔍 Ищу «{keyword}» по {len(channels)} каналам...")
    results = []

    try:
        await ensure_connected()
        for username, title in channels:
            try:
                async for m in telethon_client.iter_messages(username, search=keyword, limit=3):
                    if m.message:
                        results.append({
                            "channel_title": title or username,
                            "username":      username,
                            "text":          m.message[:250],
                            "date":          m.date.strftime("%d.%m.%Y"),
                            "link":          f"https://t.me/{username}/{m.id}",
                        })
            except Exception as e:
                logger.warning("Search @%s: %s", username, e)
    except Exception as e:
        logger.error("Telethon search: %s", e)

    if not results:
        await msg.edit_text(
            f"📭 По запросу «{keyword}» ничего не найдено.\n\nГлавное меню:",
        )
    else:
        lines = []
        for r in results[:10]:
            lines.append(
                f"*{r['channel_title']}* | {r['date']}\n"
                f"{r['text']}…\n"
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
        f"📌 Постов на канал в дайджесте: `{max_posts}`\n"
        f"🔑 Ключевых слов для фильтра: {len(keywords)}\n\n"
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
    text = "🔑 *Ключевые слова для фильтрации:*\n\n" + "\n".join(f"• {kw}" for kw in keywords)
    await query.edit_message_text(
        text,
        reply_markup=back_kb("settings"),
        parse_mode="Markdown",
    )
    return SETTINGS_MENU


# ── Отмена / Назад ────────────────────────────────────────────────────────────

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
    print("🔐 Подключаю Telethon...")
    print("   (При первом запуске введите номер телефона и код из Telegram)")
    await telethon_client.start()
    print("✅ Telethon подключён!")
    print()

    app = Application.builder().token(BOT_TOKEN).build()

    conv = ConversationHandler(
        entry_points=[CommandHandler("start", cmd_start)],
        states={
            MAIN_MENU: [
                CallbackQueryHandler(channels_menu,       pattern="^channels$"),
                CallbackQueryHandler(add_channel_prompt,  pattern="^add_channel$"),
                CallbackQueryHandler(remove_menu,         pattern="^remove_menu$"),
                CallbackQueryHandler(remove_channel_do,   pattern="^del_"),
                CallbackQueryHandler(digest_period_menu,  pattern="^digest$"),
                CallbackQueryHandler(digest_generate,     pattern="^digest_(day|week|month)$"),
                CallbackQueryHandler(search_prompt,       pattern="^search$"),
                CallbackQueryHandler(settings_menu,       pattern="^settings$"),
                CallbackQueryHandler(cancel,              pattern="^cancel$"),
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
                CallbackQueryHandler(show_keywords,  pattern="^show_keywords$"),
                CallbackQueryHandler(settings_menu,  pattern="^settings$"),
                CallbackQueryHandler(cancel,         pattern="^cancel$"),
            ],
        },
        fallbacks=[CommandHandler("start", cmd_start)],
        per_message=False,
    )
    app.add_handler(conv)

    print("🚀 Бот запущен! Откройте Telegram и напишите /start вашему боту.")
    print("   Для остановки нажмите Ctrl+C")
    print()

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

    await telethon_client.disconnect()
    print("\n👋 Бот остановлен.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
