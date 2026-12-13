import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import selectinload

from bot.database.models import Base, Choice, Episode, Season, Story, Subscription, UpdatePost, User
from bot.handlers.admin import _admin_home_keyboard, _sync_home_payload
from bot.handlers.updates import _updates_payload
from bot.services.content_sync import (
    ContentSyncService,
    GuideSyncReport,
    _fetch_story_pages_sync,
    parse_app_store_lookup_json,
    parse_telegram_channel_html,
)
from bot.services.news_processor import (
    _truncate_at_sentence,
    format_news_entry_parts,
    is_relevant_game_news,
    summarize_news_deterministic,
)


def _sample_story_html(title: str, episodes_html: str, canonical_url: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="ru">
<head>
  <title>Прохождение игры «{title}» — GamesIsArt.ru</title>
  <link rel="canonical" href="{canonical_url}" />
</head>
<body>
<table><tr><td id="main_table_td">
  <h1 class="TextTopOn">Прохождение игры «{title}»</h1>
  <h2 class="TextTop">Сезон 1</h2>
  {episodes_html}
</td></tr></table>
</body>
</html>"""


def _ep_html(season_num: int, ep_num: int, ep_title: str, choices_html: str) -> str:
    return f"""
<h3 class="TextH2">{season_num}.{ep_num}. {ep_title}</h3>
{choices_html}
"""


def test_parse_telegram_channel_html_and_app_store():
    tg_html = """
    <div class="tgme_widget_message_wrap">
      <div class="tgme_widget_message" data-post="official_romanceclub/6001">
        <div class="tgme_widget_message_text">Обновление 1.0.60500 уже доступно!<br>Вышли новые серии Секрета Небес 3 &amp; Девы Чёрных вод.</div>
        <time datetime="2026-12-12T12:00:00+00:00"></time>
      </div>
    </div>
    """
    items = parse_telegram_channel_html(tg_html, "official_romanceclub", "Официальный TG")
    assert len(items) == 1
    assert items[0].game_version == "1.0.60500"
    assert items[0].source_url == "https://t.me/official_romanceclub/6001"
    assert "&" in items[0].body

    app_item = parse_app_store_lookup_json({
        "results": [{
            "version": "1.0.60500",
            "currentVersionReleaseDate": "2026-12-12T10:00:00Z",
            "releaseNotes": "This update brings new episodes for:\n- Maiden of Blackwater",
            "trackViewUrl": "https://apps.apple.com/us/app/id1300588558",
        }]
    })
    assert app_item is not None
    assert app_item.game_version == "1.0.60500"
    assert "Вышли новые серии в историях:" in app_item.body


def test_guides_sync_adds_new_story_new_episodes_skips_unchanged_and_notifies(tmp_path):
    async def _run():
        db_file = tmp_path / "sync_test.db"
        engine = create_async_engine(f"sqlite+aiosqlite:///{db_file.as_posix()}", future=True)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        session_factory = async_sessionmaker(engine, expire_on_commit=False)

        # Seed 1 existing story with 1 episode + 1 subscriber
        async with session_factory() as session:
            user = User(telegram_id=777001, username="tester", first_name="Test", notifications_enabled=True)
            session.add(user)
            story = Story(
                id=50,
                title="Тестовая новелла",
                slug="testovaya-novella",
                description="desc",
                is_published=True,
                guide_source_name="GamesIsArt.ru",
                guide_source_url="https://gamesisart.ru/guide/Romance_Club_Prohozhdenie_Test.html",
            )
            session.add(story)
            await session.flush()
            season = Season(story_id=story.id, number=1, title="Сезон 1")
            session.add(season)
            await session.flush()
            ep1 = Episode(season_id=season.id, number=1, title="Серия 1", is_published=True)
            session.add(ep1)
            await session.flush()
            session.add(Choice(
                episode_id=ep1.id,
                order_index=1,
                scene_title="Старый вопрос",
                text="Старый выбор",
                recommended_option="",
                cost_diamonds=0,
                tags="guide",
            ))
            session.add(Subscription(user_id=user.id, story_id=story.id, is_enabled=True))
            await session.commit()

        url_existing = "https://gamesisart.ru/guide/Romance_Club_Prohozhdenie_Test.html"
        url_new = "https://gamesisart.ru/guide/Romance_Club_Prohozhdenie_Deva_Test.html"

        ep1_html = _ep_html(1, 1, "Начало", '<p>Старый вопрос</p><p class="TextDash">— Старый выбор.</p>')
        ep2_html_v1 = _ep_html(
            1, 2, "Тайна озера",
            '<p>Что ответить незнакомцу?</p>'
            '<p class="TextDash">— Довериться ему (20 к, <span class="TextUp">+1 Слава</span>).</p>'
            '<p class="TextDash">— Уйти молча (<span class="TextUp">+1 Осторожность</span>).</p>'
        )
        new_story_html = _sample_story_html(
            "Дева Чёрных вод",
            _ep_html(1, 1, "Пробуждение", '<p>Выберите наряд:</p><p class="TextDash">— Чёрное платье (30 алмазов).</p>'),
            url_new,
        )

        pages_map = {
            url_existing: _sample_story_html("Тестовая новелла", ep1_html + ep2_html_v1, url_existing),
            url_new: new_story_html,
        }

        def fake_fetcher(url: str):
            import hashlib
            from scripts.gamesisart.discovery import source_key_from_url
            from scripts.gamesisart.parser import PARSER_VERSION
            from bot.services.content_sync import _FetchedStoryPages

            raw = pages_map[url]
            h = hashlib.sha256((PARSER_VERSION + raw).encode("utf-8")).hexdigest()
            return _FetchedStoryPages(
                canonical_url=url,
                source_key=source_key_from_url(url),
                content_hash=h,
                page_urls=[url],
                pages_html={url: raw},
            )

        bot = MagicMock()
        bot.send_message = AsyncMock()

        # Run 1: Should create 1 new story + 1 new episode on existing story + notify subscriber
        rep1 = await ContentSyncService.sync_gamesisart_guides(
            session_factory,
            bot=bot,
            notify_subscribers=True,
            notify_admins=False,
            catalog_urls_override=[url_existing, url_new],
            story_fetcher_override=fake_fetcher,
        )
        assert rep1.stories_created == 1
        assert "Дева Чёрных вод" in rep1.new_story_titles
        assert rep1.episodes_created == 2
        assert rep1.choices_added == 3
        assert "Тестовая новелла" in rep1.updated_stories
        assert bot.send_message.await_count == 1
        user_msg = bot.send_message.await_args.args[1]
        assert "Добавлены новые истории <b>Дева Чёрных вод</b>" in user_msg
        assert "Добавлены новые серии в историю <b>Тестовая новелла</b>" in user_msg

        # Verify choices saved with scene_title
        async with session_factory() as session:
            new_st = await session.scalar(
                select(Story)
                .options(selectinload(Story.seasons).selectinload(Season.episodes).selectinload(Episode.choices))
                .where(Story.title == "Дева Чёрных вод")
            )
            assert new_st is not None
            assert len(new_st.seasons) == 1
            assert len(new_st.seasons[0].episodes) == 1
            ch = new_st.seasons[0].episodes[0].choices[0]
            assert ch.cost_diamonds == 30
            assert "Выберите наряд" in (ch.scene_title or "")

        # Run 2: Same HTML -> must skip both unchanged
        rep2 = await ContentSyncService.sync_gamesisart_guides(
            session_factory,
            bot=bot,
            notify_subscribers=True,
            notify_admins=False,
            catalog_urls_override=[url_existing, url_new],
            story_fetcher_override=fake_fetcher,
        )
        assert rep2.skipped_unchanged == 2
        assert rep2.stories_created == 0
        assert rep2.episodes_created == 0
        assert rep2.choices_added == 0

        # Run 3: Ep 2 of existing story gets an extra choice on GamesIsArt
        ep2_html_v2 = _ep_html(
            1, 2, "Тайна озера",
            '<p>Что ответить незнакомцу?</p>'
            '<p class="TextDash">— Довериться ему (20 к, <span class="TextUp">+1 Слава</span>).</p>'
            '<p class="TextDash">— Уйти молча (<span class="TextUp">+1 Осторожность</span>).</p>'
            '<p class="TextDash">— Задать встречный вопрос (<span class="TextUp">+1 Логика</span>).</p>'
        )
        pages_map[url_existing] = _sample_story_html("Тестовая новелла", ep1_html + ep2_html_v2, url_existing)
        rep3 = await ContentSyncService.sync_gamesisart_guides(
            session_factory,
            bot=bot,
            notify_subscribers=False,
            notify_admins=False,
            catalog_urls_override=[url_existing, url_new],
            story_fetcher_override=fake_fetcher,
        )
        assert rep3.choices_added == 1

        await engine.dispose()

    asyncio.run(_run())


def test_official_news_checker_deduplicates_and_notifies(tmp_path):
    async def _run():
        db_file = tmp_path / "news_test.db"
        engine = create_async_engine(f"sqlite+aiosqlite:///{db_file.as_posix()}", future=True)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        session_factory = async_sessionmaker(engine, expire_on_commit=False)

        async with session_factory() as session:
            session.add(User(telegram_id=888001, username="u1", first_name="U1", notifications_enabled=True))
            session.add(User(telegram_id=888002, username="u2", first_name="U2", notifications_enabled=False))
            await session.commit()

        now_iso = datetime.now(timezone.utc).isoformat()
        tg_html = f"""
        <div class="tgme_widget_message_wrap">
          <div class="tgme_widget_message" data-post="official_romanceclub/9001">
            <div class="tgme_widget_message_text">Алмазная лихорадка стартует сегодня!<br>Все платные выборы бесплатны 48 часов.</div>
            <time datetime="{now_iso}"></time>
          </div>
        </div>
        """
        app_json = {
            "results": [{
                "version": "1.0.99000",
                "currentVersionReleaseDate": now_iso,
                "releaseNotes": "This update brings new episodes for:\n- Heaven's Secret 3",
                "trackViewUrl": "https://apps.apple.com/us/app/id1300588558",
            }]
        }

        class FakeResp:
            def __init__(self, status, text_val="", json_val=None):
                self.status = status
                self._text = text_val
                self._json = json_val

            async def text(self, **kwargs):
                return self._text

            async def json(self, **kwargs):
                return self._json

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        class FakeHttp:
            def get(self, url, **kwargs):
                if "official_romanceclub" in url:
                    return FakeResp(200, text_val=tg_html)
                if "rc_official" in url:
                    return FakeResp(200, text_val="")
                if "itunes.apple.com" in url:
                    return FakeResp(200, json_val=app_json)
                return FakeResp(404)

        bot = MagicMock()
        bot.send_message = AsyncMock()

        rep1 = await ContentSyncService.check_official_news(
            session_factory,
            bot=bot,
            notify_users=True,
            notify_admins=False,
            http_session=FakeHttp(),
        )
        assert rep1.sources_checked == 3
        assert rep1.new_updates_added == 2
        # Only user 888001 (notifications_enabled=True) gets notified
        assert bot.send_message.await_count == 1
        assert bot.send_message.await_args.args[0] == 888001

        # Second check with identical responses -> deduplicated (0 new)
        rep2 = await ContentSyncService.check_official_news(
            session_factory,
            bot=bot,
            notify_users=True,
            notify_admins=False,
            http_session=FakeHttp(),
        )
        assert rep2.new_updates_added == 0
        assert bot.send_message.await_count == 1

        await engine.dispose()

    asyncio.run(_run())


def test_admin_sync_keyboard_and_updates_html_safety():
    kb = _admin_home_keyboard()
    cbs = [btn.callback_data for row in kb.inline_keyboard for btn in row]
    assert "admin:sync:home" in cbs
    assert "admin:content:home" in cbs

    text, sync_kb = _sync_home_payload()
    assert "Автообновление гайдов и новостей" in text
    sync_cbs = [btn.callback_data for row in sync_kb.inline_keyboard for btn in row]
    assert "admin:sync:guides" in sync_cbs
    assert "admin:sync:news" in sync_cbs
    assert "admin:sync:toggle" in sync_cbs


def test_news_processor_filters_noise_and_avoids_duplication():
    merch_post = (
        "В преддверии новогодних праздников особенно приятно выбирать подарки для близких! "
        "Коллекция акриловых фигурок «Кали — Пламя Сансары» пополнилась пятью персонажами."
    )
    fan_video = (
        "Финал «Шифра Шекспира» стал для поклонников истории источником вдохновения для новых "
        "творческих проектов! Сегодня делимся видео, над созданием которого работала команда игроков."
    )
    diamond_rush = (
        "💎 Отличные новости для тех, кто строит планы на выходные! "
        "В «Клубе Романтики» вновь объявляется Алмазная Лихорадка! "
        "Событие продлится 48 часов, все платные выборы будут бесплатны."
    )

    assert is_relevant_game_news(merch_post, "Официальный TG") is False
    assert is_relevant_game_news(fan_video, "Официальный TG") is False
    assert is_relevant_game_news(diamond_rush, "Официальный TG") is True

    title, summary = summarize_news_deterministic(diamond_rush, "Официальный TG")
    assert "алмазная лихорадка" in title.lower()
    assert not summary.lower().startswith(title.lower())
    assert "48 часов" in summary

    tg_noise_html = f"""
    <div class="tgme_widget_message_wrap">
      <div class="tgme_widget_message" data-post="official_romanceclub/101">
        <div class="tgme_widget_message_text">{merch_post}</div>
      </div>
    </div>
    <div class="tgme_widget_message_wrap">
      <div class="tgme_widget_message" data-post="official_romanceclub/102">
        <div class="tgme_widget_message_text">{diamond_rush}</div>
      </div>
    </div>
    """
    parsed = parse_telegram_channel_html(tg_noise_html, "official_romanceclub", "Официальный TG")
    assert len(parsed) == 1
    assert parsed[0].source_url == "https://t.me/official_romanceclub/102"

    cut = _truncate_at_sentence("Первое предложение завершено. Второе очень длинное предложение продолжается здесь.", max_len=35)
    assert cut == "Первое предложение завершено."


def test_admin_guide_report_kept_detailed_while_user_format_is_simple(monkeypatch):
    monkeypatch.setattr(
        "bot.services.content_sync.get_settings",
        lambda: MagicMock(admin_id_set={999001}),
    )

    bot = MagicMock()
    bot.send_message = AsyncMock()
    report = GuideSyncReport(
        stories_created=1,
        seasons_created=2,
        episodes_created=5,
        choices_added=40,
        choices_updated=3,
        new_story_titles=["Дева Чёрных вод"],
        updated_stories={"Шифр Шекспира": ["1.1", "1.2"]},
    )

    asyncio.run(ContentSyncService._notify_admins_guide_report(bot, report))
    assert bot.send_message.await_count == 1
    admin_msg = bot.send_message.await_args.args[1]
    assert "Автообновление гайдов завершено" in admin_msg
    assert "Новых выборов:" in admin_msg

    user_msg = ContentSyncService.format_user_guides_notification(
        report.new_story_titles,
        report.updated_stories,
    )
    assert user_msg == (
        "🆕 Добавлены новые истории <b>Дева Чёрных вод</b>\n"
        "📖 Добавлены новые серии в историю <b>Шифр Шекспира</b>"
    )


def test_long_news_never_produces_truncated_duplicate_headline():
    bingo_raw = (
        "Удалось ли вам догнать воришку благодаря сытному завтраку, получить парик от Сиире "
        "или выиграть уникальный наряд? Пора проверить, каким выдалось для вас ноябрьское обновление! "
        "Мы подготовили для вас бинго из 20 пунктов, посвящённых событиям новых серий."
    )
    title, body = summarize_news_deterministic(bingo_raw, "Официальный TG")
    assert "..." not in title and "…" not in title
    assert title == "🎯 Интерактив «Бинго» по обновлению"
    assert "Удалось ли вам догнать воришку" in body

    # Generic long update sentence without 'бинго' also avoids truncated '...' headline
    month_raw = (
        "Смогли ли вы раскрыть все тайны в новых главах и сохранить отношения с фаворитами? "
        "Декабрьское обновление уже ждёт игроков в приложении."
    )
    m_title, m_body = summarize_news_deterministic(month_raw, "Официальный TG")
    assert "..." not in m_title and "…" not in m_title
    assert m_title == "🚀 Декабрьское обновление"
    assert not m_body.lower().startswith(m_title.lower())

    # Legacy DB post with already-truncated headline gets normalized cleanly
    fixed_title, fixed_body = format_news_entry_parts(
        "Удалось ли вам догнать воришку благодаря сытному завтраку, получить парик от Сиире...",
        bingo_raw,
        "Официальный TG",
    )
    assert fixed_title == "🎯 Интерактив «Бинго» по обновлению"
    assert not fixed_title.endswith(("...", "…"))
    assert not fixed_body.lower().startswith(fixed_title.lower())


def test_seed_only_if_empty_prevents_cold_start_and_repeat_news(tmp_path, monkeypatch):
    from datetime import timedelta

    monkeypatch.setattr(
        "bot.services.content_sync.get_settings",
        lambda: MagicMock(
            admin_id_set={999001},
            notify_users_on_official_news=True,
            notify_admins_on_sync_changes=True,
        ),
    )

    async def _run():
        db_file = tmp_path / "cold_start_news.db"
        engine = create_async_engine(f"sqlite+aiosqlite:///{db_file.as_posix()}", future=True)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        session_factory = async_sessionmaker(engine, expire_on_commit=False)

        async with session_factory() as session:
            session.add(User(telegram_id=888111, username="u1", first_name="U1", notifications_enabled=True))
            await session.commit()

        old_tg_iso = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
        old_app_iso = (datetime.now(timezone.utc) - timedelta(days=20)).isoformat()
        state_html = {
            "tg": f"""
            <div class="tgme_widget_message_wrap">
              <div class="tgme_widget_message" data-post="official_romanceclub/6804">
                <div class="tgme_widget_message_text">Неделя фортуны выходит на финишную прямую!</div>
                <time datetime="{old_tg_iso}"></time>
              </div>
            </div>
            """,
            "app": {
                "results": [{
                    "version": "1.0.60500",
                    "currentVersionReleaseDate": old_app_iso,
                    "releaseNotes": "This update brings new episodes for:\n- Heaven's Secret 3",
                    "trackViewUrl": "https://apps.apple.com/us/app/id1300588558",
                }]
            },
        }

        class FakeResp:
            def __init__(self, status, text_val="", json_val=None):
                self.status = status
                self._text = text_val
                self._json = json_val

            async def text(self, **kwargs):
                return self._text

            async def json(self, **kwargs):
                return self._json

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        class FakeHttp:
            def get(self, url, **kwargs):
                if "official_romanceclub" in url:
                    return FakeResp(200, text_val=state_html["tg"])
                if "rc_official" in url:
                    return FakeResp(200, text_val="")
                if "itunes.apple.com" in url:
                    return FakeResp(200, json_val=state_html["app"])
                return FakeResp(404)

        bot = MagicMock()
        bot.send_message = AsyncMock()

        # 1. Cold start on empty DB (simulates Render restart): seeds DB quietly, sends 0 alerts
        rep1 = await ContentSyncService.check_official_news(
            session_factory,
            bot=bot,
            http_session=FakeHttp(),
            seed_only_if_empty=True,
        )
        assert rep1.new_updates_added == 2
        assert bot.send_message.await_count == 0

        # 2. Same posts checked again -> 0 added, 0 alerts
        rep2 = await ContentSyncService.check_official_news(
            session_factory,
            bot=bot,
            http_session=FakeHttp(),
            seed_only_if_empty=True,
        )
        assert rep2.new_updates_added == 0
        assert bot.send_message.await_count == 0

        # 3. Brand-new post published in official channel AFTER startup -> 1 user + 1 admin alert
        fresh_iso = (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat()
        state_html["tg"] += f"""
        <div class="tgme_widget_message_wrap">
          <div class="tgme_widget_message" data-post="official_romanceclub/6806">
            <div class="tgme_widget_message_text">Алмазная лихорадка стартует прямо сейчас на 48 часов!</div>
            <time datetime="{fresh_iso}"></time>
          </div>
        </div>
        """
        rep3 = await ContentSyncService.check_official_news(
            session_factory,
            bot=bot,
            http_session=FakeHttp(),
            seed_only_if_empty=True,
        )
        assert rep3.new_updates_added == 1
        assert bot.send_message.await_count == 2  # 1 regular user + 1 admin

        # 4. Subsequent check -> must NOT repeat post 6806
        rep4 = await ContentSyncService.check_official_news(
            session_factory,
            bot=bot,
            http_session=FakeHttp(),
            seed_only_if_empty=True,
        )
        assert rep4.new_updates_added == 0
        assert bot.send_message.await_count == 2

        await engine.dispose()

    asyncio.run(_run())
