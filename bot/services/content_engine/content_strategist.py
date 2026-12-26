"""AI Content Strategist & External Multi-Source Trend Collector.

Collects and synthesizes real external signals from Romance Club communities
and media — NEVER from the bot's own guides/updates DB (which has a separate
database topic generator):
1. Public Telegram Channels (official + fan spoiler/news/discussion feeds via t.me/s)
2. Public VK Communities (wall.get via service or user token, safely skipped on group token)
3. Google News RSS (media interviews, updates, community highlights; merch/ads filtered out)
4. Romance Club Fandom Wiki Live RecentChanges + intro extracts (trending stories & characters)
5. App Store Release Notes (external official release feed)

Provides multi-source clustering, freshness + engagement + consensus scoring,
recent-post deduplication, deterministic editorial angles, and optional LLM polish.
"""

from __future__ import annotations

import asyncio
import email.utils
import html as html_lib
import json
import logging
import re
import urllib.parse
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

import aiohttp
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from bot.config import get_settings
from bot.database.models import SocialPost, TrendSignal
from bot.services.content_engine.story_lore import (
    CANONICAL_STAT_PATHS,
    STORY_LORE_DATABASE as LORE_DATABASE,
)
from bot.services.content_sync import (
    _clean_tg_html_fragment,
    parse_app_store_lookup_json,
)
from bot.services.news_processor import (
    EN_TO_RU_STORIES,
    NOISE_PATTERNS,
    summarize_news_deterministic,
)

logger = logging.getLogger(__name__)

_ECOMMERCE_NOISE_PATTERNS = (
    *NOISE_PATTERNS,
    r"\bozon\b",
    r"\bwildberries\b",
    r"вайлдберриз",
    r"купить\s+на",
    r"по\s+низкой\s+цене",
    r"скидк[аи]\s+\d+%",
    r"артикул\s*[:#]?\s*\d+",
    r"\bwb\b",
)

_RU_STOPWORDS = {
    "это", "как", "что", "для", "при", "или", "если", "уже", "все", "всё",
    "про", "над", "под", "без", "между", "через", "после", "перед", "очень",
    "только", "можно", "нужно", "было", "будет", "есть", "нет", "кто", "где",
    "когда", "почему", "клуб", "романтики", "клуба", "история", "истории",
    "новелла", "новеллы", "серия", "серии", "новые", "новый", "новая", "новость",
    "новости", "игра", "игры", "игроков", "пост", "вконтакте", "telegram",
}

_FANDOM_IGNORED_PREFIXES = (
    "заглавная",
    "список",
    "категория:",
    "файл:",
    "шаблон:",
    "обсуждение",
    "участник:",
    "модуль:",
)

_DEFAULT_GOALS_CTA = {
    "reach": "Делитесь мнением в комментариях и пересылайте пост друзьям!",
    "saves": "Сохраняйте пост, чтобы не потерять важные детали к прохождению!",
    "comments": "А вы согласны с этим? Пишите своё мнение и теории в комментариях!",
    "subscriptions": "Подписывайтесь на канал и заглядывайте в нашего бота с гайдами!",
    "engagement": "Пишите, за кого болеете и какой выбор сделали бы вы!",
}


@dataclass
class TopicSignalCandidate:
    topic_id: str
    title: str
    main_point: str
    target_story: str
    content_type: str  # "news", "diamonds", "spoilers", "theories", "romance", "fandom", "interactive"
    strategic_goal: str  # "reach", "subscriptions", "comments", "saves", "engagement"
    freshness_score: float  # 0.0 - 1.0
    engagement_potential: str  # "high", "medium", "moderate"
    is_verified: bool
    sources: list[str] = field(default_factory=list)
    rationale: str = ""
    suggested_headline: str = ""
    facts: str = ""
    source_urls: list[str] = field(default_factory=list)
    engagement_label: str = ""
    suggested_cta: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "topic_id": self.topic_id,
            "title": self.title,
            "main_point": self.main_point,
            "target_story": self.target_story,
            "content_type": self.content_type,
            "strategic_goal": self.strategic_goal,
            "freshness_score": self.freshness_score,
            "engagement_potential": self.engagement_potential,
            "is_verified": self.is_verified,
            "sources": self.sources,
            "rationale": self.rationale,
            "suggested_headline": self.suggested_headline,
            "facts": self.facts,
            "source_urls": self.source_urls,
            "engagement_label": self.engagement_label,
            "suggested_cta": self.suggested_cta,
        }


