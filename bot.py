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
import html
import io
import logging
import os
import re
import time
from contextlib import suppress

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatAction, ChatType, ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    ForceReply,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    WebAppInfo,
)
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiohttp import web
from dotenv import load_dotenv

from divination import (
    DIVINATION_HTML,
    DivinationProfile,
    analyze_divination_profile,
    answer_divination_question,
    calculate_profile,
    create_form_token,
    oracle_step,
    parse_birth_date,
    parse_name_and_date,
    verify_form_token,
)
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
DIVINATION_TTL_SECONDS = 20 * 60  # 20 minutes

# Runtime config populated in run() for building form URLs & signing tokens
_RUNTIME_WEBHOOK_BASE = ""
_RUNTIME_SECRET = ""

# Active interactive multi-turn oracle sessions: (chat_id, prompt_msg_id) -> session dict
# Shared per chat so anyone replying to the bot's clarifying question can answer in a group.
_ORACLE_SESSIONS: dict[tuple[int, int], dict] = {}
_ORACLE_LATEST_PRIVATE: dict[int, int] = {}
ORACLE_MAX_TURNS = 3


class DivinationStates(StatesGroup):
    waiting_info = State()
    waiting_date = State()
    waiting_name = State()
    waiting_question = State()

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

# Matches standalone form-divination trigger like "гадание", "погадай!", "таро?", "аркан"
DIVINATION_TRIGGER_RE = re.compile(
    r"^\s*(?:гадани[ея]|погадай|погадать|гадать|таро|аркан|нумерология)\s*[?!.,…]*\s*$",
    re.IGNORECASE,
)

# Matches oracle-only words (on reply or with inline question)
ORACLE_REPLY_RE = re.compile(
    r"^\s*(?:нагадай|нагадать|погадай|погадать|гадани[ея]|гадать|предскажи|предсказание|"
    r"таро|совместимость|посмотри\s+по\s+(?:картам|зв[её]здам))\s*[?!.,…]*\s*$",
    re.IGNORECASE,
)

ORACLE_PREFIX_RE = re.compile(
    r"^\s*(?:нагадай|нагадать|погадай|погадать|предскажи|совместимость|"
    r"посмотри\s+по\s+(?:картам|зв[её]здам))(?:\s*[,:\-–—]?\s+|\s+)(.+)$",
    re.IGNORECASE | re.DOTALL,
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


def is_divination_trigger(text: str, bot_username: str | None) -> bool:
    raw = (text or "").strip()
    if not raw:
        return False
    cleaned = _strip_mention(raw, bot_username)
    return bool(DIVINATION_TRIGGER_RE.match(cleaned))


def parse_oracle_trigger(text: str, bot_username: str | None, has_reply: bool) -> tuple[str, str]:
    """
    Returns (mode, inline_question):
      - ("oracle", inline_question): run interactive AI oracle (if inline_question is empty, use replied text)
      - ("form", ""): open standalone Name + Birth Date divination card
      - ("oracle_hint", ""): standalone 'нагадай' / 'совместимость' without reply or text
      - ("none", ""): not a divination/oracle message
    """
    raw = (text or "").strip()
    if not raw:
        return "none", ""
    cleaned = _strip_mention(raw, bot_username)
    if not cleaned:
        return "none", ""

    if has_reply and ORACLE_REPLY_RE.match(cleaned):
        return "oracle", ""

    m = ORACLE_PREFIX_RE.match(cleaned)
    if m:
        rest = m.group(1).strip()
        if len(rest) >= 3:
            return "oracle", rest

    if DIVINATION_TRIGGER_RE.match(cleaned):
        return "form", ""

    if ORACLE_REPLY_RE.match(cleaned):
        return "oracle_hint", ""

    return "none", ""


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
        "👋 Привет! Я проверяю факты, шучу и гадаю в Telegram-группах.\n\n"
        "<b>Как пользоваться:</b>\n"
        "1. Добавь меня в группу (и отключи Group Privacy в @BotFather, или дай права админа).\n"
        "2. Ответь на сообщение или скриншот фразой <b>«это правда?»</b> — проверю факт.\n"
        "3. Или напиши прямо: <i>«Это правда, что …?»</i> / <code>/check</code>.\n"
        "4. Ответь на сообщение словом <b>«шутка»</b> (или <code>/joke</code>) — выдам короткую шутку.\n"
        "5. Ответь на любой вопрос словом <b>«нагадай»</b> (или напиши <i>«нагадай, что будет завтра?»</i> / <i>«совместимость ...»</i>) — сам уточню нужные данные (имя, дату рождения) и отвечу при всех в группе.\n"
        "6. Напиши просто <b>«гадание»</b> (или <code>/gadanie</code>) — открою анкету для разбора карты судьбы и арканов.",
    )


