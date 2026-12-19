import os
import re
import html
import math
import asyncio
import logging

from dotenv import load_dotenv

load_dotenv()  # lokal ishga tushirishda .env faylini o'qiydi (hostingda env panelidan keladi)

from aiohttp import web
from aiogram import Bot, Dispatcher, F, types
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command, CommandObject, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    MenuButtonWebApp,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    WebAppInfo,
)

import database as db

log = logging.getLogger("anibot")

# --- SOZLAMALAR (hammasi muhit o'zgaruvchilaridan) ---
BOT_TOKEN = os.getenv("BOT_TOKEN")
_admin_id_raw = os.getenv("ADMIN_ID")
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN o'rnatilmagan")
if not _admin_id_raw:
    raise RuntimeError("ADMIN_ID o'rnatilmagan")
ADMIN_ID = int(_admin_id_raw)

# Ixtiyoriy:
STORAGE_CHANNEL_ID = int(os.getenv("STORAGE_CHANNEL_ID") or 0) or None  # yopiq zaxira kanal
WEBAPP_URL = (os.getenv("WEBAPP_URL") or "").strip() or None           # sayt (Mini App) manzili
PROTECT = os.getenv("PROTECT_CONTENT", "0") == "1"                      # yuborilgan videoni saqlash/uzatishni taqiqlash

PAGE_SIZE = 40  # bir sahifadagi qism tugmalari (Telegram limiti: 100 tugma)
CODE_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
URL_RE = re.compile(r"^(https?://|tg://)\S+$", re.I)

bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher(storage=MemoryStorage())

BOT_ACTIVE = True
BOT_USERNAME = ""


def esc(s) -> str:
    return html.escape(str(s), quote=False)


# --- TUGMA MATNLARI ---
B_ADD_ANIME = "➕ Anime qo‘shish"
B_ADD_EP = "➕ Qism qo‘shish"
B_BULK = "📦 Ko‘p qism qo‘shish"
B_EDIT = "✏️ Anime tahrirlash"
B_DEL_ANIME = "🗑 Anime o‘chirish"
B_DEL_EP = "🗑 Qism o‘chirish"
B_CHANNELS = "📢 Majburiy kanallar"
B_LINKS = "🔗 Qo'shimcha linklar"
B_AUTO = "📢 Avto-kanal biriktirish"
B_BROADCAST = "📨 Xabar yuborish"
B_STATS = "📊 Mukammal Statistika"
B_ADMINS = "👥 Adminlar ro'yxati"
B_ADD_ADMIN = "👤 Admin qo'shish"
B_DEL_ADMIN = "🗑 Admin o'chirish"
B_FINISH = "✅ Yuklashni tugatish"


# --- FSM HOLATLARI ---
class AnimeState(StatesGroup):
    title = State()
    code = State()
    poster = State()


class EditAnimeState(StatesGroup):
    code = State()
    new_title = State()
    new_poster = State()


class EpisodeState(StatesGroup):
    code = State()
    season = State()
    ep_num = State()
    video = State()
    poster = State()


class BulkEpisodeState(StatesGroup):
    code = State()
    season = State()
    start_ep = State()
    videos = State()
    poster = State()


class DelEpisodeState(StatesGroup):
    code = State()
    season = State()
    ep_num = State()


class ChannelState(StatesGroup):
    ch_id = State()
    title = State()
    link = State()


class ExtraLinkState(StatesGroup):
    title = State()
    url = State()


class BroadcastState(StatesGroup):
    message = State()


class AdminState(StatesGroup):
    user_id = State()
    del_user_id = State()


class AutoChannelState(StatesGroup):
    ch_id = State()


# --- YORDAMCHI FUNKSIYALAR ---
async def is_admin(user_id: int) -> bool:
    if user_id == ADMIN_ID:
        return True
    async with db.connect() as c:
        async with c.execute("SELECT user_id FROM admins WHERE user_id = ?", (user_id,)) as cur:
            return (await cur.fetchone()) is not None


async def require_admin_cb(call: types.CallbackQuery) -> bool:
    if await is_admin(call.from_user.id):
        return True
    await call.answer("⛔ Ruxsat yo'q", show_alert=True)
    return False


def msg_of(target) -> types.Message:
    return target.message if isinstance(target, types.CallbackQuery) else target


async def render(target, text: str, kb: InlineKeyboardMarkup | None = None):
    """Callback bo'lsa xabarni tahrirlaydi (imkoni bo'lmasa yangisini yuboradi), aks holda yangi xabar."""
    if isinstance(target, types.CallbackQuery):
        try:
            await target.message.edit_text(text, reply_markup=kb)
            return
        except TelegramBadRequest as e:
            if "not modified" in str(e):
                return
        await target.message.answer(text, reply_markup=kb)
    else:
        await target.answer(text, reply_markup=kb)


def admin_menu():
    kb = [
        [KeyboardButton(text=B_ADD_ANIME), KeyboardButton(text=B_ADD_EP)],
        [KeyboardButton(text=B_BULK), KeyboardButton(text=B_EDIT)],
        [KeyboardButton(text=B_DEL_ANIME), KeyboardButton(text=B_DEL_EP)],
        [KeyboardButton(text=B_CHANNELS), KeyboardButton(text=B_LINKS)],
        [KeyboardButton(text=B_AUTO), KeyboardButton(text=B_BROADCAST)],
        [KeyboardButton(text=B_STATS), KeyboardButton(text=B_ADMINS)],
        [KeyboardButton(text=B_ADD_ADMIN), KeyboardButton(text=B_DEL_ADMIN)],
    ]
    return ReplyKeyboardMarkup(keyboard=kb, resize_keyboard=True)


def bulk_finish_kb():
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=B_FINISH)]], resize_keyboard=True)


# --- MAJBURIY OBUNA ---
async def check_subscribes(user_id: int):
    """Obuna bo'lmagan kanallar ro'yxati: [(link, ch_type), ...]"""
    async with db.connect() as c:
        async with c.execute("SELECT ch_id, link, ch_type FROM channels") as cur:
            channels = await cur.fetchall()
        async with c.execute("SELECT ch_id FROM join_requests WHERE user_id = ?", (user_id,)) as cur:
            requested = {r[0] for r in await cur.fetchall()}

    unsubbed = []
    for ch_id, link, ch_type in channels:
        try:
            member = await bot.get_chat_member(chat_id=ch_id, user_id=user_id)
        except Exception as e:
            # Bot kanalda admin emas yoki ID xato. Foydalanuvchini to'smaymiz, lekin loglaymiz.
            log.warning("Obunani tekshirib bo'lmadi (kanal %s): %s", ch_id, e)
            continue
        not_member = member.status in ("left", "kicked") or (
            member.status == "restricted" and not getattr(member, "is_member", True)
        )
        if not_member:
            if ch_type == "zayafka" and ch_id in requested:
                continue  # zayavka yuborgan -> a'zo deb hisoblanadi
            unsubbed.append((link, ch_type))
    return unsubbed


