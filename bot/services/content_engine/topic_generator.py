import random
import re
from dataclasses import dataclass
from typing import Any
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from bot.database.models import Story, Season, Episode, Choice, Parameter, Character, RomanceRoute
from bot.services.content_engine.art_director import ArtDirector, VisualConcept
from bot.services.content_engine.art_prompt_generator import ArtPromptGenerator
from bot.services.content_engine.story_lore import get_story_lore, is_generic_heroine


@dataclass
class TopicIdea:
    id: str
    category: str = "general"
    title: str = ""
    topic: str = ""
    main_point: str = ""
    facts: str = ""
    cta: str = ""
    target_story: str = ""
    character_name: str | None = None
    image_concept: str = ""
    suggested_cta: str | None = None

    def __post_init__(self) -> None:
        if self.suggested_cta and not self.cta:
            self.cta = self.suggested_cta
        if not self.topic and self.title:
            self.topic = self.title
        elif not self.title and self.topic:
            self.title = self.topic


# Fallback knowledge base for top stories and favorites when DB details are sparse
POPULAR_FAVORITES = {
    "Секрет Небес": ["Люцифер", "Мальбонте", "Дино", "Мими", "Энди"],
    "Секрет Небес 2": ["Люцифер", "Мальбонте", "Астарот", "Война", "Голод", "Дино"],
    "Песнь о Красном Ниле": ["Амен", "Ливий", "Сет", "Реммао", "Агния"],
    "Кали: Зов Тьмы": ["Рэйтан", "Амрит Дубей", "Киллан", "Лима"],
    "Кали: Пламя Сансары": ["Кристиан (Тиан)", "Рам Дубей", "Камал", "Доран Басу"],
    "Легенда Ивы": ["Кадзу", "Масамунэ", "Такао", "Сино-Одори"],
    "Тени Сентфора": ["Майкл", "Люк", "Дерек", "Человек в Маске", "Аарон"],
    "Рождённая Луной": ["Виктор Ван Арт", "Макс Фолл", "Бенни Барт"],
    "Я Охочусь на Тебя": ["Александр", "Сэм", "Эллиа", "Рэйчел"],
    "Пси": ["Иво Мартен", "Кей Стоун", "Йонас", "Даниэль"],
    "Покрой меня тьмой": ["Винсент", "Уолтер", "Эллиот"],
}

STAT_PATHS = {
    "Секрет Небес": ("Ангел", "Демон", "Мальбонте (Баланс)"),
    "Секрет Небес 2": ("Хладнокровие", "Темперамент", "Сила"),
    "Песнь о Красном Ниле": ("Честность", "Хитрость", "Признание"),
    "Кали: Зов Тьмы": ("Гнев Богини", "Милость Богини", "Лояльность / Независимость"),
    "Кали: Пламя Сансары": ("Гордость", "Страсть", "Достоинство"),
    "Легенда Ивы": ("Холод", "Страсть", "Жемчужная Лиса / Янтарная Лиса"),
    "Тени Сентфора": ("Смелость", "Осторожность", "Имидж"),
    "Рождённая Луной": ("Стойкость", "Дипломатия"),
    "Я Охочусь на Тебя": ("Логика", "Интуиция", "Авторитет"),
    "Пси": ("Импульс", "Форма", "Вектор"),
}