@router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    await cmd_start(message)


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext) -> None:
    cancelled = False
    cur = await state.get_state()
    if cur is not None:
        await state.set_state(None)
        cancelled = True
    replied = message.reply_to_message
    if replied:
        okey = (message.chat.id, replied.message_id)
        osess = _ORACLE_SESSIONS.get(okey)
        sender_uid = message.from_user.id if message.from_user else None
        if osess and (
            message.chat.type == ChatType.PRIVATE
            or osess.get("initiator_user_id") in (None, sender_uid)
        ):
            _ORACLE_SESSIONS.pop(okey, None)
            cancelled = True
    if message.chat.type == ChatType.PRIVATE:
        prev_id = _ORACLE_LATEST_PRIVATE.pop(message.chat.id, None)
        if prev_id is not None and _ORACLE_SESSIONS.pop((message.chat.id, prev_id), None) is not None:
            cancelled = True
    if cancelled:
        await _safe_reply(message, "❌ Гадание отменено.")


async def _start_divination(message: Message, state: FSMContext) -> None:
    user = message.from_user
    if not user:
        return
    is_private = message.chat.type == ChatType.PRIVATE
    thread_id = message.message_thread_id if getattr(message, "is_topic_message", False) else None

    buttons: list[list[InlineKeyboardButton]] = []
    if _RUNTIME_WEBHOOK_BASE.startswith("https://") and _RUNTIME_SECRET:
        token = create_form_token(message.chat.id, user.id, thread_id, _RUNTIME_SECRET)
        form_url = f"{_RUNTIME_WEBHOOK_BASE}/gadanie?t={token}"
        if is_private:
            buttons.append([InlineKeyboardButton(text="✨ Открыть анкету", web_app=WebAppInfo(url=form_url))])
        else:
            buttons.append([InlineKeyboardButton(text="✨ Открыть анкету", url=form_url)])
    buttons.append([InlineKeyboardButton(text="❌ Отмена", callback_data=f"div_cancel:{user.id}")])
    markup = InlineKeyboardMarkup(inline_keyboard=buttons)

    if len(buttons) == 2:
        prompt_text = (
            "🔮 <b>Гадание и карта судьбы</b>\n"
            "Нажми кнопку ниже, чтобы открыть вкладку для заполнения, "
            "<b>или</b> просто ответь (reply) на это сообщение в формате:\n"
            "<code>Имя ДД.ММ.ГГГГ</code>\n"
            "<i>Например: Алина 15.04.2003</i>"
        )
    else:
        prompt_text = (
            "🔮 <b>Гадание и карта судьбы</b>\n"
            "Ответь (reply) на это сообщение в формате:\n"
            "<code>Имя ДД.ММ.ГГГГ</code>\n"
            "<i>Например: Алина 15.04.2003</i>"
        )

    try:
        sent = await message.reply(prompt_text, reply_markup=markup, disable_web_page_preview=True)
    except TelegramAPIError as exc:
        logger.error("Failed to send divination start in chat %s: %s", message.chat.id, exc)
        return

    await state.set_state(DivinationStates.waiting_info)
    await state.update_data(
        prompt_msg_id=sent.message_id,
        started_at=time.time(),
    )