@dp.chat_join_request()
async def on_join_request(req: types.ChatJoinRequest):
    async with db.connect() as c:
        await c.execute(
            "INSERT OR IGNORE INTO join_requests (user_id, ch_id) VALUES (?, ?)",
            (req.from_user.id, req.chat.id),
        )


async def prompt_subscribe(target, unsubbed, payload: str | None):
    ikb = []
    for idx, (link, ch_type) in enumerate(unsubbed, 1):
        label = " (Zayavka)" if ch_type == "zayafka" else ""
        ikb.append([InlineKeyboardButton(text=f"📢 {idx}-Kanalga a'zo bo'lish{label}", url=link)])
    ikb.append([InlineKeyboardButton(text="✅ Tekshirish", callback_data=f"chk:{payload}" if payload else "chk")])
    await msg_of(target).answer(
        "⚠️ Botdan foydalanish uchun quyidagi kanallarga a'zo bo'ling:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=ikb),
    )


# --- ANIME / FASL / QISM KO'RSATISH ---
async def send_anime_by_code(target, code: str):
    async with db.connect() as c:
        async with c.execute("SELECT title FROM anime WHERE code = ?", (code,)) as cur:
            anime = await cur.fetchone()
        if not anime:
            await msg_of(target).answer("❌ Bu kodli anime topilmadi yoki o'chirilgan.")
            return
        async with c.execute(
            "SELECT DISTINCT season FROM episodes WHERE anime_code = ? ORDER BY season ASC", (code,)
        ) as cur:
            seasons = [r[0] for r in await cur.fetchall()]

    title = esc(anime[0])
    if not seasons:
        await msg_of(target).answer(f"🎬 <b>{title}</b> animedan qismlar topilmadi.")
        return
    if len(seasons) == 1:
        await send_season_episodes(target, code, seasons[0], 0)
        return

    ikb, row = [], []
    for s in seasons:
        row.append(InlineKeyboardButton(text=f"{s}-Fasl", callback_data=f"s:{code}:{s}"))
        if len(row) == 3:
            ikb.append(row)
            row = []
    if row:
        ikb.append(row)
    await render(target, f"🎬 <b>{title}</b>\nFaslni tanlang:", InlineKeyboardMarkup(inline_keyboard=ikb))


async def send_season_episodes(target, code: str, season: int, page: int):
    async with db.connect() as c:
        async with c.execute("SELECT title FROM anime WHERE code = ?", (code,)) as cur:
            anime = await cur.fetchone()
        if not anime:
            await msg_of(target).answer("❌ Anime topilmadi.")
            return
        async with c.execute(
            "SELECT ep_num FROM episodes WHERE anime_code = ? AND season = ? ORDER BY ep_num ASC",
            (code, season),
        ) as cur:
            ep_nums = [r[0] for r in await cur.fetchall()]
        async with c.execute(
            "SELECT COUNT(DISTINCT season) FROM episodes WHERE anime_code = ?", (code,)
        ) as cur:
            n_seasons = (await cur.fetchone())[0]

    if not ep_nums:
        await msg_of(target).answer("❌ Bu faslda qismlar yo'q.")
        return

    pages = max(1, math.ceil(len(ep_nums) / PAGE_SIZE))
    page = min(max(page, 0), pages - 1)
    chunk = ep_nums[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]

    ikb, row = [], []
    for n in chunk:
        row.append(InlineKeyboardButton(text=str(n), callback_data=f"p:{code}:{season}:{n}"))
        if len(row) == 5:
            ikb.append(row)
            row = []
    if row:
        ikb.append(row)

    if pages > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton(text="◀️", callback_data=f"e:{code}:{season}:{page - 1}"))
        nav.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data="noop"))
        if page < pages - 1:
            nav.append(InlineKeyboardButton(text="▶️", callback_data=f"e:{code}:{season}:{page + 1}"))
        ikb.append(nav)
    if n_seasons > 1:
        ikb.append([InlineKeyboardButton(text="🔙 Fasllarga qaytish", callback_data=f"b:{code}")])

    text = f"🎬 <b>{esc(anime[0])}</b>\n📌 {season}-Fasl — qismni tanlang:"
    await render(target, text, InlineKeyboardMarkup(inline_keyboard=ikb))


async def send_episode(target, code: str, season: int, ep: int) -> bool:
    msg = msg_of(target)
    async with db.connect() as c:
        async with c.execute(
            "SELECT e.file_id, e.storage_chat_id, e.storage_msg_id, a.title "
            "FROM episodes e JOIN anime a ON a.code = e.anime_code "
            "WHERE e.anime_code = ? AND e.season = ? AND e.ep_num = ?",
            (code, season, ep),
        ) as cur:
            row = await cur.fetchone()
        nxt = None
        if row:
            async with c.execute(
                "SELECT MIN(ep_num) FROM episodes WHERE anime_code = ? AND season = ? AND ep_num > ?",
                (code, season, ep),
            ) as cur:
                nxt = (await cur.fetchone())[0]
    if not row:
        await msg.answer("❌ Qism topilmadi.")
        return False

    file_id, sc, sm, title = row
    caption = f"🎬 <b>{esc(title)}</b>\n📹 {season}-Fasl | {ep}-Qism"
    buttons = []
    if nxt is not None:
        buttons.append(InlineKeyboardButton(text=f"▶️ {nxt}-qism", callback_data=f"p:{code}:{season}:{nxt}"))
    buttons.append(InlineKeyboardButton(text="📋 Qismlar", callback_data=f"e:{code}:{season}:{(ep - 1) // PAGE_SIZE}"))
    kb = InlineKeyboardMarkup(inline_keyboard=[buttons])

    try:
        await msg.answer_video(video=file_id, caption=caption, reply_markup=kb, protect_content=PROTECT)
        return True
    except Exception as e:
        log.warning("file_id bilan yuborib bo'lmadi (%s/%s/%s): %s", code, season, ep, e)
    # Zaxira: yopiq kanaldagi nusxadan olib yuboramiz (bot almashgan bo'lsa ham ishlaydi)
    if sc and sm:
        try:
            await bot.copy_message(
                chat_id=msg.chat.id, from_chat_id=sc, message_id=sm,
                caption=caption, reply_markup=kb, protect_content=PROTECT,
            )
            return True
        except Exception as e:
            log.error("Zaxira kanaldan ham yuborib bo'lmadi: %s", e)
    await msg.answer("⚠️ Videoni yuborib bo'lmadi. Keyinroq urinib ko'ring.")
    return False


