import asyncio
import pytest
from bot.database.database import AsyncSessionFactory
from bot.handlers.admin_content import _content_home_payload
from bot.services.content_engine.ai_generator import ContentAIEngine
from bot.services.content_engine.topic_generator import AutoContentSuggester, TopicIdea


def test_suggest_topic_ideas():
    async def _test():
        async with AsyncSessionFactory() as session:
            ideas = await AutoContentSuggester.suggest_topic_ideas(session, count=4)
            assert len(ideas) == 4
            for idea in ideas:
                assert isinstance(idea, TopicIdea)
                assert idea.title
                assert idea.topic
                assert idea.main_point
                assert idea.facts
                assert idea.cta
                assert idea.image_concept
    asyncio.run(_test())


def test_get_random_topic():
    async def _test():
        async with AsyncSessionFactory() as session:
            idea = await AutoContentSuggester.get_random_topic(session)
            assert isinstance(idea, TopicIdea)
            assert idea.topic
            assert len(idea.facts) > 0
    asyncio.run(_test())


def test_expand_user_query_character():
    async def _test():
        async with AsyncSessionFactory() as session:
            idea = await AutoContentSuggester.expand_user_query(session, "Люцифер")
            assert "Люцифер" in idea.topic or (idea.character_name and "Люцифер" in idea.character_name)
            assert idea.target_story
            assert idea.main_point
            assert idea.cta
    asyncio.run(_test())


def test_expand_user_query_story():
    async def _test():
        async with AsyncSessionFactory() as session:
            idea = await AutoContentSuggester.expand_user_query(session, "Секрет Небес")
            assert "Секрет Небес" in idea.target_story or "Секрет Небес" in idea.topic
    asyncio.run(_test())


def test_expand_user_query_diamonds():
    async def _test():
        async with AsyncSessionFactory() as session:
            idea = await AutoContentSuggester.expand_user_query(session, "как копить алмазы")
            assert "алмаз" in idea.topic.lower() or "алмаз" in idea.title.lower()
    asyncio.run(_test())


def test_clean_input_strips_technical_labels():
    engine = ContentAIEngine(api_key=None)
    dirty_facts = "Факты:\nВ некоторых сериях не обязательно покупать все платные выборы"
    cleaned = engine._clean_input(dirty_facts)
    assert not cleaned.lower().startswith("факты:")
    assert "В некоторых сериях" in cleaned

    dirty_cta = "СТА: Полный гайд доступен в нашем Telegram-боте!"
    cleaned_cta = engine._clean_input(dirty_cta)
    assert not cleaned_cta.lower().startswith("ста:")
    assert "Полный гайд доступен" in cleaned_cta

    # Generate fallback without raw labels
    result = engine._generate_template_fallback(
        topic="Секреты ветки с Люцифером",
        main_point="В некоторых сериях не обязательно покупать выборы",
        facts="Факты:\nСТА: Полный гайд доступен в нашем Telegram-боте!",
        cta="СТА: Полный гайд доступен в нашем Telegram-боте!",
        target_story="Секрет Небес",
    )
    for plat, v in result.variants.items():
        assert "Факты:" not in v.text
        assert "СТА:" not in v.text


def test_content_home_has_new_autopilot_buttons():
    async def _test():
        text, kb = await _content_home_payload()
        callbacks = [btn.callback_data for row in kb.inline_keyboard for btn in row]
        assert "admin:content:auto_ideas" not in callbacks
        assert "admin:content:db_stories:1" in callbacks
        assert "admin:content:smart_create" in callbacks
        assert "admin:content:trends" in callbacks
        assert "admin:content:gen_image" in callbacks
    asyncio.run(_test())


def test_story_lore_richness():
    from bot.services.content_engine.story_lore import get_story_lore

    # Test exact story
    lore_nile = get_story_lore("Песнь о Красном Ниле")
    assert "Эва" in lore_nile.heroine
    assert "Амен" in lore_nile.key_favorites
    assert "шезму" in lore_nile.heroine.lower() or "шезму" in lore_nile.core_conflict.lower()

    # Test canonical Водяная Лилия
    lore_lily = get_story_lore("Водяная Лилия")
    assert "Райли" in lore_lily.heroine or "Лили" in lore_lily.heroine
    assert "Ксавье" in lore_lily.key_favorites
    assert "Деклан" in lore_lily.key_favorites
    assert "Уиндроуз" in lore_lily.setting or "примор" in lore_lily.setting.lower()

    # Test DB and Thematic lookup for Eden
    lore_eden = get_story_lore("Эдемов сад")
    assert "Доён" in lore_eden.heroine
    assert "Кастиэль" in lore_eden.key_favorites
    assert "Сонхва" in lore_eden.key_favorites


def test_auto_image_url_in_variants():
    async def _test():
        engine = ContentAIEngine(api_key=None)
        res = await engine.generate_variants(
            topic="Секреты ветки с Аменом",
            main_point="Опасная игра с верховным эпистатом в Древнем Египте",
            target_story="Песнь о Красном Ниле",
        )
        assert res.image_url is not None
        assert res.image_url.startswith("http") or "generated_images" in res.image_url
        for plat, var in res.variants.items():
            assert var.image_url == res.image_url
            assert len(var.image_prompt) > 0
    asyncio.run(_test())


