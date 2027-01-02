import asyncio
import html
import logging
import os
import random
import shutil
import sqlite3
import time

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import BaseFilter, Command
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    BotCommand,
    User,
)


TOKEN = os.getenv("BOT_TOKEN", "8209179518:AAGSpIUPyX_xkuIoRk9JO_rQ5cIKTNcdavE")
ADMIN_CHAT_ID = -1004357922455

MESSAGE_REWARD = 2
REWARD_COOLDOWN = 10
MILESTONE_MESSAGES = 100
MILESTONE_REWARD = 50
FARM_MIN, FARM_MAX = 2, 200
FARM_COOLDOWN = 4 * 60 * 60
MAX_COINS = 2**63 - 1
BACKUP_EVERY = 6 * 60 * 60
BACKUPS_KEEP = 40
AUTO_RESTORE = True
TOP_PAGE_SIZE = 40
MEMBER_CACHE_TTL = 30 * 60

SHOP = {
    "prize": ("🎨 Любая награда", "Любая награда", 100,
              "Любая награда на ваш выбор — по согласованию с администрацией."),
    "role": ("🎭 Смена роли", "Смена роли", 500,
             "Смена вашей текущей роли в чате на другую."),
    "pin": ("📌 Закреп сообщения", "Закреп сообщения", 550,
            "Админы закрепят ваше сообщение в чате."),
    "varn": ("⛔️ Снятие варна", "Снятие варна", 1000,
             "Админы снимут с вас одно предупреждение (варн)."),
    "tag": ("🏷 Свой тег/префикс", "Кастомный тег", 1500,
            "Собственный тег или префикс рядом с вашим именем в чате."),
    "rest": ("🛡 Одноразовый рест", "Одноразовый рест", 1750,
             "Один раз на этой неделе защитит вас от чистки: вы не получите ни варн, ни бан."),
    "vip": ("💎 VIP-роль", "VIP статус", 3000,
            "Статус VIP в чате: особая роль и отметка рядом с вашим именем. Привилегии могут меняться."),
    "art": ("🖌 Арт от Ториэль", "Арт от Ториэль", 10000,
            "Покупая это, Тори нарисует вашу роль."),
}
SHOP = dict(sorted(SHOP.items(), key=lambda item: item[1][2]))


logging.basicConfig(level=logging.INFO)

bot = Bot(token=TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()


def pick_data_dir() -> str:
    folder = os.path.join(os.path.expanduser("~"), ".iriski_bot")
    try:
        os.makedirs(folder, exist_ok=True)
        probe = os.path.join(folder, ".write_test")
        with open(probe, "w"):
            pass
        os.remove(probe)
        return folder
    except OSError:
        return os.path.dirname(os.path.abspath(__file__))


DB_PATH = os.getenv("DB_PATH") or os.path.join(pick_data_dir(), "economy.db")
if not os.path.exists(DB_PATH):
    for legacy in (
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "economy.db"),
        os.path.abspath("economy.db"),
    ):
        if os.path.exists(legacy):
            shutil.copy2(legacy, DB_PATH)
            break
BACKUP_DIR = os.path.join(os.path.dirname(DB_PATH), "backups")

db = sqlite3.connect(DB_PATH)
db.row_factory = sqlite3.Row

def ensure_schema() -> None:
    db.execute("""
    CREATE TABLE IF NOT EXISTS users (
        user_id INTEGER,
        chat_id INTEGER,
        username TEXT,
        full_name TEXT,
        coins INTEGER DEFAULT 0,
        messages INTEGER DEFAULT 0,
        last_farm INTEGER DEFAULT 0,
        nick TEXT,
        PRIMARY KEY (user_id, chat_id)
    )
    """)
    db.execute("""
    CREATE TABLE IF NOT EXISTS top_excluded (
        user_id INTEGER PRIMARY KEY
    )
    """)
    db.execute("""
    CREATE TABLE IF NOT EXISTS purchases (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER,
        chat_id INTEGER,
        item TEXT,
        price INTEGER,
        status TEXT DEFAULT 'pending',
        created INTEGER
    )
    """)

    _columns = {row["name"] for row in db.execute("PRAGMA table_info(users)")}
    if "full_name" not in _columns:
        db.execute("ALTER TABLE users ADD COLUMN full_name TEXT")
    if "last_farm" not in _columns:
        db.execute("ALTER TABLE users ADD COLUMN last_farm INTEGER DEFAULT 0")
    if "nick" not in _columns:
        db.execute("ALTER TABLE users ADD COLUMN nick TEXT")
    db.commit()


ensure_schema()

last_reward: dict[tuple[int, int], float] = {}


def count_users(connection: sqlite3.Connection) -> int:
    return connection.execute("SELECT COUNT(*) FROM users").fetchone()[0]


def list_backups() -> list[str]:
    if not os.path.isdir(BACKUP_DIR):
        return []
    return sorted(f for f in os.listdir(BACKUP_DIR) if f.startswith("economy_") and f.endswith(".db"))


def make_backup() -> str | None:
    if count_users(db) == 0:
        return None
    os.makedirs(BACKUP_DIR, exist_ok=True)
    path = os.path.join(BACKUP_DIR, time.strftime("economy_%Y-%m-%d_%H-%M-%S.db"))
    target = sqlite3.connect(path)
    try:
        db.backup(target)
    finally:
        target.close()
    for old in list_backups()[:-BACKUPS_KEEP]:
        os.remove(os.path.join(BACKUP_DIR, old))
    return path