async def deliver_payload(target, payload: str):
    """/start parametri: `KOD` yoki `ep_KOD_FASL_QISM` (saytdan keladi)."""
    if payload.startswith("ep_"):
        try:
            code, season, ep = payload[3:].rsplit("_", 2)
            season, ep = int(season), int(ep)
        except ValueError:
            pass
        else:
            async with db.connect() as c:
                async with c.execute(
                    "SELECT 1 FROM episodes WHERE anime_code = ? AND season = ? AND ep_num = ?",
                    (code, season, ep),
                ) as cur:
                    exists = await cur.fetchone() is not None
            if exists:
                await send_episode(target, code, season, ep)
                return
    await send_anime_by_code(target, payload)


# --- CALLBACKLAR (foydalanuvchi) ---
@dp.callback_query(F.data == "noop")
async def noop_cb(call: types.CallbackQuery):
    await call.answer()


@dp.callback_query(F.data.startswith("s:"))
async def season_selected(call: types.CallbackQuery):
    try:
        _, code, season = call.data.split(":")
        await send_season_episodes(call, code, int(season), 0)
    except ValueError:
        pass
    await call.answer()


@dp.callback_query(F.data.startswith("e:"))
async def episodes_page(call: types.CallbackQuery):
    try:
        _, code, season, page = call.data.split(":")
        await send_season_episodes(call, code, int(season), int(page))
    except ValueError:
        pass
    await call.answer()


@dp.callback_query(F.data.startswith("b:"))
async def back_to_seasons(call: types.CallbackQuery):
    code = call.data.split(":", 1)[1]
    await send_anime_by_code(call, code)
    await call.answer()


@dp.callback_query(F.data.startswith("p:"))
async def play_ep(call: types.CallbackQuery):
    try:
        _, code, season, ep = call.data.split(":")
        season, ep = int(season), int(ep)
    except ValueError:
        await call.answer()
        return
    await call.answer()
    await send_episode(call, code, season, ep)


@dp.callback_query(F.data.startswith("chk"))
async def check_sub_cb(call: types.CallbackQuery):
    unsubbed = await check_subscribes(call.from_user.id)
    if unsubbed:
        await call.answer("❌ Barcha kanallarga a'zo bo'lmadingiz!", show_alert=True)
        return
    payload = call.data.split(":", 1)[1] if ":" in call.data else None
    try:
        await call.message.delete()
    except TelegramBadRequest:
        pass
    if payload:
        await deliver_payload(call, payload)
    else:
        await call.message.answer("✅ Obuna tasdiqlandi! Anime kodini yuborishingiz mumkin:")
    await call.answer()


# --- /start, /cancel ---
@dp.message(Command("cancel"))
async def cancel_cmd(message: types.Message, state: FSMContext):
    await state.clear()
    kb = admin_menu() if await is_admin(message.from_user.id) else ReplyKeyboardRemove()
    await message.answer("❌ Bekor qilindi.", reply_markup=kb)


@dp.message(Command("maintenance"))
async def maintenance_cmd(message: types.Message, command: CommandObject):
    global BOT_ACTIVE
    if not await is_admin(message.from_user.id):
        return
    arg = (command.args or "").strip().lower()
    if arg in ("on", "1"):
        BOT_ACTIVE = False
    elif arg in ("off", "0"):
        BOT_ACTIVE = True
    else:
        await message.answer("Foydalanish: <code>/maintenance on</code> yoki <code>/maintenance off</code>")
        return
    await message.answer("🛠 Profilaktika: " + ("YOQILDI" if not BOT_ACTIVE else "O'CHIRILDI"))


@dp.message(CommandStart())
async def start_cmd(message: types.Message, state: FSMContext, command: CommandObject = None):
    await state.clear()
    payload = command.args if command else None
    uid = message.from_user.id

    async with db.connect() as c:
        await c.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?)", (uid,))

    admin = await is_admin(uid)
    if not BOT_ACTIVE and not admin:
        await message.answer("⚠️ Botda profilaktika ishlari olib borilmoqda. Birozdan so'ng urinib ko'ring.")
        return

    if not admin:
        unsubbed = await check_subscribes(uid)
        if unsubbed:
            await prompt_subscribe(message, unsubbed, payload)
            return

    if payload:
        await deliver_payload(message, payload)
        return

    if admin:
        await message.answer("🛠 Admin paneliga xush kelibsiz:", reply_markup=admin_menu())
        return

    async with db.connect() as c:
        async with c.execute("SELECT title, url FROM extra_links") as cur:
            links = await cur.fetchall()

    ikb = []
    if WEBAPP_URL:
        ikb.append([InlineKeyboardButton(text="🌐 Saytni ochish", web_app=WebAppInfo(url=WEBAPP_URL))])
    for title, url in links:
        ikb.append([InlineKeyboardButton(text=title, url=url)])
    text = "Assalomu alaykum! ✨🌸\nXush kelibsiz! Anime kodini yuboring:"
    await message.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=ikb) if ikb else None)


# --- ANIME BOSHQARUVI ---
@dp.message(F.text == B_ADD_ANIME)
async def add_anime_start(message: types.Message, state: FSMContext):
    if not await is_admin(message.from_user.id):
        return
    await state.set_state(AnimeState.title)
    await message.answer("Anime nomini kiriting:")


@dp.message(AnimeState.title, F.text)
async def add_anime_title(message: types.Message, state: FSMContext):
    await state.update_data(title=message.text.strip())
    await state.set_state(AnimeState.code)
    await message.answer(
        "Anime uchun <b>KOD</b> kiriting (masalan: <code>101</code>).\n"
        "Faqat lotin harflari, raqam, <code>-</code> va <code>_</code> bo'lishi mumkin:"
    )


@dp.message(AnimeState.code, F.text)
async def add_anime_code(message: types.Message, state: FSMContext):
    code = message.text.strip()
    if not CODE_RE.match(code):
        await message.answer("❌ Kod noto'g'ri. Faqat lotin harflari, raqam, - va _ (40 belgigacha). Qayta kiriting:")
        return
    async with db.connect() as c:
        async with c.execute("SELECT 1 FROM anime WHERE code = ?", (code,)) as cur:
            exists = await cur.fetchone() is not None
    if exists:
        await message.answer("❌ Bu kod allaqachon mavjud! Boshqa kod kiriting:")
        return
    await state.update_data(code=code)
    await state.set_state(AnimeState.poster)
    await message.answer(
        "Saytda ko'rinadigan <b>afisha (poster) rasmi havolasi</b>ni yuboring (https://...).\n"
        "Hozircha kerak bo'lmasa <code>-</code> yuboring:"
    )