async def _deliver_divination_profile(
    bot: Bot,
    state: FSMContext,
    chat_id: int,
    user_id: int,
    thread_id: int | None,
    name: str,
    birth_date_obj,
    reply_to_message: Message | None = None,
) -> tuple[bool, str]:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        return False, "Не задан GEMINI_API_KEY в настройках бота."

    profile = calculate_profile(name, birth_date_obj)

    with suppress(Exception):
        await bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)

    reading = await analyze_divination_profile(profile, api_key)

    send_kwargs: dict = {"disable_web_page_preview": True}
    if thread_id is not None:
        send_kwargs["message_thread_id"] = thread_id

    try:
        if reply_to_message is not None:
            card_msg = await reply_to_message.reply(reading, disable_web_page_preview=True)
        else:
            card_msg = await bot.send_message(chat_id=chat_id, text=reading, **send_kwargs)
    except TelegramAPIError as exc:
        logger.error("Failed to send divination profile to chat %s: %s", chat_id, exc)
        return False, "Бот не смог отправить сообщение в этот чат (проверь права бота)."

    mention = f'<a href="tg://user?id={user_id}">{html.escape(profile.name)}</a>'
    q_text = (
        f"🌙 {mention}, <b>теперь задай свой вопрос</b> "
        "(про будущее, любовь, учёбу, деньги — что угодно).\n"
        "<i>Ответь (reply) на это сообщение. Для отмены — /cancel.</i>"
    )
    q_msg: Message | None = None
    try:
        q_msg = await bot.send_message(
            chat_id=chat_id,
            text=q_text,
            reply_markup=ForceReply(selective=True, input_field_placeholder="Задай свой вопрос..."),
            **send_kwargs,
        )
    except TelegramAPIError as exc:
        logger.warning("Failed to send ForceReply question prompt in chat %s: %s", chat_id, exc)

    await state.set_state(DivinationStates.waiting_question)
    await state.update_data(
        profile=profile.to_dict(),
        card_msg_id=card_msg.message_id,
        question_prompt_id=q_msg.message_id if q_msg else card_msg.message_id,
        started_at=time.time(),
    )
    return True, ""


@router.callback_query(F.data.startswith("div_cancel:"))
async def cb_div_cancel(query: CallbackQuery, state: FSMContext) -> None:
    try:
        owner_id = int((query.data or "").split(":", 1)[1])
    except ValueError:
        owner_id = 0
    if query.from_user.id != owner_id:
        await query.answer("Эта кнопка для того, кто запустил гадание.", show_alert=False)
        return
    await state.set_state(None)
    await query.answer("Гадание отменено")
    if query.message:
        with suppress(TelegramAPIError):
            await query.message.edit_reply_markup(reply_markup=None)