def restore_from(path: str) -> int:
    users = backup_users(path)
    if users == 0:
        return 0
    source = sqlite3.connect(path)
    try:
        source.backup(db)
    finally:
        source.close()
    ensure_schema()
    return users


def backup_users(path: str) -> int:
    try:
        connection = sqlite3.connect(path)
        try:
            return count_users(connection)
        finally:
            connection.close()
    except sqlite3.Error:
        return 0


def get_user(user: User, chat_id: int) -> sqlite3.Row:
    db.execute(
        "INSERT OR IGNORE INTO users (user_id, chat_id, username, full_name) VALUES (?, ?, ?, ?)",
        (user.id, chat_id, user.username, user.full_name),
    )
    db.execute(
        "UPDATE users SET username = ?, full_name = ? "
        "WHERE user_id = ? AND chat_id = ? AND (username IS NOT ? OR full_name IS NOT ?)",
        (user.username, user.full_name, user.id, chat_id, user.username, user.full_name),
    )
    db.commit()
    return db.execute(
        "SELECT * FROM users WHERE user_id = ? AND chat_id = ?", (user.id, chat_id)
    ).fetchone()


def display_name(user: User) -> str:
    return html.escape(f"@{user.username}" if user.username else user.full_name)


def nick_link(user_id: int, nick: str) -> str:
    return f'<a href="tg://user?id={user_id}">{html.escape(nick)}</a>'


def shown_name(user: User, chat_id: int) -> str:
    row = db.execute(
        "SELECT nick FROM users WHERE user_id = ? AND chat_id = ?", (user.id, chat_id)
    ).fetchone()
    if row and row["nick"]:
        return nick_link(user.id, row["nick"])
    return display_name(user)


NICK_MIN, NICK_MAX = 2, 32


def check_nick(nick: str) -> str | None:
    if "\n" in nick:
        return "Ник должен быть в одну строку."
    if not NICK_MIN <= len(nick) <= NICK_MAX:
        return f"Длина ника — от {NICK_MIN} до {NICK_MAX} символов."
    lowered = nick.casefold()
    if "@" in nick or nick.startswith("/") or "http" in lowered or "t.me" in lowered:
        return "В нике нельзя использовать «@», ссылки и «/» в начале."
    return None


def nick_taken(nick: str, chat_id: int, user_id: int) -> bool:
    rows = db.execute(
        "SELECT user_id, nick FROM users WHERE chat_id = ? AND nick IS NOT NULL", (chat_id,)
    ).fetchall()
    return any(r["user_id"] != user_id and r["nick"].casefold() == nick.casefold() for r in rows)


def mention_by_id(user_id: int, chat_id: int) -> str:
    row = db.execute(
        "SELECT username, full_name FROM users WHERE user_id = ? AND chat_id = ?", (user_id, chat_id)
    ).fetchone()
    name = "покупатель"
    if row:
        name = f"@{row['username']}" if row["username"] else (row["full_name"] or name)
    return f'<a href="tg://user?id={user_id}">{html.escape(name)}</a>'


def fmt_left(seconds: int) -> str:
    seconds = max(0, int(seconds))
    return f"{seconds // 3600} ч {seconds % 3600 // 60} мин"


def normalize(text: str) -> str:
    return " ".join(text.casefold().split())


class Cmd(BaseFilter):

    def __init__(self, *names: str, takes_args: bool = False, caption: bool = False):
        self.names = tuple(n.casefold() for n in names)
        self.takes_args = takes_args
        self.caption = caption

    async def __call__(self, message: Message):
        if not message.text:
            return False
        if self.caption:
            first_line, _, rest = message.text.partition("\n")
            note = rest.strip()
        else:
            first_line, note = message.text, ""
        t = normalize(first_line)
        for name in self.names:
            if t == name:
                return {"args": "", "caption": note}
            if self.takes_args and t.startswith(name + " "):
                return {"args": t[len(name) + 1:].strip(), "caption": note}
        return False


async def get_role(user_id: int, chat_id: int) -> str:
    try:
        member = await bot.get_chat_member(chat_id, user_id)
        roles = {
            "creator": "Владелец",
            "administrator": "Администратор",
            "member": "Участник",
            "restricted": "Ограничен",
            "left": "Вышел",
            "kicked": "Заблокирован",
        }
        return roles.get(member.status, "Участник")
    except Exception:
        return "Участник"


async def is_chat_admin(chat_id: int, user_id: int) -> bool:
    try:
        member = await bot.get_chat_member(chat_id, user_id)
        return member.status in ("creator", "administrator")
    except Exception:
        return False


async def is_admin(message: Message) -> bool:
    if message.sender_chat and message.sender_chat.id == message.chat.id:
        return True
    if not message.from_user:
        return False
    return await is_chat_admin(message.chat.id, message.from_user.id)


def reply_target(message: Message) -> User | None:
    reply = message.reply_to_message
    if reply is None or reply.forum_topic_created:
        return None
    target = reply.from_user
    if target is None or target.is_bot:
        return None
    return target


def parse_amount(args: str | None, allow_zero: bool = False) -> int | None:
    if not args:
        return None
    parts = args.split()
    if len(parts) != 1 or not parts[0].isascii() or not parts[0].isdigit() or len(parts[0]) > 19:
        return None
    amount = int(parts[0])
    if (amount == 0 and not allow_zero) or amount > MAX_COINS:
        return None
    return amount