@dp.message(AnimeState.poster, F.text)
async def add_anime_poster(message: types.Message, state: FSMContext):
    poster = message.text.strip()
    if poster == "-":
        poster = None
    elif not URL_RE.match(poster):
        await message.answer("❌ Havola https:// bilan boshlanishi kerak (yoki <code>-</code>):")
        return
    data = await state.get_data()
    async with db.connect() as c:
        await c.execute(
            "INSERT INTO anime (code, title, poster_url) VALUES (?, ?, ?)",
            (data["code"], data["title"], poster),
        )
    await message.answer(
        f"✅ Anime saqlandi!\nNomi: {esc(data['title'])}\nKodi: <code>{esc(data['code'])}</code>",
        reply_markup=admin_menu(),
    )
    await state.clear()


@dp.message(F.text == B_EDIT)
async def edit_anime_start(message: types.Message, state: FSMContext):
    if not await is_admin(message.from_user.id):
        return
    await state.set_state(EditAnimeState.code)
    await message.answer("Tahrirlamoqchi bo'lgan anime <b>KODINI</b> kiriting:")


@dp.message(EditAnimeState.code, F.text)
async def edit_anime_code(message: types.Message, state: FSMContext):
    code = message.text.strip()
    async with db.connect() as c:
        async with c.execute("SELECT title FROM anime WHERE code = ?", (code,)) as cur:
            anime = await cur.fetchone()
    if not anime:
        await message.answer("❌ Bunday kodli anime topilmadi!", reply_markup=admin_menu())
        await state.clear()
        return
    await state.update_data(code=code)
    await state.set_state(EditAnimeState.new_title)
    await message.answer(f"Eski nomi: <b>{esc(anime[0])}</b>\nYangi nomni kiriting (o'zgartirmaslik uchun <code>-</code>):")


@dp.message(EditAnimeState.new_title, F.text)
async def edit_anime_title(message: types.Message, state: FSMContext):
    await state.update_data(new_title=None if message.text.strip() == "-" else message.text.strip())
    await state.set_state(EditAnimeState.new_poster)
    await message.answer(
        "Yangi poster havolasini kiriting (o'zgartirmaslik uchun <code>-</code>, o'chirish uchun <code>yo'q</code>):"
    )


@dp.message(EditAnimeState.new_poster, F.text)
async def edit_anime_save(message: types.Message, state: FSMContext):
    val = message.text.strip()
    data = await state.get_data()
    async with db.connect() as c:
        if data.get("new_title"):
            await c.execute("UPDATE anime SET title = ? WHERE code = ?", (data["new_title"], data["code"]))
        if val == "yo'q":
            await c.execute("UPDATE anime SET poster_url = NULL WHERE code = ?", (data["code"],))
        elif val != "-":
            if not URL_RE.match(val):
                await message.answer("❌ Havola https:// bilan boshlanishi kerak. Qayta kiriting:")
                return
            await c.execute("UPDATE anime SET poster_url = ? WHERE code = ?", (val, data["code"]))
    await message.answer("✅ Anime yangilandi!", reply_markup=admin_menu())
    await state.clear()


@dp.message(F.text == B_DEL_ANIME)
async def del_anime_cmd(message: types.Message):
    if not await is_admin(message.from_user.id):
        return
    await message.answer("O'chirish uchun kodni shunday yuboring: <code>/del_101</code>")


@dp.message(F.text.startswith("/del_"))
async def del_anime_ask(message: types.Message):
    if not await is_admin(message.from_user.id):
        return
    code = message.text[len("/del_"):].strip()
    async with db.connect() as c:
        async with c.execute("SELECT title FROM anime WHERE code = ?", (code,)) as cur:
            anime = await cur.fetchone()
    if not anime:
        await message.answer("❌ Bunday kodli anime topilmadi.")
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🗑 Ha, o'chirish", callback_data=f"delanime:{code}"),
        InlineKeyboardButton(text="↩️ Yo'q", callback_data="delanime_no"),
    ]])
    await message.answer(
        f"⚠️ <b>{esc(anime[0])}</b> (<code>{esc(code)}</code>) va uning BARCHA qismlari o'chiriladi. Tasdiqlaysizmi?",
        reply_markup=kb,
    )


@dp.callback_query(F.data == "delanime_no")
async def del_anime_no(call: types.CallbackQuery):
    await call.message.edit_text("↩️ Bekor qilindi.")
    await call.answer()


@dp.callback_query(F.data.startswith("delanime:"))
async def del_anime_do(call: types.CallbackQuery):
    if not await require_admin_cb(call):
        return
    code = call.data.split(":", 1)[1]
    async with db.connect() as c:
        await c.execute("DELETE FROM episodes WHERE anime_code = ?", (code,))
        await c.execute("DELETE FROM anime WHERE code = ?", (code,))
    await call.message.edit_text(f"🗑 <code>{esc(code)}</code> kodli anime va barcha qismlari o'chirildi.")
    await call.answer()


# --- QISM BOSHQARUVI + AVTO-POST ---
async def backup_to_storage(from_chat_id: int, message_id: int):
    """Videoni yopiq zaxira kanalga nusxalaydi. (storage_chat_id, storage_msg_id) yoki (None, None)."""
    if not STORAGE_CHANNEL_ID:
        return None, None
    try:
        r = await bot.copy_message(chat_id=STORAGE_CHANNEL_ID, from_chat_id=from_chat_id, message_id=message_id)
        return STORAGE_CHANNEL_ID, r.message_id
    except Exception as e:
        log.warning("Zaxira kanalga nusxalab bo'lmadi: %s", e)
        return None, None


UPSERT_EP = (
    "INSERT INTO episodes (anime_code, season, ep_num, file_id, storage_chat_id, storage_msg_id) "
    "VALUES (?, ?, ?, ?, ?, ?) "
    "ON CONFLICT (anime_code, season, ep_num) DO UPDATE SET "
    "file_id = EXCLUDED.file_id, storage_chat_id = EXCLUDED.storage_chat_id, "
    "storage_msg_id = EXCLUDED.storage_msg_id"
)