def _to_naive_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(timezone.utc).replace(tzinfo=None)
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _parse_compact_count(raw: str | None) -> int:
    if not raw:
        return 0
    s = raw.strip().upper().replace(" ", "").replace(",", ".")
    mult = 1
    if s.endswith("K") or s.endswith("К"):
        mult = 1000
        s = s[:-1]
    elif s.endswith("M") or s.endswith("М"):
        mult = 1_000_000
        s = s[:-1]
    try:
        return int(float(s) * mult)
    except ValueError:
        return 0


def _is_external_noise(text: str) -> bool:
    low = (text or "").lower().strip()
    if len(low) < 25:
        return True
    return any(re.search(pat, low) for pat in _ECOMMERCE_NOISE_PATTERNS)


def _strip_fluff_and_hashtags(text: str) -> str:
    lines: list[str] = []
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if re.fullmatch(r"(?:[#@][\wа-яА-ЯёЁ_]+\s*)+", line):
            continue
        line = re.sub(r"(?:\s+#[\wа-яА-ЯёЁ_]+)+$", "", line).strip()
        line = re.sub(r"https?://\S+", "", line).strip()
        if line:
            lines.append(line)
    clean = " ".join(" ".join(lines).split())
    fluff_re = re.compile(
        r"^(?:дорогие\s+игроки[!.,\s]*|привет,\s*друзья[!.,\s]*|друзья[!.,\s]*|"
        r"отличные\s+новости[^.!?]*[.!?]\s*|хорошие\s+новости[^.!?]*[.!?]\s*)",
        re.IGNORECASE,
    )
    clean = fluff_re.sub("", clean).strip()
    return clean


def _tokenize_for_cluster(text: str) -> set[str]:
    words = re.findall(r"[а-яА-ЯёЁa-zA-Z0-9]{3,}", (text or "").lower())
    return {w[:6] if len(w) > 6 else w for w in words if w not in _RU_STOPWORDS}


def _extract_event_signature(text: str) -> str | None:
    low = (text or "").lower()
    if re.search(r"алмазн\w*\s+лихорадк", low):
        return "diamond_rush"
    if re.search(r"ден[ья]\s+чаепит", low):
        return "tea_party"
    if re.search(r"ден[ья]\s+шопинг", low):
        return "shopping_day"
    if re.search(r"(?:недел|колес)\w*\s+фортун", low):
        return "wheel_of_fortune"
    ver = re.search(r"\b(1\.\d+\.\d+)\b", low)
    if ver:
        return f"version_{ver.group(1)}"
    return None


def _clean_sentence_title(text: str, max_len: int = 72) -> str:
    clean = re.sub(r"^[^\wа-яА-ЯёЁ«\"(]+", "", (text or "")).strip()
    clean = " ".join(clean.split())
    if not clean:
        return "Актуальная тема сообщества"
    first_sent = re.split(r"(?<=[.!?])\s+", clean)[0].strip()
    candidate = first_sent if 12 <= len(first_sent) <= max_len else clean
    if len(candidate) > max_len:
        cut = candidate[: max_len - 1].rsplit(" ", 1)[0].rstrip(",;:-")
        candidate = cut if len(cut) >= 15 else candidate[: max_len - 1]
    # Strip trailing dangling prepositions/conjunctions left by truncated RSS titles
    candidate = re.sub(
        r"\s+(?:и|или|в|во|на|по|с|со|к|о|об|от|для|при|про|из|у|за|до|как|что)$",
        "",
        candidate.rstrip(",;:-"),
        flags=re.IGNORECASE,
    ).strip()
    return candidate or "Актуальная тема сообщества"