async def admin_log(text: str, markup: InlineKeyboardMarkup | None = None):
    try:
        await bot.send_message(ADMIN_CHAT_ID, text, reply_markup=markup)
    except Exception as e:
        logging.warning("Не удалось отправить лог: %s", e)


async def safe_edit(callback: CallbackQuery, text: str, markup: InlineKeyboardMarkup | None):
    try:
        await callback.message.edit_text(text, reply_markup=markup)
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e):
            raise


member_cache: dict[tuple[int, int], tuple[float, bool]] = {}


async def is_active_member(chat_id: int, user_id: int) -> bool:
    if chat_id > 0:
        return True
    cached = member_cache.get((chat_id, user_id))
    if cached and time.time() - cached[0] < MEMBER_CACHE_TTL:
        return cached[1]
    try:
        member = await bot.get_chat_member(chat_id, user_id)
    except TelegramBadRequest:
        active = False
    except Exception:
        return True
    else:
        active = not member.user.is_bot and (
            member.status in ("creator", "administrator", "member")
            or (member.status == "restricted" and member.is_member)
        )
    member_cache[(chat_id, user_id)] = (time.time(), active)
    return active


async def filter_members(chat_id: int, rows: list) -> list:
    gate = asyncio.Semaphore(15)

    async def check(row) -> bool:
        async with gate:
            return await is_active_member(chat_id, row["user_id"])

    flags = await asyncio.gather(*(check(row) for row in rows))
    return [row for row, active in zip(rows, flags) if active]


async def top_rank(user_id: int, chat_id: int, coins: int) -> int | None:
    if db.execute("SELECT 1 FROM top_excluded WHERE user_id = ?", (user_id,)).fetchone():
        return None
    ahead = db.execute(
        "SELECT user_id FROM users WHERE chat_id = ? AND coins > ? "
        "AND user_id NOT IN (SELECT user_id FROM top_excluded)",
        (chat_id, coins),
    ).fetchall()
    return len(await filter_members(chat_id, ahead)) + 1


def main_keyboard(uid: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🛒 Магазин", callback_data=f"menu:shop:{uid}")],
        [InlineKeyboardButton(text="📦 Мои покупки", callback_data=f"menu:orders:{uid}")],
        [InlineKeyboardButton(text="🏆 Топ участников", callback_data=f"menu:top:{uid}")],
        [InlineKeyboardButton(text="ℹ️ Информация", callback_data=f"menu:info:{uid}")],
    ])


def back_keyboard(uid: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Назад", callback_data=f"menu:back:{uid}")]
    ])


def shop_keyboard(uid: int) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=f"{title} — {price:,}", callback_data=f"item:{key}:{uid}")]
        for key, (title, _, price, _desc) in SHOP.items()
    ]
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data=f"menu:back:{uid}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def shop_text(balance: int) -> str:
    return (
        "🛒 <b>Магазин</b>\n\n"
        f"🍬 Ваш баланс: {balance:,}\n\n"
        "Выберите товар, чтобы посмотреть описание и оформить покупку."
    )


def item_text(key: str, balance: int) -> str:
    title, _, price, desc = SHOP[key]
    text = (
        f"{title}\n\n"
        f"<i>{desc}</i>\n\n"
        f"💰 Цена: <b>{price:,}</b> ирисок\n"
        f"🍬 Ваш баланс: {balance:,}"
    )
    if balance < price:
        text += f"\n\n⚠️ Не хватает {price - balance:,} ирисок."
    return text


def item_keyboard(key: str, uid: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Подтвердить покупку", callback_data=f"buy:{key}:{uid}")],
        [InlineKeyboardButton(text="⬅️ К магазину", callback_data=f"menu:shop:{uid}")],
    ])


async def profile_text(user: User, chat_id: int) -> str:
    row = get_user(user, chat_id)
    role = await get_role(user.id, chat_id)
    rank = await top_rank(user.id, chat_id, row["coins"])

    left = (row["last_farm"] or 0) + FARM_COOLDOWN - int(time.time())
    farm = "доступна ✅" if left <= 0 else f"через {fmt_left(left)}"

    milestone = f"{MILESTONE_MESSAGES - row['messages'] % MILESTONE_MESSAGES} сообщ."

    name = nick_link(user.id, row["nick"]) if row["nick"] else display_name(user)

    return (
        "👤 <b>Профиль</b>\n\n"
        f"{name}\n"
        f"Роль: {role}\n\n"
        f"🍬 Ириски: {row['coins']:,}\n"
        f"🏆 Место в топе: {rank if rank else '—'}\n"
        f"💬 Сообщений: {row['messages']:,}\n"
        f"🌾 Ферма: {farm}\n"
        f"🎁 До награды за активность: {milestone}"
    )


async def top_entries(chat_id: int, by: str = "coins") -> list:
    column = "messages" if by == "messages" else "coins"
    rows = db.execute(
        f"""
        SELECT user_id, username, full_name, nick, {column} AS value FROM users
        WHERE chat_id = ? AND user_id NOT IN (SELECT user_id FROM top_excluded)
        ORDER BY {column} DESC, user_id
        """,
        (chat_id,),
    ).fetchall()
    return await filter_members(chat_id, rows)


