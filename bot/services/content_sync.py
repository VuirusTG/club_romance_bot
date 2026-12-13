"""Automated Guides Sync (GamesIsArt.ru) and Official Game News/Updates Checker.

Provides:
1. Incremental & full synchronization of stories, seasons, episodes, and choices from GamesIsArt.ru.
2. Safe detection of brand-new stories and new episodes for existing stories without overwriting curated data.
3. Periodic checking of official Romance Club news/updates (Telegram web previews + Apple App Store Lookup API).
4. Subscriber & admin notifications when new guides or official updates appear.
5. Background AutoSyncScheduler integrated into bot/main.py plus manual triggers for Admin UI.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import html as html_lib
import json
import logging
import re
import time
from typing import Any

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
import aiohttp
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from bot.config import get_settings
from bot.database.models import (
    Choice,
    Episode,
    Season,
    Story,
    SyncSourceState,
    UpdatePost,
    User,
)
from bot.services.news_processor import (
    _truncate_at_sentence,
    format_news_entry_parts,
    is_relevant_game_news,
    polish_news_item,
    summarize_news_deterministic,
    translate_app_store_notes,
)
from scripts.gamesisart.discovery import (
    CATALOG_URL,
    discover_all_source_urls,
    fetch_html,
    fold_title,
    normalize_url,
    source_key_from_url,
)
from scripts.gamesisart.migration import (
    PROTECTED_CHOICE_IDS,
    PROTECTED_STORY_IDS,
    generate_slug,
)
from scripts.gamesisart.migration_readiness import IDENTITY_RESOLUTIONS, normalize_title
from scripts.gamesisart.models import EpisodeDocument, StoryDocument
from scripts.gamesisart.parser import (
    PARSER_VERSION,
    SOURCE,
    discover_story_page_urls,
    parse_html_document,
    parse_season_page,
)

logger = logging.getLogger(__name__)

APP_STORE_LOOKUP_URL = "https://itunes.apple.com/lookup?id=1300588558&country=us"
OFFICIAL_TG_CHANNELS = (
    ("official_romanceclub", "Официальный Telegram-канал «Клуб Романтики — Мои Истории»"),
    ("rc_official", "Официальный Telegram-канал «Клуб Романтики»"),
)
GAME_VERSION_RE = re.compile(r"\b(1\.\d+\.\d+)\b")


@dataclass
class GuideSyncReport:
    discovered_urls: int = 0
    checked_stories: int = 0
    skipped_unchanged: int = 0
    stories_created: int = 0
    seasons_created: int = 0
    episodes_created: int = 0
    choices_added: int = 0
    choices_updated: int = 0
    new_story_titles: list[str] = field(default_factory=list)
    updated_stories: dict[str, list[str]] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    duration_seconds: float = 0.0
    ran_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @property
    def has_changes(self) -> bool:
        return bool(
            self.stories_created
            or self.seasons_created
            or self.episodes_created
            or self.choices_added
            or self.choices_updated
        )


@dataclass
class NewsCheckReport:
    sources_checked: int = 0
    posts_fetched: int = 0
    new_updates_added: int = 0
    new_titles: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    duration_seconds: float = 0.0
    ran_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


@dataclass
class FetchedNewsItem:
    title: str
    body: str
    source_name: str
    source_url: str
    game_version: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    raw_text: str = ""


@dataclass
class _FetchedStoryPages:
    canonical_url: str
    source_key: str
    content_hash: str
    page_urls: list[str]
    pages_html: dict[str, str]


# --- Pure parsing & extraction helpers ---


def extract_episode_choice_rows(episode_doc: EpisodeDocument) -> list[dict[str, Any]]:
    """Extracts structured Choice rows with scene_title questions from EpisodeDocument blocks."""
    rows: list[dict[str, Any]] = []
    current_question = ""
    order_idx = 1

    for block in episode_doc.blocks:
        btext = (block.text or "").strip()
        if block.choice:
            ch = block.choice
            semantic_tags = ["guide"]
            for t in ch.tags:
                if t not in semantic_tags:
                    semantic_tags.append(t)
            opt_text = btext or (ch.text or "").strip() or "Выбор"
            rows.append(
                {
                    "order_index": order_idx,
                    "scene_title": current_question or None,
                    "text": opt_text,
                    "recommended_option": "",
                    "cost_diamonds": int(ch.cost_diamonds or 0),
                    "parameter_changes": json.dumps(ch.parameter_changes, ensure_ascii=False) if ch.parameter_changes else "[]",
                    "character_effects": json.dumps(ch.character_effects, ensure_ascii=False) if ch.character_effects else "[]",
                    "future_effects": json.dumps(ch.future_effects, ensure_ascii=False) if ch.future_effects else "[]",
                    "is_critical": bool(ch.is_critical),
                    "tags": ",".join(semantic_tags) + ",gamesisart_auto",
                }
            )
            order_idx += 1
        elif block.type in ("text", "note", "requirement") and btext:
            current_question = btext

    return rows


def _fetch_story_pages_sync(url: str, delay: float = 0.1) -> _FetchedStoryPages:
    """Blocking helper (run via asyncio.to_thread) to fetch all season pages for a story URL."""
    first_raw = fetch_html(url, timeout=15.0, retries=1, delay=delay)
    first_doc = parse_html_document(first_raw)
    page_urls = discover_story_page_urls(first_doc, url)
    norm_root = normalize_url(url, url) or url

    pages_html: dict[str, str] = {norm_root: first_raw}
    for page_url in page_urls:
        norm_p = normalize_url(page_url, page_url) or page_url
        if norm_p not in pages_html:
            time.sleep(delay)
            pages_html[norm_p] = fetch_html(page_url, timeout=15.0, retries=1, delay=delay)

    hasher = hashlib.sha256()
    hasher.update(PARSER_VERSION.encode("utf-8"))
    for key in sorted(pages_html.keys()):
        hasher.update(pages_html[key].encode("utf-8", errors="ignore"))

    return _FetchedStoryPages(
        canonical_url=norm_root,
        source_key=source_key_from_url(norm_root),
        content_hash=hasher.hexdigest(),
        page_urls=page_urls,
        pages_html=pages_html,
    )


def _parse_fetched_story(fetched: _FetchedStoryPages) -> StoryDocument:
    """Parses already-fetched HTML pages into a StoryDocument."""
    warnings: list[str] = []
    seasons = []
    source_title = ""
    canonical_url = fetched.canonical_url

    for page_url in fetched.page_urls:
        norm_p = normalize_url(page_url, page_url) or page_url
        raw = fetched.pages_html.get(norm_p, "")
        if not raw:
            continue
        season, page_title, page_canonical = parse_season_page(raw, page_url, warnings)
        if page_title and not source_title:
            source_title = page_title
        if page_canonical and norm_p == fetched.canonical_url:
            canonical_url = page_canonical
        if season:
            seasons.append(season)

    return StoryDocument(
        parser_version=PARSER_VERSION,
        source=SOURCE,
        source_key=fetched.source_key,
        source_url=fetched.canonical_url,
        canonical_url=canonical_url,
        source_title=source_title,
        seasons=seasons,
        warnings=warnings,
        metadata={"page_urls": fetched.page_urls},
    )


def _clean_tg_html_fragment(raw_html: str) -> str:
    """Converts Telegram web widget message HTML to clean plain text preserving line breaks."""
    with_breaks = re.sub(r"<br\s*/?>", "\n", raw_html, flags=re.IGNORECASE)
    no_tags = re.sub(r"<[^>]+>", " ", with_breaks)
    unescaped = html_lib.unescape(no_tags)
    lines = [" ".join(line.split()) for line in unescaped.splitlines()]
    return "\n".join(line for line in lines if line).strip()


def parse_telegram_channel_html(page_html: str, channel: str, source_name: str) -> list[FetchedNewsItem]:
    """Parses public Telegram channel web preview HTML into FetchedNewsItem records."""
    items: list[FetchedNewsItem] = []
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
        if not is_relevant_game_news(clean_text, source_name):
            continue

        post_match = re.search(r'data-post="([^"]+)"', wrap)
        post_ref = post_match.group(1) if post_match else ""
        source_url = f"https://t.me/{post_ref}" if post_ref else f"https://t.me/s/{channel}"

        dt_match = re.search(r'<time[^>]+datetime="([^"]+)"', wrap)
        created_at = datetime.now(timezone.utc)
        if dt_match:
            try:
                created_at = datetime.fromisoformat(dt_match.group(1).replace("Z", "+00:00"))
            except ValueError:
                pass

        ver_match = GAME_VERSION_RE.search(clean_text)
        game_version = ver_match.group(1) if ver_match else None
        title, summary = summarize_news_deterministic(clean_text, source_name, game_version)

        items.append(
            FetchedNewsItem(
                title=title,
                body=summary,
                source_name=source_name,
                source_url=source_url,
                game_version=game_version,
                created_at=created_at.replace(tzinfo=None) if created_at.tzinfo else created_at,
                raw_text=clean_text[:1500],
            )
        )
    return items


def parse_app_store_lookup_json(payload: dict[str, Any]) -> FetchedNewsItem | None:
    """Parses Apple iTunes Lookup API JSON for Romance Club into FetchedNewsItem."""
    results = payload.get("results") or []
    if not results:
        return None
    app = results[0]
    version = str(app.get("version") or "").strip()
    notes = str(app.get("releaseNotes") or "").strip()
    if not version and not notes:
        return None

    notes_ru = translate_app_store_notes(notes)
    release_dt = datetime.now(timezone.utc)
    raw_date = str(app.get("currentVersionReleaseDate") or "").strip()
    if raw_date:
        try:
            release_dt = datetime.fromisoformat(raw_date.replace("Z", "+00:00"))
        except ValueError:
            pass

    title = f"📱 Обновление {version} в App Store" if version else "📱 Новое обновление в App Store"
    body = _truncate_at_sentence(notes_ru, 1000) if notes_ru else f"Вышла версия {version} игры «Клуб Романтики» в App Store."
    source_url = str(app.get("trackViewUrl") or "https://apps.apple.com/us/app/romance-club-stories-i-play/id1300588558")

    return FetchedNewsItem(
        title=title,
        body=body,
        source_name="App Store / Your Story Interactive",
        source_url=source_url,
        game_version=version or None,
        created_at=release_dt.replace(tzinfo=None) if release_dt.tzinfo else release_dt,
        raw_text=notes_ru[:1500],
    )


def _match_existing_story(
    doc: StoryDocument,
    stories_by_url: dict[str, Story],
    stories_by_id: dict[int, Story],
    stories_by_folded_title: dict[str, Story],
) -> Story | None:
    """Matches a parsed GamesIsArt StoryDocument to an existing DB Story safely."""
    norm_canon = normalize_url(doc.canonical_url, CATALOG_URL) or doc.canonical_url
    if norm_canon in stories_by_url:
        return stories_by_url[norm_canon]

    # Check canonical alias table (IDENTITY_RESOLUTIONS)
    for pid, info in IDENTITY_RESOLUTIONS.items():
        if info.get("resolution") == "MATCH" and info.get("target_source_key") == doc.source_key:
            if pid in stories_by_id:
                return stories_by_id[pid]

    if doc.source_title:
        folded = fold_title(doc.source_title)
        if folded in stories_by_folded_title:
            return stories_by_folded_title[folded]
        norm = fold_title(normalize_title(doc.source_title))
        if norm in stories_by_folded_title:
            return stories_by_folded_title[norm]

    return None


# --- Main Sync Service ---


class ContentSyncService:
    """Coordinates periodic and manual sync for guides, new stories, and official news."""

    _guides_lock = asyncio.Lock()
    _news_lock = asyncio.Lock()

    @classmethod
    async def sync_gamesisart_guides(
        cls,
        session_factory: async_sessionmaker[AsyncSession],
        bot: Bot | None = None,
        force_rescan: bool = False,
        notify_subscribers: bool | None = None,
        notify_admins: bool | None = None,
        catalog_urls_override: list[str] | None = None,
        story_fetcher_override: Any | None = None,
    ) -> GuideSyncReport:
        """Synchronizes guides and new stories from GamesIsArt.ru into the database."""
        started = time.monotonic()
        settings = get_settings()
        report = GuideSyncReport()
        do_notify_subs = settings.notify_subscribers_on_guide_update if notify_subscribers is None else notify_subscribers
        do_notify_admins = settings.notify_admins_on_sync_changes if notify_admins is None else notify_admins

        if cls._guides_lock.locked():
            report.errors.append("Синхронизация гайдов уже выполняется.")
            return report

        async with cls._guides_lock:
            # 1. Discover story URLs from catalog
            try:
                if catalog_urls_override is not None:
                    discovered_urls = list(catalog_urls_override)
                else:
                    discovered_urls, _stats = await asyncio.to_thread(discover_all_source_urls, delay=0.1)
                report.discovered_urls = len(discovered_urls)
            except Exception as e:
                logger.exception("GamesIsArt catalog discovery failed: %s", e)
                report.errors.append(f"Ошибка каталога GamesIsArt: {e}")
                report.duration_seconds = round(time.monotonic() - started, 2)
                return report

            # 2. Load existing SyncSourceState hashes so unchanged pages are skipped fast
            async with session_factory() as session:
                state_rows = list((await session.scalars(select(SyncSourceState))).all())
                states_by_key = {row.source_key: row for row in state_rows}

            # 3. Fetch & parse changed/new stories off the event loop
            fetcher = story_fetcher_override or _fetch_story_pages_sync
            parsed_docs: list[tuple[_FetchedStoryPages, StoryDocument | None, str | None]] = []

            for url in discovered_urls:
                norm_u = normalize_url(url, CATALOG_URL) or url
                sk = source_key_from_url(norm_u)
                try:
                    fetched = await asyncio.to_thread(fetcher, norm_u)
                    report.checked_stories += 1
                    existing_state = states_by_key.get(sk)
                    if (
                        not force_rescan
                        and existing_state is not None
                        and existing_state.content_hash == fetched.content_hash
                    ):
                        report.skipped_unchanged += 1
                        parsed_docs.append((fetched, None, None))
                        continue

                    doc = await asyncio.to_thread(_parse_fetched_story, fetched)
                    parsed_docs.append((fetched, doc, None))
                except Exception as e:
                    logger.warning("Failed fetching/parsing %s: %s", norm_u, e)
                    report.errors.append(f"{norm_u}: {e}")
                    parsed_docs.append(
                        (
                            _FetchedStoryPages(norm_u, sk, "", [norm_u], {}),
                            None,
                            str(e),
                        )
                    )

            # 4. Apply incremental DB changes in clean async transaction
            subscriber_notifications: list[tuple[int, str, list[str]]] = []

            async with session_factory() as session:
                all_stories = list(
                    (
                        await session.scalars(
                            select(Story).options(
                                selectinload(Story.seasons).selectinload(Season.episodes).selectinload(Episode.choices)
                            )
                        )
                    ).all()
                )
                stories_by_url: dict[str, Story] = {}
                stories_by_id: dict[int, Story] = {}
                stories_by_folded_title: dict[str, Story] = {}
                existing_slugs: set[str] = set()

                for st in all_stories:
                    existing_slugs.add(st.slug)
                    if st.id in PROTECTED_STORY_IDS:
                        continue
                    stories_by_id[st.id] = st
                    if st.guide_source_url:
                        nu = normalize_url(st.guide_source_url, CATALOG_URL) or st.guide_source_url
                        stories_by_url[nu] = st
                    stories_by_folded_title[fold_title(st.title)] = st

                now = datetime.now(timezone.utc).replace(tzinfo=None)

                for fetched, doc, err_msg in parsed_docs:
                    state_row = await session.scalar(
                        select(SyncSourceState).where(SyncSourceState.source_key == fetched.source_key)
                    )
                    if err_msg:
                        if state_row:
                            state_row.last_checked_at = now
                            state_row.last_status = "error"
                        continue

                    if doc is None:
                        # Unchanged hash
                        if state_row:
                            state_row.last_checked_at = now
                            state_row.last_status = "unchanged"
                        continue

                    if not doc.seasons:
                        if state_row:
                            state_row.last_checked_at = now
                            state_row.last_status = "empty"
                        continue

                    story = _match_existing_story(doc, stories_by_url, stories_by_id, stories_by_folded_title)
                    is_brand_new_story = False

                    if story is None:
                        is_brand_new_story = True
                        title = doc.source_title.strip() or fetched.source_key.replace("gamesisart:", "").replace("_", " ").title()
                        slug = generate_slug(title, existing_slugs)
                        story = Story(
                            title=title,
                            slug=slug,
                            description=f"Прохождение новеллы «{title}» от GamesIsArt.ru.",
                            genre="Визуальная новелла",
                            status="В процессе",
                            is_published=True,
                            views_count=0,
                            guide_source_name="GamesIsArt.ru",
                            guide_source_url=doc.canonical_url,
                            seasons=[],
                        )
                        session.add(story)
                        await session.flush()
                        stories_by_id[story.id] = story
                        stories_by_url[doc.canonical_url] = story
                        stories_by_folded_title[fold_title(story.title)] = story
                        report.stories_created += 1
                        report.new_story_titles.append(story.title)
                        seasons_by_num: dict[int, Season] = {}
                    else:
                        if not story.guide_source_url:
                            story.guide_source_url = doc.canonical_url
                            story.guide_source_name = "GamesIsArt.ru"
                            stories_by_url[doc.canonical_url] = story
                        seasons_by_num = {s.number: s for s in story.seasons}

                    new_ep_labels: list[str] = []

                    for s_doc in doc.seasons:
                        season = seasons_by_num.get(s_doc.number)
                        if season is None:
                            season = Season(
                                story_id=story.id,
                                number=s_doc.number,
                                title=s_doc.title or f"Сезон {s_doc.number}",
                                description="",
                                episodes=[],
                            )
                            session.add(season)
                            await session.flush()
                            seasons_by_num[s_doc.number] = season
                            report.seasons_created += 1
                            eps_by_num: dict[int, Episode] = {}
                        else:
                            eps_by_num = {e.number: e for e in season.episodes}

                        for ep_doc in s_doc.episodes:
                            extracted_rows = extract_episode_choice_rows(ep_doc)
                            existing_ep = eps_by_num.get(ep_doc.number)

                            if existing_ep is None:
                                new_ep = Episode(
                                    season_id=season.id,
                                    number=ep_doc.number,
                                    title=ep_doc.title or f"Серия {ep_doc.number}",
                                    summary="",
                                    guide_intro="",
                                    guide_source_name="GamesIsArt.ru",
                                    guide_source_url=doc.canonical_url,
                                    is_published=True,
                                    choices=[],
                                )
                                session.add(new_ep)
                                await session.flush()
                                eps_by_num[ep_doc.number] = new_ep
                                report.episodes_created += 1
                                if not is_brand_new_story:
                                    new_ep_labels.append(f"С{s_doc.number}·Сер.{ep_doc.number}")

                                for ch_data in extracted_rows:
                                    session.add(Choice(episode_id=new_ep.id, **ch_data))
                                    report.choices_added += 1
                            else:
                                existing_choices = sorted(existing_ep.choices, key=lambda c: (c.order_index, c.id))
                                if len(existing_choices) == 0 and extracted_rows:
                                    for ch_data in extracted_rows:
                                        session.add(Choice(episode_id=existing_ep.id, **ch_data))
                                        report.choices_added += 1
                                    if not is_brand_new_story:
                                        new_ep_labels.append(f"С{s_doc.number}·Сер.{ep_doc.number}")
                                elif existing_choices and extracted_rows:
                                    # Only update auto-synced/imported episodes (never touch manual curated 'guide' choices)
                                    is_auto_only = all(
                                        "gamesisart_auto" in (c.tags or "")
                                        or ("gamesisart_import" in (c.tags or "") and c.id not in PROTECTED_CHOICE_IDS)
                                        for c in existing_choices
                                    )
                                    if is_auto_only and len(extracted_rows) != len(existing_choices):
                                        # Update overlapping indices and append new ones
                                        for idx in range(min(len(existing_choices), len(extracted_rows))):
                                            ec = existing_choices[idx]
                                            nc = extracted_rows[idx]
                                            if (ec.text != nc["text"]) or (ec.cost_diamonds != nc["cost_diamonds"]):
                                                ec.scene_title = nc["scene_title"]
                                                ec.text = nc["text"]
                                                ec.cost_diamonds = nc["cost_diamonds"]
                                                ec.parameter_changes = nc["parameter_changes"]
                                                ec.character_effects = nc["character_effects"]
                                                ec.future_effects = nc["future_effects"]
                                                ec.is_critical = nc["is_critical"]
                                                ec.tags = nc["tags"]
                                                report.choices_updated += 1
                                        if len(extracted_rows) > len(existing_choices):
                                            for nc in extracted_rows[len(existing_choices):]:
                                                session.add(Choice(episode_id=existing_ep.id, **nc))
                                                report.choices_added += 1

                    if new_ep_labels and not is_brand_new_story:
                        report.updated_stories[story.title] = new_ep_labels
                        subscriber_notifications.append((story.id, story.title, new_ep_labels))

                    if state_row is None:
                        session.add(
                            SyncSourceState(
                                source_key=fetched.source_key,
                                source_url=doc.canonical_url,
                                story_id=story.id,
                                content_hash=fetched.content_hash,
                                last_checked_at=now,
                                last_updated_at=now,
                                last_status="updated",
                            )
                        )
                    else:
                        state_row.source_url = doc.canonical_url
                        state_row.story_id = story.id
                        state_row.content_hash = fetched.content_hash
                        state_row.last_checked_at = now
                        state_row.last_updated_at = now
                        state_row.last_status = "updated"

                await session.commit()

            # 5. Send regular user & admin notifications
            if bot and do_notify_subs and (report.new_story_titles or report.updated_stories):
                await cls._notify_users_guide_updates(
                    session_factory,
                    bot,
                    report.new_story_titles,
                    report.updated_stories,
                    exclude_admin_ids=do_notify_admins,
                )

            if bot and do_notify_admins and report.has_changes:
                await cls._notify_admins_guide_report(bot, report)

        report.duration_seconds = round(time.monotonic() - started, 2)
        return report

    @classmethod
    async def check_official_news(
        cls,
        session_factory: async_sessionmaker[AsyncSession],
        bot: Bot | None = None,
        notify_users: bool | None = None,
        notify_admins: bool | None = None,
        http_session: aiohttp.ClientSession | None = None,
        seed_only_if_empty: bool = False,
    ) -> NewsCheckReport:
        """Checks official Romance Club channels and App Store for new game updates/news."""
        started = time.monotonic()
        settings = get_settings()
        report = NewsCheckReport()
        do_notify_users = settings.notify_users_on_official_news if notify_users is None else notify_users
        do_notify_admins = settings.notify_admins_on_sync_changes if notify_admins is None else notify_admins

        if cls._news_lock.locked():
            report.errors.append("Проверка новостей уже выполняется.")
            return report

        async with cls._news_lock:
            fetched_items: list[FetchedNewsItem] = []

            own_session = http_session is None
            client = http_session or aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=10),
                headers={"User-Agent": "Mozilla/5.0 (compatible; ClubRomanceBot/1.0)"},
            )
            try:
                # 1. Official Telegram web previews
                for ch, src_name in OFFICIAL_TG_CHANNELS:
                    report.sources_checked += 1
                    try:
                        async with client.get(f"https://t.me/s/{ch}") as resp:
                            if resp.status == 200:
                                page_html = await resp.text(errors="ignore")
                                parsed = parse_telegram_channel_html(page_html, ch, src_name)
                                fetched_items.extend(parsed)
                            else:
                                report.errors.append(f"t.me/s/{ch}: HTTP {resp.status}")
                    except Exception as e:
                        logger.debug("Official TG check failed for %s: %s", ch, e)
                        report.errors.append(f"t.me/s/{ch}: {e or type(e).__name__}")

                # 2. Apple App Store lookup API
                report.sources_checked += 1
                try:
                    async with client.get(APP_STORE_LOOKUP_URL) as resp:
                        if resp.status == 200:
                            data = await resp.json(content_type=None)
                            app_item = parse_app_store_lookup_json(data)
                            if app_item:
                                fetched_items.append(app_item)
                        else:
                            report.errors.append(f"App Store: HTTP {resp.status}")
                except Exception as e:
                    logger.debug("App Store check failed: %s", e)
                    report.errors.append(f"App Store: {e or type(e).__name__}")
            finally:
                if own_session:
                    await client.close()

            report.posts_fetched = len(fetched_items)
            if not fetched_items:
                report.duration_seconds = round(time.monotonic() - started, 2)
                return report

            # Deduplicate & save new items
            newly_inserted: list[UpdatePost] = []
            now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
            had_existing_posts = False
            last_cursor: datetime | None = None

            async with session_factory() as session:
                existing_posts = list((await session.scalars(select(UpdatePost))).all())
                had_existing_posts = bool(existing_posts)
                news_state = await session.scalar(
                    select(SyncSourceState).where(SyncSourceState.source_key == "official_news_cursor")
                )
                last_cursor = news_state.last_checked_at if news_state else None

                existing_urls = {p.source_url for p in existing_posts if p.source_url}
                existing_titles = {p.title.strip().lower() for p in existing_posts if p.title}
                existing_bodies = {
                    " ".join((p.body or "").split()).lower()[:160]
                    for p in existing_posts
                    if p.body
                }
                existing_appstore_versions = {
                    p.game_version
                    for p in existing_posts
                    if p.game_version and p.source_name and "app store" in p.source_name.lower()
                }

                # Insert oldest first so newest ends up on top
                for item in sorted(fetched_items, key=lambda x: x.created_at):
                    title_low = item.title.strip().lower()
                    raw_body_key = " ".join((item.body or "").split()).lower()[:160]
                    is_appstore = "app store" in item.source_name.lower()

                    if is_appstore and item.game_version and item.game_version in existing_appstore_versions:
                        continue
                    if not is_appstore and item.source_url and "/s/" not in item.source_url and item.source_url in existing_urls:
                        continue
                    if title_low in existing_titles:
                        continue
                    if raw_body_key and raw_body_key in existing_bodies:
                        continue

                    post_title = item.title
                    post_body = item.body
                    if not is_appstore and item.raw_text:
                        post_title, post_body = await polish_news_item(
                            item.raw_text,
                            item.source_name,
                            item.game_version,
                        )
                        if post_title.strip().lower() in existing_titles:
                            continue
                        polished_body_key = " ".join((post_body or "").split()).lower()[:160]
                        if polished_body_key and polished_body_key in existing_bodies:
                            continue

                    post_body_key = " ".join((post_body or "").split()).lower()[:160]
                    post = UpdatePost(
                        title=post_title[:255],
                        body=post_body,
                        source_name=item.source_name[:255],
                        source_url=item.source_url[:500] if item.source_url else None,
                        game_version=item.game_version[:50] if item.game_version else None,
                        is_published=True,
                        created_at=item.created_at,
                    )
                    session.add(post)
                    newly_inserted.append(post)
                    existing_titles.add(title_low)
                    existing_titles.add(post_title.strip().lower())
                    if post_body_key:
                        existing_bodies.add(post_body_key)
                    if item.source_url:
                        existing_urls.add(item.source_url)
                    if is_appstore and item.game_version:
                        existing_appstore_versions.add(item.game_version)

                if news_state is None:
                    news_state = SyncSourceState(
                        source_key="official_news_cursor",
                        source_url="https://t.me/s/official_romanceclub",
                        content_hash="v1",
                        last_checked_at=now_utc,
                        last_updated_at=now_utc if newly_inserted else None,
                        last_status="ok",
                    )
                    session.add(news_state)
                else:
                    news_state.last_checked_at = now_utc
                    if newly_inserted:
                        news_state.last_updated_at = now_utc

                if newly_inserted:
                    report.new_updates_added = len(newly_inserted)
                    report.new_titles = [p.title for p in newly_inserted]

                await session.commit()

            # Notifications ONLY for newly published posts (never repeat already-seen backlog on cold start)
            if bot and newly_inserted:
                if seed_only_if_empty and (not had_existing_posts or last_cursor is None):
                    fresh_posts = []
                else:
                    if had_existing_posts and last_cursor is not None:
                        cutoff = max(last_cursor - timedelta(minutes=2), now_utc - timedelta(hours=24))
                    else:
                        cutoff = now_utc - timedelta(hours=6)
                    fresh_posts = [p for p in newly_inserted if (p.created_at or now_utc) >= cutoff]

                if fresh_posts:
                    if do_notify_users:
                        await cls._notify_users_official_news(session_factory, bot, fresh_posts)
                    if do_notify_admins:
                        admin_report = NewsCheckReport(
                            sources_checked=report.sources_checked,
                            posts_fetched=report.posts_fetched,
                            new_updates_added=len(fresh_posts),
                            new_titles=[p.title for p in fresh_posts],
                        )
                        await cls._notify_admins_news_report(bot, admin_report)

        report.duration_seconds = round(time.monotonic() - started, 2)
        return report

    @staticmethod
    def format_user_guides_notification(
        new_story_titles: list[str],
        updated_stories: dict[str, list[str]],
    ) -> str:
        """Formats concise regular-user guide notifications matching requested wording."""
        lines: list[str] = []
        if new_story_titles:
            titles_str = ", ".join(html_lib.escape(t) for t in new_story_titles[:5])
            if len(new_story_titles) > 5:
                titles_str += f" и ещё {len(new_story_titles) - 5}"
            lines.append(f"🆕 Добавлены новые истории <b>{titles_str}</b>")

        updated_items = list(updated_stories.keys())
        for st_title in updated_items[:15]:
            lines.append(f"📖 Добавлены новые серии в историю <b>{html_lib.escape(st_title)}</b>")
        if len(updated_items) > 15:
            lines.append(f"…и ещё {len(updated_items) - 15} историй")

        return "\n".join(lines).strip()

    @classmethod
    async def _notify_users_guide_updates(
        cls,
        session_factory: async_sessionmaker[AsyncSession],
        bot: Bot,
        new_story_titles: list[str],
        updated_stories: dict[str, list[str]],
        *,
        exclude_admin_ids: bool = True,
    ) -> int:
        text = cls.format_user_guides_notification(new_story_titles, updated_stories)
        if not text:
            return 0

        settings = get_settings()
        admin_ids = settings.admin_id_set if exclude_admin_ids else set()

        async with session_factory() as session:
            user_ids = list(
                (await session.scalars(select(User.telegram_id).where(User.notifications_enabled.is_(True)))).all()
            )
        sent = 0
        for tg_id in user_ids:
            if tg_id in admin_ids:
                continue
            try:
                await bot.send_message(tg_id, text)
                sent += 1
                await asyncio.sleep(0.05)
            except TelegramRetryAfter as e:
                await asyncio.sleep(e.retry_after + 1)
            except TelegramAPIError:
                continue
        return sent

    @staticmethod
    async def _notify_users_official_news(
        session_factory: async_sessionmaker[AsyncSession],
        bot: Bot,
        fresh_posts: list[UpdatePost],
    ) -> int:
        latest_posts = list(reversed(fresh_posts))[:2]
        lines = ["🆕 <b>Официальные новости «Клуба Романтики»</b>", ""]
        for p in latest_posts:
            ver_badge = f" (v{html_lib.escape(p.game_version)})" if p.game_version else ""
            title_text, snippet = format_news_entry_parts(
                p.title,
                p.body,
                p.source_name or "",
                p.game_version,
                max_body_len=280,
            )
            lines.append(f"📢 <b>{html_lib.escape(title_text)}</b>{ver_badge}")
            if snippet:
                lines.append(html_lib.escape(snippet))
            lines.append("")
        lines.append("Подробности доступны в разделе «🆕 Обновления»!")
        text = "\n".join(lines).strip()

        async with session_factory() as session:
            user_ids = list(
                (await session.scalars(select(User.telegram_id).where(User.notifications_enabled.is_(True)))).all()
            )
        sent = 0
        for tg_id in user_ids:
            try:
                await bot.send_message(tg_id, text)
                sent += 1
                await asyncio.sleep(0.05)
            except TelegramRetryAfter as e:
                await asyncio.sleep(e.retry_after + 1)
            except TelegramAPIError:
                continue
        return sent

    @staticmethod
    async def _notify_admins_guide_report(bot: Bot, report: GuideSyncReport) -> None:
        settings = get_settings()
        lines = [
            "📚 <b>Автообновление гайдов завершено</b>",
            f"• Новых историй: <b>{report.stories_created}</b>",
            f"• Новых сезонов: <b>{report.seasons_created}</b>",
            f"• Новых серий: <b>{report.episodes_created}</b>",
            f"• Новых выборов: <b>{report.choices_added}</b> (обновлено: {report.choices_updated})",
        ]
        if report.new_story_titles:
            lines.append("🆕 Новые истории: " + ", ".join(html_lib.escape(t) for t in report.new_story_titles[:5]))
        if report.updated_stories:
            upd_preview = "; ".join(
                f"{html_lib.escape(st)} ({len(eps)} сер.)" for st, eps in list(report.updated_stories.items())[:5]
            )
            lines.append("📖 Обновлены: " + upd_preview)
        text = "\n".join(lines)
        for admin_id in settings.admin_id_set:
            try:
                await bot.send_message(admin_id, text)
            except Exception:
                continue

    @staticmethod
    async def _notify_admins_news_report(bot: Bot, report: NewsCheckReport) -> None:
        settings = get_settings()
        lines = [
            f"📰 <b>Найдены официальные новости ({report.new_updates_added})</b>",
            "",
        ]
        for title in report.new_titles[:5]:
            lines.append(f"• {html_lib.escape(title)}")
        text = "\n".join(lines)
        for admin_id in settings.admin_id_set:
            try:
                await bot.send_message(admin_id, text)
            except Exception:
                continue


class AutoSyncScheduler:
    """Periodic background scheduler for GamesIsArt guide updates and official RC news checks."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        bot: Bot | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.bot = bot
        self._guides_task: asyncio.Task | None = None
        self._news_task: asyncio.Task | None = None
        self._running = False
        self.last_guides_report: GuideSyncReport | None = None
        self.last_news_report: NewsCheckReport | None = None

    def start(self) -> None:
        settings = get_settings()
        if not settings.auto_sync_enabled:
            logger.info("AutoSyncScheduler is disabled via AUTO_SYNC_ENABLED=false.")
            return
        self._running = True
        if not self._news_task or self._news_task.done():
            self._news_task = asyncio.create_task(self._news_loop())
        if not self._guides_task or self._guides_task.done():
            self._guides_task = asyncio.create_task(self._guides_loop())
        logger.info(
            "AutoSyncScheduler started (guides every %sm, news every %sm).",
            settings.guides_sync_interval_minutes,
            settings.news_check_interval_minutes,
        )

    async def stop(self) -> None:
        self._running = False
        for task in (self._news_task, self._guides_task):
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        logger.info("AutoSyncScheduler stopped.")

    async def _news_loop(self) -> None:
        await asyncio.sleep(20)
        while self._running:
            settings = get_settings()
            if settings.auto_sync_enabled:
                try:
                    self.last_news_report = await ContentSyncService.check_official_news(
                        self.session_factory,
                        bot=self.bot,
                        seed_only_if_empty=True,
                    )
                except asyncio.CancelledError:
                    break
                except Exception as e:
                    logger.error("AutoSyncScheduler news loop error: %s", e, exc_info=True)
            interval = max(5, settings.news_check_interval_minutes) * 60
            await asyncio.sleep(interval)

    async def _guides_loop(self) -> None:
        await asyncio.sleep(60)
        while self._running:
            settings = get_settings()
            if settings.auto_sync_enabled:
                try:
                    self.last_guides_report = await ContentSyncService.sync_gamesisart_guides(
                        self.session_factory, bot=self.bot
                    )
                except asyncio.CancelledError:
                    break
                except Exception as e:
                    logger.error("AutoSyncScheduler guides loop error: %s", e, exc_info=True)
            interval = max(15, settings.guides_sync_interval_minutes) * 60
            await asyncio.sleep(interval)


