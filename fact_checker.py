"""
Fact-checking service using Google Gemini REST API.
Supports text claims and optional Telegram photo screenshots,
with automatic Google Search grounding (and graceful fallback).
"""
from __future__ import annotations

import base64
import html
import logging
import os
from datetime import datetime, timezone
from typing import Iterable

import aiohttp

logger = logging.getLogger(__name__)

DEFAULT_MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-3-flash-preview",
    "gemini-flash-lite-latest",
    "gemini-flash-latest",
]

GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/models"

# Remembers if Google Search grounding is unavailable on the current plan
# (avoids hitting 429/403 on every request on the free tier).
_search_disabled_runtime = False

VERDICT_MAP = {
    "ПРАВДА": "✅ <b>Правда</b>",
    "ЛОЖЬ": "❌ <b>Ложь / Фейк</b>",
    "ФЕЙК": "❌ <b>Ложь / Фейк</b>",
    "ЧАСТИЧНО": "⚠️ <b>Частично правда</b>",
    "ЧАСТИЧНО ПРАВДА": "⚠️ <b>Частично правда</b>",
    "НЕТОЧНО": "⚠️ <b>Частично правда</b>",
    "НЕ ПОДТВЕРЖДЕНО": "❓ <b>Невозможно подтвердить</b>",
    "НЕИЗВЕСТНО": "❓ <b>Невозможно подтвердить</b>",
}


def get_models() -> list[str]:
    raw = os.getenv("GEMINI_MODELS", "").strip()
    if not raw:
        return list(DEFAULT_MODELS)
    models = [m.strip() for m in raw.split(",") if m.strip()]
    return models or list(DEFAULT_MODELS)


def _build_prompt(claim: str, has_image: bool) -> str:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    image_note = (
        " К сообщению приложено изображение/скриншот — прочитай текст на нём и проверь утверждение на изображении."
        if has_image
        else ""
    )
    claim_block = f"Утверждение: {claim}" if claim else "Утверждение находится на приложенном изображении."

    return (
        f"Ты — краткий и точный фактчекер для Telegram-группы. Сегодняшняя дата: {today}.{image_note}\n"
        "Проверь утверждение пользователя и ответь на том же языке, на котором оно написано "
        "(если непонятно — на русском).\n\n"
        "Правила:\n"
        "- Отвечай максимально коротко: 1–3 простых предложения, без воды и вступлений.\n"
        "- Не используй Markdown (никаких **, *, #, `).\n"
        "- Если факт свежий или спорный и точных данных нет — выбери НЕ ПОДТВЕРЖДЕНО.\n"
        "- Если это шутка, очевидный мем или субъективное мнение — кратко укажи это.\n\n"
        "Ответь СТРОГО в двух строках:\n"
        "ВЕРДИКТ: [одно из: ПРАВДА | ЛОЖЬ | ЧАСТИЧНО | НЕ ПОДТВЕРЖДЕНО]\n"
        "ПОЯСНЕНИЕ: [короткое объяснение 1–3 предложения]\n\n"
        f"{claim_block}"
    )


def _format_response(raw_text: str) -> str:
    lines = [line.strip() for line in raw_text.strip().splitlines() if line.strip()]
    verdict_header = None
    explanation_lines: list[str] = []

    for i, line in enumerate(lines):
        upper = line.upper()
        if upper.startswith("ВЕРДИКТ:") or upper.startswith("VERDICT:"):
            val = line.split(":", 1)[1].strip().upper().strip("[] .!✅❌⚠️❓")
            verdict_header = VERDICT_MAP.get(val)
            if not verdict_header:
                if "ЧАСТИЧ" in val or "НЕТОЧ" in val:
                    verdict_header = VERDICT_MAP["ЧАСТИЧНО"]
                elif "ПРАВДА" in val and "НЕ" not in val:
                    verdict_header = VERDICT_MAP["ПРАВДА"]
                elif "ЛОЖ" in val or "ФЕЙК" in val or "НЕПРАВДА" in val:
                    verdict_header = VERDICT_MAP["ЛОЖЬ"]
                else:
                    verdict_header = VERDICT_MAP["НЕ ПОДТВЕРЖДЕНО"]
        elif upper.startswith("ПОЯСНЕНИЕ:") or upper.startswith("EXPLANATION:"):
            first = line.split(":", 1)[1].strip()
            if first:
                explanation_lines.append(first)
            explanation_lines.extend(lines[i + 1 :])
            break

    if not explanation_lines:
        # Fallback if the model ignored the two-line format
        cleaned = raw_text.strip()
        if len(cleaned) > 1000:
            cleaned = cleaned[:997] + "..."
        if verdict_header:
            return f"{verdict_header}\n{html.escape(cleaned)}"
        return html.escape(cleaned)

    explanation = " ".join(explanation_lines).strip()
    if len(explanation) > 1000:
        explanation = explanation[:997] + "..."

    header = verdict_header or VERDICT_MAP["НЕ ПОДТВЕРЖДЕНО"]
    return f"{header}\n{html.escape(explanation)}"