@router.callback_query(F.data.startswith("div_again:"))
async def cb_div_again(query: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    try:
        owner_id = int((query.data or "").split(":", 1)[1])
    except ValueError:
        owner_id = 0
    if query.from_user.id != owner_id:
        await query.answer("Эта кнопка для того, кто гадал.", show_alert=False)
        return
    data = await state.get_data()
    raw_profile = data.get("profile")
    if not raw_profile or not query.message:
        await query.answer("Сессия истекла — напиши «гадание» заново.", show_alert=True)
        return
    profile = DivinationProfile.from_dict(raw_profile)
    await query.answer()
    thread_id = (
        query.message.message_thread_id
        if getattr(query.message, "is_topic_message", False)
        else None
    )
    send_kwargs: dict = {}
    if thread_id is not None:
        send_kwargs["message_thread_id"] = thread_id
    mention = f'<a href="tg://user?id={owner_id}">{html.escape(profile.name)}</a>'
    q_msg = await bot.send_message(
        chat_id=query.message.chat.id,
        text=f"🌙 {mention}, <b>задай следующий вопрос</b> (ответом на это сообщение):",
        reply_markup=ForceReply(selective=True, input_field_placeholder="Задай свой вопрос..."),
        **send_kwargs,
    )
    await state.set_state(DivinationStates.waiting_question)
    await state.update_data(question_prompt_id=q_msg.message_id, started_at=time.time())


def _cleanup_oracle_sessions() -> None:
    now = time.time()
    expired = [
        key for key, sess in _ORACLE_SESSIONS.items()
        if (now - float(sess.get("updated_at", 0))) > DIVINATION_TTL_SECONDS
    ]
    for key in expired:
        _ORACLE_SESSIONS.pop(key, None)


async def _run_oracle_turn(
    bot: Bot,
    session: dict,
    reply_target: Message,
) -> None:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        await _safe_reply(reply_target, "⚠️ Не задан <code>GEMINI_API_KEY</code> в настройках бота.")
        return

    with suppress(Exception):
        await bot.send_chat_action(chat_id=session["chat_id"], action=ChatAction.TYPING)

    status, html_msg, people = await oracle_step(
        original_question=session["original_question"],
        subject_author=session.get("subject_author"),
        dialog_history=session["history"],
        turn=session["turn"],
        max_turns=session["max_turns"],
        api_key=api_key,
        existing_people=session.get("people"),
    )
    session["people"] = people
    session["updated_at"] = time.time()

    if status == "ask":
        session["history"].append(("Оракул", re.sub(r"<[^>]+>", "", html_msg).split("\n")[0].strip()))
        # Reply directly to the initiator's message so ForceReply(selective=True) targets only them
        try:
            sent = await reply_target.reply(
                html_msg,
                reply_markup=ForceReply(selective=True, input_field_placeholder="Ответь на вопрос..."),
                disable_web_page_preview=True,
            )
        except TelegramAPIError as exc:
            logger.error("Failed to send oracle question in chat %s: %s", session["chat_id"], exc)
            return

        _ORACLE_SESSIONS[(session["chat_id"], sent.message_id)] = session
        if reply_target.chat.type == ChatType.PRIVATE:
            _ORACLE_LATEST_PRIVATE[session["chat_id"]] = sent.message_id
        return

    # Final answer or error
    await _safe_reply(reply_target, html_msg)


async def _start_oracle(message: Message, bot: Bot, inline_question: str) -> None:
    _cleanup_oracle_sessions()
    replied = _get_real_reply(message)
    question = inline_question.strip()
    subject_author: str | None = None
    subject_user_id: int | None = None

    if not question and replied:
        question = (replied.text or replied.caption or "").strip()
        subject_author = _get_author_name(replied)
        if replied.from_user and not replied.from_user.is_bot:
            subject_user_id = replied.from_user.id
    elif question:
        subject_author = _get_author_name(message)
        if message.from_user and not message.from_user.is_bot:
            subject_user_id = message.from_user.id

    if not question:
        await _safe_reply(
            message,
            "Ответь словом <b>«нагадай»</b> на сообщение с вопросом — "
            "или напиши сразу, например: <i>«нагадай, что меня ждёт завтра?»</i>",
        )
        return

    thread_id = message.message_thread_id if getattr(message, "is_topic_message", False) else None
    initiator_user_id = message.from_user.id if message.from_user else None
    session = {
        "chat_id": message.chat.id,
        "thread_id": thread_id,
        "original_question": question,
        "subject_author": subject_author,
        "subject_user_id": subject_user_id,
        "initiator_user_id": initiator_user_id,
        "history": [],
        "people": [],
        "turn": 0,
        "max_turns": ORACLE_MAX_TURNS,
        "updated_at": time.time(),
    }
    logger.info("Trigger=oracle_start chat=%s (%s)", message.chat.id, message.chat.type)
    await _run_oracle_turn(bot, session, message)


async def _try_handle_oracle_reply(message: Message, bot: Bot, text: str) -> bool:
    _cleanup_oracle_sessions()
    chat_id = message.chat.id
    is_private = message.chat.type == ChatType.PRIVATE
    replied = message.reply_to_message
    key: tuple[int, int] | None = None

    if replied and (chat_id, replied.message_id) in _ORACLE_SESSIONS:
        key = (chat_id, replied.message_id)
    elif is_private and chat_id in _ORACLE_LATEST_PRIVATE:
        cand = (chat_id, _ORACLE_LATEST_PRIVATE[chat_id])
        if cand in _ORACLE_SESSIONS:
            key = cand

    if key is None:
        return False

    session = _ORACLE_SESSIONS.get(key)
    if not session:
        return False

    # Only the user who triggered "нагадай" can answer its clarifying questions in a group
    initiator_uid = session.get("initiator_user_id")
    sender_uid = message.from_user.id if message.from_user else None
    if not is_private and initiator_uid is not None and sender_uid != initiator_uid:
        return False

    _ORACLE_SESSIONS.pop(key, None)
    if is_private:
        _ORACLE_LATEST_PRIVATE.pop(chat_id, None)

    if text.strip().lower() in ("отмена", "отменить", "стоп", "cancel"):
        await _safe_reply(message, "❌ Гадание отменено.")
        return True

    speaker = _get_author_name(message) or "Участник"
    session["history"].append((speaker, text.strip()))
    session["turn"] += 1
    logger.info("Trigger=oracle_reply chat=%s turn=%s", chat_id, session["turn"])
    await _run_oracle_turn(bot, session, message)
    return True


@router.message(Command("gadanie", "nagaday", "taro", "fortune"))
async def cmd_gadanie(message: Message, bot: Bot, state: FSMContext) -> None:
    parts = (message.text or "").split(maxsplit=1)
    inline = parts[1].strip() if len(parts) > 1 else ""
    has_reply = bool(_get_real_reply(message))
    if inline or has_reply:
        await _start_oracle(message, bot, inline)
        return
    logger.info("Trigger=gadanie_cmd chat=%s (%s)", message.chat.id, message.chat.type)
    await _start_divination(message, state)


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


async def _try_handle_divination_state(
    message: Message,
    bot: Bot,
    state: FSMContext,
    text: str,
    bot_username: str | None,
) -> bool:
    """Returns True if the message was consumed by an active divination state."""
    cur_state = await state.get_state()
    if cur_state is None:
        return False

    data = await state.get_data()
    started_at = float(data.get("started_at", 0))
    if started_at and (time.time() - started_at) > DIVINATION_TTL_SECONDS:
        await state.set_state(None)
        return False

    if text.strip().lower() in ("отмена", "отменить", "стоп", "cancel"):
        await state.set_state(None)
        await _safe_reply(message, "❌ Гадание отменено.")
        return True

    is_private = message.chat.type == ChatType.PRIVATE
    replied = message.reply_to_message
    replied_id = replied.message_id if replied else None
    mentioned = bool(
        bot_username and re.search(rf"@{re.escape(bot_username)}\b", text, flags=re.IGNORECASE)
    )
    cleaned = _strip_mention(text, bot_username)
    thread_id = message.message_thread_id if getattr(message, "is_topic_message", False) else None
    user_id = message.from_user.id if message.from_user else 0

    if cur_state == DivinationStates.waiting_info.state:
        is_reply_to_prompt = replied_id is not None and replied_id == data.get("prompt_msg_id")
        name, bdate = parse_name_and_date(cleaned)
        if bdate and name:
            ok, err = await _deliver_divination_profile(
                bot, state, message.chat.id, user_id, thread_id, name, bdate, reply_to_message=message
            )
            if not ok and err:
                await _safe_reply(message, f"⚠️ {html.escape(err)}")
            return True
        if bdate and not name:
            await state.set_state(DivinationStates.waiting_name)
            await state.update_data(birth_date=bdate.isoformat(), started_at=time.time())
            sent = await message.reply(
                f"Дата <b>{bdate.strftime('%d.%m.%Y')}</b> принята! Теперь напиши своё <b>имя</b>:",
                reply_markup=ForceReply(selective=True, input_field_placeholder="Например: Алина"),
            )
            await state.update_data(prompt_msg_id=sent.message_id)
            return True
        if is_private or is_reply_to_prompt:
            if 1 <= len(cleaned) <= 40 and any(ch.isalpha() for ch in cleaned):
                await state.set_state(DivinationStates.waiting_date)
                await state.update_data(name=cleaned, started_at=time.time())
                sent = await message.reply(
                    f"Отлично, <b>{html.escape(cleaned)}</b>! Теперь введи <b>дату рождения</b> "
                    "(например: <code>15.04.2003</code>):",
                    reply_markup=ForceReply(selective=True, input_field_placeholder="15.04.2003"),
                )
                await state.update_data(prompt_msg_id=sent.message_id)
                return True
            await _safe_reply(
                message,
                "Напиши в формате <code>Имя ДД.ММ.ГГГГ</code> (например: <code>Алина 15.04.2003</code>) "
                "или нажми /cancel.",
            )
            return True
        return False

    if cur_state == DivinationStates.waiting_date.state:
        is_reply_to_prompt = replied_id is not None and replied_id == data.get("prompt_msg_id")
        bdate = parse_birth_date(cleaned)
        if bdate:
            name = data.get("name") or _get_author_name(message) or "Друг"
            ok, err = await _deliver_divination_profile(
                bot, state, message.chat.id, user_id, thread_id, name, bdate, reply_to_message=message
            )
            if not ok and err:
                await _safe_reply(message, f"⚠️ {html.escape(err)}")
            return True
        if is_private or is_reply_to_prompt:
            await _safe_reply(message, "Не понял дату. Введи в формате <code>ДД.ММ.ГГГГ</code> (например: <code>15.04.2003</code>).")
            return True
        return False

    if cur_state == DivinationStates.waiting_name.state:
        is_reply_to_prompt = replied_id is not None and replied_id == data.get("prompt_msg_id")
        if is_private or is_reply_to_prompt:
            if 1 <= len(cleaned) <= 60 and any(ch.isalpha() for ch in cleaned):
                from datetime import date as _date
                bdate = _date.fromisoformat(data["birth_date"])
                ok, err = await _deliver_divination_profile(
                    bot, state, message.chat.id, user_id, thread_id, cleaned, bdate, reply_to_message=message
                )
                if not ok and err:
                    await _safe_reply(message, f"⚠️ {html.escape(err)}")
                return True
            await _safe_reply(message, "Напиши своё имя (буквами) или /cancel.")
            return True
        return False

    if cur_state == DivinationStates.waiting_question.state:
        expected_ids = {data.get("question_prompt_id"), data.get("card_msg_id")}
        is_reply_to_prompt = replied_id is not None and replied_id in expected_ids
        if not (is_private or is_reply_to_prompt or mentioned):
            return False

        raw_profile = data.get("profile")
        if not raw_profile:
            await state.set_state(None)
            return False

        if len(cleaned) < 2:
            await _safe_reply(message, "Напиши свой вопрос (например: <i>«Что меня ждёт в этом месяце?»</i>).")
            return True

        api_key = os.getenv("GEMINI_API_KEY", "").strip()
        if not api_key:
            await _safe_reply(message, "⚠️ Не задан <code>GEMINI_API_KEY</code> в настройках бота.")
            return True

        profile = DivinationProfile.from_dict(raw_profile)
        logger.info("Trigger=gadanie_question chat=%s (%s)", message.chat.id, message.chat.type)
        with suppress(Exception):
            await bot.send_chat_action(chat_id=message.chat.id, action=ChatAction.TYPING)

        answer = await answer_divination_question(profile, cleaned, api_key)
        # Keep profile in FSM data for "ask another question", clear active state
        await state.set_state(None)

        markup = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🔁 Задать ещё вопрос", callback_data=f"div_again:{user_id}")]
            ]
        )
        try:
            await message.reply(answer, reply_markup=markup, disable_web_page_preview=True)
        except TelegramAPIError as exc:
            logger.error("Failed to send divination answer in chat %s: %s", message.chat.id, exc)
            with suppress(TelegramAPIError):
                await message.answer(answer, reply_markup=markup, disable_web_page_preview=True)
        return True

    return False