class AutoContentSuggester:
    """
    Intelligent topic and lore discovery engine that automatically mines
    stories, characters, and choices from the database to generate compelling social posts.
    """

    @staticmethod
    async def get_popular_stories(session: AsyncSession, limit: int = 12) -> list[Story]:
        query = select(Story).where(Story.is_published.is_(True)).order_by(Story.views_count.desc(), Story.id.desc()).limit(limit)
        res = await session.execute(query)
        stories = list(res.scalars().all())
        if not stories:
            query = select(Story).limit(limit)
            res = await session.execute(query)
            stories = list(res.scalars().all())
        return stories

    @staticmethod
    def _clean_snippet(raw: str | None, max_len: int = 120) -> str:
        text = " ".join((raw or "").split()).strip()
        if len(text) <= max_len:
            return text
        cut = text[: max_len - 1].rsplit(" ", 1)[0].rstrip(",;:- ")
        return (cut or text[: max_len - 1]) + "…"

    @classmethod
    async def mine_story_db_context(cls, session: AsyncSession, story: Story) -> dict[str, Any]:
        """Collects real statistics, episodes, expensive/critical choices, stats, and characters from DB."""
        ctx: dict[str, Any] = {
            "seasons_count": 0,
            "episodes_count": 0,
            "latest_season": None,
            "latest_episode": None,
            "latest_episode_title": "",
            "choices_count": 0,
            "paid_choices_count": 0,
            "total_diamonds": 0,
            "top_paid_choices": [],
            "critical_choices": [],
            "db_params": [],
            "characters": [],
            "love_interests": [],
            "romance_routes": {},
        }
        if not story or not getattr(story, "id", None) or story.id <= 0:
            return ctx

        seasons_res = await session.execute(
            select(Season).where(Season.story_id == story.id).order_by(Season.number.asc())
        )
        seasons = list(seasons_res.scalars().all())
        ctx["seasons_count"] = len(seasons)

        ep_rows = list(
            (
                await session.execute(
                    select(Season.number, Episode)
                    .join(Season, Episode.season_id == Season.id)
                    .where(Season.story_id == story.id)
                    .order_by(Season.number.asc(), Episode.number.asc())
                )
            ).all()
        )
        ctx["episodes_count"] = len(ep_rows)
        if ep_rows:
            last_s_num, last_ep = ep_rows[-1]
            ctx["latest_season"] = last_s_num
            ctx["latest_episode"] = last_ep.number
            ctx["latest_episode_title"] = (last_ep.title or "").strip()

        agg_row = (
            await session.execute(
                select(
                    func.count(Choice.id),
                    func.coalesce(func.sum(Choice.cost_diamonds), 0),
                )
                .join(Episode, Choice.episode_id == Episode.id)
                .join(Season, Episode.season_id == Season.id)
                .where(Season.story_id == story.id)
            )
        ).one()
        ctx["choices_count"] = int(agg_row[0] or 0)
        ctx["total_diamonds"] = int(agg_row[1] or 0)

        paid_cnt = await session.scalar(
            select(func.count(Choice.id))
            .join(Episode, Choice.episode_id == Episode.id)
            .join(Season, Episode.season_id == Season.id)
            .where(Season.story_id == story.id, Choice.cost_diamonds > 0)
        )
        ctx["paid_choices_count"] = int(paid_cnt or 0)

        top_paid = list(
            (
                await session.execute(
                    select(Season.number, Episode.number, Choice)
                    .join(Episode, Choice.episode_id == Episode.id)
                    .join(Season, Episode.season_id == Season.id)
                    .where(Season.story_id == story.id, Choice.cost_diamonds > 0)
                    .order_by(Choice.cost_diamonds.desc(), Choice.id.desc())
                    .limit(3)
                )
            ).all()
        )
        ctx["top_paid_choices"] = top_paid

        crit_rows = list(
            (
                await session.execute(
                    select(Season.number, Episode.number, Choice)
                    .join(Episode, Choice.episode_id == Episode.id)
                    .join(Season, Episode.season_id == Season.id)
                    .where(
                        Season.story_id == story.id,
                        (Choice.is_critical.is_(True))
                        | (Choice.consequence != "")
                        | (Choice.parameter_changes != ""),
                    )
                    .order_by(Choice.is_critical.desc(), Choice.cost_diamonds.desc(), Choice.id.desc())
                    .limit(4)
                )
            ).all()
        )
        ctx["critical_choices"] = crit_rows

        param_rows = list(
            (await session.scalars(select(Parameter.title).where(Parameter.story_id == story.id).limit(8))).all()
        )
        ctx["db_params"] = [p.strip() for p in param_rows if p and p.strip()]

        chars = list(
            (
                await session.scalars(
                    select(Character)
                    .where(Character.story_id == story.id)
                    .order_by(Character.is_love_interest.desc(), Character.id.asc())
                )
            ).all()
        )
        ctx["characters"] = chars
        ctx["love_interests"] = [c for c in chars if c.is_love_interest]

        routes = list(
            (await session.scalars(select(RomanceRoute).where(RomanceRoute.story_id == story.id))).all()
        )
        ctx["romance_routes"] = {r.character_id: r for r in routes}
        return ctx

    @classmethod
    async def build_post_idea_for_story(
        cls,
        session: AsyncSession,
        story_id: int,
        category: str = "auto",
        character_id: int | None = None,
    ) -> TopicIdea | None:
        """Builds a post TopicIdea for a specific DB story (and optional character) using live DB records."""
        story = await session.get(Story, story_id)
        if not story:
            return None

        ctx = await cls.mine_story_db_context(session, story)
        target_char: Character | None = None
        if character_id is not None:
            target_char = await session.get(Character, character_id)
            if target_char and target_char.story_id != story.id:
                target_char = None

        chosen_cat = category
        if chosen_cat == "auto":
            available = ["diamonds", "stats", "dilemma", "overview"]
            if ctx["latest_episode"] is not None:
                available.append("latest_episode")
            if ctx["love_interests"] or ctx["characters"] or POPULAR_FAVORITES.get(story.title):
                available.append("favorite")
            chosen_cat = random.choice(available)

        if target_char is not None or chosen_cat == "favorite":
            return await cls._generate_idea_for_category(
                session,
                story,
                "favorite",
                character=target_char,
                ctx=ctx,
            )

        return await cls._generate_idea_for_category(session, story, chosen_cat, ctx=ctx)

    @classmethod
    async def build_image_concept_from_db(
        cls,
        session: AsyncSession,
        story_id: int,
        character_id: int | None = None,
        scene_type: str = "story",
    ) -> tuple[Story, Character | None, VisualConcept] | None:
        """Builds an ArtDirector VisualConcept grounded directly in DB Story/Character/Episode rows."""
        story = await session.get(Story, story_id)
        if not story:
            return None

        ctx = await cls.mine_story_db_context(session, story)
        character: Character | None = None
        if character_id is not None:
            character = await session.get(Character, character_id)
            if character and character.story_id != story.id:
                character = None

        if character:
            topic = f"Ветка с {character.name} в «{story.title}»"
            desc_text = f"{character.description or ''} {character.facts or ''} {story.description or ''}".strip()
        elif scene_type == "diamonds":
            topic = f"Траты алмазов и ключевые сцены в «{story.title}»"
            desc_text = story.description or topic
        elif scene_type == "latest_episode" and ctx["latest_episode"]:
            ep_label = f"{ctx['latest_season']} сезон {ctx['latest_episode']} серия"
            topic = f"Свежая серия ({ep_label}) «{story.title}»"
            desc_text = ctx["latest_episode_title"] or story.description or topic
        else:
            topic = f"Атмосфера и герои «{story.title}»"
            desc_text = story.description or f"История {story.title} ({story.genre or 'романтика'})"

        concept = ArtDirector.create_concept(
            topic=topic,
            text=desc_text,
            target_story=story.title,
        )

        # If DB character isn't in static CANONICAL_FAVORITES, inject DB character traits into the prompt
        if character and character.name not in concept.main_subject:
            char_summary = cls._clean_snippet(character.description or character.facts, 140)
            extra = f"{character.name} ({char_summary})" if char_summary else character.name
            concept.final_prompt = concept.final_prompt.replace("Characters:", f"Characters: {extra},", 1)

        return story, character, concept

    @classmethod
    async def suggest_topic_ideas(cls, session: AsyncSession, count: int = 4) -> list[TopicIdea]:
        """
        Generate a curated list of diverse content ideas across different categories:
        Romance branches, Diamond management, Stat paths, Dilemmas, and Story overviews.
        """
        stories = await cls.get_popular_stories(session, limit=20)
        if not stories:
            return cls._get_static_fallback_ideas(count)

        ideas: list[TopicIdea] = []
        categories = ["favorite", "diamonds", "stats", "latest_episode", "dilemma", "overview"]
        random.shuffle(categories)

        for cat in categories[:count]:
            story = random.choice(stories)
            idea = await cls._generate_idea_for_category(session, story, cat)
            if idea:
                ideas.append(idea)

        # Fill remaining if needed
        while len(ideas) < count:
            story = random.choice(stories)
            idea = await cls._generate_idea_for_category(session, story, "favorite")
            if idea:
                ideas.append(idea)
            else:
                break

        return ideas[:count]

    @classmethod
    async def get_random_topic(cls, session: AsyncSession, category: str | None = None) -> TopicIdea:
        """Get a single rich topic idea immediately in 1 click."""
        stories = await cls.get_popular_stories(session, limit=20)
        story = random.choice(stories) if stories else None
        cat = category or random.choice(["favorite", "diamonds", "stats", "dilemma", "overview"])
        idea = await cls._generate_idea_for_category(session, story, cat) if story else None
        return idea or cls._get_static_fallback_ideas(1)[0]

    @classmethod
    async def expand_user_query(cls, session: AsyncSession, query_text: str) -> TopicIdea:
        """
        Smart parser: Takes any loose keyword, character name, or short phrase
        (e.g., 'Люцифер', 'СН', 'алмазы', 'Амен') and automatically constructs
        a complete, fully structured post package.
        """
        clean_query = query_text.strip()
        lower_query = clean_query.lower()

        # 1. Search for matching character
        norm_query = lower_query.replace("ё", "е")
        char_query = select(Character).options(selectinload(Character.story)).where(
            func.replace(func.lower(Character.name), "ё", "е").contains(norm_query)
        ).limit(1)
        char_res = await session.execute(char_query)
        character = char_res.scalar_one_or_none()

        if character and character.story:
            story = character.story
            ctx = await cls.mine_story_db_context(session, story)
            return cls._build_favorite_idea(
                story,
                character.name,
                character=character,
                romance_route=ctx["romance_routes"].get(character.id),
                ctx=ctx,
            )

        # 2. Search for matching story
        story_query = select(Story).where(
            func.replace(func.lower(Story.title), "ё", "е").contains(norm_query)
        ).limit(1)
        story_res = await session.execute(story_query)
        story = story_res.scalar_one_or_none()

        if story:
            ctx = await cls.mine_story_db_context(session, story)
            # Check if user mentioned stats or diamonds
            if any(w in lower_query for w in ["алмаз", "трат", "цен", "копит", "плат"]):
                return cls._build_diamond_idea(story, ctx=ctx)
            if any(w in lower_query for w in ["стат", "баланс", "путь", "финал"]):
                return cls._build_stats_idea(story, ctx=ctx)
            if any(w in lower_query for w in ["сери", "сезон", "свеж", "нов"]):
                return cls._build_latest_episode_idea(story, ctx=ctx)
            # Default to romance branch or overview
            return await cls._generate_idea_for_category(session, story, "favorite", ctx=ctx) or cls._build_overview_idea(story, ctx=ctx)

        # 3. Check popular lore dicts
        for story_title, favs in POPULAR_FAVORITES.items():
            for f in favs:
                if f.lower() in lower_query or lower_query in f.lower():
                    dummy_story = Story(id=0, title=story_title, genre="Фэнтези, Романтика")
                    return cls._build_favorite_idea(dummy_story, f)

        # 4. Keyword based fallback
        if any(w in lower_query for w in ["алмаз", "копить", "лихорадк", "экономи"]):
            dummy_story = Story(id=0, title="Клуб Романтики", genre="Интерактивные новеллы")
            return TopicIdea(
                id="custom_diamonds",
                category="diamonds",
                title="💎 Гайд: Как эффективно копить и тратить алмазы",
                topic=f"Секреты экономии алмазов: {clean_query}",
                main_point="Гайд для тех, кто хочет брать лучшие сцены с фаворитами и при этом не остаться с нулём алмазов перед новой обновой.",
                facts="• За просмотр рекламы каждые 1.5 часа можно собрать до 30+ алмазов в сутки.\n• Ежедневный вход в игру увеличивает награду вплоть до максимума.\n• Дорогие сюжетные выборы лучше откладывать на Алмазную Лихорадку, а ключевые статы брать сразу.\n• Все цены выборов и точные статы собраны в нашем интерактивном гайде.",
                cta="Откройте нашего бота, чтобы проходить любимые истории без лишних трат!",
                target_story="Клуб Романтики",
                image_concept="Glowing blue diamonds, romantic fantasy atmosphere, Romance Club UI style, cinematic lighting, 8k --ar 4:5",
            )

        # 5. General generic expansion
        return TopicIdea(
            id="custom_expanded",
            category="general",
            title=f"✨ {clean_query.capitalize()}",
            topic=clean_query,
            main_point=f"Подробный разбор и полезные советы по теме: {clean_query}. Всё самое важное для идеального прохождения.",
            facts="• Своевременный выбор правильных вариантов гарантирует высокий результат.\n• Прокачка отношений и баланс статов открывают эксклюзивные сцены.\n• Пошаговые интерактивные развилки по всем сериям доступны в нашем Telegram-боте.",
            cta="Полный интерактивный гайд доступен в нашем Telegram-боте!",
            target_story="",
            image_concept=ArtPromptGenerator.build_art_prompt("", clean_query, category="general", main_point=clean_query),
        )

    @classmethod
    async def _generate_idea_for_category(
        cls,
        session: AsyncSession,
        story: Story | None,
        category: str,
        *,
        character: Character | None = None,
        ctx: dict[str, Any] | None = None,
    ) -> TopicIdea | None:
        if not story:
            return None

        story_ctx = ctx if ctx is not None else await cls.mine_story_db_context(session, story)

        if category == "favorite":
            target_char = character
            if target_char is None:
                chars = story_ctx.get("love_interests") or story_ctx.get("characters") or []
                target_char = random.choice(chars) if chars else None

            if target_char is not None:
                char_name = target_char.name
                route = story_ctx.get("romance_routes", {}).get(target_char.id)
            else:
                known = POPULAR_FAVORITES.get(story.title, [])
                char_name = random.choice(known) if known else "любимым фаворитом"
                route = None

            return cls._build_favorite_idea(
                story,
                char_name,
                character=target_char,
                romance_route=route,
                ctx=story_ctx,
            )

        if category == "diamonds":
            return cls._build_diamond_idea(story, ctx=story_ctx)

        if category == "stats":
            return cls._build_stats_idea(story, ctx=story_ctx)

        if category == "dilemma":
            return cls._build_dilemma_idea(story, ctx=story_ctx)

        if category == "latest_episode":
            return cls._build_latest_episode_idea(story, ctx=story_ctx)

        if category == "overview":
            return cls._build_overview_idea(story, ctx=story_ctx)

        return cls._build_favorite_idea(story, "фаворитом", ctx=story_ctx)

    @classmethod
    def _build_favorite_idea(
        cls,
        story: Story,
        char_name: str,
        *,
        character: Character | None = None,
        romance_route: RomanceRoute | None = None,
        ctx: dict[str, Any] | None = None,
    ) -> TopicIdea:
        lore = get_story_lore(story.title, story.genre or "")
        fav_phrase = f"героем {char_name}" if (" " in char_name or char_name.startswith("Принц") or char_name.startswith("Король")) else char_name
        topic = f"Секреты идеальной ветки: {char_name} в «{story.title}»"

        db_char_desc = cls._clean_snippet(character.description, 170) if (character and character.description) else ""
        db_char_facts = cls._clean_snippet(character.facts, 170) if (character and character.facts) else ""
        route_advice = cls._clean_snippet(romance_route.advice, 170) if (romance_route and romance_route.advice) else ""
        route_choices = cls._clean_snippet(romance_route.important_choices, 160) if (romance_route and romance_route.important_choices) else ""

        if db_char_desc:
            main_point = (
                f"{db_char_desc} Разбираем романтическую ветку с {fav_phrase} в «{story.title}»: "
                f"главные выборы и путь к лучшему финалу."
            )
        else:
            main_point = (
                f"Как выйти на крепкую романтическую ветку с {fav_phrase} в новелле «{story.title}»? "
                f"Разбираем ключевые развилки, скрытые улучшения и как не допустить обидного разрыва отношений."
            )

        fact_lines: list[str] = []
        if db_char_facts:
            fact_lines.append(f"• Из базы бота: {db_char_facts}")
        if route_advice:
            fact_lines.append(f"• Совет по ветке: {route_advice}")
        if route_choices:
            fact_lines.append(f"• Ключевые сцены: {route_choices}")

        heroine_clean = lore.heroine.split("—")[0].split("(")[0].strip() if lore.heroine else ""
        heroine_note = f" Судьба героини {heroine_clean} в ваших руках." if (heroine_clean and not is_generic_heroine(heroine_clean)) else ""
        if len(fact_lines) < 3:
            fact_lines.append(f"• В новелле «{story.title}» каждый диалог с фаворитом может стать решающим.{heroine_note}")
            fact_lines.append("• Не совмещайте параллельные ветки в критических сериях, чтобы избежать ревности и блокировки финала.")
        if ctx and ctx.get("episodes_count"):
            fact_lines.append(f"• В базе бота собраны все {ctx['episodes_count']} сер. новеллы и пошаговые выборы для ветки с {char_name}.")
        else:
            fact_lines.append(f"• Пошаговые цепочки выборов и тайминги для ветки с {char_name} всегда доступны в нашем интерактивном боте.")

        cta = f"Откройте нашего бота, чтобы построить идеальную ветку с {char_name} без сюжетных ошибок!"
        return TopicIdea(
            id=f"fav_{story.id}_{random.randint(100, 999)}",
            category="❤️ Ветка с фаворитом",
            title=f"❤️ Ветка: {char_name} — {story.title}",
            topic=topic,
            main_point=main_point,
            facts="\n".join(fact_lines[:4]),
            cta=cta,
            target_story=story.title,
            character_name=char_name,
            image_concept=ArtPromptGenerator.build_art_prompt(
                story_title=story.title,
                topic=topic,
                category="favorite",
                character_name=char_name,
                main_point=main_point,
            ),
        )

    @classmethod
    def _build_diamond_idea(cls, story: Story, *, ctx: dict[str, Any] | None = None) -> TopicIdea:
        lore = get_story_lore(story.title, story.genre or "")
        favs = ", ".join(lore.key_favorites[:3]) if lore.key_favorites else "фаворитами"
        topic = f"Траты алмазов в «{story.title}»: на что реально стоит копить?"

        top_paid = (ctx or {}).get("top_paid_choices") or []
        total_diamonds = (ctx or {}).get("total_diamonds") or 0
        paid_count = (ctx or {}).get("paid_choices_count") or 0

        if paid_count > 0:
            main_point = (
                f"По данным гайда «{story.title}» в базе собрано {paid_count} платных выборов "
                f"(суммарно около {total_diamonds} 💎). Показываем самые дорогие сцены и что из них обязательно к покупке."
            )
        else:
            main_point = (
                f"Разбираемся, какие платные решения в новелле «{story.title}» действительно меняют сюжет "
                f"и дают статы, а на чём можно спокойно сэкономить без ущерба для финала."
            )

        fact_lines: list[str] = []
        for s_num, ep_num, ch in top_paid[:3]:
            scene = cls._clean_snippet(ch.scene_title or ch.text, 75)
            opt = cls._clean_snippet(ch.recommended_option, 55)
            detail = f"{scene} → {opt}" if opt else scene
            fact_lines.append(f"• {s_num} сезон {ep_num} серия ({ch.cost_diamonds} 💎): {detail}")

        if not fact_lines:
            fact_lines.extend([
                f"• В истории «{story.title}» ключевые платные выборы спасают союзников и авторитет героини.",
                "• Дорогие наряды и украшения часто приносят скрытые характеристики — проверяйте гайд перед покупкой!",
                f"• Сюжетные романтические сцены с ключевыми персонажами — {favs} — существенно углубляют любовные линии.",
            ])
        fact_lines.append("• Интерактивная база бота подсказывает точную стоимость в алмазах и эффект каждого выбора заранее.")

        cta = "Сверяйтесь с гайдами в нашем боте и тратьте алмазы с максимальной пользой!"
        return TopicIdea(
            id=f"dia_{story.id}_{random.randint(100, 999)}",
            category="💎 Алмазы и экономия",
            title=f"💎 Разбор трат: «{story.title}»",
            topic=topic,
            main_point=main_point,
            facts="\n".join(fact_lines[:4]),
            cta=cta,
            target_story=story.title,
            image_concept=ArtPromptGenerator.build_art_prompt(
                story_title=story.title,
                topic=topic,
                category="diamonds",
                main_point=main_point,
            ),
        )

    @classmethod
    def _build_stats_idea(cls, story: Story, *, ctx: dict[str, Any] | None = None) -> TopicIdea:
        lore = get_story_lore(story.title, story.genre or "")
        db_params = (ctx or {}).get("db_params") or []
        if len(db_params) >= 2:
            stats = tuple(db_params[:3])
        else:
            stats = lore.stat_paths if lore.stat_paths else STAT_PATHS.get(story.title, ("Путь Разума", "Путь Чувств", "Авторитет"))
        stats_str = " / ".join(stats[:2])
        topic = f"Путь {stats[0]} или {stats[1]}: баланс статов в «{story.title}»"
        heroine_clean = lore.heroine.split("—")[0].split("(")[0].strip() if lore.heroine else ""
        heroine_desc = f" {heroine_clean}" if (heroine_clean and not is_generic_heroine(heroine_clean)) else ""
        main_point = (
            f"В новелле «{story.title}» правильное распределение характеристик решает судьбу героини{heroine_desc}. "
            f"Разбираем главные развилки и проверки статов: {', '.join(stats)}."
        )

        fact_lines: list[str] = []
        crit_rows = (ctx or {}).get("critical_choices") or []
        for s_num, ep_num, ch in crit_rows[:2]:
            if ch.parameter_changes or ch.recommended_option:
                effect = cls._clean_snippet(ch.parameter_changes or ch.consequence, 70)
                rec = cls._clean_snippet(ch.recommended_option or ch.scene_title or ch.text, 65)
                if effect:
                    fact_lines.append(f"• {s_num}с {ep_num}с: «{rec}» ({effect})")
        fact_lines.append("• Проверки статов на финалах сезонов не прощают нехватки даже 1–2 баллов.")
        if lore.core_conflict:
            fact_lines.append(f"• Сюжетный вызов истории: {lore.core_conflict}.")
        fact_lines.append("• Все точные реплики для накопления максимума характеристик отмечены в нашем интерактивном боте.")

        cta = f"Узнайте правильный путь для новеллы «{story.title}» в нашем Telegram-боте!"
        return TopicIdea(
            id=f"stat_{story.id}_{random.randint(100, 999)}",
            category="⚖️ Баланс и статы",
            title=f"⚖️ Статы: {stats_str} — {story.title}",
            topic=topic,
            main_point=main_point,
            facts="\n".join(fact_lines[:4]),
            cta=cta,
            target_story=story.title,
            image_concept=ArtPromptGenerator.build_art_prompt(
                story_title=story.title,
                topic=topic,
                category="stats",
                main_point=main_point,
            ),
        )

    @classmethod
    def _build_dilemma_idea(cls, story: Story, *, ctx: dict[str, Any] | None = None) -> TopicIdea:
        lore = get_story_lore(story.title, story.genre or "")
        crit_rows = (ctx or {}).get("critical_choices") or []
        topic = f"Главная дилемма в «{story.title}»: правильный ли выбор вы сделали?"

        fact_lines: list[str] = []
        if crit_rows:
            s_num, ep_num, top_crit = crit_rows[0]
            scene_txt = cls._clean_snippet(top_crit.scene_title or top_crit.text, 95)
            rec_txt = cls._clean_snippet(top_crit.recommended_option, 70)
            cons_txt = cls._clean_snippet(top_crit.consequence or top_crit.parameter_changes, 85)
            main_point = (
                f"Критическая развилка из гайда «{story.title}» ({s_num} сезон {ep_num} серия): {scene_txt} "
                f"Разбираем последствия и оптимальный вариант."
            )
            if rec_txt:
                fact_lines.append(f"• Лучший выбор по гайду: «{rec_txt}»" + (f" ({top_crit.cost_diamonds} 💎)" if top_crit.cost_diamonds else " (бесплатно)"))
            if cons_txt:
                fact_lines.append(f"• Последствия: {cons_txt}")
        else:
            main_point = (
                f"В новелле «{story.title}» наступает момент, когда эмоции зашкаливают, а цена ошибки смертельно высока: {lore.dramatic_dilemma} "
                f"Разбираем последствия каждого решения."
            )

        fact_lines.append(f"• Ключевой конфликт новеллы: {lore.core_conflict}.")
        fact_lines.append("• Подробные схемы выборов и скрытых последствий доступны прямо в нашем боте.")
        cta = "А какой выбор сделали вы? Делитесь в комментариях и сверяйтесь с гайдом в боте!"
        return TopicIdea(
            id=f"dil_{story.id}_{random.randint(100, 999)}",
            category="🎭 Сюжетная развилка",
            title=f"🎭 Сложный выбор: «{story.title}»",
            topic=topic,
            main_point=main_point,
            facts="\n".join(fact_lines[:4]),
            cta=cta,
            target_story=story.title,
            image_concept=ArtPromptGenerator.build_art_prompt(
                story_title=story.title,
                topic=topic,
                category="dilemma",
                main_point=main_point,
            ),
        )

    @classmethod
    def _build_latest_episode_idea(cls, story: Story, *, ctx: dict[str, Any] | None = None) -> TopicIdea:
        ctx = ctx or {}
        s_num = ctx.get("latest_season") or 1
        ep_num = ctx.get("latest_episode") or 1
        ep_title = ctx.get("latest_episode_title") or ""
        ep_badge = f"{s_num} сезон {ep_num} серия" + (f" «{ep_title}»" if ep_title else "")
        topic = f"Разбор свежей серии «{story.title}» — {s_num}с {ep_num}с"
        total_ep = ctx.get("episodes_count") or ep_num
        paid_cnt = ctx.get("paid_choices_count") or 0
        total_d = ctx.get("total_diamonds") or 0

        main_point = (
            f"Готовый разбор серии {ep_badge} из новеллы «{story.title}»! "
            f"Какие выборы дают статы, что влияет на ветки с фаворитами и сколько алмазов стоит приготовить."
        )
        fact_lines: list[str] = [f"• В гайде уже доступны {total_ep} серий истории «{story.title}»."]
        if paid_cnt:
            fact_lines.append(f"• В базе разобрано {paid_cnt} платных решений суммарно на {total_d} 💎.")
        top_paid = ctx.get("top_paid_choices") or []
        if top_paid:
            ps, pe, pch = top_paid[0]
            scene = cls._clean_snippet(pch.scene_title or pch.text, 70)
            fact_lines.append(f"• Самая дорогая сцена ({ps}с {pe}с, {pch.cost_diamonds} 💎): {scene}")
        fact_lines.append("• Открывайте интерактивное прохождение в нашем боте, чтобы не пропустить ни одного стата.")

        cta = f"Все выборы серии {s_num}.{ep_num} новеллы «{story.title}» уже ждут вас в боте!"
        return TopicIdea(
            id=f"ep_{story.id}_{random.randint(100, 999)}",
            category="🎬 Свежая серия",
            title=f"🎬 Серия {s_num}.{ep_num}: «{story.title}»",
            topic=topic,
            main_point=main_point,
            facts="\n".join(fact_lines[:4]),
            cta=cta,
            target_story=story.title,
            image_concept=ArtPromptGenerator.build_art_prompt(
                story_title=story.title,
                topic=topic,
                category="update",
                main_point=main_point,
            ),
        )

    @classmethod
    def _build_overview_idea(cls, story: Story, *, ctx: dict[str, Any] | None = None) -> TopicIdea:
        lore = get_story_lore(story.title, story.genre or "")
        ctx = ctx or {}
        topic = f"Почему стоит пройти «{story.title}» — обзор и гайд"
        heroine_clean = lore.heroine.split("—")[0].split("(")[0].strip() if lore.heroine else ""
        heroine_part = ""
        if heroine_clean and not is_generic_heroine(heroine_clean):
            if heroine_clean.lower() not in lore.compelling_pitch.lower():
                heroine_part = f" В центре сюжета — {lore.heroine}."

        db_story_desc = cls._clean_snippet(story.description, 220) if story.description else ""
        main_point = (db_story_desc or f"{lore.compelling_pitch}{heroine_part}").strip()

        db_chars = [c.name for c in (ctx.get("love_interests") or ctx.get("characters") or [])[:4]]
        favs_sample = ", ".join(db_chars) if db_chars else (
            ", ".join(lore.key_favorites[:3]) if lore.key_favorites else "яркие фавориты"
        )
        facts_lines: list[str] = []
        if ctx.get("seasons_count") and ctx.get("episodes_count"):
            facts_lines.append(
                f"• Объём в базе: {ctx['seasons_count']} сез., {ctx['episodes_count']} сер., {ctx.get('choices_count', 0)} выборов."
            )
        facts_lines.append(f"• Сеттинг и атмосфера: {lore.setting}.")
        facts_lines.append(f"• Романтические линии и герои: {favs_sample}.")
        facts_lines.append("• С интерактивным гайдом в нашем боте прохождение станет лёгким и без потерь статов!")

        cta = f"Начните играть в «{story.title}» вместе с нашим ботом-помощником!"
        return TopicIdea(
            id=f"over_{story.id}_{random.randint(100, 999)}",
            category="📖 Обзор новеллы",
            title=f"📖 Обзор: «{story.title}»",
            topic=topic,
            main_point=main_point,
            facts="\n".join(facts_lines[:4]),
            cta=cta,
            target_story=story.title,
            image_concept=ArtPromptGenerator.build_art_prompt(
                story_title=story.title,
                topic=topic,
                category="overview",
                main_point=main_point,
            ),
        )

    @staticmethod
    def _get_static_fallback_ideas(count: int = 4) -> list[TopicIdea]:
        fallbacks = [
            TopicIdea(
                id="fallback_lucifer",
                category="❤️ Ветка с фаворитом",
                title="❤️ Ветка: Люцифер (Секрет Небес)",
                topic="Секреты идеальной ветки с Люцифером в СН",
                main_point="Как растопить сердце властного сына Сатаны, не потерять признание и выйти на счастливый финал.",
                facts="• В 1 сезоне важно забирать сцены тренировок и диалоги на крыше.\n• Не берите романтические сцены с Дино, чтобы не заблокировать ветку.\n• Пошаговое руководство доступно в нашем боте!",
                cta="Откройте нашего бота, чтобы увидеть полное прохождение ветки с Люцифером!",
                target_story="Секрет Небес",
                character_name="Люцифер",
                image_concept="Lucifer from Heaven's Secret, glowing red demon wings, handsome demonic gaze, cinematic lighting, 8k --ar 4:5",
            ),
            TopicIdea(
                id="fallback_amen",
                category="❤️ Ветка с фаворитом",
                title="❤️ Ветка: Амен (Песнь о Красном Ниле)",
                topic="Как спастись от гнева верховного эпистата Амена в ПОКН",
                main_point="Разбор опасных развилок и романтических взаимодействий с Аменом для чернокнижницы Эвы.",
                facts="• Держите баланс между скрытностью и сближением с охотниками.\n• Все скрытые реакции Амена подробно расписаны в гайде бота.",
                cta="Сверяйтесь с нашим Telegram-ботом, чтобы не попасться эпистату!",
                target_story="Песнь о Красном Ниле",
                character_name="Амен",
                image_concept="Amen epistat from Song of the Crimson Nile, white hair, ancient Egyptian aesthetic, dramatic sunset, 8k --ar 4:5",
            ),
            TopicIdea(
                id="fallback_kazu",
                category="❤️ Ветка с фаворитом",
                title="❤️ Ветка: Кадзу (Легенда Ивы)",
                topic="Кадзу: почему ветка с ним считается одной из лучших в КР",
                main_point="Тонкий психологизм, сдержанная забота и ключевые развилки в отношениях с ниндзя клана Синоби.",
                facts="• Доверие Кадзу выстраивается постепенно через уважение к его выбору.\n• Полный путь синоби описан в нашем интерактивном путеводителе.",
                cta="Полный гайд по «Легенде Ивы» ждёт вас в нашем боте!",
                target_story="Легенда Ивы",
                character_name="Кадзу",
                image_concept="Kazu shinobi from Legend of the Willow, bamboo forest at night, moonlight, Japanese aesthetic, 8k --ar 4:5",
            ),
            TopicIdea(
                id="fallback_diamonds",
                category="💎 Алмазы и экономия",
                title="💎 Гайд: Экономия алмазов в Клубе Романтики",
                topic="Как проходить новеллы без доната и копить тысячи алмазов",
                main_point="Рабочие лайфхаки для подготовки к Алмазной Лихорадке и правильного распределения ресурсов.",
                facts="• Регулярный сбор наград за просмотр рекламы каждые 1.5 часа.\n• Использование гайдов бота, чтобы не платить за пустые выборы.",
                cta="Читайте с удовольствием и пользуйтесь нашими бесплатными гайдами!",
                target_story="Клуб Романтики",
                image_concept="Shining blue diamonds, magic glow, fantasy romance style, 8k --ar 4:5",
            ),
        ]
        return fallbacks[:count]