def top_keyboard(by: str, page: int, pages: int, uid: int, with_back: bool) -> InlineKeyboardMarkup | None:
    rows = []
    if pages > 1:
        flag = int(with_back)
        nav = []
        if page > 1:
            nav.append(InlineKeyboardButton(text="⬅️", callback_data=f"toppg:{by}:{page - 1}:{flag}:{uid}"))
        nav.append(InlineKeyboardButton(text=f"{page}/{pages}", callback_data=f"toppg:{by}:{page}:{flag}:{uid}"))
        if page < pages:
            nav.append(InlineKeyboardButton(text="➡️", callback_data=f"toppg:{by}:{page + 1}:{flag}:{uid}"))
        rows.append(nav)
    if with_back:
        rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data=f"menu:back:{uid}")])
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


async def top_page(chat_id: int, by: str, page: int, uid: int, with_back: bool):
    entries = await top_entries(chat_id, by)
    pages = max(1, (len(entries) + TOP_PAGE_SIZE - 1) // TOP_PAGE_SIZE)
    page = min(max(page, 1), pages)
    start = (page - 1) * TOP_PAGE_SIZE

    title = "💬 <b>Топ по сообщениям</b>" if by == "messages" else "🏆 <b>Топ участников</b>"
    unit = "сообщ." if by == "messages" else "ирисок"
    text = f"{title}\n\n"
    if not entries:
        return text + "Пока здесь никого нет.", top_keyboard(by, 1, 1, uid, with_back)

    medals = {1: "🥇", 2: "🥈", 3: "🥉"}
    for n, row in enumerate(entries[start:start + TOP_PAGE_SIZE], start=start + 1):
        if row["nick"]:
            name = nick_link(row["user_id"], row["nick"])
        else:
            name = html.escape(f"@{row['username']}" if row["username"] else (row["full_name"] or "Без имени"))
        text += f"{medals.get(n, f'{n}.')} {name} — {row['value']:,} {unit}\n"
    if pages > 1:
        text += f"\nСтраница {page} из {pages} · участников: {len(entries)}"
    return text, top_keyboard(by, page, pages, uid, with_back)


STATUS_ICONS = {"pending": "⏳", "done": "✅", "cancelled": "❌"}


def orders_text(user_id: int, chat_id: int) -> str:
    rows = db.execute(
        "SELECT * FROM purchases WHERE user_id = ? AND chat_id = ? ORDER BY id DESC LIMIT 10",
        (user_id, chat_id),
    ).fetchall()
    text = "📦 <b>Мои покупки</b>\n\n"
    if not rows:
        return text + "Вы пока ничего не покупали."
    for r in rows:
        text += f"{STATUS_ICONS.get(r['status'], '•')} №{r['id']} · {html.escape(r['item'])} — {r['price']:,}\n"
    return text + "\n⏳ ждёт · ✅ выполнено · ❌ отклонено (ириски возвращены)"


HELP_TEXT = (
    "📖 <b>Команды ирисок</b>\n"
    "<i>Писать можно с большой или маленькой буквы, без «/».</i>\n\n"
    "<b>Для всех</b>\n"
    "• <b>мои ириски</b> — ваш профиль\n"
    "• <b>твои ириски</b> — профиль участника (ответом на его сообщение)\n"
    "• <b>ферма</b> — награда раз в 4 часа\n"
    "• <b>+ник</b> — задать свой ник (сам ник — со следующей строки)\n"
    "• <b>-ник</b> — убрать свой ник\n"
    f"• За каждые {MILESTONE_MESSAGES} сообщений бот сам начисляет {MILESTONE_REWARD} ирисок\n"
    "• <b>магазин</b> — купить что-нибудь за ириски\n"
    "• <b>покупки</b> — мои заказы и их статус\n"
    "• <b>топ ирисок</b> — богатейшие участники\n"
    "• <b>топ сообщений</b> — самые активные\n"
    "• <b>казна</b> — общая статистика чата\n\n"
    "🛡 <b>Для админов</b> (ответом на сообщение пользователя)\n"
    "Реплика — со следующей строки, бот добавит её в ответ. Пример:\n"
    "<code>дать ириски 500\nпобедитель конкурса!</code>\n\n"
    "• <b>дать ириски</b> <i>N</i>\n"
    "• <b>забрать ириски</b> <i>N</i>\n"
    "• <b>установить ириски</b> <i>N</i>\n"
    "• <b>сбросить ферму</b>\n"
    "• <b>сбросить ник</b>\n"
    "• <b>исключить из топа</b> / <b>вернуть в топ</b>\n"
    "• <b>удалить из базы</b>"
)

NEED_REPLY = "ℹ️ Ответьте этой командой на сообщение пользователя (не бота)."


@dp.message(Command("start"))
async def start(message: Message):
    await message.answer(
        "👋 Привет! Я бот-менеджер ирисок — внутренней валюты этого чата.\n\n"
        "• <b>Мои ириски</b> — ваш профиль\n"
        "• <b>Ферма</b> — награда раз в 4 часа\n"
        "• <b>Команды ирисок</b> — полный список"
    )


@dp.message(Cmd("мои ириски"))
async def my_profile(message: Message):
    if not message.from_user or message.sender_chat:
        return
    text = await profile_text(message.from_user, message.chat.id)
    await message.answer(text, reply_markup=main_keyboard(message.from_user.id))


@dp.message(Cmd("твои ириски"))
async def other_profile(message: Message):
    reply = message.reply_to_message
    if reply is None or reply.forum_topic_created:
        await message.answer("ℹ️ Ответьте командой <b>Твои ириски</b> на сообщение участника.")
        return
    target = reply_target(message)
    if target is None:
        await message.answer("❌ Нельзя посмотреть профиль бота или канала.")
        return
    await message.answer(await profile_text(target, message.chat.id))


@dp.message(Cmd("+ник", takes_args=True, caption=True))
async def set_nick(message: Message, args: str, caption: str):
    user = message.from_user
    if not user or message.sender_chat:
        return
    if args or not caption:
        await message.answer("ℹ️ Напишите ник со следующей строки:\n<code>+ник\nВаш ник</code>")
        return
    error = check_nick(caption)
    if error:
        await message.answer(f"❌ {error}")
        return

    chat_id = message.chat.id
    get_user(user, chat_id)
    if nick_taken(caption, chat_id, user.id):
        await message.answer("❌ Этот ник уже занят.")
        return
    db.execute("UPDATE users SET nick = ? WHERE user_id = ? AND chat_id = ?", (caption, user.id, chat_id))
    db.commit()
    await message.answer(f"✅ Теперь я буду называть вас <b>{html.escape(caption)}</b>.")


@dp.message(Cmd("-ник"))
async def clear_nick(message: Message):
    user = message.from_user
    if not user or message.sender_chat:
        return
    row = get_user(user, message.chat.id)
    if not row["nick"]:
        await message.answer("ℹ️ У вас и так нет ника.")
        return
    db.execute("UPDATE users SET nick = NULL WHERE user_id = ? AND chat_id = ?", (user.id, message.chat.id))
    db.commit()
    await message.answer("✅ Ник убран.")


@dp.message(Cmd("команды ирисок"))
async def help_cmd(message: Message):
    await message.answer(HELP_TEXT)


@dp.message(Cmd("топ ирисок"))
async def top_cmd(message: Message):
    uid = message.from_user.id if message.from_user else 0
    text, markup = await top_page(message.chat.id, "coins", 1, uid, False)
    await message.answer(text, reply_markup=markup)


@dp.message(Cmd("топ сообщений"))
async def top_messages_cmd(message: Message):
    uid = message.from_user.id if message.from_user else 0
    text, markup = await top_page(message.chat.id, "messages", 1, uid, False)
    await message.answer(text, reply_markup=markup)


@dp.message(Cmd("магазин"))
async def shop_cmd(message: Message):
    if not message.from_user:
        return
    row = get_user(message.from_user, message.chat.id)
    await message.answer(shop_text(row["coins"]), reply_markup=shop_keyboard(message.from_user.id))


@dp.message(Cmd("покупки"))
async def orders_cmd(message: Message):
    if not message.from_user:
        return
    await message.answer(orders_text(message.from_user.id, message.chat.id))


@dp.message(Cmd("казна"))
async def treasury(message: Message):
    chat_id = message.chat.id
    stats = db.execute(
        "SELECT COUNT(*) AS n, COALESCE(SUM(coins), 0) AS total FROM users WHERE chat_id = ?", (chat_id,)
    ).fetchone()
    spent = db.execute(
        "SELECT COALESCE(SUM(price), 0) AS s FROM purchases WHERE chat_id = ? AND status != 'cancelled'",
        (chat_id,),
    ).fetchone()["s"]
    await message.answer(
        "🏦 <b>Казна чата</b>\n\n"
        f"👥 Участников в базе: {stats['n']:,}\n"
        f"🍬 Ирисок на руках: {stats['total']:,}\n"
        f"🛍 Потрачено в магазине: {spent:,}"
    )


FARM_PHRASES = [
    "🌾 Вы собрали урожай ирисок:",
    "🍬 Ирисовая плантация принесла:",
    "🧺 Вы нашли в корзине:",
    "⛏ Добыча на ирисовом руднике:",
]


@dp.message(Cmd("ферма"))
async def farm(message: Message):
    if not message.from_user or message.sender_chat:
        return
    row = get_user(message.from_user, message.chat.id)
    now = int(time.time())
    left = (row["last_farm"] or 0) + FARM_COOLDOWN - now
    if left > 0:
        await message.reply(f"⏳ Вы уже собирали урожай. Следующий через {fmt_left(left)}.")
        return

    reward = random.randint(FARM_MIN, FARM_MAX)
    reward = max(0, min(reward, MAX_COINS - row["coins"]))
    db.execute(
        "UPDATE users SET coins = coins + ?, last_farm = ? WHERE user_id = ? AND chat_id = ?",
        (reward, now, message.from_user.id, message.chat.id),
    )
    db.commit()
    await message.reply(
        f"{random.choice(FARM_PHRASES)} <b>+{reward}</b> ирисок!\n"
        f"🍬 Баланс: {row['coins'] + reward:,}"
    )


def owner_id(callback: CallbackQuery) -> int | None:
    try:
        return int(callback.data.split(":")[-1])
    except (ValueError, AttributeError):
        return None


@dp.callback_query(F.data.startswith("menu:"))
async def menu(callback: CallbackQuery):
    uid = owner_id(callback)
    if uid is None:
        await callback.answer()
        return
    if callback.from_user.id != uid:
        await callback.answer("❌ Это не твоё меню!", show_alert=True)
        return

    action = callback.data.split(":")[1]
    chat_id = callback.message.chat.id

    if action == "shop":
        row = get_user(callback.from_user, chat_id)
        await safe_edit(callback, shop_text(row["coins"]), shop_keyboard(uid))
    elif action == "orders":
        await safe_edit(callback, orders_text(uid, chat_id), back_keyboard(uid))
    elif action == "info":
        text = (
            "ℹ️ <b>Информация</b>\n\n"
            "🍬 Ириски — внутренняя валюта сообщества.\n\n"
            f"• За сообщения в чате начисляется по {MESSAGE_REWARD} ирисок "
            f"(не чаще раза в {REWARD_COOLDOWN} сек.).\n"
            f"• Команда <b>ферма</b> раз в 4 часа даёт от {FARM_MIN} до {FARM_MAX} ирисок.\n"
            f"• За каждые {MILESTONE_MESSAGES} сообщений бот сам начисляет {MILESTONE_REWARD} ирисок.\n"
            "• Ириски можно потратить в магазине.\n\n"
            "Все команды: <b>команды ирисок</b>"
        )
        await safe_edit(callback, text, back_keyboard(uid))
    elif action == "top":
        text, markup = await top_page(chat_id, "coins", 1, uid, True)
        await safe_edit(callback, text, markup)
    elif action == "back":
        text = await profile_text(callback.from_user, chat_id)
        await safe_edit(callback, text, main_keyboard(uid))

    await callback.answer()


@dp.callback_query(F.data.startswith("toppg:"))
async def top_pages(callback: CallbackQuery):
    parts = callback.data.split(":")
    uid = owner_id(callback)
    if uid is None or len(parts) != 5 or parts[1] not in ("coins", "messages") or not parts[2].isdigit():
        await callback.answer()
        return
    if callback.from_user.id != uid:
        await callback.answer("❌ Это не твоё меню!", show_alert=True)
        return
    text, markup = await top_page(callback.message.chat.id, parts[1], int(parts[2]), uid, parts[3] == "1")
    await safe_edit(callback, text, markup)
    await callback.answer()


@dp.callback_query(F.data.startswith("item:"))
async def item_page(callback: CallbackQuery):
    parts = callback.data.split(":")
    uid = owner_id(callback)
    if uid is None or len(parts) != 3 or parts[1] not in SHOP:
        await callback.answer()
        return
    if callback.from_user.id != uid:
        await callback.answer("❌ Это не твоё меню!", show_alert=True)
        return

    row = get_user(callback.from_user, callback.message.chat.id)
    await safe_edit(callback, item_text(parts[1], row["coins"]), item_keyboard(parts[1], uid))
    await callback.answer()


@dp.callback_query(F.data.startswith("buy:"))
async def buy(callback: CallbackQuery):
    parts = callback.data.split(":")
    uid = owner_id(callback)
    if uid is None or len(parts) != 3 or parts[1] not in SHOP:
        await callback.answer()
        return
    if callback.from_user.id != uid:
        await callback.answer("❌ Это не твоё меню!", show_alert=True)
        return

    title, item_name, price, _desc = SHOP[parts[1]]
    chat = callback.message.chat
    get_user(callback.from_user, chat.id)

    cur = db.execute(
        "UPDATE users SET coins = coins - ? WHERE user_id = ? AND chat_id = ? AND coins >= ?",
        (price, uid, chat.id, price),
    )
    if cur.rowcount == 0:
        db.rollback()
        await callback.answer("❌ Недостаточно ирисок", show_alert=True)
        return
    order_id = db.execute(
        "INSERT INTO purchases (user_id, chat_id, item, price, created) VALUES (?, ?, ?, ?, ?)",
        (uid, chat.id, item_name, price, int(time.time())),
    ).lastrowid
    db.commit()

    markup = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Выполнено", callback_data=f"ord:done:{order_id}"),
        InlineKeyboardButton(text="❌ Отклонить (возврат)", callback_data=f"ord:cancel:{order_id}"),
    ]])
    await admin_log(
        f"🛍 <b>Новая покупка №{order_id}</b>\n"
        f"👤 Пользователь: {display_name(callback.from_user)} (ID: {uid})\n"
        f"Чат: {html.escape(chat.title or 'Личные сообщения')} (ID: {chat.id})\n"
        f"📦 Товар: {item_name}\n"
        f"💰 Стоимость: {price:,} ирисок",
        markup,
    )
    done_markup = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🛒 В магазин", callback_data=f"menu:shop:{uid}")],
        [InlineKeyboardButton(text="📦 Мои покупки", callback_data=f"menu:orders:{uid}")],
    ])
    await safe_edit(
        callback,
        f"✅ <b>Заказ №{order_id} оформлен!</b>\n\n"
        f"{title}\n"
        f"💰 Списано: {price:,} ирисок\n\n"
        "Администрация уже получила заказ. Статус виден в «📦 Мои покупки», "
        "а когда заказ выполнят, бот напишет в чат.",
        done_markup,
    )
    await callback.answer("✅ Покупка оформлена!")