async def autopost(title, code, season, is_new_season, ep_label, poster_id) -> list[str]:
    async with db.connect() as c:
        async with c.execute("SELECT ch_id FROM auto_channels") as cur:
            channels = [r[0] for r in await cur.fetchall()]
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🎬 Botda tomosha qilish", url=f"https://t.me/{BOT_USERNAME}?start={code}")
    ]])
    errors = []
    for ch_id in channels:
        try:
            if is_new_season:
                await bot.send_photo(
                    ch_id, poster_id, reply_markup=kb,
                    caption=(f"🔥 <b>YANGI FASL PREMYERASI!</b>\n\n🎬 <b>Nomi:</b> {esc(title)}\n"
                             f"🗓 <b>Fasl:</b> {season}-Fasl\n🔑 <b>Kodi:</b> <code>{esc(code)}</code>"),
                )
            await bot.send_photo(
                ch_id, poster_id, reply_markup=kb,
                caption=(f"🎬 <b>{esc(title)}</b>\n\n📌 <b>{season}-Fasl | {ep_label}</b>\n"
                         f"🔑 <b>Anime kodi:</b> <code>{esc(code)}</code>"),
            )
        except Exception as e:
            errors.append(f"{ch_id}: {e}")
    return errors


async def report_errors(message: types.Message, errors: list[str]):
    if errors:
        await message.answer("⚠️ Ba'zi kanallarga post yuborilmadi:\n" + "\n".join(esc(e) for e in errors))


@dp.message(F.text == B_ADD_EP)
async def add_ep_start(message: types.Message, state: FSMContext):
    if not await is_admin(message.from_user.id):
        return
    await state.set_state(EpisodeState.code)
    await message.answer("Anime kodini kiriting:")


@dp.message(EpisodeState.code, F.text)
async def add_ep_code(message: types.Message, state: FSMContext):
    code = message.text.strip()
    async with db.connect() as c:
        async with c.execute("SELECT title FROM anime WHERE code = ?", (code,)) as cur:
            anime = await cur.fetchone()
    if not anime:
        await message.answer("❌ Anime topilmadi!", reply_markup=admin_menu())
        await state.clear()
        return
    await state.update_data(code=code, title=anime[0])
    await state.set_state(EpisodeState.season)
    await message.answer("Fasl raqamini kiriting (masalan: <code>1</code>):")


@dp.message(EpisodeState.season, F.text)
async def add_ep_season(message: types.Message, state: FSMContext):
    if not message.text.strip().isdigit():
        await message.answer("❌ Faqat raqam kiriting:")
        return
    await state.update_data(season=int(message.text))
    await state.set_state(EpisodeState.ep_num)
    await message.answer("Qism raqamini kiriting:")


@dp.message(EpisodeState.ep_num, F.text)
async def add_ep_num(message: types.Message, state: FSMContext):
    if not message.text.strip().isdigit():
        await message.answer("❌ Faqat raqam kiriting:")
        return
    await state.update_data(ep_num=int(message.text))
    await state.set_state(EpisodeState.video)
    await message.answer("📹 Videoni yuboring:")


@dp.message(EpisodeState.video, F.video)
async def add_ep_video(message: types.Message, state: FSMContext):
    await state.update_data(file_id=message.video.file_id, video_msg_id=message.message_id)
    await state.set_state(EpisodeState.poster)
    await message.answer("📸 Kanalga avto-post uchun <b>POSTER (RASM)</b> yuboring:")


@dp.message(EpisodeState.poster, F.photo)
async def add_ep_finish(message: types.Message, state: FSMContext):
    poster_id = message.photo[-1].file_id
    d = await state.get_data()
    code, season, ep_num, title = d["code"], d["season"], d["ep_num"], d["title"]

    sc, sm = await backup_to_storage(message.chat.id, d["video_msg_id"])
    async with db.connect() as c:
        async with c.execute(
            "SELECT COUNT(*) FROM episodes WHERE anime_code = ? AND season = ?", (code, season)
        ) as cur:
            count = (await cur.fetchone())[0]
        await c.execute(UPSERT_EP, (code, season, ep_num, d["file_id"], sc, sm))

    note = ""
    if STORAGE_CHANNEL_ID and not sc:
        note = "\n⚠️ Zaxira kanalga nusxalab bo'lmadi (bot kanalda admin ekanini tekshiring)."
    await message.answer("✅ Qism saqlandi, avto-postlar yuborilmoqda..." + note, reply_markup=admin_menu())
    errors = await autopost(title, code, season, count == 0, f"{ep_num}-Qism", poster_id)
    await report_errors(message, errors)
    await state.clear()


# --- KO'P QISM ---
@dp.message(F.text == B_BULK)
async def bulk_ep_start(message: types.Message, state: FSMContext):
    if not await is_admin(message.from_user.id):
        return
    await state.set_state(BulkEpisodeState.code)
    await message.answer("Anime kodini kiriting:")


@dp.message(BulkEpisodeState.code, F.text)
async def bulk_ep_code(message: types.Message, state: FSMContext):
    code = message.text.strip()
    async with db.connect() as c:
        async with c.execute("SELECT title FROM anime WHERE code = ?", (code,)) as cur:
            anime = await cur.fetchone()
    if not anime:
        await message.answer("❌ Anime topilmadi!", reply_markup=admin_menu())
        await state.clear()
        return
    await state.update_data(code=code, title=anime[0])
    await state.set_state(BulkEpisodeState.season)
    await message.answer("Fasl raqamini kiriting (masalan: <code>1</code>):")


@dp.message(BulkEpisodeState.season, F.text)
async def bulk_ep_season(message: types.Message, state: FSMContext):
    if not message.text.strip().isdigit():
        await message.answer("❌ Faqat raqam kiriting:")
        return
    await state.update_data(season=int(message.text))
    await state.set_state(BulkEpisodeState.start_ep)
    await message.answer("Nechinchi qismdan boshlab yuklaysiz? (masalan: <code>1</code>):")


@dp.message(BulkEpisodeState.start_ep, F.text)
async def bulk_ep_start_num(message: types.Message, state: FSMContext):
    if not message.text.strip().isdigit():
        await message.answer("❌ Faqat raqam kiriting:")
        return
    await state.update_data(start_ep=int(message.text), videos=[])
    await state.set_state(BulkEpisodeState.videos)
    await message.answer(
        "📹 Endi videolarni <b>tartib bilan, birin-ketin</b> yuboring (1-qism, 2-qism, 3-qism...).\n\n"
        f"Barchasini yuborib bo'lgach, «{B_FINISH}» tugmasini bosing.",
        reply_markup=bulk_finish_kb(),
    )


