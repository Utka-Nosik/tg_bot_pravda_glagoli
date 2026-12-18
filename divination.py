"""
Numerology, Zodiac, Chinese calendar, and 22 Major Arcana Tarot calculations,
plus Gemini-powered reading helpers and the HTML form for Telegram bots.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import logging
import random
import re
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Iterable

import aiohttp

from fact_checker import _call_gemini, get_models

logger = logging.getLogger(__name__)

# (start_month, start_day, end_month, end_day, emoji, name, element, quality, planet, traits)
ZODIAC_SIGNS = [
    (12, 22, 1, 19, "♑", "Козерог", "Земля", "Кардинальный", "Сатурн", "стойкость, амбиции, стратегия, скрытая глубина"),
    (1, 20, 2, 18, "♒", "Водолей", "Воздух", "Фиксированный", "Уран", "независимость, нестандартный ум, свобода, интуиция будущего"),
    (2, 19, 3, 20, "♓", "Рыбы", "Вода", "Мутабельный", "Нептун", "эмпатия, воображение, тонкое чутьё, творческая натура"),
    (3, 21, 4, 19, "♈", "Овен", "Огонь", "Кардинальный", "Марс", "смелость, импульс, лидерство, прямолинейность"),
    (4, 20, 5, 20, "♉", "Телец", "Земля", "Фиксированный", "Венера", "упорство, вкус к жизни, верность, практичность"),
    (5, 21, 6, 20, "♊", "Близнецы", "Воздух", "Мутабельный", "Меркурий", "живой ум, адаптивность, любопытство, харизма в общении"),
    (6, 21, 7, 22, "♋", "Рак", "Вода", "Кардинальный", "Луна", "преданность, сильная интуиция, забота, защита своих"),
    (7, 23, 8, 22, "♌", "Лев", "Огонь", "Фиксированный", "Солнце", "магнетизм, щедрость, гордость, яркая энергия"),
    (8, 23, 9, 22, "♍", "Дева", "Земля", "Мутабельный", "Меркурий", "внимательность к деталям, аналитика, надёжность, перфекционизм"),
    (9, 23, 10, 22, "♎", "Весы", "Воздух", "Кардинальный", "Венера", "дипломатия, чувство баланса, эстетика, обаяние"),
    (10, 23, 11, 21, "♏", "Скорпион", "Вода", "Фиксированный", "Плутон", "интенсивность, проницательность, сила воли, трансформация"),
    (11, 22, 12, 21, "♐", "Стрелец", "Огонь", "Мутабельный", "Юпитер", "оптимизм, тяга к приключениям, честность, масштаб мысли"),
]

CHINESE_ANIMALS = [
    ("🐀", "Крыса"),
    ("🐂", "Бык"),
    ("🐅", "Тигр"),
    ("🐇", "Кролик"),
    ("🐉", "Дракон"),
    ("🐍", "Змея"),
    ("🐎", "Лошадь"),
    ("🐐", "Коза"),
    ("🐒", "Обезьяна"),
    ("🐓", "Петух"),
    ("🐕", "Собака"),
    ("🐖", "Свинья"),
]

# Last digit of year -> Eastern element
CHINESE_ELEMENTS = {
    0: "Металл", 1: "Металл",
    2: "Вода", 3: "Вода",
    4: "Дерево", 5: "Дерево",
    6: "Огонь", 7: "Огонь",
    8: "Земля", 9: "Земля",
}

# Pythagorean letter mapping (Russian + Kazakh + Latin)
LETTER_VALUES: dict[str, int] = {}
for _idx, _ch in enumerate("АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯ"):
    LETTER_VALUES[_ch] = (_idx % 9) + 1
for _idx, _ch in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZ"):
    LETTER_VALUES[_ch] = (_idx % 9) + 1
LETTER_VALUES.update({
    "Ә": 1, "Ғ": 4, "Қ": 3, "Ң": 6, "Ө": 7, "Ұ": 3, "Ү": 3, "Һ": 5, "І": 1,
})

NUMEROLOGY_MEANINGS: dict[int, str] = {
    1: "Лидер, первопроходец, независимость и инициатива",
    2: "Дипломат, партнёрство, чуткость и гармония",
    3: "Творец, самовыражение, оптимизм и харизма",
    4: "Строитель, порядок, надёжность и упорный труд",
    5: "Искатель свободы, перемены, драйв и гибкость",
    6: "Хранитель, забота, ответственность и эстетика",
    7: "Мыслитель, поиск истины, интуиция и глубина",
    8: "Стратег, сила, амбиции и материальный успех",
    9: "Гуманист, мудрость, масштаб и завершение циклов",
    11: "Мастер-число: сильная интуиция, вдохновение и озарения",
    22: "Мастер-число: архитектор больших идей и реальных дел",
    33: "Мастер-число: наставник, сострадание и влияние на людей",
}

# 22 Major Arcana (Destiny Matrix: 1..22, where 22 corresponds to 0 The Fool)
MAJOR_ARCANA: dict[int, tuple[str, str, str, str]] = {
    1: ("I", "Маг", "сила воли, идеи, умение воплощать задуманное", "сомнения в себе или распыление сил"),
    2: ("II", "Верховная Жрица", "интуиция, тайные знания, дипломатия, наблюдательность", "скрытность и колебания"),
    3: ("III", "Императрица", "изобилие, творчество, забота, притягательность", "гиперопека и желание всё контролировать"),
    4: ("IV", "Император", "структура, власть, защита, чёткие границы", "упрямство и чрезмерная жёсткость"),
    5: ("V", "Иерофант", "мудрость, обучение, традиции, наставничество", "догматизм и поучения"),
    6: ("VI", "Влюблённые", "выбор сердцем, притяжение, гармония, красота", "нерешительность и поиск идеала"),
    7: ("VII", "Колесница", "прорыв, победа, движение, целеустремлённость", "спешка и желание всё продавить"),
    8: ("VIII", "Справедливость", "честность, баланс, ясность ума, причина и следствие", "крайний критицизм и обида на несправедливость"),
    9: ("IX", "Отшельник", "глубина, самодостаточность, мудрый поиск, фокус", "замкнутость и уход от людей"),
    10: ("X", "Колесо Фортуны", "удача, поток, внезапные повороты, цикличность", "зависимость от настроения и страх перемен"),
    11: ("XI", "Сила", "внутренняя мощь, выносливость, мягкое влияние, страсть", "перегорание и резкие вспышки"),
    12: ("XII", "Повешенный", "нестандартный взгляд, эмпатия, переосмысление", "жертвенность и зависание в паузах"),
    13: ("XIII", "Смерть (Трансформация)", "обновление, смелость закрывать старое, возрождение", "резкость и страх отпускать"),
    14: ("XIV", "Умеренность", "алхимия баланса, терпение, тонкий вкус, исцеление", "крайности и нетерпеливость"),
    15: ("XV", "Дьявол", "харизма, магнетизм, амбиции, видение людей насквозь", "соблазны, ревность и манипуляции"),
    16: ("XVI", "Башня", "мощное пробуждение, снос лишнего, честность с собой", "внезапные бури и упрямство перед переменами"),
    17: ("XVII", "Звезда", "вдохновение, талант, надежда, заметность", "неверие в себя и отрыв от земли"),
    18: ("XVIII", "Луна", "магия воображения, сильные сны, притягательная загадка", "тревожность и иллюзии"),
    19: ("XIX", "Солнце", "радость, успех, тепло, лидерство и масштаб", "выгорание и желание нравиться всем"),
    20: ("XX", "Суд", "зов призвания, ясновидение, обновление рода и связей", "застревание в прошлом и самокритика"),
    21: ("XXI", "Мир", "свобода, широкий кругозор, гармония, большие горизонты", "боязнь выйти за привычные рамки"),
    22: ("XXII", "Шут", "лёгкость, спонтанность, свежий старт, свобода духа", "безрассудство и бегство от ответственности"),
}

DATE_RE = re.compile(r"\b(\d{1,2})[./\-](\d{1,2})[./\-](\d{4})\b")
ISO_DATE_RE = re.compile(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b")


@dataclass
class DivinationProfile:
    name: str
    birth_date: date
    zodiac_emoji: str
    zodiac_name: str
    zodiac_element: str
    zodiac_quality: str
    zodiac_planet: str
    zodiac_traits: str
    chinese_emoji: str
    chinese_animal: str
    chinese_element: str
    life_path: int
    birthday_number: int
    name_number: int | None
    personal_year: int
    current_year: int
    arcana_personality: int  # by day of birth
    arcana_soul: int         # by birth month
    arcana_destiny: int      # by full birth date

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "birth_date": self.birth_date.isoformat(),
            "zodiac_emoji": self.zodiac_emoji,
            "zodiac_name": self.zodiac_name,
            "zodiac_element": self.zodiac_element,
            "zodiac_quality": self.zodiac_quality,
            "zodiac_planet": self.zodiac_planet,
            "zodiac_traits": self.zodiac_traits,
            "chinese_emoji": self.chinese_emoji,
            "chinese_animal": self.chinese_animal,
            "chinese_element": self.chinese_element,
            "life_path": self.life_path,
            "birthday_number": self.birthday_number,
            "name_number": self.name_number,
            "personal_year": self.personal_year,
            "current_year": self.current_year,
            "arcana_personality": self.arcana_personality,
            "arcana_soul": self.arcana_soul,
            "arcana_destiny": self.arcana_destiny,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "DivinationProfile":
        copy = dict(data)
        copy["birth_date"] = date.fromisoformat(copy["birth_date"])
        return cls(**copy)


def _sum_digits(n: int) -> int:
    return sum(int(ch) for ch in str(abs(n)) if ch.isdigit())


def reduce_numerology(n: int, masters: tuple[int, ...] = (11, 22, 33)) -> int:
    val = abs(n)
    while val > 9 and val not in masters:
        val = _sum_digits(val)
    return val


def reduce_arcana(n: int) -> int:
    val = abs(n)
    while val > 22:
        val = _sum_digits(val)
    return val if val >= 1 else 22


def get_zodiac(day: int, month: int) -> tuple[str, str, str, str, str, str]:
    for sm, sd, em, ed, emoji, name, element, quality, planet, traits in ZODIAC_SIGNS:
        if sm == 12 and em == 1:
            if (month == 12 and day >= sd) or (month == 1 and day <= ed):
                return emoji, name, element, quality, planet, traits
        elif (month == sm and day >= sd) or (month == em and day <= ed):
            return emoji, name, element, quality, planet, traits
    return "♑", "Козерог", "Земля", "Кардинальный", "Сатурн", ""


def get_chinese_sign(year: int) -> tuple[str, str, str]:
    emoji, animal = CHINESE_ANIMALS[(year - 4) % 12]
    element = CHINESE_ELEMENTS[year % 10]
    return emoji, animal, element


def calc_name_number(name: str) -> int | None:
    total = sum(LETTER_VALUES[ch] for ch in name.upper() if ch in LETTER_VALUES)
    if total == 0:
        return None
    return reduce_numerology(total)


def parse_birth_date(raw: str) -> date | None:
    text = (raw or "").strip()
    m = DATE_RE.search(text)
    if m:
        day, month, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
    else:
        m2 = ISO_DATE_RE.search(text)
        if not m2:
            return None
        year, month, day = int(m2.group(1)), int(m2.group(2)), int(m2.group(3))

    today = datetime.now(timezone.utc).date()
    if year < 1900 or year > today.year:
        return None
    try:
        parsed = date(year, month, day)
    except ValueError:
        return None
    if parsed > today:
        return None
    return parsed


def parse_name_and_date(raw: str) -> tuple[str | None, date | None]:
    """Extracts (name, birth_date) from text like 'Алина 15.04.2003' or '15.04.2003, Алина'."""
    parsed_date = parse_birth_date(raw)
    if not parsed_date:
        return None, None
    cleaned = DATE_RE.sub(" ", raw)
    cleaned = ISO_DATE_RE.sub(" ", cleaned)
    cleaned = re.sub(r"[,;:\-–—]+", " ", cleaned).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    if len(cleaned) > 60:
        cleaned = cleaned[:60].strip()
    return (cleaned if cleaned else None), parsed_date


def calculate_profile(name: str, birth_date: date, today: date | None = None) -> DivinationProfile:
    now_date = today or datetime.now(timezone.utc).date()
    d, m, y = birth_date.day, birth_date.month, birth_date.year

    z_emoji, z_name, z_el, z_qual, z_planet, z_traits = get_zodiac(d, m)
    c_emoji, c_animal, c_el = get_chinese_sign(y)

    all_digits_sum = _sum_digits(d) + _sum_digits(m) + _sum_digits(y)
    life_path = reduce_numerology(all_digits_sum)
    birthday_number = reduce_numerology(d, masters=(11, 22))
    name_number = calc_name_number(name)

    personal_year = reduce_numerology(
        _sum_digits(d) + _sum_digits(m) + _sum_digits(now_date.year),
        masters=(11, 22),
    )

    arcana_personality = reduce_arcana(d)
    arcana_soul = reduce_arcana(m)
    arcana_destiny = reduce_arcana(all_digits_sum)

    return DivinationProfile(
        name=name.strip()[:60],
        birth_date=birth_date,
        zodiac_emoji=z_emoji,
        zodiac_name=z_name,
        zodiac_element=z_el,
        zodiac_quality=z_qual,
        zodiac_planet=z_planet,
        zodiac_traits=z_traits,
        chinese_emoji=c_emoji,
        chinese_animal=c_animal,
        chinese_element=c_el,
        life_path=life_path,
        birthday_number=birthday_number,
        name_number=name_number,
        personal_year=personal_year,
        current_year=now_date.year,
        arcana_personality=arcana_personality,
        arcana_soul=arcana_soul,
        arcana_destiny=arcana_destiny,
    )


def format_arcana(num: int) -> str:
    roman, title, _, _ = MAJOR_ARCANA[num]
    return f"{roman} — {title} ({num})"


def format_profile_header(p: DivinationProfile) -> str:
    bdate = p.birth_date.strftime("%d.%m.%Y")
    name_num_line = f"\n• Число имени: <b>{p.name_number}</b>" if p.name_number is not None else ""
    return (
        f"🔮 <b>Карта судьбы: {html.escape(p.name)}</b> ({bdate})\n\n"
        f"{p.zodiac_emoji} <b>Знак:</b> {p.zodiac_name} ({p.zodiac_element}, управитель — {p.zodiac_planet})\n"
        f"{p.chinese_emoji} <b>Восточный год:</b> {p.chinese_animal} ({p.chinese_element})\n\n"
        f"🔢 <b>Нумерология:</b>\n"
        f"• Число жизненного пути: <b>{p.life_path}</b>\n"
        f"• Число дня рождения: <b>{p.birthday_number}</b>{name_num_line}\n"
        f"• Персональный год ({p.current_year}): <b>{p.personal_year}</b>\n\n"
        f"🃏 <b>Старшие Арканы Таро:</b>\n"
        f"• Аркан личности: <b>{format_arcana(p.arcana_personality)}</b>\n"
        f"• Аркан души: <b>{format_arcana(p.arcana_soul)}</b>\n"
        f"• Аркан судьбы: <b>{format_arcana(p.arcana_destiny)}</b>"
    )


def _profile_context_for_prompt(p: DivinationProfile) -> str:
    ap = MAJOR_ARCANA[p.arcana_personality]
    as_ = MAJOR_ARCANA[p.arcana_soul]
    ad = MAJOR_ARCANA[p.arcana_destiny]
    name_part = (
        f"Число имени: {p.name_number} ({NUMEROLOGY_MEANINGS.get(p.name_number, '')}).\n"
        if p.name_number is not None
        else ""
    )
    return (
        f"Имя: {p.name}\n"
        f"Дата рождения: {p.birth_date.strftime('%d.%m.%Y')}\n"
        f"Знак зодиака: {p.zodiac_name} (стихия: {p.zodiac_element}, крест: {p.zodiac_quality}, "
        f"планета: {p.zodiac_planet}; черты: {p.zodiac_traits}).\n"
        f"Восточный календарь: {p.chinese_animal}, стихия {p.chinese_element}.\n"
        f"Число жизненного пути: {p.life_path} ({NUMEROLOGY_MEANINGS.get(p.life_path, '')}).\n"
        f"Число дня рождения: {p.birthday_number} ({NUMEROLOGY_MEANINGS.get(p.birthday_number, '')}).\n"
        f"{name_part}"
        f"Персональный год ({p.current_year}): {p.personal_year} ({NUMEROLOGY_MEANINGS.get(p.personal_year, '')}).\n"
        f"Аркан личности: {ap[0]} {ap[1]} — плюс: {ap[2]}; тень: {ap[3]}.\n"
        f"Аркан души: {as_[0]} {as_[1]} — плюс: {as_[2]}; тень: {as_[3]}.\n"
        f"Аркан судьбы: {ad[0]} {ad[1]} — плюс: {ad[2]}; тень: {ad[3]}."
    )


async def _generate_text(
    prompt: str,
    api_key: str,
    temperature: float = 0.85,
    models: Iterable[str] | None = None,
) -> tuple[str | None, bool]:
    """Returns (text_or_none, saw_rate_limit)."""
    parts = [{"text": prompt}]
    model_list = list(models) if models is not None else get_models()
    saw_rate_limit = False

    async with aiohttp.ClientSession() as session:
        for model in model_list:
            text, status, err = await _call_gemini(
                session,
                api_key,
                model,
                parts,
                use_search=False,
                temperature=temperature,
                max_output_tokens=700,
            )
            if text:
                logger.info("Divination generated with %s", model)
                return text.strip(), False
            logger.warning("Gemini divination %s failed [%s]: %s", model, status, err)
            if status == 429:
                saw_rate_limit = True
            if status == 401 or status is None:
                break
    return None, saw_rate_limit


WITCH_PERSONA = (
    "Твой образ: властная, холодная, слегка высокомерная и остроумная ведьма, "
    "которая видит людей насквозь. Говори уверенно, свысока, отрывисто и без сюсюканья — "
    "никакой жизнерадостности, восторга, ласковых слов, восклицательных знаков подряд и эмодзи в тексте. "
    "Обращайся спокойно и резко, с театральным превосходством, но без реальных злых оскорблений, травли и мата."
)


async def analyze_divination_profile(profile: DivinationProfile, api_key: str) -> str:
    """Returns HTML-formatted Telegram message with exact calculations + Gemini character reading."""
    header = format_profile_header(profile)
    ctx = _profile_context_for_prompt(profile)
    prompt = (
        f"{WITCH_PERSONA}\n"
        "Перед тобой ТОЧНО рассчитанные данные смертного:\n"
        f"{ctx}\n\n"
        "Дай короткий, проницательный и чуть язвительный разбор характера на русском языке (на «ты», по имени). "
        "Соедини знак зодиака, арканы и числа — не перечисляй их списком заново.\n\n"
        "Правила:\n"
        "- Ровно 3–4 коротких, ёмких предложения: главная черта, скрытая слабость, как ведёт себя с людьми и в чём удача этого года.\n"
        "- Без приветствий, без воды и без клише «всё в твоих руках».\n"
        "- Без Markdown (никаких **, *, #, `).\n"
        "- Без пугалок, травли, медицинских или юридических советов."
    )
    text, saw_429 = await _generate_text(prompt, api_key, temperature=0.8)
    if text:
        if len(text) > 1500:
            text = text[:1497] + "..."
        return f"{header}\n\n🕯 <b>Суть твоя:</b>\n{html.escape(text)}"

    if saw_429:
        fallback = "⏳ Сейчас превышен лимит запросов к нейросети — числа и арканы рассчитаны выше, а подробный разбор попробуй через минуту."
    else:
        fallback = "Нейросеть сейчас не ответила, но твои числа и арканы уже рассчитаны выше."
    return f"{header}\n\n{fallback}"


def _draw_spread(topic: str) -> tuple[list[tuple[str, int]], str, str]:
    """Draws 3 distinct Major Arcana cards. Returns (cards, html_block, prompt_block)."""
    labels_map = {
        "compatibility": ("Притяжение", "Преграда", "Итог"),
        "future": ("Сейчас", "Поворот", "Итог"),
    }
    labels = labels_map.get(topic, ("Сейчас", "Поворот", "Итог"))
    nums = random.sample(range(1, 23), 3)
    cards = list(zip(labels, nums))
    html_lines = ["🃏 <b>Расклад (3 карты):</b>"]
    ctx_lines = ["Расклад Таро (3 карты):"]
    for label, num in cards:
        roman, title, plus, shadow = MAJOR_ARCANA[num]
        html_lines.append(f"• {label}: <b>{roman} — {title}</b>")
        ctx_lines.append(f"- {label}: {roman} {title} (свет: {plus}; тень: {shadow})")
    return cards, "\n".join(html_lines), "\n".join(ctx_lines)


async def answer_divination_question(
    profile: DivinationProfile,
    question: str,
    api_key: str,
) -> str:
    """Draws a 3-card Major Arcana spread and gives a direct, concise prediction."""
    _, spread_html, spread_ctx = _draw_spread("future")
    today_str = datetime.now(timezone.utc).strftime("%d.%m.%Y")
    ctx = _profile_context_for_prompt(profile)

    prompt = (
        f"{WITCH_PERSONA} Сегодня: {today_str}.\n"
        f"Данные:\n{ctx}\n\n"
        f"{spread_ctx}\n\n"
        f"Вопрос: {question.strip()}\n\n"
        "Сделай короткий, прямой и безапелляционный расклад на языке вопроса (по умолчанию русский). "
        "Опирайся на 3 выпавшие карты, знак зодиака, арканы и числа.\n\n"
        "Формат (СТРОГО коротко, без Markdown — никаких **, *, #, `):\n"
        "1. Три короткие строки по картам (по 1 короткому предложению, без воды).\n"
        "2. Пустая строка и строка «Итог: ...» — прямой, конкретный ответ/вердикт на вопрос (1–2 предложения).\n\n"
        "Запрещено:\n"
        "- Приветствия («Привет!», «Дорогая группа!»), пафосные заходы («Звёзды шепчут...»).\n"
        "- Отмазки вроде «всё в твоих руках», «карты лишь показывают направление», «решаешь ты сам» — гадай прямо!\n"
        "- Пугающие предсказания (смерть, болезни, катастрофы) и медицинские/финансовые советы."
    )

    header = f"🔮 <b>Расклад для {html.escape(profile.name)}</b>\n\n{spread_html}"
    text, saw_429 = await _generate_text(prompt, api_key, temperature=0.8)
    if text:
        if len(text) > 1200:
            text = text[:1197] + "..."
        return f"{header}\n\n{html.escape(text)}"

    if saw_429:
        return f"{header}\n\n⏳ Превышен лимит запросов к нейросети — задай вопрос снова через минуту."
    return f"{header}\n\nНейросеть временно не ответила — попробуй отправить вопрос ещё раз."


# ---- Interactive multi-turn AI Oracle (for group & private Q&A) ----

async def _generate_json(
    prompt: str,
    api_key: str,
    temperature: float = 0.3,
    models: Iterable[str] | None = None,
) -> tuple[dict | None, bool]:
    parts = [{"text": prompt}]
    model_list = list(models) if models is not None else get_models()
    saw_rate_limit = False

    async with aiohttp.ClientSession() as session:
        for model in model_list:
            text, status, err = await _call_gemini(
                session,
                api_key,
                model,
                parts,
                use_search=False,
                temperature=temperature,
                max_output_tokens=450,
                response_mime_type="application/json",
            )
            if text:
                cleaned = text.strip()
                cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
                cleaned = re.sub(r"\s*```$", "", cleaned)
                try:
                    parsed = json.loads(cleaned)
                    if isinstance(parsed, dict):
                        logger.info("Oracle JSON generated with %s", model)
                        return parsed, False
                except json.JSONDecodeError as exc:
                    logger.warning("Oracle JSON decode failed on %s: %s", model, exc)
                    continue
            else:
                logger.warning("Gemini oracle JSON %s failed [%s]: %s", model, status, err)
                if status == 429:
                    saw_rate_limit = True
                if status == 401 or status is None:
                    break
    return None, saw_rate_limit


BRIGHT_ARCANA = {1, 3, 6, 7, 10, 11, 14, 17, 19, 21}
TOUGH_ARCANA = {9, 12, 13, 16, 18}

LIFE_PATH_HARMONY: dict[int, tuple[set[int], set[int]]] = {
    # number: (best_matches, good_matches)
    1: ({1, 3, 5, 9}, {2, 6, 8, 11}),
    2: ({2, 4, 6, 8, 11}, {1, 3, 9, 22}),
    3: ({1, 3, 5, 6, 9}, {2, 7, 8, 33}),
    4: ({2, 4, 6, 8, 22}, {7, 11}),
    5: ({1, 3, 5, 7, 9}, {6, 8, 11}),
    6: ({2, 3, 4, 6, 9, 33}, {1, 5, 8, 11}),
    7: ({3, 5, 7, 9, 11}, {2, 4, 22}),
    8: ({2, 4, 6, 8, 22}, {1, 3, 5}),
    9: ({1, 3, 5, 6, 7, 9, 33}, {2, 11}),
    11: ({2, 6, 7, 9, 11, 22}, {1, 4, 5, 33}),
    22: ({2, 4, 8, 11, 22, 33}, {6, 7}),
    33: ({3, 6, 9, 22, 33}, {2, 11}),
}


def calculate_pair_compatibility(
    p1: DivinationProfile,
    p2: DivinationProfile,
    outcome_card: int | None = None,
) -> tuple[int, int, int, str]:
    """
    Returns (percent, pair_num, pair_arc, verdict_label) calculated from
    elements, Chinese trines, Life Path numbers, Destiny Arcana, and outcome card.
    """
    pair_num = reduce_numerology(p1.life_path + p2.life_path, masters=(11, 22))
    pair_arc = reduce_arcana(p1.arcana_destiny + p2.arcana_destiny)

    score = 18  # base

    # 1. Zodiac elements (6..26)
    e1, e2 = p1.zodiac_element, p2.zodiac_element
    pair_e = {e1, e2}
    if e1 == e2:
        score += 21
    elif pair_e in ({"Огонь", "Воздух"}, {"Земля", "Вода"}):
        score += 26
    elif pair_e in ({"Огонь", "Вода"}, {"Земля", "Воздух"}):
        score += 6
    else:
        score += 13

    # 2. Chinese zodiac trines & clashes (2..14)
    diff = abs(p1.birth_date.year - p2.birth_date.year) % 12
    if diff in (0, 4, 8):
        score += 14
    elif diff == 6:
        score += 2
    else:
        score += 8

    # 3. Numerology Life Path (3..18)
    best, good = LIFE_PATH_HARMONY.get(p1.life_path, (set(), set()))
    if p2.life_path in best:
        score += 18
    elif p2.life_path in good:
        score += 11
    else:
        score += 3

    # 4. Pair Arcana (4..15)
    if pair_arc in BRIGHT_ARCANA:
        score += 15
    elif pair_arc in TOUGH_ARCANA:
        score += 4
    else:
        score += 10

    # 5. Outcome Tarot card (-6..+9)
    if outcome_card is not None:
        if outcome_card in BRIGHT_ARCANA:
            score += 9
        elif outcome_card in TOUGH_ARCANA:
            score -= 6
        else:
            score += 3

    # 6. Fine deterministic offset (-4..+6) so pairs don't cluster on identical multiples of 5
    d1, m1 = p1.birth_date.day, p1.birth_date.month
    d2, m2 = p2.birth_date.day, p2.birth_date.month
    offset = ((d1 + d2) * 7 + (m1 + m2) * 13 + abs(d1 - d2) * 3 + p1.arcana_personality + p2.arcana_personality) % 11 - 4
    score += offset

    percent = max(14, min(97, score))
    if percent >= 75:
        verdict = "ДА — сильный союз, будут вместе"
    elif percent >= 56:
        verdict = "СКОРЕЕ ДА — хороший шанс, если не будут упрямиться"
    elif percent >= 40:
        verdict = "СЛОЖНО (50/50) — притяжение есть, но будут искры и качели"
    else:
        verdict = "НЕТ — союз слабый, вместе вряд ли останутся"
    return percent, pair_num, pair_arc, verdict


def _build_people_math_blocks(
    raw_people: list[dict],
    outcome_card: int | None = None,
    is_compatibility: bool = False,
) -> tuple[str, str, int | None, str | None]:
    """
    Takes extracted people dicts from Gemini:
      [{"name": "...", "birth_date": "DD.MM.YYYY" | null, "birth_year": int | null, "zodiac": str | null}]
    Returns (html_header_block, plain_prompt_context_block, compat_percent, compat_verdict).
    """
    profiles: list[DivinationProfile] = []
    partial_years: list[int] = []
    partial_names: list[str] = []
    html_lines: list[str] = []
    ctx_lines: list[str] = []
    today = datetime.now(timezone.utc).date()

    for item in raw_people[:4]:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()[:60]
        raw_bdate = str(item.get("birth_date") or "").strip()
        bdate = parse_birth_date(raw_bdate) if raw_bdate else None

        if bdate:
            prof = calculate_profile(name or "Участник", bdate, today=today)
            profiles.append(prof)
            html_lines.append(
                f"{prof.zodiac_emoji} <b>{html.escape(prof.name)}</b> ({bdate.strftime('%d.%m.%Y')}): "
                f"{prof.zodiac_name} ({prof.zodiac_element}), {prof.chinese_emoji} {prof.chinese_animal}, "
                f"ЧЖП <b>{prof.life_path}</b>, арканы: <b>{MAJOR_ARCANA[prof.arcana_personality][0]} "
                f"{MAJOR_ARCANA[prof.arcana_personality][1]}</b> / "
                f"<b>{MAJOR_ARCANA[prof.arcana_destiny][0]} {MAJOR_ARCANA[prof.arcana_destiny][1]}</b>"
            )
            ctx_lines.append(_profile_context_for_prompt(prof))
        elif name:
            partial_names.append(name)
            extras_html: list[str] = []
            extras_ctx: list[str] = []
            raw_year = item.get("birth_year")
            try:
                yr = int(raw_year) if raw_year is not None else None
            except (TypeError, ValueError):
                yr = None
            if yr and 1900 <= yr <= today.year:
                partial_years.append(yr)
                ce, ca, cel = get_chinese_sign(yr)
                extras_html.append(f"{yr} г., {ce} {ca} ({cel})")
                extras_ctx.append(f"год рождения {yr} ({ca}, стихия {cel})")
            zod = str(item.get("zodiac") or "").strip()
            if zod:
                extras_html.append(html.escape(zod))
                extras_ctx.append(f"знак зодиака {zod}")
            if extras_html:
                html_lines.append(f"• <b>{html.escape(name)}</b>: {', '.join(extras_html)}")
                ctx_lines.append(f"Имя: {name}; {', '.join(extras_ctx)}.")

    compat_pct: int | None = None
    compat_verdict: str | None = None

    # Pair compatibility math when exactly 2 full profiles exist
    if len(profiles) == 2:
        p1, p2 = profiles
        compat_pct, pair_num, pair_arc, compat_verdict = calculate_pair_compatibility(
            p1, p2, outcome_card=outcome_card
        )
        pr_rom, pr_title, pr_plus, pr_shadow = MAJOR_ARCANA[pair_arc]
        same_or_pair = (
            f"стихия {p1.zodiac_element}"
            if p1.zodiac_element == p2.zodiac_element
            else f"{p1.zodiac_element} + {p2.zodiac_element}"
        )
        html_lines.append(
            f"💞 <b>Совместимость:</b> <b>{compat_pct}%</b> — {same_or_pair}, число союза <b>{pair_num}</b>, "
            f"аркан пары: <b>{pr_rom} — {pr_title} ({pair_arc})</b>"
        )
        ctx_lines.append(
            f"СОВМЕСТИМОСТЬ ПАРЫ ({p1.name} и {p2.name}): ТОЧНЫЙ ПРОЦЕНТ {compat_pct}% ({compat_verdict}); "
            f"стихии {same_or_pair}; число союза {pair_num} ({NUMEROLOGY_MEANINGS.get(pair_num, '')}); "
            f"аркан пары {pr_rom} {pr_title} (свет: {pr_plus}; тень: {pr_shadow})."
        )
    elif is_compatibility and (len(profiles) + len(partial_names)) >= 2:
        # Fallback deterministic compatibility when full dates aren't known
        seed_str = "|".join(sorted([p.name.lower() for p in profiles] + [n.lower() for n in partial_names]))
        seed_val = int(hashlib.sha256(seed_str.encode("utf-8")).hexdigest()[:8], 16)
        base = 24 + (seed_val % 63)  # 24..86
        if outcome_card in BRIGHT_ARCANA:
            base += 8
        elif outcome_card in TOUGH_ARCANA:
            base -= 7
        compat_pct = max(16, min(95, base))
        if compat_pct >= 72:
            compat_verdict = "ДА — сильное притяжение, будут вместе"
        elif compat_pct >= 54:
            compat_verdict = "СКОРЕЕ ДА — хороший шанс"
        elif compat_pct >= 38:
            compat_verdict = "СЛОЖНО (50/50) — много искр и сомнений"
        else:
            compat_verdict = "НЕТ — вместе вряд ли останутся"
        html_lines.append(f"💞 <b>Совместимость:</b> <b>{compat_pct}%</b>")
        ctx_lines.append(f"СОВМЕСТИМОСТЬ ПАРЫ: ТОЧНЫЙ ПРОЦЕНТ {compat_pct}% ({compat_verdict}).")

    return "\n".join(html_lines), "\n\n".join(ctx_lines), compat_pct, compat_verdict


def _format_dialog_history(history: list[tuple[str, str]]) -> str:
    if not history:
        return "(пока нет дополнительных ответов)"
    return "\n".join(f"- {speaker}: {msg}" for speaker, msg in history)


async def oracle_step(
    original_question: str,
    subject_author: str | None,
    dialog_history: list[tuple[str, str]],
    turn: int,
    max_turns: int,
    api_key: str,
    existing_people: list[dict] | None = None,
) -> tuple[str, str, list[dict]]:
    """
    Runs one step of the interactive AI oracle.
    Returns (status, html_message, people_list):
      - status == "ask": send html_message and wait for reply
      - status == "answer": send final html_message and close session
      - status == "error": send error html_message and keep or close session
    """
    today_str = datetime.now(timezone.utc).strftime("%d.%m.%Y")
    author_note = f"Автор исходного сообщения: {subject_author}." if subject_author else ""
    hist_text = _format_dialog_history(dialog_history)
    known_json = json.dumps(existing_people or [], ensure_ascii=False)
    must_answer = turn >= max_turns

    decide_prompt = (
        f"{WITCH_PERSONA} Сегодня: {today_str}.\n"
        f"Исходный вопрос: {original_question}\n"
        f"{author_note}\n"
        f"Уже известные данные о людях: {known_json}\n"
        f"Ход диалога (шаг {turn} из {max_turns}):\n{hist_text}\n\n"
        "Твоя задача: решить, достаточно ли данных для точного расклада, или нужно вытянуть недостающие детали.\n"
        "Какие данные обычно нужны:\n"
        "- Вопрос про будущее/завтра/событие («что будет завтра?»): имя и дата рождения человека (если не хочет давать дату — хватит хотя бы года/знака или коротко, что за планы/сфера волнует).\n"
        "- Вопрос про характер («что за я человек?»): имя, дата рождения (можно также спросить 1 короткий уточняющий вопрос, если даты нет).\n"
        "- Вопрос про совместимость («этот и этот будут вместе?»): кто именно (имена ОБОИХ людей) и их даты рождения (или хотя бы год/знак), а также кто они сейчас (друзья, пара, симпатия — если не понятно).\n\n"
        "Правила:\n"
        "- Если ключевых данных (имени или даты рождения нужного человека / обоих людей) ещё НЕТ и человек не сказал «не знаю/не скажу», верни action=\"ask\".\n"
        "- Задавай за раз 1 короткий, холодный и чуть высокомерный вопрос (в духе «Имя и дату рождения. Не трать моё время.» — без «приветик», «пожалуйста», сюсюканья и без Markdown).\n"
        "- Если данных достаточно ИЛИ человек уже сказал, что не знает дату/год, верни action=\"answer\".\n"
        f"{'- ОБЯЗАТЕЛЬНО верни action=\"answer\", потому что лимит уточняющих вопросов исчерпан!' if must_answer else ''}\n"
        "- В поле people собери ВСЕХ упомянутых людей с уже известными данными (сохраняй и дополняй ранее известные). "
        "Дату приводи к формату DD.MM.YYYY, если указана полная дата; иначе null.\n\n"
        "Верни СТРОГО JSON-объект такого вида:\n"
        '{\n'
        '  "action": "ask" или "answer",\n'
        '  "topic": "future" | "personality" | "compatibility" | "general",\n'
        '  "question_to_user": "короткий вопрос для чата (если action=ask, иначе пустая строка)",\n'
        '  "people": [{"name": "Имя", "birth_date": "DD.MM.YYYY или null", "birth_year": 2003 или null, "zodiac": "знак или null"}]\n'
        '}'
    )

    decision, saw_429 = await _generate_json(decide_prompt, api_key, temperature=0.25)
    if decision is None:
        if saw_429:
            return "error", "⏳ <b>Превышен лимит запросов к нейросети.</b>\nПопробуйте через минуту.", existing_people or []
        return "error", "🔮 Нейросеть временно не ответила. Попробуй ещё раз.", existing_people or []

    people = decision.get("people")
    if not isinstance(people, list):
        people = existing_people or []

    action = str(decision.get("action", "answer")).strip().lower()
    topic = str(decision.get("topic", "general")).strip().lower()
    q_to_user = str(decision.get("question_to_user", "")).strip()

    if action == "ask" and not must_answer and q_to_user:
        return (
            "ask",
            f"🔮 {html.escape(q_to_user)}\n<i>(Ответь reply на это сообщение • /cancel — отмена)</i>",
            people,
        )

    # Personality reading: use ONLY exact zodiac, numerology, and birth Arcana (no random 3-card spread)
    if topic == "personality":
        today_date = datetime.now(timezone.utc).date()
        full_profiles: list[DivinationProfile] = []
        for item in people[:4]:
            if not isinstance(item, dict):
                continue
            raw_bdate = str(item.get("birth_date") or "").strip()
            bdate = parse_birth_date(raw_bdate) if raw_bdate else None
            if bdate:
                nm = str(item.get("name") or "").strip()[:60] or subject_author or "Участник"
                full_profiles.append(calculate_profile(nm, bdate, today=today_date))

        if len(full_profiles) == 1:
            prof = full_profiles[0]
            header_block = format_profile_header(prof).replace("🔮 <b>Карта судьбы:", "🕯 <b>Характеристика:", 1)
            math_ctx = _profile_context_for_prompt(prof)
        else:
            html_header, math_ctx, _, _ = _build_people_math_blocks(people, outcome_card=None, is_compatibility=False)
            header_block = f"🕯 <b>Характеристика</b>\n\n{html_header}" if html_header else "🕯 <b>Характеристика</b>"

        math_section = f"ТОЧНЫЕ РАСЧЁТЫ (используй их, НЕ пересчитывай и НЕ путай ЧЖП с номером Аркана судьбы):\n{math_ctx}\n\n" if math_ctx else ""
        pers_prompt = (
            f"{WITCH_PERSONA}\n"
            f"Исходный вопрос: {original_question}\n"
            f"{author_note}\n"
            f"Уточнения:\n{hist_text}\n\n"
            f"{math_section}"
            "Дай КОРОТКУЮ, холодную и точную характеристику человека на языке вопроса (по умолчанию русский), "
            "опираясь ТОЛЬКО на его знак зодиака, восточный год, числа нумерологии и его личные арканы рождения. "
            "НЕ выдумывай и НЕ тяни случайные карты Таро.\n\n"
            "Формат (СТРОГО коротко, всего до 60–80 слов, без Markdown — никаких **, *, #, `):\n"
            "- 3–4 сжатых предложения: главный характер и сильная сторона, скрытая слабость/тень, как ведёт себя с людьми.\n"
            "- Пустая строка и «Итог: ...» (1–2 предложения) — чёткий вердикт без лести.\n\n"
            "Запрещено:\n"
            "- Приветствия, вступления, озвучивание сегодняшней даты, упоминание «расклада».\n"
            "- Отмазки вроде «всё в твоих руках» и клише.\n"
            "- Пугалки, травля, реальные злые оскорбления, медицинские/финансовые советы."
        )
        answer_text, saw_429_final = await _generate_text(pers_prompt, api_key, temperature=0.8)
        if not answer_text:
            if saw_429_final:
                return "error", "⏳ <b>Превышен лимит запросов к нейросети.</b>\nПопробуйте через минуту.", people
            return "error", "🕯 Не удалось составить характеристику сейчас — попробуй ещё раз.", people
        if len(answer_text) > 1200:
            answer_text = answer_text[:1197] + "..."
        return "answer", f"{header_block}\n\n{html.escape(answer_text)}", people

    # Ready to answer: draw 3-card spread FIRST so outcome card factors into compatibility math
    cards, spread_html, spread_ctx = _draw_spread(topic)
    outcome_card = cards[2][1]
    html_header, math_ctx, compat_pct, compat_verdict = _build_people_math_blocks(
        people,
        outcome_card=outcome_card,
        is_compatibility=(topic == "compatibility"),
    )

    if topic == "compatibility" and compat_pct is not None:
        verdict_hint = (
            f"В «Итог:» ОБЯЗАТЕЛЬНО опирайся на рассчитанный процент {compat_pct}% ({compat_verdict}). "
            "НЕ выдумывай другой процент и пиши его цифрами (например, 78%, а не словами). "
            "Если процент высокий — признай это высокомерно и свысока («как ни странно, вы сработаетесь»), "
            "НЕ занижай и НЕ говори «нет» всем подряд."
        )
    elif topic == "future":
        verdict_hint = (
            "В «Итог:» дай прямой, конкретный прогноз — выйдет / не выйдет, удача / задержка. "
            "Если 3-я карта (Итог) светлая — признай успех высокомерно («тебе повезёт, не зазнавайся»), "
            "не превращай хорошие карты в негатив."
        )
    else:
        verdict_hint = "В «Итог:» дай прямой, конкретный вердикт/ответ на вопрос (1–2 предложения)."

    math_section = f"ТОЧНЫЕ РАСЧЁТЫ (используй их, НЕ пересчитывай и НЕ выводи списком заново):\n{math_ctx}\n\n" if math_ctx else ""

    final_prompt = (
        f"{WITCH_PERSONA} Сегодня: {today_str}.\n"
        f"Исходный вопрос: {original_question}\n"
        f"{author_note}\n"
        f"Уточнения:\n{hist_text}\n\n"
        f"{math_section}"
        f"{spread_ctx}\n\n"
        "Сделай КОРОТКИЙ, холодный и безапелляционный расклад на языке вопроса (по умолчанию русский). "
        "Опирайся на 3 карты, знаки, числа и арканы.\n\n"
        "Формат (СТРОГО коротко, всего до 60–80 слов, без Markdown — никаких **, *, #, `):\n"
        "- По одной короткой строке (1 сжатое предложение) на каждую из 3 карт, привязывая к вопросу. Начинай сразу с расклада, без вступительного абзаца и БЕЗ озвучивания сегодняшней даты.\n"
        f"- Пустая строка и «Итог: ...» (1–2 предложения). {verdict_hint}\n\n"
        "Запрещено:\n"
        "- Приветствия, фразы «слушай внимательно», «твоё любопытство утомительно», «сегодня 18 декабря...», пафос («Звёзды шепчут...»).\n"
        "- Отмазки вроде «всё в твоих руках», «карты показывают направление, а решают люди», «главное верить в себя» — гадай уверенно и по делу!\n"
        "- Проценты писать словами (пиши только цифрами, например 74%).\n"
        "- Пугающие предсказания (смерть, болезни, катастрофы), травля, опасные медицинские/финансовые советы."
    )

    answer_text, saw_429_final = await _generate_text(final_prompt, api_key, temperature=0.8)
    if not answer_text:
        if saw_429_final:
            return "error", "⏳ <b>Превышен лимит запросов к нейросети.</b>\nПопробуйте через минуту.", people
        return "error", "🔮 Не удалось сложить расклад сейчас — попробуй ещё раз.", people

    if len(answer_text) > 1200:
        answer_text = answer_text[:1197] + "..."

    title_map = {
        "future": "🔮 <b>Расклад на будущее</b>",
        "personality": "🔮 <b>Расклад на человека</b>",
        "compatibility": "🔮 <b>Расклад на совместимость</b>",
    }
    top = title_map.get(topic, "🔮 <b>Расклад Таро</b>")
    if html_header:
        full_msg = f"{top}\n\n{html_header}\n\n{spread_html}\n\n{html.escape(answer_text)}"
    else:
        full_msg = f"{top}\n\n{spread_html}\n\n{html.escape(answer_text)}"

    return "answer", full_msg, people


# ---- Signed tokens for the web form ----

def create_form_token(
    chat_id: int,
    user_id: int,
    thread_id: int | None,
    secret: str,
    ttl_seconds: int = 1800,
) -> str:
    payload = {
        "c": chat_id,
        "u": user_id,
        "t": thread_id,
        "e": int(time.time()) + ttl_seconds,
    }
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    sig = hmac.new(secret.encode("utf-8"), b64.encode("ascii"), hashlib.sha256).hexdigest()[:24]
    return f"{b64}.{sig}"


def verify_form_token(token: str, secret: str) -> dict | None:
    try:
        b64, sig = token.strip().split(".", 1)
    except ValueError:
        return None
    expected = hmac.new(secret.encode("utf-8"), b64.encode("ascii"), hashlib.sha256).hexdigest()[:24]
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        pad = "=" * (-len(b64) % 4)
        data = json.loads(base64.urlsafe_b64decode(b64 + pad).decode("utf-8"))
        if int(data.get("e", 0)) < int(time.time()):
            return None
        return {
            "chat_id": int(data["c"]),
            "user_id": int(data["u"]),
            "thread_id": int(data["t"]) if data.get("t") is not None else None,
        }
    except Exception:
        return None


DIVINATION_HTML = """<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Гадание — Анкета</title>
  <script src="https://telegram.org/js/telegram-web-app.js"></script>
  <style>
    :root {
      --bg1: #0d0b1a;
      --bg2: #1c1338;
      --card: rgba(28, 20, 56, 0.88);
      --border: rgba(212, 175, 55, 0.35);
      --gold: #f0c96a;
      --gold2: #c9963b;
      --text: #f4f1ff;
      --muted: #b5a9d6;
      --err: #ff7b8a;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      min-height: 100vh;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      color: var(--text);
      background:
        radial-gradient(circle at 20% 15%, rgba(138, 79, 255, 0.25), transparent 45%),
        radial-gradient(circle at 80% 85%, rgba(240, 201, 106, 0.16), transparent 45%),
        linear-gradient(160deg, var(--bg1), var(--bg2));
      display: flex;
      align-items: center;
      justify-content: center;
      padding: 20px;
    }
    .card {
      width: 100%;
      max-width: 400px;
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 20px;
      padding: 28px 24px;
      box-shadow: 0 20px 50px rgba(0, 0, 0, 0.55);
      backdrop-filter: blur(10px);
    }
    .icon {
      font-size: 42px;
      text-align: center;
      margin-bottom: 6px;
    }
    h1 {
      margin: 0 0 6px;
      font-size: 22px;
      text-align: center;
      color: var(--gold);
      letter-spacing: 0.4px;
    }
    p.sub {
      margin: 0 0 22px;
      font-size: 13.5px;
      text-align: center;
      color: var(--muted);
      line-height: 1.45;
    }
    label {
      display: block;
      font-size: 13px;
      color: var(--gold);
      margin-bottom: 6px;
      font-weight: 600;
    }
    input {
      width: 100%;
      padding: 13px 14px;
      border-radius: 12px;
      border: 1px solid rgba(255, 255, 255, 0.16);
      background: rgba(10, 8, 22, 0.72);
      color: var(--text);
      font-size: 16px;
      outline: none;
      margin-bottom: 16px;
      transition: border-color 0.2s, box-shadow 0.2s;
    }
    input:focus {
      border-color: var(--gold);
      box-shadow: 0 0 0 3px rgba(240, 201, 106, 0.18);
    }
    button {
      width: 100%;
      padding: 14px;
      border: none;
      border-radius: 12px;
      background: linear-gradient(135deg, var(--gold), var(--gold2));
      color: #161026;
      font-size: 16px;
      font-weight: 700;
      cursor: pointer;
      margin-top: 4px;
      transition: transform 0.1s, opacity 0.2s;
    }
    button:active { transform: scale(0.985); }
    button:disabled { opacity: 0.6; cursor: not-allowed; }
    .msg {
      margin-top: 14px;
      font-size: 14px;
      text-align: center;
      line-height: 1.45;
      min-height: 20px;
    }
    .msg.err { color: var(--err); }
    .msg.ok { color: #9cf5b8; }
  </style>
</head>
<body>
  <div class="card">
    <div class="icon">🔮</div>
    <h1>Карта судьбы</h1>
    <p class="sub">Введи имя и дату рождения — бот рассчитает знак зодиака, нумерологию, арканы Таро и разберёт твой характер.</p>
    <form id="form">
      <label for="name">Имя</label>
      <input id="name" name="name" type="text" placeholder="Например: Алина" maxlength="60" autocomplete="given-name" required />

      <label for="bdate">Дата рождения (ДД.ММ.ГГГГ)</label>
      <input id="bdate" name="bdate" type="text" inputmode="numeric" placeholder="15.04.2003" maxlength="10" required />

      <button id="btn" type="submit">✨ Рассчитать аркан</button>
      <div id="msg" class="msg"></div>
    </form>
  </div>
  <script>
    if (window.Telegram && Telegram.WebApp) {
      try { Telegram.WebApp.ready(); Telegram.WebApp.expand(); } catch (e) {}
    }
    const params = new URLSearchParams(window.location.search);
    const token = params.get("t") || "";
    const form = document.getElementById("form");
    const bdate = document.getElementById("bdate");
    const btn = document.getElementById("btn");
    const msg = document.getElementById("msg");

    bdate.addEventListener("input", () => {
      let digits = bdate.value.replace(/\\D/g, "").slice(0, 8);
      if (digits.length > 4) bdate.value = digits.slice(0,2) + "." + digits.slice(2,4) + "." + digits.slice(4);
      else if (digits.length > 2) bdate.value = digits.slice(0,2) + "." + digits.slice(2);
      else bdate.value = digits;
    });

    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      msg.className = "msg";
      msg.textContent = "";
      const name = document.getElementById("name").value.trim();
      const birth_date = bdate.value.trim();
      if (!name || birth_date.length < 8) {
        msg.className = "msg err";
        msg.textContent = "Заполни имя и дату рождения в формате ДД.ММ.ГГГГ.";
        return;
      }
      if (!token) {
        msg.className = "msg err";
        msg.textContent = "Ссылка устарела. Напиши «гадание» в чате ещё раз.";
        return;
      }
      btn.disabled = true;
      btn.textContent = "🔮 Раскладываю арканы...";
      try {
        const resp = await fetch("/api/gadanie", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ token, name, birth_date }),
        });
        const data = await resp.json();
        if (resp.ok && data.ok) {
          msg.className = "msg ok";
          msg.textContent = "✨ Готово! Разбор отправлен в чат — вернись туда и задай свой вопрос.";
          btn.textContent = "✅ Отправлено в чат";
          setTimeout(() => {
            if (window.Telegram && Telegram.WebApp && Telegram.WebApp.close) {
              try { Telegram.WebApp.close(); } catch (e) {}
            }
          }, 900);
        } else {
          msg.className = "msg err";
          msg.textContent = data.error || "Ошибка. Попробуй ещё раз.";
          btn.disabled = false;
          btn.textContent = "✨ Рассчитать аркан";
        }
      } catch (err) {
        msg.className = "msg err";
        msg.textContent = "Не удалось связаться с сервером. Попробуй ещё раз.";
        btn.disabled = false;
        btn.textContent = "✨ Рассчитать аркан";
      }
    });
  </script>
</body>
</html>
"""