@dp.callback_query(F.data.startswith("ord:"))
async def process_order(callback: CallbackQuery):
    try:
        _, action, raw_id = callback.data.split(":")
        order_id = int(raw_id)
    except ValueError:
        await callback.answer()
        return

    if not await is_chat_admin(callback.message.chat.id, callback.from_user.id):
        await callback.answer("❌ Только для администрации.", show_alert=True)
        return

    order = db.execute("SELECT * FROM purchases WHERE id = ?", (order_id,)).fetchone()
    if order is None:
        await callback.answer("Заказ не найден.", show_alert=True)
        return

    new_status = "done" if action == "done" else "cancelled"
    cur = db.execute(
        "UPDATE purchases SET status = ? WHERE id = ? AND status = 'pending'", (new_status, order_id)
    )
    if cur.rowcount == 0:
        db.rollback()
        await callback.answer("Этот заказ уже обработан.", show_alert=True)
        return
    if new_status == "cancelled":
        db.execute(
            "UPDATE users SET coins = coins + ? WHERE user_id = ? AND chat_id = ?",
            (order["price"], order["user_id"], order["chat_id"]),
        )
    db.commit()

    mark = "✅ Выполнено" if new_status == "done" else "❌ Отклонено, ириски возвращены"
    await safe_edit(
        callback,
        f"{callback.message.html_text}\n\n{mark} — {display_name(callback.from_user)}",
        None,
    )

    buyer = mention_by_id(order["user_id"], order["chat_id"])
    note = (
        f"✅ {buyer}, ваша покупка «{html.escape(order['item'])}» (№{order_id}) выполнена!"
        if new_status == "done"
        else f"↩️ {buyer}, покупка «{html.escape(order['item'])}» (№{order_id}) отклонена, "
             f"{order['price']:,} ирисок возвращены."
    )
    try:
        await bot.send_message(order["chat_id"], note)
    except Exception as e:
        logging.warning("Не удалось уведомить покупателя: %s", e)

    await callback.answer("Готово")