@router.message(F.text | F.caption)
async def on_message(message: Message, bot: Bot, state: FSMContext) -> None:
    user = message.from_user
    if user and user.is_bot and user.id != ANONYMOUS_ADMIN_ID:
        return

    text = message.text or message.caption or ""
    if text.startswith("/"):
        return

    me = await bot.me()
    is_private = message.chat.type == ChatType.PRIVATE
    has_reply = bool(_get_real_reply(message))

    # 1. New oracle / divination trigger (checked first so users can start fresh anytime)
    div_mode, div_inline = parse_oracle_trigger(text, me.username, has_reply=has_reply)
    if div_mode == "oracle":
        if is_private:
            _ORACLE_LATEST_PRIVATE.pop(message.chat.id, None)
        await _start_oracle(message, bot, div_inline)
        return
    if div_mode == "form":
        if is_private:
            _ORACLE_LATEST_PRIVATE.pop(message.chat.id, None)
        logger.info("Trigger=gadanie chat=%s (%s)", message.chat.id, message.chat.type)
        await _start_divination(message, state)
        return
    if div_mode == "oracle_hint":
        await _safe_reply(
            message,
            "Ответь словом <b>«нагадай»</b> на сообщение с вопросом — "
            "или напиши сразу, например: <i>«нагадай, что меня ждёт завтра?»</i>",
        )
        return

    # 2. Reply to an active interactive oracle clarifying question (any user in the group can reply)
    if await _try_handle_oracle_reply(message, bot, text):
        return

    # 3. Active per-user form divination state
    if await _try_handle_divination_state(message, bot, state, text, me.username):
        return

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


