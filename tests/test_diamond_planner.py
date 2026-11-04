import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from bot.database.models import Base, Character, Choice, Episode, Season, Story
from bot.services.diamond_planner import (
    categorize_choice,
    choice_matches_character,
    get_al_tips_text,
    get_character_diamond_plan,
    get_story_diamond_summary,
    get_top_stories_for_al,
)


def test_categorize_choice():
    # Wardrobe
    assert categorize_choice(30, "Выбираем наряд", "Шелковое платье", "[]", "guide,diamond") == "wardrobe"
    assert categorize_choice(20, None, "Сменим прическу и макияж", "[]", "guide") == "wardrobe"
    assert categorize_choice(15, "Гардероб", "Костюм детектива", "[]", "") == "wardrobe"

    # Romance
    assert categorize_choice(45, "Встреча", "Поцеловать его", "[]", "guide,romance") == "romance"
    assert categorize_choice(50, "В спальне", "Остаться на ночь", '["интимная сцена"]', "guide") == "romance"
    assert categorize_choice(35, None, "Взять за руку", '["+ отношения"]', "") == "romance"

    # Plot
    assert categorize_choice(25, "Осмотр кабинета", "Найти тайник с картой", "[]", "guide,diamond") == "plot"
    assert categorize_choice(0, "Любой выбор", "Бесплатный вариант", "[]", "") == "free"


def test_choice_matches_character():
    # Standard names
    assert choice_matches_character("Амен", "Встреча", "Подойти к Амену", "[]", "") is True
    assert choice_matches_character("Каин", "Окно", "Взглянуть на ангела", '["Каин благодарен"]', "") is True
    assert choice_matches_character("Дмитрий", None, "Разговор", '["+ Дмитрий"]', "") is True

    # Short names with boundaries
    assert choice_matches_character("Сет", None, "Поговорить с Сетом", "[]", "") is True
    assert choice_matches_character("Сет", None, "Изучить новый сеттинг игры", "[]", "") is False  # Word boundary test!

    # Unrelated
    assert choice_matches_character("Люцифер", "В саду", "Мимо прошел Дино", "[]", "") is False


def test_diamond_planner_db_calculations():
    async def _run():
        from bot.database.database import AsyncSessionFactory

        async with AsyncSessionFactory() as session:
            # 1. Test top stories ranking
            top = await get_top_stories_for_al(session, limit=10)
            assert len(top) == 10
            assert top[0]["rank"] == 1
            assert top[0]["total_diamonds"] > 20000
            assert "choices_count" in top[0]

            # 2. Test Story Summary (Story 52: Секрет Небес: Реквием)
            summary = await get_story_diamond_summary(session, story_id=52)
            assert summary is not None
            assert summary.total_diamonds > 10000
            assert summary.wardrobe_diamonds > 0
            assert summary.romance_diamonds > 0
            assert summary.plot_diamonds > 0
            assert summary.diamond_choices_count > 100
            assert len(summary.seasons) >= 1

            # 3. Test Route Plan for Love Interest (Каин: id 129 in story 52)
            plan = await get_character_diamond_plan(session, story_id=52, character_id=129)
            assert plan is not None
            assert plan.character_name == "Каин"
            assert plan.total_route_diamonds > 500
            assert plan.character_choices_count > 10
            assert plan.wardrobe_estimate > 0
            assert plan.full_story_total == summary.total_diamonds

    import asyncio
    asyncio.run(_run())

    import asyncio
    asyncio.run(_run())


def test_al_tips_text():
    tips = get_al_tips_text()
    assert "Алмазной Лихорадки" in tips
    assert "Выбрать всё" in tips
    assert "Чашек Чая" in tips