async def admin_target(message: Message) -> User | None:
    if not await is_admin(message):
        return None
    target = reply_target(message)
    if target is None:
        await message.answer(NEED_REPLY)
    return target


def admin_name(message: Message) -> str:
    return display_name(message.from_user) if message.from_user else "анонимный админ"


def with_caption(text: str, caption: str) -> str:
    if not caption:
        return text
    return f'{text}\nс репликой: "{html.escape(caption[:300])}"'


def usage_hint(example: str) -> str:
    return (
        f"ℹ️ Использование: ответом на сообщение — <b>{example}</b>\n"
        "Реплику можно дописать со следующей строки."
    )


@dp.message(Cmd("дать ириски", takes_args=True, caption=True))
async def give_coins(message: Message, args: str, caption: str):
    target = await admin_target(message)
    if target is None:
        return
    amount = parse_amount(args)
    if amount is None:
        await message.answer(usage_hint("дать ириски 500"))
        return

    chat_id = message.chat.id
    row = get_user(target, chat_id)
    if row["coins"] + amount > MAX_COINS:
        await message.answer("❌ Столько ирисок у одного участника не поместится: это технический потолок базы данных.")
        return
    db.execute(
        "UPDATE users SET coins = coins + ? WHERE user_id = ? AND chat_id = ?",
        (amount, target.id, chat_id),
    )
    db.commit()
    await message.answer(with_caption(f"✅ {shown_name(target, message.chat.id)} получает {amount:,} ирисок.", caption))
    await admin_log(with_caption(
        f"🛠 {admin_name(message)} выдал {amount:,} ирисок: {display_name(target)} (чат {chat_id})", caption))