async def gadanie_page_handler(_request: web.Request) -> web.Response:
    return web.Response(text=DIVINATION_HTML, content_type="text/html", charset="utf-8")


async def gadanie_api_handler(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Неверный формат запроса."}, status=400)

    token = str(body.get("token", "")).strip()
    name = str(body.get("name", "")).strip()[:60]
    raw_date = str(body.get("birth_date", "")).strip()

    info = verify_form_token(token, _RUNTIME_SECRET) if _RUNTIME_SECRET else None
    if not info:
        return web.json_response(
            {"ok": False, "error": "Ссылка устарела. Напиши «гадание» в чате ещё раз."},
            status=400,
        )
    if not name or not any(ch.isalpha() for ch in name):
        return web.json_response({"ok": False, "error": "Введи корректное имя."}, status=400)

    bdate = parse_birth_date(raw_date)
    if not bdate:
        return web.json_response(
            {"ok": False, "error": "Неверная дата рождения. Используй формат ДД.ММ.ГГГГ."},
            status=400,
        )

    bot: Bot = request.app["bot"]
    dp: Dispatcher = request.app["dp"]
    state = FSMContext(
        storage=dp.storage,
        key=StorageKey(
            bot_id=bot.id,
            chat_id=info["chat_id"],
            user_id=info["user_id"],
            thread_id=info["thread_id"],
        ),
    )

    logger.info("Trigger=gadanie_form chat=%s user=%s", info["chat_id"], info["user_id"])
    ok, err = await _deliver_divination_profile(
        bot=bot,
        state=state,
        chat_id=info["chat_id"],
        user_id=info["user_id"],
        thread_id=info["thread_id"],
        name=name,
        birth_date_obj=bdate,
    )
    if not ok:
        return web.json_response({"ok": False, "error": err}, status=500)
    return web.json_response({"ok": True})


def _webhook_secret(bot_token: str) -> str:
    custom = os.getenv("WEBHOOK_SECRET", "").strip()
    if custom:
        return custom
    return hashlib.sha256(f"pravdu-hook:{bot_token}".encode()).hexdigest()[:32]


async def run() -> None:
    global _RUNTIME_WEBHOOK_BASE, _RUNTIME_SECRET

    bot_token = os.getenv("BOT_TOKEN", "").strip()
    if not bot_token:
        raise RuntimeError("BOT_TOKEN не задан в .env или переменных окружения!")

    bot = Bot(
        token=bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)

    webhook_base = (
        os.getenv("WEBHOOK_URL", "").strip() or os.getenv("RENDER_EXTERNAL_URL", "").strip()
    ).rstrip("/")
    secret = _webhook_secret(bot_token)
    _RUNTIME_WEBHOOK_BASE = webhook_base
    _RUNTIME_SECRET = secret
    port = int(os.getenv("PORT", "10000"))

    app = web.Application()
    app["bot"] = bot
    app["dp"] = dp
    app.router.add_get("/", health_handler)
    app.router.add_get("/health", health_handler)
    app.router.add_get("/gadanie", gadanie_page_handler)
    app.router.add_post("/api/gadanie", gadanie_api_handler)

    if webhook_base:
        webhook_url = f"{webhook_base}{WEBHOOK_PATH}"

        async def on_startup(_app: web.Application) -> None:
            await bot.set_webhook(
                url=webhook_url,
                secret_token=secret,
                drop_pending_updates=False,
                allowed_updates=["message", "callback_query"],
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
