"""
Telegram fact-check bot (@pravdu_glagolit_bot).

Usage in groups:
- Reply to a message (or photo) with "это правда?" (or /check).
- Write "это правда, что <утверждение>?" or "<утверждение> — это правда?".
- Mention @pravdu_glagolit_bot with a claim.

Deployment:
- Locally (no WEBHOOK_URL / RENDER_EXTERNAL_URL): runs long polling.
- On Render Free Web Service (RENDER_EXTERNAL_URL is set automatically):
  runs webhook on /webhook + health endpoints on / and /health.
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import os
import re
from contextlib import suppress

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatAction, ChatType, ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramAPIError
from aiogram.filters import Command, CommandStart
from aiogram.types import Message
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiohttp import web
from dotenv import load_dotenv

from fact_checker import check_fact, make_joke

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

MAX_IMAGE_BYTES = 5 * 1024 * 1024  # 5 MB
WEBHOOK_PATH = "/webhook"
ANONYMOUS_ADMIN_ID = 1087968824  # Telegram's GroupAnonymousBot (real human admin)

# Matches standalone trigger like "это правда?", "это правда или нет??", "это правда ли"
TRIGGER_ONLY_RE = re.compile(
    r"^\s*это\s+правда(?:\s+(?:ли|или\s+нет|или\s+фейк|или\s+ложь|что\s+ли))?\s*[?!.,…]*\s*$",
    re.IGNORECASE,
)

# Matches "это правда" anywhere in a sentence
TRIGGER_ANY_RE = re.compile(
    r"(?<!\w)это\s+правда(?:\s+(?:ли|что|или\s+нет|или\s+фейк|или\s+ложь|что\s+ли))?(?!\w)",
    re.IGNORECASE,
)

# Matches standalone reply trigger like "шутка", "шутку!", "пошути?"
JOKE_TRIGGER_RE = re.compile(
    r"^\s*(?:шутк[ау]|пошути)\s*[?!.,…]*\s*$",
    re.IGNORECASE,
)

router = Router()


def _strip_mention(text: str, bot_username: str | None) -> str:
    if not bot_username:
        return text
    return re.sub(rf"@{re.escape(bot_username)}\b", "", text, flags=re.IGNORECASE).strip()


def is_joke_trigger(text: str, bot_username: str | None) -> tuple[bool, bool]:
    """Returns (is_joke, was_mentioned)."""
    raw = (text or "").strip()
    if not raw:
        return False, False
    mentioned = bool(
        bot_username and re.search(rf"@{re.escape(bot_username)}\b", raw, flags=re.IGNORECASE)
    )
    cleaned = _strip_mention(raw, bot_username)
    return bool(JOKE_TRIGGER_RE.match(cleaned)), mentioned


def extract_claim(
    text: str,
    bot_username: str | None,
    has_reply: bool,
    is_private: bool,
) -> tuple[bool, str]:
    """
    Returns (should_respond, inline_claim).
    - If should_respond is False, ignore the message.
    - If inline_claim is empty, caller should check replied-to message (if any).
    """
    raw = (text or "").strip()
    if not raw:
        return False, ""

    mentioned = bool(
        bot_username and re.search(rf"@{re.escape(bot_username)}\b", raw, flags=re.IGNORECASE)
    )
    cleaned = _strip_mention(raw, bot_username)

    if is_private:
        return True, cleaned

    # 1. Exact phrase "это правда?" (optionally with "ли" / "или нет")
    if TRIGGER_ONLY_RE.match(cleaned):
        return True, ""

    # 2. Inline phrase "это правда, что ..." or "... — это правда?"
    if TRIGGER_ANY_RE.search(cleaned):
        remainder = TRIGGER_ANY_RE.sub(" ", cleaned)
        remainder = re.sub(r"[\s?!.,…—–\-:;\"'«»()]+", " ", remainder).strip()
        if len(remainder) >= 6:
            return True, cleaned
        return True, ""

    # 3. Direct @mention of the bot in a group
    if mentioned:
        if cleaned and not TRIGGER_ONLY_RE.match(cleaned):
            return True, cleaned
        if has_reply:
            return True, ""
        return True, ""

    return False, ""


async def _download_photo(bot: Bot, message: Message) -> bytes | None:
    if not message.photo:
        return None
    # Pick the largest photo that fits under MAX_IMAGE_BYTES
    chosen = None
    for photo in reversed(message.photo):
        if not photo.file_size or photo.file_size <= MAX_IMAGE_BYTES:
            chosen = photo
            break
    if not chosen:
        return None

    buf = io.BytesIO()
    await bot.download(chosen, destination=buf)
    return buf.getvalue()


async def _safe_reply(message: Message, text: str) -> None:
    try:
        await message.reply(text, disable_web_page_preview=True)
    except TelegramBadRequest as exc:
        logger.warning(
            "reply() failed in chat %s (%s), trying answer(): %s",
            message.chat.id,
            message.chat.type,
            exc,
        )
        try:
            await message.answer(text, disable_web_page_preview=True)
        except TelegramAPIError as exc2:
            logger.error("answer() also failed in chat %s: %s", message.chat.id, exc2)
    except TelegramAPIError as exc:
        logger.error("Failed to reply in chat %s (%s): %s", message.chat.id, message.chat.type, exc)


def _get_real_reply(message: Message) -> Message | None:
    replied = message.reply_to_message
    if not replied or getattr(replied, "forum_topic_created", None):
        return None
    return replied


async def _handle_fact_check(message: Message, bot: Bot, inline_claim: str) -> None:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        await _safe_reply(message, "⚠️ Не задан <code>GEMINI_API_KEY</code> в настройках бота.")
        return

    claim = inline_claim.strip()
    image_bytes: bytes | None = None
    replied = _get_real_reply(message)

    if not claim and replied:
        claim = (replied.text or replied.caption or "").strip()
        if replied.photo:
            try:
                image_bytes = await _download_photo(bot, replied)
            except Exception as exc:
                logger.warning("Failed to download replied photo: %s", exc)
    elif not image_bytes and message.photo:
        try:
            image_bytes = await _download_photo(bot, message)
        except Exception as exc:
            logger.warning("Failed to download attached photo: %s", exc)

    if not claim and not image_bytes:
        await _safe_reply(
            message,
            "Ответь (reply) фразой <b>«это правда?»</b> на сообщение, которое нужно проверить, "
            "или напиши так:\n<i>«Это правда, что …?»</i>",
        )
        return

    with suppress(Exception):
        await bot.send_chat_action(chat_id=message.chat.id, action=ChatAction.TYPING)

    verdict = await check_fact(claim=claim, api_key=api_key, image_bytes=image_bytes)
    await _safe_reply(message, verdict)


def _get_author_name(message: Message) -> str | None:
    if message.from_user and not message.from_user.is_bot:
        for candidate in (message.from_user.first_name, message.from_user.username):
            cleaned = (candidate or "").strip()
            if cleaned and any(ch.isalnum() for ch in cleaned):
                return cleaned
        return None
    if message.sender_chat and message.sender_chat.title:
        cleaned = message.sender_chat.title.strip()
        if cleaned and any(ch.isalnum() for ch in cleaned):
            return cleaned
    return None


async def _handle_joke(message: Message, bot: Bot, inline_text: str = "") -> None:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        await _safe_reply(message, "⚠️ Не задан <code>GEMINI_API_KEY</code> в настройках бота.")
        return

    source_text = inline_text.strip()
    author_name: str | None = None
    image_bytes: bytes | None = None
    replied = _get_real_reply(message)

    if not source_text and replied:
        source_text = (replied.text or replied.caption or "").strip()
        author_name = _get_author_name(replied)
        if replied.photo:
            try:
                image_bytes = await _download_photo(bot, replied)
            except Exception as exc:
                logger.warning("Failed to download replied photo for joke: %s", exc)
    elif not source_text and message.photo:
        author_name = _get_author_name(message)
        try:
            image_bytes = await _download_photo(bot, message)
        except Exception as exc:
            logger.warning("Failed to download attached photo for joke: %s", exc)

    if not source_text and not image_bytes:
        await _safe_reply(
            message,
            "Ответь (reply) словом <b>«шутка»</b> на сообщение, из которого сделать шутку.",
        )
        return

    with suppress(Exception):
        await bot.send_chat_action(chat_id=message.chat.id, action=ChatAction.TYPING)

    joke = await make_joke(
        source_text=source_text,
        api_key=api_key,
        author_name=author_name,
        image_bytes=image_bytes,
    )
    await _safe_reply(message, joke)


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    await _safe_reply(
        message,
        "👋 Привет! Я проверяю факты и шучу в Telegram-группах.\n\n"
        "<b>Как пользоваться:</b>\n"
        "1. Добавь меня в группу (и отключи Group Privacy в @BotFather, или дай права админа).\n"
        "2. Ответь на сообщение или скриншот фразой <b>«это правда?»</b> — проверю факт.\n"
        "3. Или напиши прямо: <i>«Это правда, что …?»</i> / <code>/check</code>.\n"
        "4. Ответь на сообщение словом <b>«шутка»</b> (или <code>/joke</code>) — выдам короткую шутку.",
    )


@router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    await cmd_start(message)


@router.message(Command("check", "pravda"))
async def cmd_check(message: Message, bot: Bot) -> None:
    parts = (message.text or "").split(maxsplit=1)
    inline_claim = parts[1].strip() if len(parts) > 1 else ""
    await _handle_fact_check(message, bot, inline_claim)


@router.message(Command("joke", "shutka"))
async def cmd_joke(message: Message, bot: Bot) -> None:
    parts = (message.text or "").split(maxsplit=1)
    inline_text = parts[1].strip() if len(parts) > 1 else ""
    await _handle_joke(message, bot, inline_text)


@router.message(F.text | F.caption)
async def on_message(message: Message, bot: Bot) -> None:
    user = message.from_user
    if user and user.is_bot and user.id != ANONYMOUS_ADMIN_ID:
        return

    text = message.text or message.caption or ""
    if text.startswith("/"):
        return

    me = await bot.me()
    is_private = message.chat.type == ChatType.PRIVATE
    has_reply = bool(_get_real_reply(message))

    joke_hit, mentioned = is_joke_trigger(text, me.username)
    if joke_hit and (has_reply or mentioned or is_private or bool(message.photo)):
        logger.info("Trigger=joke chat=%s (%s) reply=%s", message.chat.id, message.chat.type, has_reply)
        await _handle_joke(message, bot)
        return

    should_respond, inline_claim = extract_claim(
        text=text,
        bot_username=me.username,
        has_reply=has_reply,
        is_private=is_private,
    )
    if not should_respond:
        return

    logger.info("Trigger=fact chat=%s (%s) reply=%s", message.chat.id, message.chat.type, has_reply)
    await _handle_fact_check(message, bot, inline_claim)


async def health_handler(_request: web.Request) -> web.Response:
    return web.Response(text="OK", status=200)


def _webhook_secret(bot_token: str) -> str:
    custom = os.getenv("WEBHOOK_SECRET", "").strip()
    if custom:
        return custom
    return hashlib.sha256(f"pravdu-hook:{bot_token}".encode()).hexdigest()[:32]


async def run() -> None:
    bot_token = os.getenv("BOT_TOKEN", "").strip()
    if not bot_token:
        raise RuntimeError("BOT_TOKEN не задан в .env или переменных окружения!")

    bot = Bot(
        token=bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher()
    dp.include_router(router)

    webhook_base = (
        os.getenv("WEBHOOK_URL", "").strip() or os.getenv("RENDER_EXTERNAL_URL", "").strip()
    ).rstrip("/")
    port = int(os.getenv("PORT", "10000"))

    app = web.Application()
    app.router.add_get("/", health_handler)
    app.router.add_get("/health", health_handler)

    if webhook_base:
        webhook_url = f"{webhook_base}{WEBHOOK_PATH}"
        secret = _webhook_secret(bot_token)

        async def on_startup(_app: web.Application) -> None:
            await bot.set_webhook(
                url=webhook_url,
                secret_token=secret,
                drop_pending_updates=False,
            )
            logger.info("Webhook установлен: %s", webhook_url)

        async def on_shutdown(_app: web.Application) -> None:
            await bot.session.close()

        app.on_startup.append(on_startup)
        app.on_shutdown.append(on_shutdown)

        SimpleRequestHandler(
            dispatcher=dp,
            bot=bot,
            secret_token=secret,
            handle_in_background=True,
        ).register(app, path=WEBHOOK_PATH)
        setup_application(app, dp, bot=bot)

        logger.info("Запуск в режиме webhook на порту %s", port)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "0.0.0.0", port)
        await site.start()

        try:
            await asyncio.Event().wait()
        finally:
            await runner.cleanup()
    else:
        logger.info("Запуск в режиме long polling (локально)")
        await bot.delete_webhook(drop_pending_updates=True)

        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "0.0.0.0", port)
        await site.start()
        logger.info("Health-сервер слушает порт %s", port)

        try:
            await dp.start_polling(bot)
        finally:
            await runner.cleanup()
            await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(run())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Бот остановлен")