@dp.message(Cmd("забрать ириски", takes_args=True, caption=True))
async def take_coins(message: Message, args: str, caption: str):
    target = await admin_target(message)
    if target is None:
        return
    amount = parse_amount(args)
    if amount is None:
        await message.answer(usage_hint("забрать ириски 500"))
        return

    chat_id = message.chat.id
    row = get_user(target, chat_id)
    taken = min(amount, row["coins"])
    db.execute(
        "UPDATE users SET coins = coins - ? WHERE user_id = ? AND chat_id = ?",
        (taken, target.id, chat_id),
    )
    db.commit()
    await message.answer(with_caption(f"✅ У {shown_name(target, message.chat.id)} забрано {taken:,} ирисок.", caption))
    await admin_log(with_caption(
        f"🛠 {admin_name(message)} забрал {taken:,} ирисок: {display_name(target)} (чат {chat_id})", caption))


@dp.message(Cmd("установить ириски", takes_args=True, caption=True))
async def set_coins(message: Message, args: str, caption: str):
    target = await admin_target(message)
    if target is None:
        return
    amount = parse_amount(args, allow_zero=True)
    if amount is None:
        await message.answer(usage_hint("установить ириски 500"))
        return

    chat_id = message.chat.id
    get_user(target, chat_id)
    db.execute(
        "UPDATE users SET coins = ? WHERE user_id = ? AND chat_id = ?",
        (amount, target.id, chat_id),
    )
    db.commit()
    await message.answer(with_caption(f"✅ Баланс {shown_name(target, message.chat.id)}: {amount:,} ирисок.", caption))
    await admin_log(with_caption(
        f"🛠 {admin_name(message)} установил баланс {amount:,}: {display_name(target)} (чат {chat_id})", caption))


