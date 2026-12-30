from __future__ import annotations

import asyncio
import html
from contextlib import asynccontextmanager
from collections.abc import AsyncIterator
import json
import logging
import os
import re
import secrets
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import urlparse

import aiosqlite
from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.types import (
    InputMediaDocument,
    InputMediaVideo,
    InputRichMessage,
    InputRichMessageMedia,
    Message,
    CallbackQuery,
)
from cryptography.fernet import Fernet, InvalidToken
from dotenv import load_dotenv

from bot_emojis import emoji, strip_custom_emoji
from storage import SQLiteStorage

load_dotenv()

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("bymevpn-media")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
BOT_USERNAME = os.getenv("BOT_USERNAME", "ByMeVPNMediaBot").strip().lstrip("@")
PRODUCT_BOT_USERNAME = os.getenv("PRODUCT_BOT_USERNAME", "ByMeVPNbot").strip().lstrip("@")
BRAND_NAME = os.getenv("BRAND_NAME", "ByMeVPN").strip()
CAMPAIGN_HASHTAG = os.getenv("CAMPAIGN_HASHTAG", "#bymevpn").strip() or "#bymevpn"
DB_PATH = os.getenv("DB_PATH", "data/media_bot.sqlite3")
ADMIN_IDS = {
    int(value.strip())
    for value in os.getenv("ADMIN_IDS", "").split(",")
    if value.strip().isdigit()
}
FERNET_KEY = os.getenv("PAYOUT_ENCRYPTION_KEY", "").strip()
MIN_PAYOUT_RUB = Decimal(os.getenv("MIN_PAYOUT_RUB", "0"))
SUPPORT_USERNAME = os.getenv("SUPPORT_USERNAME", "").strip().lstrip("@")
BANNER_PRICE_TRIAL_FILE_ID = os.getenv("BANNER_PRICE_TRIAL_FILE_ID", "").strip()
BANNER_WHITELISTS_FILE_ID = os.getenv("BANNER_WHITELISTS_FILE_ID", "").strip()
HERO_VIDEO_FILE_ID = os.getenv("HERO_VIDEO_FILE_ID", "").strip()

router = Router()

_UI_LOCKS: dict[int, asyncio.Lock] = {}


def ui_lock(chat_id: int) -> asyncio.Lock:
    return _UI_LOCKS.setdefault(chat_id, asyncio.Lock())


class UserFlow(StatesGroup):
    account_url = State()
    video_link = State()
    video_proof = State()
    payee_name = State()
    sbp_phone = State()
    sbp_bank = State()
    card_number = State()
    payout_amount = State()


class AdminFlow(StatesGroup):
    review_views = State()
    reject_submission = State()
    payout_reject_reason = State()
    file_id = State()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def esc(value: object) -> str:
    return html.escape(str(value or ""), quote=True)


def rub(value: Decimal | float | int) -> str:
    amount = Decimal(str(value)).quantize(Decimal("0.01"))
    if amount == amount.to_integral():
        return f"{int(amount):,}".replace(",", " ") + " ₽"
    return f"{amount:,.2f}".replace(",", " ").replace(".", ",") + " ₽"


def get_cipher() -> Fernet:
    if not FERNET_KEY:
        raise RuntimeError("PAYOUT_ENCRYPTION_KEY is not configured")
    try:
        return Fernet(FERNET_KEY.encode("ascii"))
    except Exception as exc:
        raise RuntimeError("PAYOUT_ENCRYPTION_KEY is invalid") from exc


def encrypt_payload(payload: dict) -> str:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return get_cipher().encrypt(raw).decode("ascii")


def decrypt_payload(value: str) -> dict:
    try:
        raw = get_cipher().decrypt(value.encode("ascii"))
        return json.loads(raw.decode("utf-8"))
    except (InvalidToken, ValueError, json.JSONDecodeError) as exc:
        raise RuntimeError("Could not decrypt payout details") from exc


@asynccontextmanager
async def connect_db() -> AsyncIterator[aiosqlite.Connection]:
    """Yield one initialized SQLite connection and always close it."""
    db = await aiosqlite.connect(DB_PATH)
    try:
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA foreign_keys = ON")
        yield db
    finally:
        await db.close()


async def init_db() -> None:
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript(
            """
            PRAGMA journal_mode = WAL;
            PRAGMA foreign_keys = ON;

            CREATE TABLE IF NOT EXISTS authors (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                referral_code TEXT NOT NULL UNIQUE,
                referred_by INTEGER,
                created_at TEXT NOT NULL,
                is_banned INTEGER NOT NULL DEFAULT 0,
                rate_bonus_percent REAL NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES authors(user_id) ON DELETE CASCADE,
                platform TEXT NOT NULL,
                profile_url TEXT NOT NULL,
                profile_name TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(user_id, profile_url)
            );

            CREATE TABLE IF NOT EXISTS submissions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES authors(user_id),
                account_id INTEGER NOT NULL REFERENCES accounts(id),
                platform TEXT NOT NULL,
                video_url TEXT NOT NULL UNIQUE,
                proof_file_id TEXT NOT NULL,
                proof_type TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                views INTEGER,
                credited_views INTEGER,
                rate_type TEXT,
                amount_rub REAL NOT NULL DEFAULT 0,
                reject_reason TEXT,
                created_at TEXT NOT NULL,
                reviewed_at TEXT
            );

            CREATE TABLE IF NOT EXISTS ledger (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES authors(user_id),
                submission_id INTEGER,
                payout_id INTEGER,
                entry_type TEXT NOT NULL,
                available_delta REAL NOT NULL DEFAULT 0,
                reserved_delta REAL NOT NULL DEFAULT 0,
                note TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS payout_details (
                user_id INTEGER PRIMARY KEY REFERENCES authors(user_id) ON DELETE CASCADE,
                method TEXT NOT NULL,
                payload_encrypted TEXT NOT NULL,
                masked TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS payout_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES authors(user_id),
                amount_rub REAL NOT NULL,
                method TEXT NOT NULL,
                details_snapshot_encrypted TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                admin_id INTEGER,
                admin_note TEXT,
                created_at TEXT NOT NULL,
                processed_at TEXT
            );

            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS ui_messages (
                chat_id INTEGER PRIMARY KEY,
                message_id INTEGER NOT NULL,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE INDEX IF NOT EXISTS idx_submissions_user ON submissions(user_id, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_submissions_status ON submissions(status, created_at);
            CREATE INDEX IF NOT EXISTS idx_payout_status ON payout_requests(status, created_at);
            CREATE INDEX IF NOT EXISTS idx_ledger_user ON ledger(user_id, created_at);
            """
        )
        await db.execute(
            "INSERT OR IGNORE INTO settings(key, value) VALUES('rate_general', '0')"
        )
        await db.execute(
            "INSERT OR IGNORE INTO settings(key, value) VALUES('rate_vpn', '0')"
        )
        await db.commit()


async def db_one(sql: str, params: tuple = ()) -> aiosqlite.Row | None:
    async with connect_db() as db:
        cursor = await db.execute(sql, params)
        row = await cursor.fetchone()
        await cursor.close()
        return row


async def db_all(sql: str, params: tuple = ()) -> list[aiosqlite.Row]:
    async with connect_db() as db:
        cursor = await db.execute(sql, params)
        rows = await cursor.fetchall()
        await cursor.close()
        return rows


async def db_execute(sql: str, params: tuple = ()) -> None:
    async with connect_db() as db:
        await db.execute(sql, params)
        await db.commit()



async def get_ui_message_id(chat_id: int) -> int | None:
    row = await db_one(
        "SELECT message_id FROM ui_messages WHERE chat_id = ?",
        (chat_id,),
    )
    return int(row["message_id"]) if row else None


async def _store_ui_message(chat_id: int, message_id: int) -> None:
    async with connect_db() as db:
        await db.execute(
            """
            INSERT INTO ui_messages(chat_id, message_id, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(chat_id) DO UPDATE SET
                message_id=excluded.message_id,
                updated_at=CURRENT_TIMESTAMP
            """,
            (chat_id, message_id),
        )
        await db.commit()


async def remember_ui_message(chat_id: int, message_id: int) -> None:
    async with ui_lock(chat_id):
        await _store_ui_message(chat_id, message_id)