async def _call_gemini(
    session: aiohttp.ClientSession,
    api_key: str,
    model: str,
    parts: list[dict],
    use_search: bool,
    temperature: float = 0.2,
    max_output_tokens: int = 350,
    response_mime_type: str | None = None,
) -> tuple[str | None, int | None, str]:
    url = f"{GEMINI_BASE_URL}/{model}:generateContent"
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": api_key,
    }
    gen_config: dict = {
        "temperature": temperature,
        "maxOutputTokens": max_output_tokens,
    }
    if response_mime_type:
        gen_config["responseMimeType"] = response_mime_type
    payload: dict = {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": gen_config,
    }
    if use_search:
        payload["tools"] = [{"google_search": {}}]

    try:
        async with session.post(
            url,
            headers=headers,
            json=payload,
            timeout=aiohttp.ClientTimeout(total=20),
        ) as resp:
            if resp.status == 200:
                data = await resp.json()
                candidates = data.get("candidates") or []
                if not candidates:
                    return None, 200, "empty candidates"
                res_parts = candidates[0].get("content", {}).get("parts") or []
                text = "".join(p.get("text", "") for p in res_parts).strip()
                if text:
                    return text, 200, ""
                return None, 200, "empty text"
            err = (await resp.text())[:300]
            return None, resp.status, err
    except Exception as exc:
        return None, None, str(exc)


async def check_fact(
    claim: str,
    api_key: str,
    image_bytes: bytes | None = None,
    image_mime: str = "image/jpeg",
    models: Iterable[str] | None = None,
) -> str:
    """Checks a claim via Gemini and returns an HTML-formatted short Telegram reply."""
    parts: list[dict] = [{"text": _build_prompt(claim.strip(), has_image=bool(image_bytes))}]
    if image_bytes:
        parts.append(
            {
                "inline_data": {
                    "mime_type": image_mime,
                    "data": base64.b64encode(image_bytes).decode("ascii"),
                }
            }
        )

    global _search_disabled_runtime

    model_list = list(models) if models is not None else get_models()
    search_mode = os.getenv("GEMINI_USE_SEARCH", "auto").strip().lower()
    want_search = (search_mode in ("1", "true", "on", "yes")) or (
        search_mode == "auto" and not _search_disabled_runtime
    )

    last_error = ""
    saw_rate_limit = False

    async with aiohttp.ClientSession() as session:
        for model in model_list:
            if want_search:
                text, status, err = await _call_gemini(
                    session, api_key, model, parts, use_search=True
                )
                if text:
                    logger.info("Fact-checked with %s (search=on)", model)
                    return _format_response(text)

                logger.warning("Gemini %s (search=on) failed [%s]: %s", model, status, err)
                last_error = f"{model}: {status or 'err'} {err}"

                if status == 401 or status is None:
                    break
                if status == 404:
                    continue
                if status not in (400, 403, 429):
                    continue
                if status == 429:
                    saw_rate_limit = True

                # Retry without Google Search grounding (free tier often returns 429/403 for it)
                text2, status2, err2 = await _call_gemini(
                    session, api_key, model, parts, use_search=False
                )
                if text2:
                    if search_mode == "auto":
                        _search_disabled_runtime = True
                        logger.info("Disabled Google Search grounding automatically (free tier).")
                    logger.info("Fact-checked with %s (search=off)", model)
                    return _format_response(text2)

                logger.warning("Gemini %s (search=off) failed [%s]: %s", model, status2, err2)
                last_error = f"{model}: {status2 or 'err'} {err2}"
                if status2 == 429:
                    saw_rate_limit = True
                if status2 == 401 or status2 is None:
                    break
            else:
                text, status, err = await _call_gemini(
                    session, api_key, model, parts, use_search=False
                )
                if text:
                    logger.info("Fact-checked with %s (search=off)", model)
                    return _format_response(text)

                logger.warning("Gemini %s (search=off) failed [%s]: %s", model, status, err)
                last_error = f"{model}: {status or 'err'} {err}"
                if status == 429:
                    saw_rate_limit = True
                if status == 401 or status is None:
                    break

    logger.error("All Gemini models failed. Last error: %s", last_error)
    if saw_rate_limit:
        return (
            "⏳ <b>Превышен лимит запросов к нейросети.</b>\n"
            "Попробуйте через минуту или проверьте квоту в Google AI Studio."
        )
    return (
        "❓ <b>Не удалось проверить сейчас.</b>\n"
        "Нейросеть временно не ответила. Попробуйте через пару секунд."
    )