@dp.message(Cmd("сбросить ферму", caption=True))
async def reset_farm(message: Message, caption: str):
    target = await admin_target(message)
    if target is None:
        return
    get_user(target, message.chat.id)
    db.execute(
        "UPDATE users SET last_farm = 0 WHERE user_id = ? AND chat_id = ?", (target.id, message.chat.id)
    )
    db.commit()
    await message.answer(with_caption(f"✅ {shown_name(target, message.chat.id)} снова может использовать ферму.", caption))
    await admin_log(with_caption(
        f"🛠 {admin_name(message)} сбросил ферму: {display_name(target)} (чат {message.chat.id})", caption))


@dp.message(Cmd("сбросить ник", caption=True))
async def reset_nick(message: Message, caption: str):
    target = await admin_target(message)
    if target is None:
        return
    row = get_user(target, message.chat.id)
    if not row["nick"]:
        await message.answer(f"ℹ️ У {display_name(target)} нет ника.")
        return
    db.execute("UPDATE users SET nick = NULL WHERE user_id = ? AND chat_id = ?", (target.id, message.chat.id))
    db.commit()
    await message.answer(with_caption(f"✅ Ник {display_name(target)} сброшен.", caption))
    await admin_log(with_caption(
        f"🛠 {admin_name(message)} сбросил ник «{html.escape(row['nick'])}»: {display_name(target)} (чат {message.chat.id})",
        caption))


@dp.message(Cmd("удалить из базы", caption=True))
async def delete_from_base(message: Message, caption: str):
    target = await admin_target(message)
    if target is None:
        return
    row = db.execute(
        "SELECT coins, messages FROM users WHERE user_id = ? AND chat_id = ?", (target.id, message.chat.id)
    ).fetchone()
    if row is None:
        await message.answer(f"ℹ️ {shown_name(target, message.chat.id)} и так нет в базе этого чата.")
        return
    db.execute("DELETE FROM users WHERE user_id = ? AND chat_id = ?", (target.id, message.chat.id))
    db.commit()
    await message.answer(with_caption(
        f"✅ {shown_name(target, message.chat.id)} удалён из базы этого чата "
        f"(было: {row['coins']:,} ирисок, {row['messages']:,} сообщений).", caption))
    await admin_log(with_caption(
        f"🛠 {admin_name(message)} удалил из базы: {display_name(target)} (чат {message.chat.id})", caption))


@dp.message(Cmd("исключить из топа", caption=True))
async def exclude_from_top(message: Message, caption: str):
    target = await admin_target(message)
    if target is None:
        return
    db.execute("INSERT OR IGNORE INTO top_excluded (user_id) VALUES (?)", (target.id,))
    db.commit()
    await message.answer(with_caption(f"✅ {shown_name(target, message.chat.id)} исключён из топа.", caption))
    await admin_log(with_caption(
        f"🛠 {admin_name(message)} исключил из топа: {display_name(target)}", caption))


@dp.message(Cmd("вернуть в топ", caption=True))
async def return_to_top(message: Message, caption: str):
    target = await admin_target(message)
    if target is None:
        return
    db.execute("DELETE FROM top_excluded WHERE user_id = ?", (target.id,))
    db.commit()
    await message.answer(with_caption(f"✅ {shown_name(target, message.chat.id)} снова в топе.", caption))
    await admin_log(with_caption(
        f"🛠 {admin_name(message)} вернул в топ: {display_name(target)}", caption))


@dp.message(F.text)
async def earn_on_messages(message: Message):
    if message.chat.type not in ("group", "supergroup"):
        return
    user = message.from_user
    if user is None or user.is_bot:
        return
    if message.text.strip().startswith("/"):
        return

    row = get_user(user, message.chat.id)

    key = (message.chat.id, user.id)
    now = time.monotonic()
    reward = 0
    if now - last_reward.get(key, 0) >= REWARD_COOLDOWN:
        last_reward[key] = now
        reward = MESSAGE_REWARD

    messages = row["messages"] + 1
    bonus = MILESTONE_REWARD if messages % MILESTONE_MESSAGES == 0 else 0
    if row["coins"] > MAX_COINS - 1000:
        reward = bonus = 0

    db.execute(
        "UPDATE users SET coins = coins + ?, messages = ? WHERE user_id = ? AND chat_id = ?",
        (reward + bonus, messages, user.id, message.chat.id),
    )
    db.commit()

    if bonus:
        await message.reply(
            f"🎁 {shown_name(user, message.chat.id)} написал(а) уже {messages:,} сообщений "
            f"и получает <b>+{bonus:,}</b> ирисок!"
        )


def startup_check() -> None:
    users_now = count_users(db)
    print(f"База данных: {DB_PATH} (участников: {users_now})")
    if users_now > 0:
        make_backup()
        return
    if not AUTO_RESTORE:
        return
    for name in reversed(list_backups()):
        users = restore_from(os.path.join(BACKUP_DIR, name))
        if users > 0:
            print(f"База была пуста — восстановлена из копии {name} (участников: {users})")
            return


async def backup_loop():
    while True:
        await asyncio.sleep(BACKUP_EVERY)
        try:
            make_backup()
        except Exception as error:
            logging.warning("Не удалось сделать резервную копию: %s", error)


async def main():
    await bot.delete_my_commands()
    startup_check()
    backup_task = asyncio.create_task(backup_loop())
    print("Бот запущен!")
    try:
        await dp.start_polling(bot)
    finally:
        backup_task.cancel()


if __name__ == "__main__":
    asyncio.run(main())
