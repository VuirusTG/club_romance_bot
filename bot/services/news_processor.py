"""Smart News Filter, Summarizer, and Translator for Official Romance Club Updates.

Eliminates noisy merch/fan-art promos and prevents ugly raw-text duplication or
mid-word truncation in user/admin notifications.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

import aiohttp

from bot.config import get_settings

logger = logging.getLogger(__name__)

# English -> Russian official story titles for App Store release notes
EN_TO_RU_STORIES: dict[str, str] = {
    "Song of the Crimson Nile": "Песнь о Красном Ниле",
    "The Thunderstorms Saga": "Сага о грозах",
    "Shakespeare's Code": "Шифр Шекспира",
    "Where Love Burns Eternal": "Там, где любовь горит вечно",
    "Heaven's Secret 3": "Секрет Небес 3",
    "Heaven's Secret: Requiem": "Секрет Небес: Реквием",
    "Heaven's Secret 2": "Секрет Небес 2",
    "Averris: The Riftborn": "Аверрис: Дитя Разлома",
    "The Sins That Cry for Vengeance": "Грехи, просящие возмездия",
    "Waterlily": "Водяная Лилия",
    "Shadows of Saintfour 2": "Тени Сентфора 2",
    "Sunborn": "Рождённая Солнцем",
    "Shadowborn": "Рождённый Тенью",
    "Of Red and Waveless Sea": "О красном и безмолвном море",
    "Te Amo — Vol. 3": "Te Amo. Том 3",
    "Te Amo — Vol. 2": "Te Amo. Том 2: Хрустальная мечта",
    "Maiden of Blackwater": "Дева Чёрных вод",
    "Code Blue": "Код синий",
    "Advent No. 3": "Пришествие Номер Три",
    "The Parallel Universes Bureau Vol. 2": "Бюро параллельных миров. Том 2",
    "And the Haze Will Take Us": "И поглотит нас морок",
    "Kali — Flame of Samsara": "Кали: Пламя Сансары",
    "W: Time Catcher": "W: Ловчая времени",
    "Chasing You 2": "Я охочусь на тебя 2",
    "Soulless": "Бездушная",
    "Garden of Eden": "Эдемов сад",
    "Astrea's Broken Heart": "Разбитое сердце Астреи",
    "7 Brothers": "7 братьев",
    "The Missing": "Пропавшая",
}

NOISE_PATTERNS = (
    r"акрилов\w+\s+фигур",
    r"коллекци\w+\s+фигур",
    r"выбирать\s+подарки\s+для\s+близких",
    r"мерч",
    r"в\s+нашем\s+магазине",
    r"оформить\s+заказ",
    r"промокод",
    r"творческ\w+\s+проект",
    r"видео,\s+над\s+созданием\s+которого",
    r"команда\s+игроков",
    r"конкурс\s+репост",
    r"розыгрыш",
    r"итоги\s+конкурса",
    r"пора\s+обсудить\s+заключительные\s+серии",
    r"пришла\s+пора\s+обсудить",
)

GAME_NEWS_PATTERNS = (
    r"алмазн\w+\s+лихорадк",
    r"ден[ья]\s+чаепит",
    r"ден[ья]\s+шопинг",
    r"недел\w+\s+фортун",
    r"колес\w+\s+фортун",
    r"обновлен",
    r"тех(?:\.|ническ\w+)\s+обновлен",
    r"верси\w+\s+1\.\d+",
    r"\b1\.\d+\.\d+\b",
    r"новые\s+серии",
    r"выход\w*\s+новых\s+серий",
    r"расписани",
    r"график\w*\s+выход",
    r"финал\w*\s+(?:истории|новеллы)",
    r"нов\w+\s+истори",
    r"профилакти",
    r"исправлен\w+\s+ошиб",
    r"app\s*store",
    r"google\s*play",
    r"steam",
)


def is_relevant_game_news(raw_text: str, source_name: str = "") -> bool:
    """Filters out merch/fan-video promos while preserving real game updates and events."""
    if "app store" in source_name.lower():
        return True
    low = (raw_text or "").lower()
    if len(low.strip()) < 35:
        return False

    has_game_signal = any(re.search(pat, low) for pat in GAME_NEWS_PATTERNS)
    is_noise = any(re.search(pat, low) for pat in NOISE_PATTERNS)

    if is_noise and not has_game_signal:
        return False
    # Reject merch/fan-work posts even if they mention a story name
    if is_noise and not re.search(r"алмазн|лихорадк|чаепит|шопинг|фортун|верси|1\.\d+\.\d+|обновлен\w*\s+игр|новые\s+серии|расписани", low):
        return False
    return has_game_signal


def translate_app_store_notes(notes: str) -> str:
    """Translates standard App Store release notes header and known story titles to Russian."""
    if not notes:
        return ""
    out = notes.replace(
        "This update brings new episodes for:",
        "Вышли новые серии в историях:",
    )
    for en_name, ru_name in sorted(EN_TO_RU_STORIES.items(), key=lambda kv: len(kv[0]), reverse=True):
        out = out.replace(en_name, ru_name)
    return out.strip()


def _strip_leading_emojis_and_hashtags(text: str) -> str:
    """Cleans hashtags, promo tails, and leading emoji clutter from social posts."""
    lines = []
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        # Skip pure hashtag lines
        if re.fullmatch(r"(?:#[\wа-яА-ЯёЁ]+\s*)+", line):
            continue
        # Remove inline hashtags at end
        line = re.sub(r"(?:\s+#[\wа-яА-ЯёЁ]+)+$", "", line).strip()
        # Strip leading non-alphanumeric emoji/symbol cluster
        line = re.sub(r"^[^\wа-яА-ЯёЁ«\"(]+", "", line).strip()
        if line:
            lines.append(line)
    return " ".join(lines).strip()


def _truncate_at_sentence(text: str, max_len: int = 280) -> str:
    """Truncates text cleanly on sentence or word boundary without cutting mid-word."""
    clean = " ".join((text or "").split())
    if len(clean) <= max_len:
        return clean

    sentences = re.split(r"(?<=[.!?])\s+", clean)
    picked: list[str] = []
    total = 0
    for s in sentences:
        add_len = len(s) + (1 if picked else 0)
        if total + add_len <= max_len:
            picked.append(s)
            total += add_len
        else:
            break
    if picked:
        return " ".join(picked)

    # Fallback: trim cleanly on word boundary
    cut = clean[: max_len - 1].rsplit(" ", 1)[0].rstrip(",;:- ")
    return f"{cut}..." if cut else clean[: max_len - 1] + "…"


def _extract_quoted_story(text: str) -> str | None:
    m = re.search(r'[«"]([^»"]{3,60})[»"]', text)
    return m.group(1).strip() if m else None


def summarize_news_deterministic(raw_text: str, source_name: str = "", game_version: str | None = None) -> tuple[str, str]:
    """Produces a clean, non-repetitive (title, body) pair from raw official news text."""
    clean = _strip_leading_emojis_and_hashtags(raw_text)
    low = clean.lower()
    story_name = _extract_quoted_story(clean)

    # Determine clear category headline
    if "app store" in source_name.lower():
        title = f"📱 Обновление {game_version} в App Store" if game_version else "📱 Новое обновление игры в App Store"
        return title, _truncate_at_sentence(raw_text, max_len=500)

    if re.search(r"алмазн\w+\s+лихорадк", low):
        title = "💎 Стартует Алмазная Лихорадка!"
    elif re.search(r"ден[ья]\s+чаепит", low):
        title = "☕ Объявлен День Чаепития!"
    elif re.search(r"ден[ья]\s+шопинг", low):
        title = "🛍 Объявлен День Шопинга!"
    elif re.search(r"недел\w+\s+фортун|колес\w+\s+фортун", low):
        title = "🍀 Событие «Неделя Фортуны»"
    elif re.search(r"тех(?:\.|ническ\w+)\s+обновлен", low):
        title = f"🛠 Техническое обновление {game_version}" if game_version else "🛠 Техническое обновление игры"
    elif re.search(r"расписани|график\w*\s+выход", low):
        title = "📅 График выхода новых серий"
    elif re.search(r"финал", low) and story_name:
        title = f"🎭 Финал истории «{story_name}»"
    elif re.search(r"нов\w+\s+истори", low) and story_name:
        title = f"🆕 Анонс новой истории «{story_name}»"
    elif game_version:
        title = f"🚀 Вышло обновление {game_version}"
    else:
        first_sent = re.split(r"(?<=[.!?])\s+", clean)[0]
        title = _truncate_at_sentence(first_sent, max_len=85)

    # Build concise body avoiding hype intros and never duplicating title
    sentences = re.split(r"(?<=[.!?])\s+", clean)
    informative: list[str] = []
    fluff_starts = (
        "отличные новости для тех",
        "дорогие игроки",
        "друзья!",
        "привет, друзья",
        "сегодня хотим поделиться",
    )
    for sent in sentences:
        s_clean = sent.strip()
        if not s_clean:
            continue
        if s_clean.lower().startswith(fluff_starts) and len(sentences) > 1:
            continue
        if s_clean.lower() == title.lower().lstrip("💎☕🛍🍀🛠📅🎭🆕🚀📱 "):
            continue
        informative.append(s_clean)

    body_source = " ".join(informative) if informative else clean
    body = _truncate_at_sentence(body_source, max_len=320)
    return title[:120], body


async def polish_news_item(
    raw_text: str,
    source_name: str = "",
    game_version: str | None = None,
) -> tuple[str, str]:
    """Rewrites raw official post into crisp Russian news (AI when available, deterministic fallback)."""
    fallback_title, fallback_body = summarize_news_deterministic(raw_text, source_name, game_version)

    # App Store notes are already cleanly structured & translated
    if "app store" in source_name.lower():
        return fallback_title, fallback_body

    settings = get_settings()
    if not ((settings.cloudflare_api_token and settings.cloudflare_account_id) or settings.openai_api_key):
        return fallback_title, fallback_body

    prompt = (
        "Ты редактор новостной ленты бота по игре «Клуб Романтики». "
        "Преврати сырой пост из официального канала в короткую, понятную новость без воды и повторов.\n"
        "Требования:\n"
        "1. Верни строго JSON: {\"title\": \"...\", \"body\": \"...\"}\n"
        "2. title: короткий информативный заголовок (4-8 слов, с 1 подходящим эмодзи в начале, БЕЗ многоточий).\n"
        "3. body: 1-2 законченных предложения с главной сутью (даты, версия, событие, истории), "
        "БЕЗ повторения заголовка и БЕЗ обрывов на полуслове (до 260 символов).\n\n"
        f"Исходный текст:\n{raw_text[:800]}"
    )

    try:
        content: str | None = None
        if settings.cloudflare_api_token and settings.cloudflare_account_id:
            model = settings.cloudflare_text_model or "@cf/meta/llama-3.1-8b-instruct"
            url = f"https://api.cloudflare.com/client/v4/accounts/{settings.cloudflare_account_id}/ai/run/{model}"
            headers = {
                "Authorization": f"Bearer {settings.cloudflare_api_token}",
                "Content-Type": "application/json",
            }
            payload: dict[str, Any] = {
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.3,
                "max_tokens": 300,
            }
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
                async with session.post(url, headers=headers, json=payload) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        res_obj = data.get("result", {})
                        content = res_obj.get("response") or (
                            res_obj["choices"][0].get("text") if res_obj.get("choices") else None
                        )
        elif settings.openai_api_key:
            base_url = (settings.openai_base_url or "https://api.openai.com/v1").rstrip("/")
            url = f"{base_url}/chat/completions"
            headers = {
                "Authorization": f"Bearer {settings.openai_api_key}",
                "Content-Type": "application/json",
            }
            payload = {
                "model": settings.openai_model or "gpt-4o-mini",
                "messages": [{"role": "user", "content": prompt}],
                "response_format": {"type": "json_object"},
                "temperature": 0.3,
            }
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
                async with session.post(url, headers=headers, json=payload) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        content = data["choices"][0]["message"]["content"]

        if content:
            match = re.search(r"\{.*\}", content, re.DOTALL)
            parsed = json.loads(match.group(0) if match else content)
            ai_title = str(parsed.get("title") or "").strip()
            ai_body = str(parsed.get("body") or "").strip()
            if ai_title and ai_body and len(ai_title) <= 120:
                return ai_title, _truncate_at_sentence(ai_body, max_len=350)
    except Exception as e:
        logger.debug("AI news polish fallback used: %s", e)

    return fallback_title, fallback_body