async def ensure_author(user, referral_token: str | None = None) -> None:
    existing = await db_one("SELECT user_id FROM authors WHERE user_id = ?", (user.id,))
    if existing:
        await db_execute(
            "UPDATE authors SET username = ?, first_name = ? WHERE user_id = ?",
            (user.username, user.first_name, user.id),
        )
        return

    referral_code = secrets.token_urlsafe(8).replace("-", "").replace("_", "")[:10]
    referred_by = None
    if referral_token:
        ref = None
        if referral_token.isdigit():
            ref = await db_one(
                "SELECT user_id FROM authors WHERE user_id = ?",
                (int(referral_token),),
            )
        if not ref:
            ref = await db_one(
                "SELECT user_id FROM authors WHERE referral_code = ?",
                (referral_token,),
            )
        if ref and int(ref["user_id"]) != user.id:
            referred_by = int(ref["user_id"])

    await db_execute(
        """INSERT OR IGNORE INTO authors
           (user_id, username, first_name, referral_code, referred_by, created_at)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (user.id, user.username, user.first_name, referral_code, referred_by, now_iso()),
    )


async def author_is_banned(user_id: int) -> bool:
    row = await db_one("SELECT is_banned FROM authors WHERE user_id = ?", (user_id,))
    return bool(row and row["is_banned"])


async def get_balance(user_id: int) -> tuple[Decimal, Decimal]:
    row = await db_one(
        """SELECT COALESCE(SUM(available_delta), 0) AS available,
                  COALESCE(SUM(reserved_delta), 0) AS reserved
           FROM ledger WHERE user_id = ?""",
        (user_id,),
    )
    return Decimal(str(row["available"] or 0)), Decimal(str(row["reserved"] or 0))


async def get_paid_total(user_id: int) -> Decimal:
    row = await db_one(
        "SELECT COALESCE(SUM(amount_rub), 0) AS total FROM payout_requests WHERE user_id = ? AND status = 'paid'",
        (user_id,),
    )
    return Decimal(str(row["total"] or 0))


async def get_pending_count(user_id: int) -> int:
    row = await db_one(
        "SELECT COUNT(*) AS n FROM submissions WHERE user_id = ? AND status = 'pending'",
        (user_id,),
    )
    return int(row["n"] or 0)


async def get_accepted_count(user_id: int) -> int:
    row = await db_one(
        "SELECT COUNT(*) AS n FROM submissions WHERE user_id = ? AND status = 'approved'",
        (user_id,),
    )
    return int(row["n"] or 0)


async def get_rate(rate_type: str) -> Decimal:
    key = "rate_vpn" if rate_type == "vpn" else "rate_general"
    row = await db_one("SELECT value FROM settings WHERE key = ?", (key,))
    return Decimal(str(row["value"] if row else "0"))


async def set_rate(rate_type: str, amount: Decimal) -> None:
    key = "rate_vpn" if rate_type == "vpn" else "rate_general"
    await db_execute(
        "INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, str(amount)),
    )


def round_views(views: int) -> int:
    if views <= 50_000:
        step = 10_000
    elif views <= 100_000:
        step = 25_000
    elif views < 1_000_000:
        step = 100_000
    else:
        step = 500_000
    return (views // step) * step


def platform_from_url(url: str) -> str | None:
    try:
        host = (urlparse(url.strip()).hostname or "").lower()
    except ValueError:
        return None
    if host == "tiktok.com" or host.endswith(".tiktok.com"):
        return "TikTok"
    if host == "instagram.com" or host.endswith(".instagram.com"):
        return "Instagram"
    if host in {"youtube.com", "youtu.be"} or host.endswith(".youtube.com"):
        return "YouTube"
    return None


def clean_url(value: str) -> str:
    return value.strip().rstrip(".,!?)»")


def is_http_url(value: str) -> bool:
    try:
        parsed = urlparse(value)
        return parsed.scheme in {"http", "https"} and bool(parsed.netloc)
    except ValueError:
        return False


def referral_token_from_payload(payload: str) -> str | None:
    """Parse both primary ByMeVPN ref_<user_id> and legacy Media referral payloads."""
    value = (payload or "").strip()
    if value.startswith("ref_") and value[4:].isdigit():
        return value[4:]
    if value.startswith("src_u_") and value[6:]:
        return value[6:]
    if value.isdigit():
        return value
    return None


def profile_name_from_url(url: str, platform: str) -> str:
    path = urlparse(url).path.strip("/")
    segment = path.split("/")[0] if path else "profile"
    if platform == "TikTok" and segment.startswith("@"):
        return segment
    if platform == "YouTube" and segment not in {"", "shorts", "watch", "channel", "c"}:
        return segment
    return segment or platform


def format_status(status: str) -> str:
    return {
        "pending": "⏳ На проверке",
        "approved": f"{emoji('success')} Принят",
        "rejected": f"{emoji('error')} Отклонён",
    }.get(status, status)


def button(text: str, data: str | None = None, url: str | None = None, style: str | None = None) -> str:
    if url:
        attrs = f'type="url" url="{esc(url)}"'
    else:
        attrs = f'type="callback_data" data="{esc(data or "noop")}"'
    if style in {"primary", "success", "danger", "link"}:
        attrs += f' style="{style}"'
    return f"<tg-button {attrs}>{esc(text)}</tg-button>"


def button_rows(rows: list[list[tuple]]) -> str:
    result = []
    for row in rows:
        rendered = []
        for item in row:
            label, data, *optional = item
            url = optional[0] if optional else None
            style = optional[1] if len(optional) > 1 else None
            rendered.append(button(label, data=data, url=url, style=style))
        if rendered:
            result.append("<tg-button-row>" + "".join(rendered) + "</tg-button-row>")
    return "".join(result)


async def send_rich_chat(
    chat_id: int,
    body: str,
    rows: list[list[tuple]] | None = None,
    media_file_id: str | None = None,
    media_type: str = "video",
) -> None:
    """Create one UI message per chat and edit it for every subsequent screen."""
    content = body
    if media_file_id:
        if media_type == "document":
            content = '<figure><tg-document src="tg://document?id=media_video"></tg-document></figure><br>' + content
            input_media = InputMediaDocument(media=media_file_id)
        else:
            content = '<figure><video src="tg://video?id=media_video"></video></figure><br>' + content
            input_media = InputMediaVideo(media=media_file_id)
        media = [InputRichMessageMedia(id="media_video", media=input_media)]
    else:
        media = None
    if rows:
        content += "<br>" + button_rows(rows)

    rich_message = InputRichMessage(html=content, media=media)
    async with ui_lock(chat_id):
        message_id = await get_ui_message_id(chat_id)

        async def apply(rich_content: InputRichMessage) -> None:
            if message_id is not None:
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=message_id,
                    rich_message=rich_content,
                )
                return

            sent = await bot.send_rich_message(
                chat_id=chat_id,
                rich_message=rich_content,
            )
            await _store_ui_message(chat_id, sent.message_id)

        try:
            await apply(rich_message)
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc).casefold():
                return
            if "<tg-emoji " not in content:
                log.exception("Could not render the persistent UI message for chat %s", chat_id)
                raise

            log.warning("Custom emoji rejected by Telegram; retrying UI edit with Unicode fallback: %s", exc)
            fallback = InputRichMessage(html=strip_custom_emoji(content), media=media)
            try:
                await apply(fallback)
            except TelegramBadRequest as fallback_exc:
                if "message is not modified" in str(fallback_exc).casefold():
                    return
                log.exception("Could not render the persistent UI message for chat %s", chat_id)
                raise


async def send_page(message: Message, body: str, rows: list[list[tuple]] | None = None) -> None:
    await send_rich_chat(message.chat.id, body, rows)


async def render_callback(
    callback: CallbackQuery,
    body: str,
    rows: list[list[tuple]] | None = None,
    media_file_id: str | None = None,
    media_type: str = "video",
    *,
    answer: bool = True,
) -> None:
    if answer:
        await callback.answer()
    chat_id = callback.message.chat.id if callback.message else callback.from_user.id
    if callback.message:
        await remember_ui_message(chat_id, callback.message.message_id)
    await send_rich_chat(chat_id, body, rows, media_file_id, media_type)


async def main_page(message: Message) -> None:
    user_id = message.from_user.id
    available, _ = await get_balance(user_id)
    pending = await get_pending_count(user_id)
    accepted = await get_accepted_count(user_id)
    body = (
        f"<h1>{emoji('video')} Зарабатывайте на роликах с {esc(BRAND_NAME)}</h1>"
        "<blockquote>Вставьте наш баннер в свой ролик в TikTok, Reels или Shorts — "
        "получайте вознаграждение за подтверждённые просмотры.</blockquote>"
        f"<blockquote>{emoji('wallet')} К выплате: <b>{rub(available)}</b><br>"
        f"⏳ На проверке: <b>{pending}</b><br>"
        f"{emoji('success')} Принято роликов: <b>{accepted}</b></blockquote>"
    )
    rows = [
        [("✈️ Подать ролик", "submit:start", None, "success"), ("💰 Ставки", "menu:rates")],
        [("📱 Баннеры", "menu:banners"), ("🧾 Мои ролики", "menu:videos")],
        [("👤 Аккаунты", "menu:accounts"), ("💸 Выплата", "menu:payout")],
        [("ℹ️ Правила", "menu:rules")],
    ]
    await send_rich_chat(message.chat.id, body, rows, HERO_VIDEO_FILE_ID or None)


async def accounts_page(chat_id: int) -> None:
    author = await db_one(
        "SELECT referral_code FROM authors WHERE user_id = ?", (chat_id,)
    )
    accounts = await db_all(
        """SELECT ac.id, ac.platform, ac.profile_url, ac.profile_name,
                  COUNT(s.id) AS submission_count
           FROM accounts ac
           LEFT JOIN submissions s ON s.account_id = ac.id
           WHERE ac.user_id = ?
           GROUP BY ac.id
           ORDER BY ac.id""",
        (chat_id,),
    )
    invite_url = f"https://t.me/{PRODUCT_BOT_USERNAME}?start=ref_{chat_id}" if author else ""
    if accounts:
        items = []
        for item in accounts:
            items.append(
                f"<b>{esc(item['platform'])}</b> · {esc(item['profile_name'])}<br>"
                f"<a href=\"{esc(item['profile_url'])}\">{esc(item['profile_url'])}</a>"
            )
        account_text = "<br><br>".join(items)
    else:
        account_text = "Пока нет ни одного. Пришлите ссылку на профиль TikTok, Instagram или YouTube."
    body = (
        f"<h2>{emoji('account')} Аккаунты</h2>"
        f"{account_text}<br><br>"
        "<blockquote>🔗 Ссылка для шапки профиля — по желанию.<br>"
        "Она ведёт в основной бот ByMeVPN. Новые пользователи, пришедшие по вашей ссылке, учитываются реферальной системой сервиса. Авторам, которые приводят аудиторию, можем повышать ставку.</blockquote>"
    )
    if invite_url:
        body += f"<br><code>{esc(invite_url)}</code>"
    rows: list[list[tuple]] = []
    if len(accounts) < 3:
        rows.append([("➕ Добавить аккаунт", "account:add", None, "success")])
    for item in accounts:
        used_count = int(item["submission_count"] or 0)
        if used_count == 0:
            rows.append([(f"🗑 Удалить {item['platform']} · {item['profile_name'][:12]}", f"account:delete:{item['id']}", None, "danger")])
        else:
            body += f"<br><i>{esc(item['profile_name'])}: удалить нельзя — {used_count} роликов в истории.</i>"
    rows.append([("⬅️ В меню", "menu:home")])
    await send_rich_chat(chat_id, body, rows)


async def payout_page(chat_id: int) -> None:
    available, reserved = await get_balance(chat_id)
    paid = await get_paid_total(chat_id)
    details = await db_one(
        "SELECT method, masked FROM payout_details WHERE user_id = ?", (chat_id,)
    )
    pending = await db_all(
        "SELECT id, amount_rub, created_at FROM payout_requests WHERE user_id = ? AND status = 'pending' ORDER BY id DESC LIMIT 5",
        (chat_id,),
    )
    body = (
        f"<h2>{emoji('payout')} Выплата</h2>"
        f"<blockquote>👛 Доступно к выводу: <b>{rub(available)}</b><br>"
        f"⏳ В заявках: <b>{rub(reserved)}</b><br>"
        f"✅ Уже выплачено: <b>{rub(paid)}</b></blockquote>"
        "<b>Выплаты производятся вручную в рублях на СБП или банковскую карту.</b>"
    )
    if details:
        method_name = "СБП" if details["method"] == "sbp" else "Банковская карта"
        body += f"<br><br><b>Реквизиты:</b> {method_name} · {esc(details['masked'])}"
    else:
        body += "<br><br>Сначала добавьте реквизиты для получения выплаты."
    if pending:
        body += "<br><br><b>Заявки:</b><br>" + "<br>".join(
            f"№{int(item['id'])} · {rub(item['amount_rub'])} · на рассмотрении"
            for item in pending
        )
    accepted = await get_accepted_count(chat_id)
    if accepted and SUPPORT_USERNAME:
        body += f"<br><br>Поддержка: <a href=\"https://t.me/{esc(SUPPORT_USERNAME)}\">@{esc(SUPPORT_USERNAME)}</a>"
    rows = [
        [("💳 Реквизиты", "payout:details")],
        [("💸 Запросить выплату", "payout:request", None, "success")],
        [("📜 История выплат", "payout:history")],
        [("⬅️ В меню", "menu:home")],
    ]
    await send_rich_chat(chat_id, body, rows)


async def rates_page(chat_id: int) -> None:
    general = await get_rate("general")
    vpn = await get_rate("vpn")
    if general <= 0 and vpn <= 0:
        rate_text = "<blockquote>Ставки пока не опубликованы. Информация появится здесь после настройки программы.</blockquote>"
    else:
        rate_rows = [
            "<table bordered striped compact>",
            "<tr><th>Просмотры ролика</th><th>Обычный ролик</th><th>Ролик о VPN</th></tr>",
        ]
        for views in (10_000, 30_000, 50_000, 100_000, 500_000, 1_000_000):
            credited = round_views(views)
            general_amount = (Decimal(credited) / Decimal(1000) * general).quantize(Decimal("0.01"))
            vpn_amount = (Decimal(credited) / Decimal(1000) * vpn).quantize(Decimal("0.01"))
            label = f"{views:,}".replace(",", " ")
            rate_rows.append(
                f"<tr><td>{label}</td><td>{rub(general_amount)}</td><td>{rub(vpn_amount)}</td></tr>"
            )
        rate_rows.append("</table>")
        rate_text = (
            f"<b>Ставка за 1 000 просмотров:</b> обычный ролик — {rub(general)}; "
            f"ролик о VPN — {rub(vpn)}.<br><br>"
            "<b>Примеры выплат по ступеням</b><br>"
            + "".join(rate_rows)
        )
    body = (
        f"<h2>{emoji('stats')} Ставки</h2>"
        "<blockquote>Платим один раз за ролик — по просмотрам на момент проверки. "
        "Чем больше подтверждённых просмотров, тем больше сумма.</blockquote>"
        "<b>Как считаем просмотры</b>"
        "<table bordered striped compact>"
        "<tr><th>Просмотры</th><th>Учитываем с шагом</th></tr>"
        "<tr><td>До 50 000</td><td>10 000</td></tr>"
        "<tr><td>До 100 000</td><td>25 000</td></tr>"
        "<tr><td>До 1 000 000</td><td>100 000</td></tr>"
        "<tr><td>От 1 000 000</td><td>500 000</td></tr>"
        "</table>"
        f"{rate_text}"
        "<blockquote>Например, 33 000 просмотров считаем как 30 000. "
        "Постоянным авторам, которые приводят аудиторию, может быть повышена ставка.</blockquote>"
    )
    rows = [
        [("✈️ Подать ролик", "submit:start", None, "success")],
        [("⬅️ В меню", "menu:home")],
    ]
    await send_rich_chat(chat_id, body, rows)


async def banners_page(chat_id: int) -> None:
    body = (
        f"<h2>{emoji('banner')} Баннеры</h2>"
        "<blockquote>Выберите любой — бот пришлёт видео. Вставьте его в ролик: "
        "CapCut → «Наложение» → видео → «Удалить фон» → «Хромакей», цвет — синий.</blockquote>"
        "<b>Требования к вставке</b><br>"
        "✅ По центру, не меньше 25 % экрана<br>"
        "✅ Синий фон убран полностью<br>"
        "✅ Звук баннера оставьте, ускорение — не больше 1,1×<br>"
        f"✅ В описании ролика — хэштег {esc(CAMPAIGN_HASHTAG)}"
    )
    rows = [
        [("📱 Цена и пробный · 10 с", "banner:price")],
        [("📱 Белые списки · 5 с", "banner:white")],
        [("⬅️ В меню", "menu:home")],
    ]
    await send_rich_chat(chat_id, body, rows)


async def videos_page(chat_id: int) -> None:
    items = await db_all(
        """SELECT id, platform, video_url, status, views, credited_views, amount_rub, reject_reason
           FROM submissions WHERE user_id = ? ORDER BY id DESC LIMIT 10""",
        (chat_id,),
    )
    if not items:
        body = f"<h2>{emoji('video')} Мои ролики</h2><blockquote>Вы ещё не подавали ролики.</blockquote>"
        rows = [[("✈️ Подать ролик", "submit:start", None, "success")], [("⬅️ В меню", "menu:home")]]
    else:
        lines = []
        for item in items:
            lines.append(
                f"<b>№{int(item['id'])} · {esc(item['platform'])}</b><br>"
                f"{format_status(item['status'])}<br>"
                f"<a href=\"{esc(item['video_url'])}\">Открыть ролик</a>"
            )
            if item["status"] == "approved":
                lines[-1] += (
                    f"<br>Просмотры: {int(item['views'] or 0):,}".replace(",", " ")
                    + f" · учтено: {int(item['credited_views'] or 0):,}".replace(",", " ")
                    + f"<br>Начислено: <b>{rub(item['amount_rub'])}</b>"
                )
            elif item["status"] == "rejected" and item["reject_reason"]:
                lines[-1] += f"<br>Причина: {esc(item['reject_reason'])}"
        body = f"<h2>{emoji('video')} Мои ролики</h2>" + "<br><br>".join(lines)
        rows = [[("✈️ Подать ещё ролик", "submit:start", None, "success")], [("⬅️ В меню", "menu:home")]]
    await send_rich_chat(chat_id, body, rows)


RULE_SECTIONS = {
    "1": (
        "ℹ️ 1. Общие условия",
        [
            "1.1 Принимаем ролики из TikTok, Instagram Reels и YouTube Shorts.",
            "1.2 Начать можно с любого аккаунта, даже с нового. До 3 аккаунтов на автора.",
            "1.3 Подать ролик можно от 10 000 просмотров.",
            "1.4 Длина ролика — от 10 секунд до 5 минут.",
            "1.5 Подать ролик можно в течение 7 дней после публикации. С 8-го дня не принимаем.",
            "1.6 За ролик платим один раз: после роста просмотров повторно не платим.",
            "1.7 Ролики только для русскоязычной аудитории.",
            "1.8 Подозрительная статистика — уменьшаем выплату или отказываем.",
            "1.9 Не принимаем ролики-приманки: «отметь друга», «найди в поиске», «перешли тому, кто…».",
            "1.10 Чистите комментарии от спама и зазывов на чужие профили («интересное у меня в профиле», «+200 ₽ за день»). Много спама — выплата −20 %, совсем много — отказ. Включите автофильтр комментариев.",
        ],
    ),
    "2": (
        "🧾 2. Требования к ролику",
        [
            f"2.1 В описании ролика — хэштег {CAMPAIGN_HASHTAG}.",
            "2.2 Нормальное качество: без пикселей, обрывов, нечитаемого текста и чужих водяных знаков.",
            "2.3 Звук обязателен, озвучку баннера хорошо слышно.",
            "2.4 Чужой материал — только с монтажом и своей подачей. Простой перезалив не принимаем.",
            "2.5 Без политики, 18+, оскорблений, шок-контента и нарушений правил площадки.",
            "2.6 Никаких упоминаний и рекламы других проектов, в том числе других VPN.",
            "2.7 Ссылка на бота в шапке профиля — по желанию. Свою личную ссылку возьмите в «Аккаунтах»: тем, кто приводит людей, повышаем ставку.",
        ],
    ),
    "3": (
        "📱 3. Баннер",
        [
            "3.1 Только наши баннеры, без изменений. Выбрать и скачать — кнопка «Баннеры».",
            "3.2 Ровно по центру экрана и не меньше 25 % его площади.",
            "3.3 Ролик до 2 минут — один баннер в середине. От 2 минут — два, на 0:30 и на 1:30.",
            "3.4 Синий фон баннера (хромакей) удалите полностью. Остался синий фон — не принимаем.",
            "3.5 Ускорять баннер можно максимум до 1,1×.",
        ],
    ),
}

PROHIBITED = [
    "Любая накрутка просмотров, лайков, подписчиков",
    "Продвижение через TikTok Promote и любую другую рекламу",
    "Подавать один ролик дважды, в том числе с другого аккаунта или площадки",
    "Скрывать, удалять или менять ролик до и после выплаты",
    "Свои реферальные ссылки вместо ссылки на бота",
    "Грубость с проверяющими и поддержкой — отказ",
]


async def rules_page(chat_id: int) -> None:
    body = (
        f"<h2>{emoji('info')} Правила для авторов</h2>"
        "<blockquote>Платим за просмотры роликов с нашим баннером. Правила одни для всех — "
        "чтобы выплаты были честными и понятными. Нажмите на раздел, чтобы открыть.</blockquote>"
    )
    rows = [
        [("ℹ️ 1. Общие условия", "rules:1")],
        [("🧾 2. Требования к ролику", "rules:2")],
        [("📱 3. Баннер", "rules:3")],
        [("❌ Запрещено", "rules:prohibited")],
        [("✈️ Как подать ролик", "rules:submit")],
        [("💸 Выплата", "rules:payout")],
        [("⬅️ В меню", "menu:home")],
    ]
    await send_rich_chat(chat_id, body, rows)


async def show_rules_section(chat_id: int, section: str) -> None:
    if section in RULE_SECTIONS:
        heading, lines = RULE_SECTIONS[section]
        body = f"<h2>{esc(heading)}</h2>" + "<br>".join(esc(line) for line in lines)
    elif section == "prohibited":
        body = "<h2>❌ Запрещено</h2>" + "<br>".join("❌ " + esc(line) for line in PROHIBITED)
    elif section == "submit":
        body = (
            "<h2>✈️ Как подать ролик</h2>"
            "Запишите экран телефона одним видео, без склеек: ваш аккаунт → шапка профиля → "
            "ролик → момент с баннером → полная статистика ролика.<br><br>"
            "Ссылку на ролик и запись отправьте боту — кнопка «Подать ролик».<br>"
            "Обрезанная запись или неполная статистика — можем отказать.<br>"
            "После принятия ролика появится контакт поддержки."
        )
    else:
        body = (
            f"<h2>{emoji('payout')} Выплата</h2>"
            "Проверка ролика — до 3 дней, обычно быстрее. Выплата производится вручную в рублях "
            "на СБП или банковскую карту после создания заявки.<br><br>"
            "Просмотры считаем ступенями: до 50 тыс. — шаг 10 тыс., до 100 тыс. — 25 тыс., "
            "до 1 млн — 100 тыс., от 1 млн — 500 тыс. Например, 33 000 просмотров — выплата "
            "как за 30 000.<br><br>"
            "Отклонённый ролик повторно не рассматривается."
        )
    body += (
        "<br><br><blockquote>Решение о принятии ролика, количестве засчитанных просмотров, "
        "уменьшении выплаты или отказе принимает проверяющий. Если нарушение обнаружится после "
        "выплаты, начисление может быть отменено, а за обман доступ к боту закрыт. "
        "Правила могут обновляться — действует версия в боте.</blockquote>"
    )
    await send_rich_chat(
        chat_id,
        body,
        [[("⬅️ К правилам", "menu:rules")], [("⬅️ В меню", "menu:home")]],
    )


async def notify_admins_submission(submission_id: int) -> None:
    row = await db_one(
        """SELECT s.*, a.username, a.first_name, ac.profile_url, ac.profile_name
           FROM submissions s
           JOIN authors a ON a.user_id = s.user_id
           JOIN accounts ac ON ac.id = s.account_id
           WHERE s.id = ?""",
        (submission_id,),
    )
    if not row:
        return
    username = f"@{row['username']}" if row["username"] else str(row["first_name"] or "Без имени")
    body = (
        f"<h2>🆕 Новый ролик №{submission_id}</h2>"
        f"<b>Автор:</b> {esc(username)} · <code>{int(row['user_id'])}</code><br>"
        f"<b>Аккаунт:</b> {esc(row['platform'])} · {esc(row['profile_name'])}<br>"
        f"<a href=\"{esc(row['profile_url'])}\">Профиль автора</a><br>"
        f"<a href=\"{esc(row['video_url'])}\">Открыть ролик</a><br>"
        "<blockquote>Запись экрана приложена отдельным сообщением.</blockquote>"
    )
    for admin_id in ADMIN_IDS:
        try:
            if row["proof_type"] == "document":
                await bot.send_document(admin_id, row["proof_file_id"], caption=f"Доказательство к ролику №{submission_id}")
            else:
                await bot.send_video(admin_id, row["proof_file_id"], caption=f"Доказательство к ролику №{submission_id}")
            await send_rich_chat(
                admin_id,
                body,
                [[("Проверить ролик", f"admin:review:{submission_id}", None, "success")]],
            )
        except Exception:
            log.exception("Could not notify admin %s about submission %s", admin_id, submission_id)


async def notify_admins_payout(payout_id: int) -> None:
    row = await db_one(
        """SELECT p.*, a.username, a.first_name
           FROM payout_requests p JOIN authors a ON a.user_id = p.user_id
           WHERE p.id = ?""",
        (payout_id,),
    )
    if not row:
        return
    try:
        details = decrypt_payload(row["details_snapshot_encrypted"])
    except Exception:
        details = {"error": "Не удалось расшифровать реквизиты"}
    method_name = "СБП" if row["method"] == "sbp" else "Банковская карта"
    body = (
        f"<h2>💸 Заявка на выплату №{payout_id}</h2>"
        f"<b>Автор:</b> {esc(row['username'] or row['first_name'] or 'Без имени')} "
        f"· <code>{int(row['user_id'])}</code><br>"
        f"<b>Сумма:</b> {rub(row['amount_rub'])}<br>"
        f"<b>Способ:</b> {method_name}<br>"
        f"<b>Получатель:</b> {esc(details.get('holder', '—'))}<br>"
    )
    if row["method"] == "sbp":
        body += (
            f"<b>Телефон:</b> <code>{esc(details.get('phone', '—'))}</code><br>"
            f"<b>Банк:</b> {esc(details.get('bank', '—'))}"
        )
    else:
        body += f"<b>Карта:</b> <code>{esc(details.get('card', '—'))}</code>"
    body += "<br><br><blockquote>Перевод сделайте вручную, затем отметьте заявку выплаченной.</blockquote>"
    for admin_id in ADMIN_IDS:
        try:
            await send_rich_chat(
                admin_id,
                body,
                [
                    [("✅ Перевод выполнен", f"admin:payout:paid:{payout_id}", None, "success")],
                    [("❌ Отклонить и вернуть баланс", f"admin:payout:reject:{payout_id}", None, "danger")],
                ],
            )
        except Exception:
            log.exception("Could not notify admin %s about payout %s", admin_id, payout_id)


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


@router.message(CommandStart())
async def start_handler(message: Message, state: FSMContext) -> None:
    await state.clear()
    payload = (message.text or "").partition(" ")[2].strip()
    referral_token = referral_token_from_payload(payload)
    await ensure_author(message.from_user, referral_token)
    if await author_is_banned(message.from_user.id):
        await send_page(message, "Доступ к программе закрыт.")
        return
    await main_page(message)


@router.message(Command("menu"))
async def menu_handler(message: Message, state: FSMContext) -> None:
    await state.clear()
    await main_page(message)


@router.message(Command("cancel"))
async def cancel_handler(message: Message, state: FSMContext) -> None:
    await state.clear()
    await send_page(message, "<b>Действие отменено.</b>", [[("⬅️ В меню", "menu:home")]])


@router.callback_query(F.data == "menu:home")
async def menu_home(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message:
        await remember_ui_message(callback.message.chat.id, callback.message.message_id)
    await state.clear()
    await callback.answer()
    await main_page_proxy(callback.from_user.id)


async def main_page_proxy(chat_id: int) -> None:
    available, _ = await get_balance(chat_id)
    pending = await get_pending_count(chat_id)
    accepted = await get_accepted_count(chat_id)
    body = (
        f"<h1>{emoji('video')} Зарабатывайте на роликах с {esc(BRAND_NAME)}</h1>"
        "<blockquote>Вставьте наш баннер в свой ролик в TikTok, Reels или Shorts — "
        "получайте вознаграждение за подтверждённые просмотры.</blockquote>"
        f"<blockquote>{emoji('wallet')} К выплате: <b>{rub(available)}</b><br>"
        f"⏳ На проверке: <b>{pending}</b><br>"
        f"{emoji('success')} Принято роликов: <b>{accepted}</b></blockquote>"
    )
    rows = [
        [("✈️ Подать ролик", "submit:start", None, "success"), ("💰 Ставки", "menu:rates")],
        [("📱 Баннеры", "menu:banners"), ("🧾 Мои ролики", "menu:videos")],
        [("👤 Аккаунты", "menu:accounts"), ("💸 Выплата", "menu:payout")],
        [("ℹ️ Правила", "menu:rules")],
    ]
    await send_rich_chat(chat_id, body, rows, HERO_VIDEO_FILE_ID or None)


@router.callback_query(F.data == "menu:accounts")
async def menu_accounts(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message:
        await remember_ui_message(callback.message.chat.id, callback.message.message_id)
    await state.clear()
    await callback.answer()
    await accounts_page(callback.from_user.id)


@router.callback_query(F.data == "menu:payout")
async def menu_payout(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message:
        await remember_ui_message(callback.message.chat.id, callback.message.message_id)
    await state.clear()
    await callback.answer()
    await payout_page(callback.from_user.id)


@router.callback_query(F.data == "menu:rates")
async def menu_rates(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message:
        await remember_ui_message(callback.message.chat.id, callback.message.message_id)
    await state.clear()
    await callback.answer()
    await rates_page(callback.from_user.id)


@router.callback_query(F.data == "menu:banners")
async def menu_banners(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message:
        await remember_ui_message(callback.message.chat.id, callback.message.message_id)
    await state.clear()
    await callback.answer()
    await banners_page(callback.from_user.id)


@router.callback_query(F.data == "menu:videos")
async def menu_videos(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message:
        await remember_ui_message(callback.message.chat.id, callback.message.message_id)
    await state.clear()
    await callback.answer()
    await videos_page(callback.from_user.id)


@router.callback_query(F.data == "menu:rules")
async def menu_rules(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message:
        await remember_ui_message(callback.message.chat.id, callback.message.message_id)
    await state.clear()
    await callback.answer()
    await rules_page(callback.from_user.id)


@router.callback_query(F.data.startswith("rules:"))
async def rules_section(callback: CallbackQuery) -> None:
    if callback.message:
        await remember_ui_message(callback.message.chat.id, callback.message.message_id)
    section = callback.data.split(":", 1)[1]
    await callback.answer()
    await show_rules_section(callback.from_user.id, section)


@router.callback_query(F.data == "account:add")
async def account_add_start(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message:
        await remember_ui_message(callback.message.chat.id, callback.message.message_id)
    count = await db_one("SELECT COUNT(*) AS n FROM accounts WHERE user_id = ?", (callback.from_user.id,))
    if int(count["n"] or 0) >= 3:
        await callback.answer("Можно добавить не более трёх аккаунтов.", show_alert=True)
        return
    await state.set_state(UserFlow.account_url)
    await render_callback(
        callback,
        "<h2>➕ Добавить аккаунт</h2>Пришлите ссылку на профиль TikTok, Instagram или YouTube.<br><br><i>Пример:</i> https://www.tiktok.com/@username",
        [[("❌ Отмена", "menu:accounts")]],
    )


@router.message(UserFlow.account_url)
async def account_add_save(message: Message, state: FSMContext) -> None:
    url = clean_url(message.text or "")
    platform = platform_from_url(url) if is_http_url(url) else None
    if not platform:
        await send_page(
            message,
            "Не удалось определить платформу. Пришлите ссылку на профиль TikTok, Instagram или YouTube.",
            [[("❌ Отмена", "menu:accounts")]],
        )
        return
    count = await db_one("SELECT COUNT(*) AS n FROM accounts WHERE user_id = ?", (message.from_user.id,))
    if int(count["n"] or 0) >= 3:
        await state.clear()
        await send_page(message, "Достигнут лимит: не более трёх аккаунтов.", [[("⬅️ Аккаунты", "menu:accounts")]])
        return
    name = profile_name_from_url(url, platform)
    try:
        await db_execute(
            "INSERT INTO accounts(user_id, platform, profile_url, profile_name, created_at) VALUES(?, ?, ?, ?, ?)",
            (message.from_user.id, platform, url, name, now_iso()),
        )
    except aiosqlite.IntegrityError:
        await send_page(message, "Этот аккаунт уже добавлен.", [[("⬅️ Аккаунты", "menu:accounts")]])
    else:
        await send_page(
            message,
            f"<b>✅ Добавлен {esc(platform)} {esc(name)}</b>",
            [[("✈️ Подать ролик", "submit:start", None, "success")], [("👤 Аккаунты", "menu:accounts")]],
        )
    await state.clear()


@router.callback_query(F.data.startswith("account:delete:"))
async def account_delete(callback: CallbackQuery) -> None:
    if callback.message:
        await remember_ui_message(callback.message.chat.id, callback.message.message_id)
    try:
        account_id = int(callback.data.rsplit(":", 1)[1])
    except (IndexError, ValueError):
        await callback.answer("Некорректный аккаунт.", show_alert=True)
        return
    usage = await db_one(
        "SELECT COUNT(*) AS n FROM submissions WHERE account_id = ? AND user_id = ?",
        (account_id, callback.from_user.id),
    )
    if int(usage["n"] or 0) > 0:
        await callback.answer("Аккаунт используется в истории роликов и не может быть удалён.", show_alert=True)
        return
    try:
        await db_execute(
            "DELETE FROM accounts WHERE id = ? AND user_id = ?",
            (account_id, callback.from_user.id),
        )
    except aiosqlite.IntegrityError:
        await callback.answer("Нельзя удалить аккаунт: он уже используется в истории роликов.", show_alert=True)
        return
    await callback.answer("Аккаунт удалён.")
    await accounts_page(callback.from_user.id)


@router.callback_query(F.data == "submit:start")
async def submit_start(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message:
        await remember_ui_message(callback.message.chat.id, callback.message.message_id)
    accounts = await db_all(
        "SELECT id, platform, profile_name FROM accounts WHERE user_id = ? ORDER BY id",
        (callback.from_user.id,),
    )
    if not accounts:
        await render_callback(
            callback,
            "<h2>⚠️ Сначала добавьте аккаунт</h2>Нужно добавить профиль, с которого вы публикуете ролики.",
            [[("👤 Добавить аккаунт", "account:add", None, "success")], [("⬅️ В меню", "menu:home")]],
        )
        return
    rows = [[(f"{item['platform']} · {item['profile_name']}", f"submit:account:{item['id']}")] for item in accounts]
    rows.append([("❌ Отмена", "menu:home")])
    await render_callback(
        callback,
        "<h2>✈️ Подать ролик · шаг 1 из 3</h2>Выберите аккаунт, с которого опубликован ролик.",
        rows,
    )


@router.callback_query(F.data.startswith("submit:account:"))
async def submit_choose_account(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message:
        await remember_ui_message(callback.message.chat.id, callback.message.message_id)
    account_id = int(callback.data.rsplit(":", 1)[1])
    account = await db_one(
        "SELECT id, platform FROM accounts WHERE id = ? AND user_id = ?",
        (account_id, callback.from_user.id),
    )
    if not account:
        await callback.answer("Аккаунт не найден.", show_alert=True)
        return
    await state.update_data(account_id=account_id, platform=account["platform"])
    await state.set_state(UserFlow.video_link)
    await render_callback(
        callback,
        f"<h2>✈️ Подать ролик · шаг 2 из 3</h2>Пришлите ссылку на ролик в {esc(account['platform'])}.<br><br>Подать ролик можно от 10 000 просмотров и в течение 7 дней после публикации.",
        [[("❌ Отмена", "menu:home")]],
    )


@router.message(UserFlow.video_link)
async def submit_link(message: Message, state: FSMContext) -> None:
    url = clean_url(message.text or "")
    data = await state.get_data()
    platform = platform_from_url(url) if is_http_url(url) else None
    if not platform:
        await send_page(message, "Пришлите корректную ссылку на ролик TikTok, Instagram Reels или YouTube Shorts.")
        return
    if platform != data.get("platform"):
        await send_page(message, f"Ссылка относится к {platform}, а выбран аккаунт {data.get('platform')}. Выберите правильный аккаунт или отмените подачу.")
        return
    duplicate = await db_one("SELECT id FROM submissions WHERE video_url = ?", (url,))
    if duplicate:
        await state.clear()
        await send_page(message, "Этот ролик уже подавали. Повторная подача не принимается.", [[("⬅️ В меню", "menu:home")]])
        return
    await state.update_data(video_url=url)
    await state.set_state(UserFlow.video_proof)
    await send_page(
        message,
        "<h2>✈️ Подать ролик · шаг 3 из 3</h2>"
        "Запишите экран телефона одним видео, без склеек:<br>"
        "1. Ваш аккаунт и шапка профиля<br>"
        "2. Ролик и момент с баннером<br>"
        "3. Полная статистика ролика<br><br>"
        "Отправьте запись экрана сюда как видео или файл MP4. Обрезанная запись или неполная статистика могут стать причиной отказа.",
        [[("❌ Отмена", "menu:home")]],
    )


@router.message(UserFlow.video_proof)
async def submit_proof(message: Message, state: FSMContext) -> None:
    file_id = None
    proof_type = None
    if message.video:
        file_id = message.video.file_id
        proof_type = "video"
    elif message.document and (message.document.mime_type or "").startswith("video/"):
        file_id = message.document.file_id
        proof_type = "document"
    if not file_id:
        await send_page(message, "Нужна запись экрана одним видео или видеофайл MP4. Отправьте видео.")
        return
    data = await state.get_data()
    try:
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute(
                """INSERT INTO submissions
                   (user_id, account_id, platform, video_url, proof_file_id, proof_type, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    message.from_user.id,
                    int(data["account_id"]),
                    data["platform"],
                    data["video_url"],
                    file_id,
                    proof_type,
                    now_iso(),
                ),
            )
            submission_id = cursor.lastrowid
            await db.commit()
    except aiosqlite.IntegrityError:
        await state.clear()
        await send_page(message, "Этот ролик уже отправлен на проверку.")
        return
    await state.clear()
    await send_page(
        message,
        f"<h2>✅ Ролик отправлен</h2>Заявка №{submission_id} принята в очередь проверки.<br>Проверка — до 3 дней, обычно быстрее. После решения вы получите уведомление.",
        [[("🧾 Мои ролики", "menu:videos")], [("⬅️ В меню", "menu:home")]],
    )
    await notify_admins_submission(int(submission_id))