def _build_joke_prompt(source_text: str, author_name: str | None, has_image: bool) -> str:
    author_line = (
        f"Автор сообщения: {author_name}. Можешь коротко обратиться по имени (по желанию), "
        "но НЕ обыгрывай смысл ника и НЕ шути про имя/эмодзи — шути именно про само сообщение."
        if author_name
        else ""
    )
    image_line = " На сообщении есть картинка — обыграй её тоже." if has_image else ""
    body = f"Сообщение: {source_text}" if source_text else "Обыграй приложенную картинку."

    return (
        f"Ты — друг в групповом чате с максимально тупым, абсурдным и дерзким чувством юмора "
        f"(щитпост, постирония, дурацкий чёрный юмор, как в коротких мемах).{image_line}\n"
        "Напиши ОДНУ максимально простую, абсурдную и смешную реакцию/шутку на сообщение ниже. "
        "Язык — как в сообщении (по умолчанию русский).\n"
        f"{author_line}\n\n"
        "Стиль:\n"
        "- Очень коротко: 1–2 рубленых предложения, максимум 20–25 слов.\n"
        "- Пиши как живой человек в чате: разговорно, туповато, с внезапным нелепым поворотом или дерзким панчлайном.\n"
        "- ЗАПРЕЩЕНЫ душные умные слова, длинные метафоры (про космос, вселенную, здравый смысл и т.п.), "
        "канцелярит и заходы вроде «Ну да, ...», «Видимо, ...», «Вот шутка:».\n"
        "- Без Markdown (никаких **, *, #, `).\n\n"
        "Границы:\n"
        "- Строго без реальной травли, тяжёлых оскорблений, разжигания ненависти, дискриминации, "
        "насилия, самоповреждения, реальных трагедий и 18+.\n\n"
        f"{body}"
    )


async def make_joke(
    source_text: str,
    api_key: str,
    author_name: str | None = None,
    image_bytes: bytes | None = None,
    image_mime: str = "image/jpeg",
    models: Iterable[str] | None = None,
) -> str:
    """Generates a short sarcastic / light-dark-humor joke from a message."""
    parts: list[dict] = [
        {"text": _build_joke_prompt(source_text.strip(), author_name, has_image=bool(image_bytes))}
    ]
    if image_bytes:
        parts.append(
            {
                "inline_data": {
                    "mime_type": image_mime,
                    "data": base64.b64encode(image_bytes).decode("ascii"),
                }
            }
        )

    model_list = list(models) if models is not None else get_models()
    last_error = ""
    saw_rate_limit = False

    async with aiohttp.ClientSession() as session:
        for model in model_list:
            text, status, err = await _call_gemini(
                session, api_key, model, parts, use_search=False, temperature=1.0
            )
            if text:
                logger.info("Joke generated with %s", model)
                cleaned = text.strip()
                if len(cleaned) > 1000:
                    cleaned = cleaned[:997] + "..."
                return f"🃏 {html.escape(cleaned)}"

            logger.warning("Gemini joke %s failed [%s]: %s", model, status, err)
            last_error = f"{model}: {status or 'err'} {err}"
            if status == 429:
                saw_rate_limit = True
            if status == 401 or status is None:
                break

    logger.error("All Gemini models failed for joke. Last error: %s", last_error)
    if saw_rate_limit:
        return (
            "⏳ <b>Превышен лимит запросов к нейросети.</b>\n"
            "Попробуйте через минуту."
        )
    return "🃏 Не получилось придумать шутку прямо сейчас — попробуйте ещё раз."