@dp.message(BulkEpisodeState.videos, F.video)
async def bulk_ep_collect_video(message: types.Message, state: FSMContext):
    d = await state.get_data()
    videos = d.get("videos", [])
    videos.append([message.video.file_id, message.message_id])
    await state.update_data(videos=videos)
    await message.answer(
        f"✅ {d['start_ep'] + len(videos) - 1}-qism qabul qilindi. (Jami: {len(videos)} ta)\nDavom eting yoki tugating."
    )


@dp.message(BulkEpisodeState.videos, F.text == B_FINISH)
async def bulk_ep_finish_upload(message: types.Message, state: FSMContext):
    d = await state.get_data()
    videos = d.get("videos", [])
    if not videos:
        await message.answer("❌ Hech qanday video yuklanmadi! Kamida bitta video yuboring.")
        return
    await state.set_state(BulkEpisodeState.poster)
    await message.answer(
        f"📸 {len(videos)} ta qism uchun kanalga avto-post qilinadigan <b>POSTER (RASM)</b>ni yuboring:",
        reply_markup=ReplyKeyboardRemove(),
    )


@dp.message(BulkEpisodeState.videos)
async def bulk_ep_wrong_input(message: types.Message):
    await message.answer(f"⚠️ Iltimos, video yuboring yoki «{B_FINISH}» tugmasini bosing.")


@dp.message(BulkEpisodeState.poster, F.photo)
async def bulk_ep_save(message: types.Message, state: FSMContext):
    poster_id = message.photo[-1].file_id
    d = await state.get_data()
    code, season, start_ep, videos, title = d["code"], d["season"], d["start_ep"], d["videos"], d["title"]

    await message.answer("⏳ Saqlanmoqda...")
    rows, backup_fail = [], 0
    for i, (file_id, msg_id) in enumerate(videos):
        sc, sm = await backup_to_storage(message.chat.id, msg_id)
        if STORAGE_CHANNEL_ID and not sc:
            backup_fail += 1
        rows.append((code, season, start_ep + i, file_id, sc, sm))
        if STORAGE_CHANNEL_ID:
            await asyncio.sleep(0.3)

    async with db.connect() as c:
        async with c.execute(
            "SELECT COUNT(*) FROM episodes WHERE anime_code = ? AND season = ?", (code, season)
        ) as cur:
            existing = (await cur.fetchone())[0]
        await c.executemany(UPSERT_EP, rows)  # bitta tranzaksiya: yo hammasi, yo hech biri

    end_ep = start_ep + len(videos) - 1
    note = f"\n⚠️ {backup_fail} ta qism zaxira kanalga nusxalanmadi." if backup_fail else ""
    await message.answer(
        f"✅ {len(videos)} ta qism ({start_ep}-{end_ep}) saqlandi, avto-postlar yuborilmoqda...{note}",
        reply_markup=admin_menu(),
    )
    label = f"{start_ep}-{end_ep}-Qismlar" if len(videos) > 1 else f"{start_ep}-Qism"
    errors = await autopost(title, code, season, existing == 0, label, poster_id)
    await report_errors(message, errors)
    await state.clear()


# --- QISM O'CHIRISH ---
@dp.message(F.text == B_DEL_EP)
async def del_ep_start(message: types.Message, state: FSMContext):
    if not await is_admin(message.from_user.id):
        return
    await state.set_state(DelEpisodeState.code)
    await message.answer("Anime kodini kiriting:")


@dp.message(DelEpisodeState.code, F.text)
async def del_ep_code(message: types.Message, state: FSMContext):
    await state.update_data(code=message.text.strip())
    await state.set_state(DelEpisodeState.season)
    await message.answer("Fasl raqamini kiriting:")


@dp.message(DelEpisodeState.season, F.text)
async def del_ep_season(message: types.Message, state: FSMContext):
    if not message.text.strip().isdigit():
        await message.answer("❌ Faqat raqam kiriting:")
        return
    await state.update_data(season=int(message.text))
    await state.set_state(DelEpisodeState.ep_num)
    await message.answer("O'chiriladigan qism raqamini kiriting:")


@dp.message(DelEpisodeState.ep_num, F.text)
async def del_ep_do(message: types.Message, state: FSMContext):
    if not message.text.strip().isdigit():
        await message.answer("❌ Faqat raqam kiriting:")
        return
    d = await state.get_data()
    async with db.connect() as c:
        cur = await c.execute(
            "DELETE FROM episodes WHERE anime_code = ? AND season = ? AND ep_num = ?",
            (d["code"], d["season"], int(message.text)),
        )
    if cur.rowcount > 0:
        await message.answer("🗑 Qism o'chirildi.", reply_markup=admin_menu())
    else:
        await message.answer("❌ Bunday qism topilmadi.", reply_markup=admin_menu())
    await state.clear()


# --- MAJBURIY KANALLAR ---
@dp.message(F.text == B_CHANNELS)
async def channels_cmd(message: types.Message):
    if not await is_admin(message.from_user.id):
        return
    async with db.connect() as c:
        async with c.execute("SELECT id, title, ch_type FROM channels") as cur:
            chs = await cur.fetchall()

    text = "📢 <b>Majburiy kanallar ro'yxati:</b>\n\n"
    ikb = []
    if chs:
        for cid, ctitle, ctype in chs:
            text += f"🔹 <b>{esc(ctitle)}</b> ({esc(ctype).capitalize()})\n"
            ikb.append([InlineKeyboardButton(text=f"❌ O'chirish: {ctitle}", callback_data=f"delch:{cid}")])
    else:
        text += "Hozircha majburiy kanallar yo'q.\n"
    ikb.append([InlineKeyboardButton(text="➕ Ommaviy kanal", callback_data="addch:ommaviy")])
    ikb.append([InlineKeyboardButton(text="➕ Shaxsiy kanal", callback_data="addch:shaxsiy")])
    ikb.append([InlineKeyboardButton(text="➕ Zayavka kanal", callback_data="addch:zayafka")])
    await message.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=ikb))


@dp.callback_query(F.data.startswith("addch:"))
async def add_ch_type(call: types.CallbackQuery, state: FSMContext):
    if not await require_admin_cb(call):
        return
    await state.update_data(ch_type=call.data.split(":", 1)[1])
    await state.set_state(ChannelState.ch_id)
    await call.message.answer("Kanal <b>ID</b>sini kiriting (masalan: <code>-100123456789</code>):")
    await call.answer()


@dp.message(ChannelState.ch_id, F.text)
async def add_ch_id(message: types.Message, state: FSMContext):
    try:
        ch_id = int(message.text.strip())
    except ValueError:
        await message.answer("❌ Kanal IDsi raqam bo'lishi kerak (masalan: -100123456789). Qayta kiriting:")
        return
    await state.update_data(ch_id=ch_id)
    await state.set_state(ChannelState.title)
    await message.answer("Kanal nomini kiriting:")