class ContentStrategist:
    """Discovers, clusters, scores, and polishes external social/community trend topics."""

    @classmethod
    def _known_story_titles(cls) -> list[str]:
        titles = set(LORE_DATABASE.keys()) | set(CANONICAL_STAT_PATHS.keys()) | set(EN_TO_RU_STORIES.values())
        return sorted(titles, key=len, reverse=True)

    @classmethod
    def _detect_story_from_text(cls, text: str) -> str:
        low = (text or "").lower()
        for story_title in cls._known_story_titles():
            if story_title.lower() in low:
                return story_title
        for story_title, lore in LORE_DATABASE.items():
            for fav in lore.key_favorites:
                if len(fav) >= 4 and fav.lower() in low:
                    return story_title
        return "Клуб Романтики"

    @classmethod
    async def _fetch_telegram_channel(
        cls,
        http_session: aiohttp.ClientSession,
        channel: str,
    ) -> list[TrendSignal]:
        ch = channel.strip().lstrip("@")
        if not ch:
            return []
        url = f"https://t.me/s/{ch}"
        out: list[TrendSignal] = []
        is_official = ch.lower() in {"official_romanceclub", "rc_official"}
        try:
            async with http_session.get(url) as resp:
                if resp.status != 200:
                    return []
                page_html = await resp.text(errors="ignore")
        except Exception as e:
            logger.debug("External Telegram fetch skipped (%s): %s", ch, e)
            return []

        wraps = re.findall(
            r'<div class="tgme_widget_message_wrap[^"]*".*?(?=<div class="tgme_widget_message_wrap|\Z)',
            page_html,
            re.DOTALL,
        )
        for wrap in wraps[-8:]:
            text_match = re.search(
                r'<div class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>',
                wrap,
                re.DOTALL,
            )
            if not text_match:
                continue
            clean_text = _clean_tg_html_fragment(text_match.group(1))
            if _is_external_noise(clean_text):
                continue

            post_match = re.search(r'data-post="([^"]+)"', wrap)
            post_ref = post_match.group(1) if post_match else ""
            source_url = f"https://t.me/{post_ref}" if post_ref else url

            dt_match = re.search(r'<time[^>]+datetime="([^"]+)"', wrap)
            observed_at = datetime.now(timezone.utc).replace(tzinfo=None)
            if dt_match:
                try:
                    observed_at = _to_naive_utc(datetime.fromisoformat(dt_match.group(1).replace("Z", "+00:00")))
                except ValueError:
                    pass

            views_match = re.search(r'tgme_widget_message_views">([^<]+)<', wrap)
            views = _parse_compact_count(views_match.group(1)) if views_match else 0
            metric = f"views: {views}" if views else "public tg post"

            stripped = _strip_fluff_and_hashtags(clean_text)
            title_cand, summary = summarize_news_deterministic(clean_text, f"Telegram @{ch}")
            if title_cand == "📢 Новости «Клуба Романтики»":
                title_cand = _clean_sentence_title(stripped)

            out.append(
                TrendSignal(
                    source_name=f"telegram_@{ch}",
                    source_url=source_url,
                    title=title_cand,
                    raw_content=(summary or stripped)[:600],
                    observed_at=observed_at,
                    story_keyword=cls._detect_story_from_text(clean_text),
                    engagement_metric=metric,
                    is_verified=is_official,
                )
            )
        return out[-4:]

    @classmethod
    async def _fetch_vk_communities(
        cls,
        http_session: aiohttp.ClientSession,
        domains: list[str],
        token: str,
    ) -> list[TrendSignal]:
        out: list[TrendSignal] = []
        for dom in domains:
            domain = dom.strip()
            if not domain:
                continue
            try:
                vk_params = {
                    "domain": domain,
                    "count": "5",
                    "filter": "owner",
                    "v": "5.199",
                    "access_token": token,
                }
                async with http_session.get("https://api.vk.com/method/wall.get", params=vk_params) as resp:
                    if resp.status != 200:
                        continue
                    vk_data = await resp.json(content_type=None)
                if "error" in vk_data:
                    err_code = vk_data["error"].get("error_code")
                    # Community tokens cannot call wall.get on external groups (Error 27)
                    if err_code in (5, 15, 27):
                        logger.debug("VK wall.get skipped (%s): error %s", domain, err_code)
                        break
                    continue

                is_official = domain.lower() == "romanceclubofficial"
                for item in vk_data.get("response", {}).get("items", []):
                    if item.get("marked_as_ads"):
                        continue
                    raw_text = str(item.get("text") or "").strip()
                    if _is_external_noise(raw_text):
                        continue
                    stripped = _strip_fluff_and_hashtags(raw_text)
                    likes = int((item.get("likes") or {}).get("count") or 0)
                    comments = int((item.get("comments") or {}).get("count") or 0)
                    views = int((item.get("views") or {}).get("count") or 0)
                    ts = item.get("date")
                    obs = (
                        datetime.fromtimestamp(int(ts), tz=timezone.utc).replace(tzinfo=None)
                        if ts
                        else datetime.now(timezone.utc).replace(tzinfo=None)
                    )
                    owner_id = item.get("owner_id")
                    post_id = item.get("id")
                    post_url = f"https://vk.com/wall{owner_id}_{post_id}" if owner_id and post_id else f"https://vk.com/{domain}"

                    title_cand, summary = summarize_news_deterministic(raw_text, f"VK {domain}")
                    if title_cand == "📢 Новости «Клуба Романтики»":
                        title_cand = _clean_sentence_title(stripped)

                    out.append(
                        TrendSignal(
                            source_name=f"vk_{domain}",
                            source_url=post_url,
                            title=title_cand,
                            raw_content=(summary or stripped)[:600],
                            observed_at=obs,
                            story_keyword=cls._detect_story_from_text(raw_text),
                            engagement_metric=f"views: {views}, likes: {likes}, comments: {comments}",
                            is_verified=is_official,
                        )
                    )
            except Exception as e:
                logger.debug("External VK fetch skipped (%s): %s", domain, e)
        return out

    @classmethod
    async def _fetch_google_news_rss(cls, http_session: aiohttp.ClientSession) -> list[TrendSignal]:
        query = urllib.parse.quote(
            '"Клуб Романтики" (обновление OR новелла OR спойлеры OR интервью OR фаворит OR прохождение OR финал) '
            '-купить -ozon -wildberries -брелок -фигурка -промокод when:30d'
        )
        url = f"https://news.google.com/rss/search?q={query}&hl=ru&gl=RU&ceid=RU:ru"
        out: list[TrendSignal] = []
        try:
            async with http_session.get(url) as resp:
                if resp.status != 200:
                    return []
                xml_txt = await resp.text(errors="ignore")
            root = ET.fromstring(xml_txt)
        except Exception as e:
            logger.debug("Google News RSS fetch skipped: %s", e)
            return []

        for item in root.findall(".//item")[:10]:
            raw_title = html_lib.unescape((item.findtext("title") or "").strip())
            if not raw_title or _is_external_noise(raw_title):
                continue
            link = (item.findtext("link") or "").strip()
            pub_raw = (item.findtext("pubDate") or "").strip()
            source_el = item.find("source")
            media_name = (source_el.text or "").strip() if source_el is not None else ""

            clean_title = re.sub(r"\s+-\s+[^-]+$", "", raw_title).strip() if " - " in raw_title else raw_title
            clean_title = re.sub(r"\s+\|\s+[^|]+$", "", clean_title).strip() if " | " in clean_title else clean_title
            if len(clean_title) < 18:
                continue
            obs = datetime.now(timezone.utc).replace(tzinfo=None)
            if pub_raw:
                try:
                    obs = _to_naive_utc(email.utils.parsedate_to_datetime(pub_raw))
                except (TypeError, ValueError):
                    pass

            src_tag = f"media:{media_name}" if media_name else "google_news"
            out.append(
                TrendSignal(
                    source_name=src_tag,
                    source_url=link or url,
                    title=_clean_sentence_title(clean_title, max_len=76),
                    raw_content=f"{clean_title}. Источник упоминания: {media_name or 'СМИ/сообщества'}.",
                    observed_at=obs,
                    story_keyword=cls._detect_story_from_text(clean_title),
                    engagement_metric="media/community mention",
                    is_verified="официальн" in media_name.lower(),
                )
            )
            if len(out) >= 5:
                break
        return out

    @classmethod
    async def _fetch_fandom_trends(cls, http_session: aiohttp.ClientSession) -> list[TrendSignal]:
        rc_url = (
            "https://romance-club.fandom.com/ru/api.php?"
            "action=query&list=recentchanges&rcnamespace=0&rclimit=25&rcprop=title|timestamp&format=json"
        )
        out: list[TrendSignal] = []
        try:
            async with http_session.get(rc_url) as resp:
                if resp.status != 200:
                    return []
                data = await resp.json(content_type=None)
        except Exception as e:
            logger.debug("Fandom recentchanges skipped: %s", e)
            return []

        counts: dict[str, int] = {}
        latest_ts: dict[str, datetime] = {}
        for rc in data.get("query", {}).get("recentchanges", []):
            title = str(rc.get("title") or "").strip()
            if not title or any(title.lower().startswith(p) for p in _FANDOM_IGNORED_PREFIXES):
                continue
            counts[title] = counts.get(title, 0) + 1
            raw_ts = str(rc.get("timestamp") or "")
            if raw_ts and title not in latest_ts:
                try:
                    latest_ts[title] = _to_naive_utc(datetime.fromisoformat(raw_ts.replace("Z", "+00:00")))
                except ValueError:
                    pass

        if not counts:
            return []

        top_titles = [t for t, _ in sorted(counts.items(), key=lambda kv: kv[1], reverse=True)[:4]]
        extracts: dict[str, str] = {}
        try:
            ext_url = (
                "https://romance-club.fandom.com/ru/api.php?"
                + urllib.parse.urlencode({
                    "action": "query",
                    "prop": "extracts",
                    "exintro": "1",
                    "explaintext": "1",
                    "exsentences": "2",
                    "titles": "|".join(top_titles),
                    "format": "json",
                })
            )
            async with http_session.get(ext_url) as ext_resp:
                if ext_resp.status == 200:
                    ext_data = await ext_resp.json(content_type=None)
                    for page in (ext_data.get("query", {}).get("pages") or {}).values():
                        ptitle = str(page.get("title") or "")
                        pextract = " ".join(str(page.get("extract") or "").split())
                        if ptitle and pextract:
                            extracts[ptitle] = pextract
        except Exception as e:
            logger.debug("Fandom extracts skipped: %s", e)

        for title in top_titles:
            snippet = extracts.get(title) or f"Страница «{title}» активно обновляется игроками в фандом-энциклопедии."
            detected = cls._detect_story_from_text(f"{title} {snippet}")
            if detected == "Клуб Романтики":
                story_hint = re.search(
                    r"(?:истори[ия]|новелл[еы]|сери[ия])\s+[«\"]([^»\"]{3,50})[»\"]",
                    snippet,
                    re.IGNORECASE,
                )
                if story_hint:
                    detected = story_hint.group(1)
            edits = counts[title]
            out.append(
                TrendSignal(
                    source_name="fandom_wiki",
                    source_url=f"https://romance-club.fandom.com/ru/wiki/{urllib.parse.quote(title.replace(' ', '_'))}",
                    title=f"В центре внимания фандома: {title}",
                    raw_content=snippet[:500],
                    observed_at=latest_ts.get(title, datetime.now(timezone.utc).replace(tzinfo=None)),
                    story_keyword=detected,
                    engagement_metric=f"edits: {edits}",
                    is_verified=False,
                )
            )
        return out

    @classmethod
    async def _fetch_app_store_signal(cls, http_session: aiohttp.ClientSession) -> list[TrendSignal]:
        url = "https://itunes.apple.com/lookup?id=1300588558&country=us"
        try:
            async with http_session.get(url) as resp:
                if resp.status != 200:
                    return []
                payload = await resp.json(content_type=None)
            item = parse_app_store_lookup_json(payload)
            if not item:
                return []
            return [
                TrendSignal(
                    source_name="app_store_official",
                    source_url=item.source_url,
                    title=item.title,
                    raw_content=item.body[:600],
                    observed_at=_to_naive_utc(item.created_at),
                    story_keyword=cls._detect_story_from_text(item.body),
                    engagement_metric=f"version: {item.game_version or 'latest'}",
                    is_verified=True,
                )
            ]
        except Exception as e:
            logger.debug("App Store signal skipped: %s", e)
            return []

    @classmethod
    async def collect_live_signals(cls, session: AsyncSession | None = None) -> list[TrendSignal]:
        """Concurrently gathers live trend signals exclusively from external communities & feeds."""
        settings = get_settings()
        tg_channels = [
            c.strip() for c in (settings.trend_telegram_channels or "").split(",") if c.strip()
        ] or ["official_romanceclub", "rc_official", "tgpkr", "sueta_rc", "lediclubromance"]
        vk_domains = [
            d.strip() for d in (settings.trend_vk_domains or "").split(",") if d.strip()
        ] or ["romanceclubofficial", "podslushanoklubromantiki"]
        vk_token = (settings.vk_service_token or settings.vk_access_token or "").strip()

        timeout = aiohttp.ClientTimeout(total=5)
        headers = {"User-Agent": "Mozilla/5.0 (compatible; ClubRomanceStrategist/2.0)"}

        async with aiohttp.ClientSession(timeout=timeout, headers=headers) as http_session:
            tasks: list[Any] = [cls._fetch_telegram_channel(http_session, ch) for ch in tg_channels]
            tasks.append(cls._fetch_google_news_rss(http_session))
            tasks.append(cls._fetch_fandom_trends(http_session))
            tasks.append(cls._fetch_app_store_signal(http_session))
            if vk_token:
                tasks.append(cls._fetch_vk_communities(http_session, vk_domains, vk_token))

            results = await asyncio.gather(*tasks, return_exceptions=True)

        signals: list[TrendSignal] = []
        for res in results:
            if isinstance(res, list):
                signals.extend(res)
            elif isinstance(res, Exception):
                logger.debug("External collector task warning: %s", res)
        return signals

    @classmethod
    def _classify_signal(cls, signal: TrendSignal) -> tuple[str, str]:
        low = f"{signal.title} {signal.raw_content}".lower()
        if re.search(r"алмазн\w+\s+лихорадк|лихорадк|чаепит|шопинг|фортун", low):
            return "diamonds", "saves"
        if re.search(r"спойлер|тизер|теори|нам[её]к|интервью|секрет|разбор", low):
            return "spoilers", "comments"
        if re.search(r"ветк|фаворит|любов|отношен|поцелуй|финал\s+с", low) or signal.source_name == "fandom_wiki":
            return "romance" if signal.source_name != "fandom_wiki" else "fandom", "comments"
        if re.search(r"опрос|кто\s+ваш|кого\s+выбр|обсуд|мнен", low):
            return "interactive", "engagement"
        return "news", "reach"

    @classmethod
    def _compute_signal_score(
        cls,
        signal: TrendSignal,
        cluster_size: int = 1,
        overlap_penalty: float = 0.0,
    ) -> tuple[float, str, str]:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        age_hours = max(0.0, (now - _to_naive_utc(signal.observed_at)).total_seconds() / 3600.0)

        if age_hours <= 24:
            base = 0.94
        elif age_hours <= 72:
            base = 0.86
        elif age_hours <= 168:
            base = 0.74
        elif age_hours <= 336:
            base = 0.62
        elif age_hours <= 720:
            base = 0.50
        else:
            base = 0.36

        metric = signal.engagement_metric or ""
        views_m = re.search(r"views:\s*(\d+)", metric)
        likes_m = re.search(r"likes:\s*(\d+)", metric)
        edits_m = re.search(r"edits:\s*(\d+)", metric)
        views = int(views_m.group(1)) if views_m else 0
        likes = int(likes_m.group(1)) if likes_m else 0
        edits = int(edits_m.group(1)) if edits_m else 0

        eng_bonus = 0.0
        eng_label = ""
        if views >= 50_000:
            eng_bonus = 0.07
            eng_label = f"👁 {views // 1000}K"
        elif views >= 10_000:
            eng_bonus = 0.04
            eng_label = f"👁 {views // 1000}K"
        elif views > 0:
            eng_label = f"👁 {views}"
        elif likes >= 300:
            eng_bonus = 0.05
            eng_label = f"❤️ {likes}"
        elif edits >= 3:
            eng_bonus = 0.06
            eng_label = f"📝 {edits} правок"
        elif edits > 0:
            eng_label = f"📝 {edits} правки"
        elif signal.source_name.startswith("media:"):
            eng_label = "📰 СМИ"
        elif signal.source_name == "app_store_official":
            eng_label = "📱 App Store"

        consensus_bonus = min(0.12, max(0, cluster_size - 1) * 0.07)
        official_bonus = 0.03 if signal.is_verified else 0.0

        score = max(0.10, min(0.99, round(base + eng_bonus + consensus_bonus + official_bonus - overlap_penalty, 2)))
        potential = "high" if score >= 0.80 else ("medium" if score >= 0.60 else "moderate")
        return score, potential, eng_label

    @classmethod
    def _build_rationale(cls, sources: list[str], goal: str, is_verified: bool, eng_label: str) -> str:
        src_text = ", ".join(sources[:3])
        parts = [f"Источник: {src_text}"]
        if len(sources) > 1:
            parts.append(f"подтверждено в {len(sources)} сообществах")
        elif is_verified:
            parts.append("официальный инфоповод")
        if eng_label:
            parts.append(eng_label)
        goal_hint = {
            "reach": "даёт максимальный охват",
            "saves": "активно сохраняют игроки",
            "comments": "провоцирует обсуждения в комментариях",
            "engagement": "повышает вовлечённость и реакции",
            "subscriptions": "приводит новых подписчиков",
        }.get(goal, "актуально для аудитории")
        return f"{'; '.join(parts)} — {goal_hint}."

    @classmethod
    async def _fetch_recent_post_topics(cls, session: AsyncSession | None) -> list[set[str]]:
        if session is None:
            return []
        try:
            cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=14)
            stmt = (
                select(SocialPost.topic)
                .where(SocialPost.created_at >= cutoff)
                .order_by(desc(SocialPost.created_at))
                .limit(20)
            )
            topics = list((await session.scalars(stmt)).all())
            return [_tokenize_for_cluster(t) for t in topics if t]
        except Exception as e:
            logger.debug("Recent SocialPost topic dedup skipped: %s", e)
            return []

    @classmethod
    def _cluster_signals(
        cls,
        signals: list[TrendSignal],
        recent_topic_tokens: list[set[str]],
    ) -> list[TopicSignalCandidate]:
        clusters: list[list[TrendSignal]] = []
        cluster_tokens: list[set[str]] = []
        cluster_events: list[str | None] = []

        sorted_sigs = sorted(signals, key=lambda s: _to_naive_utc(s.observed_at), reverse=True)
        for sig in sorted_sigs:
            full_text = f"{sig.title} {sig.raw_content}"
            toks = _tokenize_for_cluster(full_text)
            ev_sig = _extract_event_signature(full_text)
            sig_ts = _to_naive_utc(sig.observed_at)
            matched_idx = None
            for idx, c_toks in enumerate(cluster_tokens):
                if ev_sig and cluster_events[idx] == ev_sig:
                    anchor_ts = _to_naive_utc(clusters[idx][0].observed_at)
                    if abs((anchor_ts - sig_ts).total_seconds()) <= 5 * 86400:
                        matched_idx = idx
                        break
                if not toks or not c_toks:
                    continue
                inter = len(toks & c_toks)
                union = len(toks | c_toks)
                jaccard = inter / union if union else 0.0
                same_event = (
                    sig.story_keyword
                    and sig.story_keyword != "Клуб Романтики"
                    and sig.story_keyword == clusters[idx][0].story_keyword
                    and inter >= 2
                )
                if jaccard >= 0.35 or same_event:
                    matched_idx = idx
                    break
            if matched_idx is not None:
                clusters[matched_idx].append(sig)
                cluster_tokens[matched_idx] |= toks
                if not cluster_events[matched_idx] and ev_sig:
                    cluster_events[matched_idx] = ev_sig
            else:
                clusters.append([sig])
                cluster_tokens.append(set(toks))
                cluster_events.append(ev_sig)

        candidates: list[TopicSignalCandidate] = []
        for idx, group in enumerate(clusters, start=1):
            anchor = max(
                group,
                key=lambda s: (1 if s.is_verified else 0, len(s.raw_content or ""), _to_naive_utc(s.observed_at)),
            )
            unique_sources: list[str] = []
            unique_urls: list[str] = []
            for s in group:
                pretty_src = s.source_name.replace("telegram_", "").replace("media:", "").replace("vk_", "VK ")
                if pretty_src not in unique_sources:
                    unique_sources.append(pretty_src)
                if s.source_url and s.source_url not in unique_urls:
                    unique_urls.append(s.source_url)

            c_toks = _tokenize_for_cluster(f"{anchor.title} {anchor.raw_content}")
            overlap_penalty = 0.0
            for prev_toks in recent_topic_tokens:
                if prev_toks and c_toks:
                    ratio = len(c_toks & prev_toks) / max(1, min(len(c_toks), len(prev_toks)))
                    if ratio >= 0.60:
                        overlap_penalty = 0.35
                        break

            content_type, goal = cls._classify_signal(anchor)
            score, potential, eng_label = cls._compute_signal_score(
                anchor,
                cluster_size=len(unique_sources),
                overlap_penalty=overlap_penalty,
            )
            is_verified = any(s.is_verified for s in group)
            target_story = anchor.story_keyword or cls._detect_story_from_text(f"{anchor.title} {anchor.raw_content}")
            facts_parts = [s.raw_content.strip() for s in group if s.raw_content]
            facts_joined = "\n\n".join(dict.fromkeys(facts_parts))[:900]
            clean_title = _clean_sentence_title(anchor.title, max_len=68)

            candidates.append(
                TopicSignalCandidate(
                    topic_id=f"ext_{idx}_{abs(hash(clean_title)) % 10000}",
                    title=clean_title,
                    main_point=(anchor.raw_content or clean_title)[:360],
                    target_story=target_story,
                    content_type=content_type,
                    strategic_goal=goal,
                    freshness_score=score,
                    engagement_potential=potential,
                    is_verified=is_verified,
                    sources=unique_sources,
                    rationale=cls._build_rationale(unique_sources, goal, is_verified, eng_label),
                    suggested_headline=clean_title,
                    facts=facts_joined,
                    source_urls=unique_urls[:4],
                    engagement_label=eng_label,
                    suggested_cta=_DEFAULT_GOALS_CTA.get(goal, _DEFAULT_GOALS_CTA["reach"]),
                )
            )

        candidates.sort(key=lambda c: (c.freshness_score, 1 if c.is_verified else 0, len(c.sources)), reverse=True)
        return candidates

    @classmethod
    async def _polish_candidates_with_llm(cls, candidates: list[TopicSignalCandidate]) -> list[TopicSignalCandidate]:
        """Optionally sharpens titles & editorial angles using fast LLM without inventing facts."""
        if not candidates:
            return candidates
        settings = get_settings()
        has_cf = bool(settings.cloudflare_api_token and settings.cloudflare_account_id)
        has_oai = bool(settings.openai_api_key)
        if not has_cf and not has_oai:
            return candidates

        compact_items = [
            {
                "topic_id": c.topic_id,
                "raw_title": c.title,
                "story": c.target_story,
                "sources": c.sources,
                "facts": (c.facts or c.main_point)[:320],
            }
            for c in candidates[:6]
        ]
        sys_prompt = (
            "Ты главный редактор и SMM-стратег паблика про игру «Клуб Романтики». "
            "Преврати сырые внешние инфоповоды в чёткие, цепляющие редакционные темы для постов. "
            "НЕ выдумывай новые факты, опирайся только на переданный текст. "
            "Верни ТОЛЬКО JSON-объект вида "
            '{"items":[{"topic_id":"...","title":"заголовок 4-9 слов без троеточий","main_point":"ключевой угол поста 1-2 предложения","goal":"reach|saves|comments|engagement"}]}'
        )
        user_msg = json.dumps(compact_items, ensure_ascii=False)

        content = ""
        try:
            timeout = aiohttp.ClientTimeout(total=6)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                if has_cf:
                    model = "@cf/meta/llama-3.1-8b-instruct"
                    url = f"https://api.cloudflare.com/client/v4/accounts/{settings.cloudflare_account_id}/ai/run/{model}"
                    async with session.post(
                        url,
                        headers={"Authorization": f"Bearer {settings.cloudflare_api_token}", "Content-Type": "application/json"},
                        json={
                            "messages": [
                                {"role": "system", "content": sys_prompt},
                                {"role": "user", "content": user_msg},
                            ],
                            "temperature": 0.3,
                            "max_tokens": 700,
                        },
                    ) as resp:
                        if resp.status == 200:
                            data = await resp.json()
                            res_obj = data.get("result", {})
                            content = res_obj.get("response", "") or (res_obj.get("choices") or [{}])[0].get("text", "")
                elif has_oai:
                    base_url = (settings.openai_base_url or "https://api.openai.com/v1").rstrip("/")
                    async with session.post(
                        f"{base_url}/chat/completions",
                        headers={"Authorization": f"Bearer {settings.openai_api_key}", "Content-Type": "application/json"},
                        json={
                            "model": settings.openai_model or "gpt-4o-mini",
                            "messages": [
                                {"role": "system", "content": sys_prompt},
                                {"role": "user", "content": user_msg},
                            ],
                            "response_format": {"type": "json_object"},
                            "temperature": 0.3,
                        },
                    ) as resp:
                        if resp.status == 200:
                            data = await resp.json()
                            content = data["choices"][0]["message"]["content"]
        except Exception as e:
            logger.debug("Strategist LLM polish skipped: %s", e)
            return candidates

        if not content:
            return candidates

        try:
            start = content.find("{")
            end = content.rfind("}")
            if start == -1 or end <= start:
                return candidates
            parsed = json.loads(content[start : end + 1])
            by_id = {str(x.get("topic_id")): x for x in (parsed.get("items") or []) if isinstance(x, dict)}
            for c in candidates:
                upd = by_id.get(c.topic_id)
                if not upd:
                    continue
                new_title = _clean_sentence_title(str(upd.get("title") or ""), max_len=68)
                new_point = " ".join(str(upd.get("main_point") or "").split())
                new_goal = str(upd.get("goal") or "").strip().lower()
                if len(new_title) >= 10:
                    c.title = new_title
                    c.suggested_headline = new_title
                if len(new_point) >= 20:
                    c.main_point = new_point[:360]
                if new_goal in _DEFAULT_GOALS_CTA:
                    c.strategic_goal = new_goal
                    c.suggested_cta = _DEFAULT_GOALS_CTA[new_goal]
        except Exception as e:
            logger.debug("Failed parsing strategist LLM polish JSON: %s", e)

        return candidates

    @classmethod
    async def analyze_and_rank_topics(
        cls,
        session: AsyncSession | None = None,
        limit: int = 6,
    ) -> list[TopicSignalCandidate]:
        """Collects external community signals, deduplicates, scores, and returns top editorial topics."""
        signals, recent_tokens = await asyncio.gather(
            cls.collect_live_signals(session),
            cls._fetch_recent_post_topics(session),
        )

        candidates = cls._cluster_signals(signals, recent_tokens)

        if not candidates:
            candidates = [
                TopicSignalCandidate(
                    topic_id="offline_external_discussion",
                    title="Обсуждение горячих теорий фандома перед обновлением",
                    main_point="Интерактивный пост для обсуждения главных теорий и ожиданий игроков по текущим новеллам.",
                    target_story="Клуб Романтики",
                    content_type="theories",
                    strategic_goal="comments",
                    freshness_score=0.40,
                    engagement_potential="medium",
                    is_verified=False,
                    sources=["резерв (внешние источники недоступны)"],
                    rationale="Внешние ленты временно не ответили — предложен резервный формат обсуждения.",
                    suggested_headline="Теории фандома",
                    facts="Сбор мнений и теорий сообщества перед ближайшим обновлением.",
                    suggested_cta=_DEFAULT_GOALS_CTA["comments"],
                )
            ]
        else:
            candidates = await cls._polish_candidates_with_llm(candidates[:limit])

        return candidates[:limit]