@router.callback_query(F.data.startswith("banner:"))
async def send_banner(callback: CallbackQuery) -> None:
    if callback.message:
        await remember_ui_message(callback.message.chat.id, callback.message.message_id)
    kind = callback.data.split(":", 1)[1]
    file_id = BANNER_PRICE_TRIAL_FILE_ID if kind == "price" else BANNER_WHITELISTS_FILE_ID
    title = "Цена и пробный · 10 с" if kind == "price" else "Белые списки · 5 с"
    if not file_id:
        await render_callback(
            callback,
            f"<h2>📱 Баннер «{esc(title)}»</h2>Файл баннера ещё не загружен. Администратор добавит его в настройки бота.",
            [[("⬅️ К баннерам", "menu:banners")]],
        )
        return
    await callback.answer()
    caption = (
        f"<b>📱 Баннер «{esc(title)}»</b><br>"
        "Сохраните видео и вставьте в ролик: «Наложение» → «Хромакей», цвет — синий."
    )
    await send_rich_chat(
        callback.from_user.id,
        caption,
        [[("⬅️ К баннерам", "menu:banners")], [("⬅️ В меню", "menu:home")]],
        media_file_id=file_id,
    )


@router.callback_query(F.data == "payout:details")
async def payout_details_start(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message:
        await remember_ui_message(callback.message.chat.id, callback.message.message_id)
    try:
        get_cipher()
    except RuntimeError:
        await callback.answer("Выплаты пока настраиваются. Администратор должен добавить ключ шифрования.", show_alert=True)
        return
    await render_callback(
        callback,
        f"<h2>{emoji('payment_method')} Реквизиты для выплаты</h2>Выберите способ получения вознаграждения. Реквизиты хранятся в зашифрованном виде и используются только для перевода выплаты.",
        [[("СБП · по номеру телефона", "payout:method:sbp")], [("Банковская карта", "payout:method:card")], [("⬅️ Назад", "menu:payout")]],
    )


@router.callback_query(F.data.startswith("payout:method:"))
async def payout_method(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message:
        await remember_ui_message(callback.message.chat.id, callback.message.message_id)
    method = callback.data.rsplit(":", 1)[1]
    if method not in {"sbp", "card"}:
        await callback.answer("Неизвестный способ выплаты.", show_alert=True)
        return
    await state.update_data(payout_method=method)
    await state.set_state(UserFlow.payee_name)
    await render_callback(
        callback,
        "<h2>💳 Реквизиты · шаг 1 из 2</h2>Введите ФИО получателя выплаты так, как оно указано в банке.",
        [[("❌ Отмена", "menu:payout")]],
    )


@router.message(UserFlow.payee_name)
async def payout_name(message: Message, state: FSMContext) -> None:
    name = (message.text or "").strip()
    if len(name) < 3 or len(name) > 100:
        await send_page(message, "Введите ФИО длиной от 3 до 100 символов.")
        return
    await state.update_data(payee_name=name)
    data = await state.get_data()
    if data["payout_method"] == "sbp":
        await state.set_state(UserFlow.sbp_phone)
        await send_page(message, "Введите номер телефона, к которому подключён СБП. Можно указать номер в формате +7XXXXXXXXXX.")
    else:
        await state.set_state(UserFlow.card_number)
        await send_page(message, "Введите номер банковской карты (16–19 цифр без пробелов или с пробелами).")


@router.message(UserFlow.sbp_phone)
async def payout_phone(message: Message, state: FSMContext) -> None:
    phone = re.sub(r"\D", "", message.text or "")
    if len(phone) not in {10, 11}:
        await send_page(message, "Проверьте номер: для СБП нужен номер телефона из 10 или 11 цифр.")
        return
    await state.update_data(phone=phone)
    await state.set_state(UserFlow.sbp_bank)
    await send_page(message, "Укажите банк получателя, например: Сбербанк, Т-Банк, ВТБ.")


@router.message(UserFlow.sbp_bank)
async def payout_sbp_bank(message: Message, state: FSMContext) -> None:
    bank = (message.text or "").strip()
    if len(bank) < 2 or len(bank) > 80:
        await send_page(message, "Введите название банка.")
        return
    data = await state.get_data()
    payload = {
        "holder": data["payee_name"],
        "phone": data["phone"],
        "bank": bank,
    }
    masked = f"+{data['phone'][-4:]} · {bank}"
    await db_execute(
        """INSERT INTO payout_details(user_id, method, payload_encrypted, masked, updated_at)
           VALUES(?, 'sbp', ?, ?, ?)
           ON CONFLICT(user_id) DO UPDATE SET method='sbp',
             payload_encrypted=excluded.payload_encrypted, masked=excluded.masked,
             updated_at=excluded.updated_at""",
        (message.from_user.id, encrypt_payload(payload), masked, now_iso()),
    )
    await state.clear()
    await send_page(message, "<b>✅ Реквизиты СБП сохранены.</b>", [[("💸 Выплата", "menu:payout")]])


@router.message(UserFlow.card_number)
async def payout_card(message: Message, state: FSMContext) -> None:
    card = re.sub(r"\D", "", message.text or "")
    if not 16 <= len(card) <= 19:
        await send_page(message, "Номер карты должен содержать от 16 до 19 цифр.")
        return
    data = await state.get_data()
    payload = {"holder": data["payee_name"], "card": card}
    masked = "•••• " + card[-4:]
    await db_execute(
        """INSERT INTO payout_details(user_id, method, payload_encrypted, masked, updated_at)
           VALUES(?, 'card', ?, ?, ?)
           ON CONFLICT(user_id) DO UPDATE SET method='card',
             payload_encrypted=excluded.payload_encrypted, masked=excluded.masked,
             updated_at=excluded.updated_at""",
        (message.from_user.id, encrypt_payload(payload), masked, now_iso()),
    )
    await state.clear()
    await send_page(message, "<b>✅ Реквизиты банковской карты сохранены.</b>", [[("💸 Выплата", "menu:payout")]])


@router.callback_query(F.data == "payout:request")
async def payout_request_start(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message:
        await remember_ui_message(callback.message.chat.id, callback.message.message_id)
    details = await db_one(
        "SELECT method FROM payout_details WHERE user_id = ?", (callback.from_user.id,)
    )
    if not details:
        await render_callback(
            callback,
            "<h2>Сначала добавьте реквизиты</h2>Для выплаты нужны реквизиты СБП или банковская карта.",
            [[("💳 Добавить реквизиты", "payout:details", None, "success")], [("⬅️ Назад", "menu:payout")]],
        )
        return
    available, _ = await get_balance(callback.from_user.id)
    if available < MIN_PAYOUT_RUB:
        await callback.answer(f"Минимальная сумма вывода: {rub(MIN_PAYOUT_RUB)}", show_alert=True)
        return
    if available <= 0:
        await callback.answer("Пока нет доступного баланса для вывода.", show_alert=True)
        return
    await state.set_state(UserFlow.payout_amount)
    minimum_text = f"Минимальная сумма: <b>{rub(MIN_PAYOUT_RUB)}</b><br>" if MIN_PAYOUT_RUB > 0 else ""
    await render_callback(
        callback,
        f"<h2>💸 Запросить выплату</h2>Доступно: <b>{rub(available)}</b><br>{minimum_text}<br>Введите сумму в рублях. Можно запросить весь доступный баланс.",
        [[("❌ Отмена", "menu:payout")]],
    )


def parse_money(value: str) -> Decimal | None:
    cleaned = value.strip().replace("₽", "").replace("руб", "").replace(" ", "").replace(",", ".")
    try:
        amount = Decimal(cleaned)
        if not amount.is_finite():
            return None
        return amount.quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return None


@router.message(UserFlow.payout_amount)
async def payout_amount(message: Message, state: FSMContext) -> None:
    amount = parse_money(message.text or "")
    if amount is None or amount <= 0:
        await send_page(message, "Введите положительную сумму в рублях, например 500 или 1250,50.")
        return
    if amount < MIN_PAYOUT_RUB:
        await send_page(message, f"Минимальная сумма выплаты — {rub(MIN_PAYOUT_RUB)}.")
        return
    user_id = message.from_user.id
    try:
        details = await db_one(
            "SELECT method, payload_encrypted FROM payout_details WHERE user_id = ?",
            (user_id,),
        )
        if not details:
            await state.clear()
            await send_page(message, "Сначала добавьте реквизиты для выплаты.", [[("💳 Реквизиты", "payout:details")]])
            return
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("BEGIN IMMEDIATE")
            balance_row = await (await db.execute(
                "SELECT COALESCE(SUM(available_delta), 0) AS balance FROM ledger WHERE user_id = ?",
                (user_id,),
            )).fetchone()
            available = Decimal(str(balance_row[0] or 0))
            if amount > available:
                await db.rollback()
                await send_page(message, f"Недостаточно средств. Доступно: {rub(available)}. Введите другую сумму.")
                return
            cursor = await db.execute(
                """INSERT INTO payout_requests
                   (user_id, amount_rub, method, details_snapshot_encrypted, created_at)
                   VALUES(?, ?, ?, ?, ?)""",
                (user_id, float(amount), details["method"], details["payload_encrypted"], now_iso()),
            )
            payout_id = cursor.lastrowid
            await db.execute(
                """INSERT INTO ledger
                   (user_id, payout_id, entry_type, available_delta, reserved_delta, note, created_at)
                   VALUES(?, ?, 'payout_reserved', ?, ?, ?, ?)""",
                (user_id, payout_id, -float(amount), float(amount), "Заявка на выплату", now_iso()),
            )
            await db.commit()
    except Exception:
        log.exception("Failed to create payout request for user %s", user_id)
        await send_page(message, "Не удалось создать заявку. Средства не списаны. Попробуйте ещё раз.")
        return
    await state.clear()
    await send_page(
        message,
        f"<h2>✅ Заявка №{payout_id} создана</h2>Сумма: <b>{rub(amount)}</b><br>Перевод выполняется вручную после проверки заявки. Статус можно посмотреть в разделе «Выплата».",
        [[("💸 Выплата", "menu:payout")], [("⬅️ В меню", "menu:home")]],
    )
    await notify_admins_payout(int(payout_id))


@router.callback_query(F.data == "payout:history")
async def payout_history(callback: CallbackQuery) -> None:
    if callback.message:
        await remember_ui_message(callback.message.chat.id, callback.message.message_id)
    items = await db_all(
        "SELECT id, amount_rub, status, created_at, processed_at, admin_note FROM payout_requests WHERE user_id = ? ORDER BY id DESC LIMIT 15",
        (callback.from_user.id,),
    )
    if not items:
        body = "<h2>📜 История выплат</h2>Заявок пока нет."
    else:
        lines = []
        for item in items:
            status = {"pending": "⏳ На рассмотрении", "paid": "✅ Выплачено", "rejected": "❌ Отклонено"}.get(item["status"], item["status"])
            lines.append(f"№{item['id']} · <b>{rub(item['amount_rub'])}</b> · {status}")
            if item["admin_note"]:
                lines.append(f"<i>{esc(item['admin_note'])}</i>")
        body = "<h2>📜 История выплат</h2>" + "<br>".join(lines)
    await render_callback(callback, body, [[("⬅️ К выплате", "menu:payout")], [("⬅️ В меню", "menu:home")]])


@router.message(Command("admin"))
async def admin_panel(message: Message) -> None:
    if not is_admin(message.from_user.id):
        return
    pending_subs = await db_one("SELECT COUNT(*) AS n FROM submissions WHERE status='pending'")
    pending_payouts = await db_one("SELECT COUNT(*) AS n FROM payout_requests WHERE status='pending'")
    authors = await db_one("SELECT COUNT(*) AS n FROM authors")
    body = (
        f"<h2>{emoji('settings')} Администрирование ByMeVPN Media</h2>"
        f"Авторы: <b>{int(authors['n'] or 0)}</b><br>"
        f"Ролики на проверке: <b>{int(pending_subs['n'] or 0)}</b><br>"
        f"Заявки на выплату: <b>{int(pending_payouts['n'] or 0)}</b><br><br>"
        "<blockquote>Выплаты выполняются вручную. Сначала переведите деньги, затем отметьте заявку как выплаченную.</blockquote>"
    )
    await send_page(
        message,
        body,
        [
            [("🧾 Проверка роликов", "admin:submissions")],
            [("💸 Заявки на выплаты", "admin:payouts")],
            [("💰 Ставки", "admin:rates")],
            [("📊 Статистика", "admin:stats")],
        ],
    )


@router.callback_query(F.data.startswith("admin:"))
async def admin_callbacks(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.message:
        await remember_ui_message(callback.message.chat.id, callback.message.message_id)
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    action = callback.data.split(":")
    if action[1] == "submissions":
        items = await db_all(
            "SELECT id, platform, video_url, created_at FROM submissions WHERE status='pending' ORDER BY id LIMIT 20"
        )
        body = f"<h2>{emoji('video')} Ролики на проверке</h2>"
        rows = []
        if not items:
            body += "Очередь пуста."
        else:
            for item in items:
                body += f"<br>№{item['id']} · {esc(item['platform'])} · <a href=\"{esc(item['video_url'])}\">ролик</a>"
                rows.append([(f"Открыть заявку №{item['id']}", f"admin:review:{item['id']}")])
        rows.append([("⬅️ Админ-панель", "admin:home")])
        await render_callback(callback, body, rows)
        return
    if action[1] == "review" and len(action) == 3:
        submission_id = int(action[2])
        row = await db_one(
            """SELECT s.*, a.username, a.first_name, ac.profile_url, ac.profile_name
               FROM submissions s JOIN authors a ON a.user_id=s.user_id
               JOIN accounts ac ON ac.id=s.account_id WHERE s.id=?""",
            (submission_id,),
        )
        if not row or row["status"] != "pending":
            await callback.answer("Заявка уже обработана или не найдена.", show_alert=True)
            return
        body = (
            f"<h2>{emoji('video')} Проверка ролика №{submission_id}</h2>"
            f"<b>Автор:</b> {esc(row['username'] or row['first_name'] or 'Без имени')} "
            f"· <code>{int(row['user_id'])}</code><br>"
            f"<b>Аккаунт:</b> {esc(row['platform'])} · {esc(row['profile_name'])}<br>"
            f"<a href=\"{esc(row['profile_url'])}\">Профиль</a><br>"
            f"<a href=\"{esc(row['video_url'])}\">Ролик</a><br>"
            "<blockquote>Проверьте запись экрана, статистику, дату публикации, баннер и комментарии.</blockquote>"
        )
        media_id = row["proof_file_id"]
        await render_callback(
            callback,
            body,
            [
                [("✅ Принять · обычный ролик", f"admin:approve:{submission_id}:general", None, "success")],
                [("✅ Принять · ролик о VPN", f"admin:approve:{submission_id}:vpn", None, "success")],
                [("❌ Отклонить", f"admin:reject:{submission_id}", None, "danger")],
                [("⬅️ К очереди", "admin:submissions")],
            ],
            media_file_id=media_id,
            media_type=row["proof_type"],
        )
        return
    if action[1] == "approve" and len(action) == 4:
        submission_id = int(action[2])
        rate_type = action[3]
        await state.set_state(AdminFlow.review_views)
        await state.update_data(submission_id=submission_id, rate_type=rate_type)
        await render_callback(
            callback,
            f"<h2>✅ Принятие ролика №{submission_id}</h2>Введите количество просмотров, подтверждённое проверкой. Бот округлит его вниз по правилам программы и рассчитает сумму по ставке в рублях.",
            [[("❌ Отмена", f"admin:review:{submission_id}")]],
        )
        return
    if action[1] == "reject" and len(action) == 3:
        submission_id = int(action[2])
        await state.set_state(AdminFlow.reject_submission)
        await state.update_data(submission_id=submission_id)
        await render_callback(
            callback,
            f"<h2>❌ Отклонение ролика №{submission_id}</h2>Введите причину отказа. Она будет отправлена автору.",
            [[("❌ Отмена", f"admin:review:{submission_id}")]],
        )
        return
    if action[1] == "payouts":
        items = await db_all(
            "SELECT id, user_id, amount_rub, method, created_at FROM payout_requests WHERE status='pending' ORDER BY id LIMIT 20"
        )
        body = f"<h2>{emoji('payout')} Заявки на выплаты</h2>"
        rows = []
        if not items:
            body += "Нет ожидающих заявок."
        else:
            for item in items:
                method = "СБП" if item["method"] == "sbp" else "Карта"
                body += f"<br>№{item['id']} · {rub(item['amount_rub'])} · {method} · <code>{item['user_id']}</code>"
                rows.append([(f"Открыть заявку №{item['id']}", f"admin:payout:view:{item['id']}")])
        rows.append([("⬅️ Админ-панель", "admin:home")])
        await render_callback(callback, body, rows)
        return
    if action[1] == "payout" and len(action) == 4 and action[2] == "view":
        payout_id = int(action[3])
        row = await db_one(
            """SELECT p.*, a.username, a.first_name FROM payout_requests p
               JOIN authors a ON a.user_id=p.user_id WHERE p.id=?""",
            (payout_id,),
        )
        if not row or row["status"] != "pending":
            await callback.answer("Заявка не найдена или уже обработана.", show_alert=True)
            return
        try:
            details = decrypt_payload(row["details_snapshot_encrypted"])
        except Exception:
            details = {}
        method = "СБП" if row["method"] == "sbp" else "Банковская карта"
        body = (
            f"<h2>💸 Заявка №{payout_id}</h2>"
            f"<b>Автор:</b> {esc(row['username'] or row['first_name'] or 'Без имени')} "
            f"· <code>{int(row['user_id'])}</code><br>"
            f"<b>Сумма:</b> {rub(row['amount_rub'])}<br>"
            f"<b>Способ:</b> {method}<br>"
            f"<b>Получатель:</b> {esc(details.get('holder', '—'))}<br>"
        )
        if row["method"] == "sbp":
            body += f"<b>Телефон:</b> <code>{esc(details.get('phone', '—'))}</code><br><b>Банк:</b> {esc(details.get('bank', '—'))}"
        else:
            body += f"<b>Карта:</b> <code>{esc(details.get('card', '—'))}</code>"
        body += "<br><br><blockquote>Сделайте перевод в банковском приложении. После успешного перевода нажмите «Отметить выплаченной».</blockquote>"
        await render_callback(
            callback,
            body,
            [
                [("✅ Перевод выполнен", f"admin:payout:paid:{payout_id}", None, "success")],
                [("❌ Отклонить и вернуть баланс", f"admin:payout:reject:{payout_id}", None, "danger")],
                [("⬅️ К заявкам", "admin:payouts")],
            ],
        )
        return
    if action[1] == "payout" and len(action) == 4 and action[2] == "paid":
        payout_id = int(action[3])
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("BEGIN IMMEDIATE")
            row = await (await db.execute(
                "SELECT user_id, amount_rub, status FROM payout_requests WHERE id=?",
                (payout_id,),
            )).fetchone()
            if not row or row[2] != "pending":
                await db.rollback()
                await callback.answer("Заявка уже обработана.", show_alert=True)
                return
            await db.execute(
                """UPDATE payout_requests SET status='paid', admin_id=?, processed_at=?
                   WHERE id=? AND status='pending'""",
                (callback.from_user.id, now_iso(), payout_id),
            )
            await db.execute(
                """INSERT INTO ledger
                   (user_id, payout_id, entry_type, available_delta, reserved_delta, note, created_at)
                   VALUES(?, ?, 'payout_paid', 0, ?, 'Выплата выполнена вручную', ?)""",
                (row[0], payout_id, -float(row[1]), now_iso()),
            )
            await db.commit()
        await callback.answer("Заявка отмечена выплаченной.")
        await send_rich_chat(
            int(row[0]),
            f"<h2>✅ Выплата отправлена</h2>Заявка №{payout_id}. Сумма: <b>{rub(row[1])}</b>.",
            [[("💸 Выплата", "menu:payout")]],
        )
        if callback.message:
            await render_callback(callback, f"<b>✅ Заявка №{payout_id} отмечена выплаченной.</b>", [[("К заявкам", "admin:payouts")], [("Админ-панель", "admin:home")]], answer=False)
        return
    if action[1] == "payout" and len(action) == 4 and action[2] == "reject":
        payout_id = int(action[3])
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("BEGIN IMMEDIATE")
            row = await (await db.execute(
                "SELECT user_id, amount_rub, status FROM payout_requests WHERE id=?",
                (payout_id,),
            )).fetchone()
            if not row or row[2] != "pending":
                await db.rollback()
                await callback.answer("Заявка уже обработана.", show_alert=True)
                return
            await db.execute(
                "UPDATE payout_requests SET status='rejected', admin_id=?, admin_note='Отклонено администратором', processed_at=? WHERE id=?",
                (callback.from_user.id, now_iso(), payout_id),
            )
            await db.execute(
                """INSERT INTO ledger
                   (user_id, payout_id, entry_type, available_delta, reserved_delta, note, created_at)
                   VALUES(?, ?, 'payout_refund', ?, ?, 'Возврат после отклонения заявки', ?)""",
                (row[0], payout_id, float(row[1]), -float(row[1]), now_iso()),
            )
            await db.commit()
        await callback.answer("Заявка отклонена, средства возвращены.")
        await send_rich_chat(
            int(row[0]),
            f"<h2>Заявка №{payout_id} отклонена</h2>Средства в размере <b>{rub(row[1])}</b> возвращены на доступный баланс.",
            [[("💸 Выплата", "menu:payout")]],
        )
        if callback.message:
            await render_callback(callback, f"<b>Заявка №{payout_id} отклонена. Баланс восстановлен.</b>", [[("К заявкам", "admin:payouts")]], answer=False)
        return
    if action[1] == "rates":
        general = await get_rate("general")
        vpn = await get_rate("vpn")
        body = (
            "<h2>💰 Управление ставками</h2>"
            f"Обычный ролик: <b>{rub(general)} / 1 000 просмотров</b><br>"
            f"Ролик о VPN: <b>{rub(vpn)} / 1 000 просмотров</b><br><br>"
            "Изменение: команда <code>/setrate general 10</code> или <code>/setrate vpn 20</code>."
        )
        await render_callback(callback, body, [[("⬅️ Админ-панель", "admin:home")]])
        return
    if action[1] == "stats":
        authors = await db_one("SELECT COUNT(*) AS n FROM authors")
        accounts = await db_one("SELECT COUNT(*) AS n FROM accounts")
        total_subs = await db_one("SELECT COUNT(*) AS n FROM submissions")
        approved = await db_one("SELECT COUNT(*) AS n FROM submissions WHERE status='approved'")
        rejected = await db_one("SELECT COUNT(*) AS n FROM submissions WHERE status='rejected'")
        paid = await db_one("SELECT COALESCE(SUM(amount_rub),0) AS n FROM payout_requests WHERE status='paid'")
        earned = await db_one("SELECT COALESCE(SUM(amount_rub),0) AS n FROM submissions WHERE status='approved'")
        body = (
            f"<h2>{emoji('stats')} Статистика</h2>"
            f"Авторов: <b>{authors['n']}</b><br>Аккаунтов: <b>{accounts['n']}</b><br>"
            f"Подано роликов: <b>{total_subs['n']}</b><br>Принято: <b>{approved['n']}</b><br>"
            f"Отклонено: <b>{rejected['n']}</b><br>Начислено авторам: <b>{rub(earned['n'])}</b><br>"
            f"Выплачено: <b>{rub(paid['n'])}</b>"
        )
        await render_callback(callback, body, [[("⬅️ Админ-панель", "admin:home")]])
        return
    if action[1] == "home":
        await callback.answer()
        await send_rich_chat(
            callback.from_user.id,
            f"<h2>{emoji('settings')} Администрирование ByMeVPN Media</h2>",
            [
                [("🧾 Проверка роликов", "admin:submissions")],
                [("💸 Заявки на выплаты", "admin:payouts")],
                [("💰 Ставки", "admin:rates")],
                [("📊 Статистика", "admin:stats")],
            ],
        )
        return
    await callback.answer("Неизвестное действие.", show_alert=True)


@router.message(AdminFlow.review_views)
async def admin_enter_views(message: Message, state: FSMContext) -> None:
    if not is_admin(message.from_user.id):
        await state.clear()
        return
    raw = (message.text or "").replace(" ", "")
    if not raw.isdigit() or int(raw) < 10_000:
        await send_page(message, "Введите целое число просмотров не меньше 10 000.")
        return
    views = int(raw)
    data = await state.get_data()
    submission_id = int(data["submission_id"])
    rate_type = data["rate_type"]
    rate = await get_rate(rate_type)
    if rate <= 0:
        await send_page(message, 
            f"Ставка для этой категории не настроена. Выполните /setrate {rate_type} 10, затем повторите проверку."
        )
        return
    credited = round_views(views)
    author = await db_one("SELECT user_id FROM submissions WHERE id=? AND status='pending'", (submission_id,))
    if not author:
        await state.clear()
        await send_page(message, "Заявка уже обработана или не найдена.")
        return
    author_id = int(author["user_id"])
    bonus_row = await db_one("SELECT rate_bonus_percent FROM authors WHERE user_id=?", (author_id,))
    bonus = Decimal(str(bonus_row["rate_bonus_percent"] or 0))
    amount = (Decimal(credited) / Decimal(1000) * rate * (Decimal(1) + bonus / Decimal(100))).quantize(Decimal("0.01"))
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        current = await (await db.execute("SELECT status FROM submissions WHERE id=?", (submission_id,))).fetchone()
        if not current or current[0] != "pending":
            await db.rollback()
            await state.clear()
            await send_page(message, "Заявка уже обработана.")
            return
        await db.execute(
            """UPDATE submissions SET status='approved', views=?, credited_views=?,
               rate_type=?, amount_rub=?, reviewed_at=? WHERE id=? AND status='pending'""",
            (views, credited, rate_type, float(amount), now_iso(), submission_id),
        )
        await db.execute(
            """INSERT INTO ledger(user_id, submission_id, entry_type, available_delta, note, created_at)
               VALUES(?, ?, 'earning', ?, ?, ?)""",
            (author_id, submission_id, float(amount), f"Вознаграждение за ролик №{submission_id}", now_iso()),
        )
        await db.commit()
    await state.clear()
    await send_page(message, 
        f"✅ Ролик №{submission_id} принят. Просмотры: {views:,}; учтено: {credited:,}; начислено: {rub(amount)}.".replace(",", " ")
    )
    await send_rich_chat(
        author_id,
        f"<h2>✅ Ролик принят</h2>Заявка №{submission_id}<br>Подтверждённые просмотры: <b>{views:,}</b><br>Учтено по правилам: <b>{credited:,}</b><br>Начислено: <b>{rub(amount)}</b>.".replace(",", " "),
        [[("💸 Выплата", "menu:payout")], [("🧾 Мои ролики", "menu:videos")]],
    )


@router.message(AdminFlow.reject_submission)
async def admin_reject_reason(message: Message, state: FSMContext) -> None:
    if not is_admin(message.from_user.id):
        await state.clear()
        return
    reason = (message.text or "").strip()
    if len(reason) < 3 or len(reason) > 500:
        await send_page(message, "Укажите причину от 3 до 500 символов.")
        return
    data = await state.get_data()
    submission_id = int(data["submission_id"])
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        row = await (await db.execute(
            "SELECT user_id, status FROM submissions WHERE id=?", (submission_id,)
        )).fetchone()
        if not row or row[1] != "pending":
            await db.rollback()
            await state.clear()
            await send_page(message, "Заявка уже обработана.")
            return
        await db.execute(
            "UPDATE submissions SET status='rejected', reject_reason=?, reviewed_at=? WHERE id=?",
            (reason, now_iso(), submission_id),
        )
        await db.commit()
    await state.clear()
    await send_page(message, f"Заявка №{submission_id} отклонена.")
    await send_rich_chat(
        int(row[0]),
        f"<h2>❌ Ролик отклонён</h2>Заявка №{submission_id}<br><b>Причина:</b> {esc(reason)}<br><br>Отклонённый ролик повторно не рассматривается.",
        [[("ℹ️ Правила", "menu:rules")], [("⬅️ В меню", "menu:home")]],
    )


@router.message(Command("setrate"))
async def setrate_command(message: Message) -> None:
    if not is_admin(message.from_user.id):
        return
    parts = (message.text or "").split()
    if len(parts) != 3 or parts[1] not in {"general", "vpn"}:
        await send_page(message, "Формат: /setrate general 10 или /setrate vpn 20. Сумма — ₽ за 1 000 просмотров.")
        return
    amount = parse_money(parts[2])
    if amount is None or amount < 0 or amount > Decimal("100000"):
        await send_page(message, "Укажите ставку от 0 до 100 000 ₽ за 1 000 просмотров.")
        return
    await set_rate(parts[1], amount)
    await send_page(message, f"Ставка {parts[1]} установлена: {rub(amount)} за 1 000 просмотров.")


@router.message(Command("setbonus"))
async def setbonus_command(message: Message) -> None:
    if not is_admin(message.from_user.id):
        return
    parts = (message.text or "").split()
    if len(parts) != 3 or not parts[1].isdigit():
        await send_page(message, "Формат: /setbonus USER_ID PERCENT. Например: /setbonus 123456789 10")
        return
    try:
        bonus = Decimal(parts[2].replace(",", "."))
    except InvalidOperation:
        await send_page(message, "Процент должен быть числом.")
        return
    if bonus < 0 or bonus > 200:
        await send_page(message, "Допустимый диапазон — от 0 до 200 %. ")
        return
    await db_execute(
        "UPDATE authors SET rate_bonus_percent=? WHERE user_id=?",
        (float(bonus), int(parts[1])),
    )
    await send_page(message, f"Персональная надбавка автора {parts[1]} установлена: {bonus} %.")


@router.message(Command("fileid"))
async def request_file_id(message: Message, state: FSMContext) -> None:
    if not is_admin(message.from_user.id):
        return
    await state.set_state(AdminFlow.file_id)
    await send_page(message, 
        "Пришлите видео или документ. Я верну Telegram file_id для настроек баннеров и главного экрана."
    )


@router.message(AdminFlow.file_id)
async def capture_file_id(message: Message, state: FSMContext) -> None:
    if not is_admin(message.from_user.id):
        await state.clear()
        return
    if message.video:
        file_id = message.video.file_id
        media_type = "video"
    elif message.document and (
        (message.document.mime_type or "").startswith("video/")
        or (message.document.file_name or "").lower().endswith(".mp4")
    ):
        file_id = message.document.file_id
        media_type = message.document.mime_type or "video/mp4"
    else:
        await send_page(message, "Пришлите видео или MP4-документ. Для отмены используйте /cancel.")
        return
    await state.clear()
    await send_page(message, f"Тип: {media_type}\nfile_id:\n{file_id}")


async def run() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("Set BOT_TOKEN in the environment")
    if not ADMIN_IDS:
        log.warning("ADMIN_IDS is empty: admin review and payout controls are unavailable")
    if not ADMIN_IDS:
        raise RuntimeError("ADMIN_IDS must contain at least one Telegram user ID")
    get_cipher()  # Fail fast before starting when payout encryption is not configured.
    await init_db()
    global bot
    bot = Bot(token=BOT_TOKEN)
    storage = SQLiteStorage(DB_PATH)
    await storage.setup()
    dp = Dispatcher(storage=storage, events_isolation=SimpleEventIsolation())
    dp.include_router(router)
    me = await bot.get_me()
    log.info("Starting @%s", me.username)
    try:
        await dp.start_polling(
            bot,
            allowed_updates=dp.resolve_used_update_types(),
            drop_pending_updates=False,
        )
    finally:
        await storage.close()
        await bot.session.close()


bot: Bot


if __name__ == "__main__":
    asyncio.run(run())