@dp.message(ChannelState.title, F.text)
async def add_ch_title(message: types.Message, state: FSMContext):
    await state.update_data(title=message.text.strip())
    await state.set_state(ChannelState.link)
    await message.answer("Kanal <b>LINKI</b>ni kiriting (masalan: <code>https://t.me/...</code>):")


@dp.message(ChannelState.link, F.text)
async def add_ch_save(message: types.Message, state: FSMContext):
    link = message.text.strip()
    if not URL_RE.match(link):
        await message.answer("❌ Havola https:// bilan boshlanishi kerak. Qayta kiriting:")
        return
    d = await state.get_data()
    async with db.connect() as c:
        await c.execute(
            "INSERT INTO channels (ch_id, ch_type, title, link) VALUES (?, ?, ?, ?)",
            (d["ch_id"], d["ch_type"], d["title"], link),
        )
    await message.answer("✅ Majburiy kanal saqlandi!", reply_markup=admin_menu())
    await state.clear()


@dp.callback_query(F.data.startswith("delch:"))
async def del_ch(call: types.CallbackQuery):
    if not await require_admin_cb(call):
        return
    cid = int(call.data.split(":", 1)[1])
    async with db.connect() as c:
        await c.execute("DELETE FROM channels WHERE id = ?", (cid,))
    await call.answer("🗑 Kanal muvaffaqiyatli o'chirildi!", show_alert=True)
    await call.message.delete()


# --- QO'SHIMCHA LINKLAR ---
@dp.message(F.text == B_LINKS)
async def extra_links_cmd(message: types.Message):
    if not await is_admin(message.from_user.id):
        return
    async with db.connect() as c:
        async with c.execute("SELECT id, title, url FROM extra_links") as cur:
            links = await cur.fetchall()
    text = "🔗 <b>Qo'shimcha linklar (tugmalar):</b>\n\n"
    ikb = []
    if links:
        for lid, ltitle, lurl in links:
            text += f'🔹 <a href="{html.escape(lurl)}">{esc(ltitle)}</a>\n'
            ikb.append([InlineKeyboardButton(text=f"🗑 O'chirish: {ltitle}", callback_data=f"dellink:{lid}")])
    else:
        text += "Hozircha qo'shimcha linklar yo'q.\n"
    ikb.append([InlineKeyboardButton(text="➕ Yangi link qo'shish", callback_data="addlink")])
    await message.answer(
        text, reply_markup=InlineKeyboardMarkup(inline_keyboard=ikb), disable_web_page_preview=True
    )


@dp.callback_query(F.data.startswith("dellink:"))
async def del_link_callback(call: types.CallbackQuery):
    if not await require_admin_cb(call):
        return
    lid = int(call.data.split(":", 1)[1])
    async with db.connect() as c:
        await c.execute("DELETE FROM extra_links WHERE id = ?", (lid,))
    await call.answer("🗑 Link o'chirildi!", show_alert=True)
    await call.message.delete()


@dp.callback_query(F.data == "addlink")
async def add_link_start_cb(call: types.CallbackQuery, state: FSMContext):
    if not await require_admin_cb(call):
        return
    await state.set_state(ExtraLinkState.title)
    await call.message.answer("Tugma matnini kiriting (masalan: <code>💬 Bizning guruh</code>):")
    await call.answer()


@dp.message(ExtraLinkState.title, F.text)
async def extra_link_title(message: types.Message, state: FSMContext):
    await state.update_data(title=message.text)
    await state.set_state(ExtraLinkState.url)
    await message.answer("URL manzilni kiriting:")


@dp.message(ExtraLinkState.url, F.text)
async def extra_link_save(message: types.Message, state: FSMContext):
    url = message.text.strip()
    if not URL_RE.match(url):
        await message.answer("❌ Havola https:// bilan boshlanishi kerak. Qayta kiriting:")
        return
    d = await state.get_data()
    async with db.connect() as c:
        await c.execute("INSERT INTO extra_links (title, url) VALUES (?, ?)", (d["title"], url))
    await message.answer("✅ Qo'shimcha link saqlandi!", reply_markup=admin_menu())
    await state.clear()


# --- AVTO-KANAL ---
@dp.message(F.text == B_AUTO)
async def auto_channel_cmd(message: types.Message, state: FSMContext):
    if not await is_admin(message.from_user.id):
        return
    await state.set_state(AutoChannelState.ch_id)
    await message.answer("Avto-post yuboriladigan kanal <b>ID</b>sini kiriting (masalan: <code>-100123456789</code>):")


@dp.message(AutoChannelState.ch_id, F.text)
async def auto_channel_save(message: types.Message, state: FSMContext):
    try:
        ch_id = int(message.text.strip())
    except ValueError:
        await message.answer("❌ Kanal IDsi faqat raqamlardan iborat bo'lishi kerak! Qayta kiriting:")
        return
    async with db.connect() as c:
        await c.execute("INSERT OR REPLACE INTO auto_channels (ch_id) VALUES (?)", (ch_id,))
    await message.answer(
        f"✅ Avto-kanal (<code>{ch_id}</code>) muvaffaqiyatli biriktirildi!", reply_markup=admin_menu()
    )
    await state.clear()


# --- XABAR YUBORISH ---
@dp.message(F.text == B_BROADCAST)
async def broad_start(message: types.Message, state: FSMContext):
    if not await is_admin(message.from_user.id):
        return
    await state.set_state(BroadcastState.message)
    await message.answer("Barcha foydalanuvchilarga yuboriladigan xabarni (matn, rasm yoki video) kiriting.\nBekor qilish: /cancel")


@dp.message(BroadcastState.message)
async def broad_send(message: types.Message, state: FSMContext):
    await state.clear()
    async with db.connect() as c:
        async with c.execute("SELECT user_id FROM users") as cur:
            users = [r[0] for r in await cur.fetchall()]

    ok = fail = 0
    blocked = []
    await message.answer(f"🚀 Xabar yuborish boshlandi ({len(users)} ta)...")
    for uid in users:
        try:
            await message.copy_to(chat_id=uid)
            ok += 1
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after)
            try:
                await message.copy_to(chat_id=uid)
                ok += 1
            except Exception:
                fail += 1
        except TelegramForbiddenError:
            blocked.append(uid)  # botni bloklagan
        except Exception:
            fail += 1
        await asyncio.sleep(0.05)  # ~20 xabar/soniya, Telegram limitidan past

    if blocked:
        async with db.connect() as c:
            await c.executemany("DELETE FROM users WHERE user_id = ?", [(u,) for u in blocked])

    await message.answer(
        f"✅ Xabar yuborildi!\n🟢 Muvaffaqiyatli: {ok}\n🚫 Botni bloklaganlar (bazadan olib tashlandi): {len(blocked)}\n🔴 Boshqa xato: {fail}",
        reply_markup=admin_menu(),
    )