def test_db_story_post_and_image_generation_mines_real_db_facts(tmp_path):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from bot.database.models import Base, Character, Choice, Episode, Parameter, RomanceRoute, Season, Story
    from bot.handlers.admin_content import (
        _db_characters_payload,
        _db_stories_payload,
        _db_story_detail_payload,
    )

    async def _test():
        db_file = tmp_path / "db_gen_test.db"
        engine = create_async_engine(f"sqlite+aiosqlite:///{db_file.as_posix()}", future=True)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        sf = async_sessionmaker(engine, expire_on_commit=False)

        async with sf() as session:
            st = Story(
                title="Тайна Алого Ордена",
                slug="tayna-alogo-ordena",
                description="Мрачный детектив о тайном обществе и запретной любви.",
                genre="Детектив, Мистика",
                is_published=True,
                views_count=500,
            )
            session.add(st)
            await session.flush()

            s1 = Season(story_id=st.id, number=1, title="Сезон 1")
            s2 = Season(story_id=st.id, number=2, title="Сезон 2")
            session.add_all([s1, s2])
            await session.flush()

            ep = Episode(season_id=s2.id, number=4, title="Бал в особняке", is_published=True)
            session.add(ep)
            await session.flush()

            session.add_all([
                Parameter(story_id=st.id, title="Хладнокровие"),
                Parameter(story_id=st.id, title="Дерзость"),
            ])
            ch = Character(
                story_id=st.id,
                name="Дамиан Кроу",
                description="Загадочный инквизитор с серебристыми глазами и шрамом.",
                facts="Хранит старинное кольцо Ордена.",
                is_love_interest=True,
            )
            session.add(ch)
            await session.flush()

            session.add(RomanceRoute(
                story_id=st.id,
                character_id=ch.id,
                title="Ветка с Дамианом",
                advice="Соглашайтесь на ночную встречу на крыше и не выдавайте его тайну.",
                important_choices="Сцена в библиотеке во 2 сезоне.",
            ))
            session.add(Choice(
                episode_id=ep.id,
                order_index=1,
                scene_title="Танец в бальном зале",
                text="Пригласить Дамиана на откровенный разговор",
                recommended_option="Открыть тайный архив вместе",
                cost_diamonds=95,
                parameter_changes="+2 Хладнокровие",
                consequence="Укрепит доверие Дамиана перед финалом.",
                is_critical=True,
            ))
            await session.commit()

            # 1. Verify real DB diamond post mining
            dia_idea = await AutoContentSuggester.build_post_idea_for_story(session, st.id, category="diamonds")
            assert dia_idea is not None
            assert "95 💎" in dia_idea.facts or "95 💎" in dia_idea.main_point
            assert "2 сезон 4 серия" in dia_idea.facts

            # 2. Verify real DB stats post mining
            stat_idea = await AutoContentSuggester.build_post_idea_for_story(session, st.id, category="stats")
            assert stat_idea is not None
            assert "Хладнокровие" in stat_idea.topic
            assert "Дерзость" in stat_idea.topic

            # 3. Verify latest episode post mining
            ep_idea = await AutoContentSuggester.build_post_idea_for_story(session, st.id, category="latest_episode")
            assert ep_idea is not None
            assert "2.4" in ep_idea.title
            assert "Бал в особняке" in ep_idea.main_point

            # 4. Verify character + romance route mining
            char_idea = await AutoContentSuggester.build_post_idea_for_story(
                session, st.id, category="favorite", character_id=ch.id
            )
            assert char_idea is not None
            assert "Дамиан Кроу" in char_idea.topic
            assert "ночную встречу на крыше" in char_idea.facts

            # 5. Verify DB image concept incorporates story and custom DB character traits
            built = await AutoContentSuggester.build_image_concept_from_db(
                session, st.id, character_id=ch.id, scene_type="romance"
            )
            assert built is not None
            _, ret_char, concept = built
            assert ret_char is not None and ret_char.id == ch.id
            assert "Дамиан Кроу" in concept.final_prompt
            assert "инквизитор" in concept.final_prompt.lower()

            # 6. Verify admin UI payloads
            list_txt, list_kb = await _db_stories_payload(session, page=1)
            assert "Тайна Алого Ордена" in [b.text.lstrip("📖 ") for r in list_kb.inline_keyboard for b in r]

            det = await _db_story_detail_payload(session, st.id)
            assert det is not None
            assert "95 💎" in det[0]
            det_cbs = [b.callback_data for r in det[1].inline_keyboard for b in r]
            assert f"admin:content:db_gen_post:{st.id}:auto" in det_cbs
            assert f"admin:content:db_gen_img:{st.id}:story" in det_cbs
            assert f"admin:content:db_chars:{st.id}:image" in det_cbs

            chars_pl = await _db_characters_payload(session, st.id, mode="image")
            assert chars_pl is not None
            char_cbs = [b.callback_data for r in chars_pl[1].inline_keyboard for b in r]
            assert f"admin:content:db_gen_char_img:{st.id}:{ch.id}" in char_cbs

        await engine.dispose()

    asyncio.run(_test())

