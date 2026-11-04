"""Diamond Planner and Diamond Rush (Алмазная Лихорадка) Calculator Service.

Analyzes diamond costs across stories, seasons, episodes, and romance routes.
Provides budget planning, wishlist calculations, and event optimization tips.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from bot.database.models import Character, Choice, Episode, Season, Story


# Keywords indicating wardrobe, hairstyles, makeup, and cosmetic options
WARDROBE_KEYWORDS = [
    "наряд",
    "прическ",
    "причёск",
    "макияж",
    "гардероб",
    "одежд",
    "платье",
    "костюм",
    "образ",
    "аксессуар",
    "украшен",
    "белье",
    "бельё",
    "обувь",
    "тату",
    "комнат",
]

# Keywords indicating romance / intimate interactions
ROMANCE_KEYWORDS = [
    "отношен",
    "интим",
    "поцелу",
    "любов",
    "роман",
    "сердц",
    "чувств",
    "постел",
    "свидан",
    "объят",
]


def categorize_choice(
    cost_diamonds: int,
    scene_title: str | None,
    text: str,
    character_effects: str,
    tags: str,
) -> str:
    """Categorizes a paid choice into 'wardrobe', 'romance', or 'plot'."""
    if cost_diamonds <= 0:
        return "free"

    combined = f"{scene_title or ''} {text} {tags}".lower()
    effects = character_effects.lower()

    # 1. Check wardrobe keywords
    if any(keyword in combined for keyword in WARDROBE_KEYWORDS):
        return "wardrobe"

    # 2. Check romance keywords and tags
    if "romance" in tags.lower():
        return "romance"
    if any(keyword in effects for keyword in ROMANCE_KEYWORDS):
        return "romance"
    if any(keyword in combined for keyword in ROMANCE_KEYWORDS):
        return "romance"

    return "plot"


def choice_matches_character(
    char_name: str,
    scene_title: str | None,
    text: str,
    character_effects: str,
    consequence: str,
) -> bool:
    """Checks if a choice involves a specific character/love interest.

    Uses word boundary check for short names (e.g., Сет, Ли, Мэй) to prevent false positives.
    """
    clean_name = char_name.strip()
    if not clean_name:
        return False

    # For names >= 4 characters, substring match is generally safe
    # For shorter names, use regex word boundaries
    pattern = rf"(?<![а-яёa-z]){re.escape(clean_name[:4].lower())}[а-яёa-z]*(?![а-яёa-z])"
    combined = f"{scene_title or ''} {text} {character_effects} {consequence}".lower()

    if len(clean_name) <= 3:
        # Strict boundary match for short names
        short_pattern = rf"(?<![а-яёa-z]){re.escape(clean_name.lower())}(?:а|у|ом|е|я|ю|ем)?(?![а-яёa-z])"
        return bool(re.search(short_pattern, combined))

    return bool(re.search(pattern, combined))


@dataclass
class StoryDiamondSummary:
    story_id: int
    title: str
    total_diamonds: int
    diamond_choices_count: int
    total_episodes_count: int
    avg_per_episode: int
    wardrobe_diamonds: int
    romance_diamonds: int
    plot_diamonds: int
    seasons: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class FavoriteDiamondPlan:
    story_id: int
    story_title: str
    character_id: int
    character_name: str
    character_status: str
    total_route_diamonds: int
    character_choices_count: int
    route_choices: list[dict[str, Any]] = field(default_factory=list)
    wardrobe_estimate: int = 0
    full_story_total: int = 0
    al_saving_percent: int = 100


async def get_story_diamond_summary(session: AsyncSession, story_id: int) -> StoryDiamondSummary | None:
    """Computes comprehensive diamond cost statistics for a story."""
    story = await session.scalar(
        select(Story)
        .options(
            selectinload(Story.seasons)
            .selectinload(Season.episodes)
            .selectinload(Episode.choices)
        )
        .where(Story.id == story_id)
    )
    if not story:
        return None

    total_diamonds = 0
    diamond_choices_count = 0
    wardrobe_diamonds = 0
    romance_diamonds = 0
    plot_diamonds = 0
    total_episodes = 0
    seasons_summary = []

    for season in sorted(story.seasons, key=lambda s: s.number):
        season_diamonds = 0
        season_choices = 0
        episodes_data = []

        for episode in sorted(season.episodes, key=lambda e: e.number):
            if not episode.is_published:
                continue
            total_episodes += 1
            ep_diamonds = 0
            ep_choices = 0

            for choice in episode.choices:
                if choice.cost_diamonds > 0:
                    ep_diamonds += choice.cost_diamonds
                    ep_choices += 1
                    category = categorize_choice(
                        choice.cost_diamonds,
                        choice.scene_title,
                        choice.text,
                        choice.character_effects,
                        choice.tags,
                    )
                    if category == "wardrobe":
                        wardrobe_diamonds += choice.cost_diamonds
                    elif category == "romance":
                        romance_diamonds += choice.cost_diamonds
                    else:
                        plot_diamonds += choice.cost_diamonds

            season_diamonds += ep_diamonds
            season_choices += ep_choices
            episodes_data.append({
                "episode_id": episode.id,
                "episode_number": episode.number,
                "diamonds": ep_diamonds,
                "choices_count": ep_choices,
            })

        total_diamonds += season_diamonds
        diamond_choices_count += season_choices

        seasons_summary.append({
            "season_id": season.id,
            "season_number": season.number,
            "title": season.title or f"Сезон {season.number}",
            "diamonds": season_diamonds,
            "choices_count": season_choices,
            "episodes_count": len(episodes_data),
            "episodes": episodes_data,
        })

    avg_per_ep = round(total_diamonds / total_episodes) if total_episodes > 0 else 0

    return StoryDiamondSummary(
        story_id=story.id,
        title=story.title,
        total_diamonds=total_diamonds,
        diamond_choices_count=diamond_choices_count,
        total_episodes_count=total_episodes,
        avg_per_episode=avg_per_ep,
        wardrobe_diamonds=wardrobe_diamonds,
        romance_diamonds=romance_diamonds,
        plot_diamonds=plot_diamonds,
        seasons=seasons_summary,
    )


async def get_character_diamond_plan(
    session: AsyncSession,
    story_id: int,
    character_id: int,
) -> FavoriteDiamondPlan | None:
    """Calculates specific diamond budget for a chosen romance route/favorite."""
    character = await session.get(Character, character_id)
    if not character or character.story_id != story_id:
        return None

    story = await session.get(Story, story_id)
    if not story:
        return None

    # Load all choices with episodes and seasons for this story
    stmt = (
        select(Choice, Episode, Season)
        .join(Episode, Choice.episode_id == Episode.id)
        .join(Season, Episode.season_id == Season.id)
        .where(
            Season.story_id == story_id,
            Episode.is_published.is_(True),
            Choice.cost_diamonds > 0,
        )
        .order_by(Season.number, Episode.number, Choice.order_index)
    )
    result = await session.execute(stmt)
    rows = result.all()

    total_route_diamonds = 0
    route_choices = []
    full_story_total = 0
    wardrobe_total = 0

    for choice, episode, season in rows:
        full_story_total += choice.cost_diamonds

        is_wardrobe = categorize_choice(
            choice.cost_diamonds,
            choice.scene_title,
            choice.text,
            choice.character_effects,
            choice.tags,
        ) == "wardrobe"

        if is_wardrobe:
            wardrobe_total += choice.cost_diamonds

        matches = choice_matches_character(
            character.name,
            choice.scene_title,
            choice.text,
            choice.character_effects,
            choice.consequence,
        )

        if matches:
            total_route_diamonds += choice.cost_diamonds
            route_choices.append({
                "choice_id": choice.id,
                "season_number": season.number,
                "episode_number": episode.number,
                "cost_diamonds": choice.cost_diamonds,
                "scene_title": (choice.scene_title or "").strip()[:80],
                "text": choice.text.strip()[:80],
                "effects": choice.character_effects,
            })

    return FavoriteDiamondPlan(
        story_id=story.id,
        story_title=story.title,
        character_id=character.id,
        character_name=character.name,
        character_status=character.status,
        total_route_diamonds=total_route_diamonds,
        character_choices_count=len(route_choices),
        route_choices=route_choices,
        wardrobe_estimate=wardrobe_total,
        full_story_total=full_story_total,
        al_saving_percent=100,
    )


async def get_top_stories_for_al(session: AsyncSession, limit: int = 10) -> list[dict[str, Any]]:
    """Returns stories ranked by total diamond cost (where AL provides maximum benefit)."""
    stmt = (
        select(
            Story.id,
            Story.title,
            func.sum(Choice.cost_diamonds).label("total_diamonds"),
            func.count(Choice.id).label("choices_count"),
            func.count(func.distinct(Episode.id)).label("episodes_count"),
        )
        .join(Season, Season.story_id == Story.id)
        .join(Episode, Episode.season_id == Season.id)
        .join(Choice, Choice.episode_id == Episode.id)
        .where(Story.is_published.is_(True), Choice.cost_diamonds > 0)
        .group_by(Story.id)
        .order_by(func.sum(Choice.cost_diamonds).desc())
        .limit(limit)
    )
    result = await session.execute(stmt)
    rows = result.all()

    top_list = []
    for rank, (story_id, title, total_d, c_count, ep_count) in enumerate(rows, start=1):
        total = int(total_d or 0)
        eps = int(ep_count or 1)
        avg = round(total / eps) if eps > 0 else 0
        top_list.append({
            "rank": rank,
            "story_id": story_id,
            "title": title,
            "total_diamonds": total,
            "choices_count": int(c_count or 0),
            "episodes_count": eps,
            "avg_per_episode": avg,
        })
    return top_list


def get_al_tips_text() -> str:
    """Returns curated expert tips for maximizing efficiency during Diamond Rush."""
    return (
        "💎 <b>Памятка игрока: Как выжать максимум из Алмазной Лихорадки (АЛ)</b>\n\n"
        "✨ <b>Что такое Алмазная Лихорадка?</b>\n"
        "Временное официальное событие в «Клубе Романтики» (обычно длится 48-72 часа), "
        "во время которого <b>все платные выборы, интимные сцены и гардероб стоят 0 💎</b>!\n\n"
        "🎯 <b>Золотые правила экономии:</b>\n"
        "1. <b>Скупайте опцию «Выбрать всё» в гардеробе</b>\n"
        "В новых историях есть кнопка покупки всех нарядов и причесок сразу (стоит до 150 💎). "
        "На АЛ она бесплатна! Купленные наряды навсегда останутся у вас в гардеробе даже после окончания акции.\n\n"
        "2. <b>Проходите самые дорогие новеллы из ТОПа</b>\n"
        "Такие истории, как <i>«Секрет Небес 2 / Реквием»</i>, <i>«Эдемов Сад»</i>, <i>«Бездушная»</i> или <i>«Кали»</i> "
        "требуют более 20 000 💎 на полное прохождение. Именно их выгоднее всего читать на АЛ!\n\n"
        "3. <b>Брать все улучшения отношений</b>\n"
        "Все платные сцены с вашим фаворитом будут бесплатными — вы не упустите ни одной детали сюжета и арта.\n\n"
        "☕ <b>Контроль Чашек Чая:</b>\n"
        "Чашка восстанавливается <b>3 часа 15 минут</b> (максимум 2 бесплатные чашки). "
        "Ставьте таймер и заходите в игру вовремя, чтобы за 48 часов пройти до 30 серий без покупки чая!"
    )