# --- STATISTIKA ---
@dp.message(F.text == B_STATS)
async def stats_cmd(message: types.Message):
    if not await is_admin(message.from_user.id):
        return
    async with db.connect() as c:
        res = []
        for table in ("users", "anime", "episodes", "channels"):
            async with c.execute(f"SELECT COUNT(*) FROM {table}") as cur:
                res.append((await cur.fetchone())[0])
        async with c.execute("SELECT COUNT(*) FROM episodes WHERE storage_msg_id IS NOT NULL") as cur:
            backed = (await cur.fetchone())[0]
    u, a, e, ch = res
    await message.answer(
        "📊 <b>BOT STATISTIKASI</b>\n\n"
        f"👥 Barcha foydalanuvchilar: <b>{u} ta</b>\n"
        f"🎬 Animelar soni: <b>{a} ta</b>\n"
        f"📹 Qismlar soni: <b>{e} ta</b>\n"
        f"💾 Zaxira kanalda nusxasi bor: <b>{backed} ta</b>\n"
        f"📢 Majburiy kanallar: <b>{ch} ta</b>"
    )


# --- ADMINLAR ---
@dp.message(F.text == B_ADMINS)
async def show_admins(message: types.Message):
    if not await is_admin(message.from_user.id):
        return
    async with db.connect() as c:
        async with c.execute("SELECT user_id FROM admins") as cur:
            admins = await cur.fetchall()
    text = f"👑 <b>Asosiy Admin:</b> <code>{ADMIN_ID}</code>\n\n👥 <b>Yordamchi Adminlar:</b>\n"
    if admins:
        text += "".join(f"{i}. <code>{uid}</code>\n" for i, (uid,) in enumerate(admins, 1))
    else:
        text += "Hozircha qo'shimcha adminlar yo'q."
    await message.answer(text)


@dp.message(F.text == B_ADD_ADMIN)
async def admin_add_start(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        await message.answer("❌ Admin qo'shish huquqi faqat asosiy adminga berilgan!")
        return
    await state.set_state(AdminState.user_id)
    await message.answer("Yangi adminning Telegram <b>ID</b>sini kiriting:")


@dp.message(AdminState.user_id, F.text)
async def admin_save(message: types.Message, state: FSMContext):
    if not message.text.strip().isdigit():
        await message.answer("❌ ID faqat raqamlardan iborat bo'lishi kerak!")
        return
    new_id = int(message.text.strip())
    if new_id == ADMIN_ID:
        await message.answer("⚠️ Bu ID asosiy admin IDsi bilan bir xil!", reply_markup=admin_menu())
        await state.clear()
        return
    async with db.connect() as c:
        await c.execute("INSERT OR IGNORE INTO admins (user_id) VALUES (?)", (new_id,))
    await message.answer(f"✅ <code>{new_id}</code> muvaffaqiyatli admin qilindi!", reply_markup=admin_menu())
    await state.clear()


@dp.message(F.text == B_DEL_ADMIN)
async def admin_del_start(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        await message.answer("❌ Admin o'chirish huquqi faqat asosiy adminga berilgan!")
        return
    await state.set_state(AdminState.del_user_id)
    await message.answer("O'chirmoqchi bo'lgan adminning Telegram <b>ID</b>sini kiriting:")


@dp.message(AdminState.del_user_id, F.text)
async def admin_delete_save(message: types.Message, state: FSMContext):
    if not message.text.strip().isdigit():
        await message.answer("❌ ID faqat raqamlardan iborat bo'lishi kerak!")
        return
    target = int(message.text.strip())
    if target == ADMIN_ID:
        await message.answer("❌ Asosiy adminni o'chirib bo'lmaydi!", reply_markup=admin_menu())
        await state.clear()
        return
    async with db.connect() as c:
        cur = await c.execute("DELETE FROM admins WHERE user_id = ?", (target,))
    if cur.rowcount > 0:
        await message.answer(f"🗑 <code>{target}</code> adminlikdan olib tashlandi!", reply_markup=admin_menu())
    else:
        await message.answer("❌ Bunday IDli admin ro'yxatda topilmadi.", reply_markup=admin_menu())
    await state.clear()


# --- QIDIRUV (kod yuborilganda) ---
@dp.message(StateFilter(None), F.text, ~F.text.startswith("/"))
async def search_anime(message: types.Message):
    uid = message.from_user.id
    admin = await is_admin(uid)
    if not BOT_ACTIVE and not admin:
        return
    code = message.text.strip()
    if not admin:
        unsubbed = await check_subscribes(uid)
        if unsubbed:
            await prompt_subscribe(message, unsubbed, code if CODE_RE.match(code) else None)
            return
    await send_anime_by_code(message, code)


# Holat ichida kutilmagan xabar kelsa (eng oxirgi handler)
@dp.message(~StateFilter(None))
async def state_fallback(message: types.Message):
    await message.answer("⚠️ Kutilgan javob emas. Bekor qilish uchun /cancel yuboring.")


# --- ISHGA TUSHIRISH ---
async def start_web_server():
    port = os.environ.get("PORT")
    if not port:
        return  # oddiy bot hostingida port kerak emas
    app = web.Application()

    async def health(_):
        return web.Response(text="Bot runs smoothly!")

    app.router.add_get("/", health)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(port)).start()


async def main():
    global BOT_USERNAME
    logging.basicConfig(level=logging.INFO)
    await db.init_db()
    await start_web_server()

    BOT_USERNAME = (await bot.get_me()).username
    if WEBAPP_URL:
        try:
            await bot.set_chat_menu_button(
                menu_button=MenuButtonWebApp(text="🌐 Sayt", web_app=WebAppInfo(url=WEBAPP_URL))
            )
        except Exception as e:
            log.warning("Menyu tugmasini o'rnatib bo'lmadi: %s", e)

    # Bot o'chiq turganda yig'ilib qolgan eski xabarlarni tashlab yuboradi
    await bot.delete_webhook(drop_pending_updates=True)
    try:
        await dp.start_polling(bot)
    finally:
        await db.close_db()


if __name__ == "__main__":
    asyncio.run(main())