# Singleton instance attached to bot lifecycle in bot/main.py and accessible from admin UI
_active_sync_scheduler: AutoSyncScheduler | None = None
_last_manual_guides_report: GuideSyncReport | None = None
_last_manual_news_report: NewsCheckReport | None = None


def set_active_sync_scheduler(scheduler: AutoSyncScheduler | None) -> None:
    global _active_sync_scheduler
    _active_sync_scheduler = scheduler


def get_active_sync_scheduler() -> AutoSyncScheduler | None:
    return _active_sync_scheduler


def record_manual_guides_report(report: GuideSyncReport) -> None:
    global _last_manual_guides_report
    _last_manual_guides_report = report


def record_manual_news_report(report: NewsCheckReport) -> None:
    global _last_manual_news_report
    _last_manual_news_report = report


def get_latest_sync_reports() -> tuple[GuideSyncReport | None, NewsCheckReport | None]:
    sched = _active_sync_scheduler
    g = _last_manual_guides_report
    if sched and sched.last_guides_report:
        if g is None or sched.last_guides_report.ran_at > g.ran_at:
            g = sched.last_guides_report
    n = _last_manual_news_report
    if sched and sched.last_news_report:
        if n is None or sched.last_news_report.ran_at > n.ran_at:
            n = sched.last_news_report
    return g, n
