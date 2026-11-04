"""Handlers for Diamond Rush Calculator and Route Planner."""

from __future__ import annotations

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from bot.database.database import AsyncSessionFactory
from bot.database.models import Character, Season, Story
from bot.database.repositories import content
from bot.handlers.common import ensure_user_from_callback, ensure_user_from_message
from bot.keyboards.diamonds import (
    diamonds_character_plan_kb,
    diamonds_characters_kb,
    diamonds_hub_kb,
    diamonds_seasons_kb,
    diamonds_stories_kb,
    diamonds_story_menu_kb,
    diamonds_tips_kb,
    diamonds_top_kb,
)
from bot.services.diamond_planner import (
    get_al_tips_text,
    get_character_diamond_plan,
    get_story_diamond_summary,
    get_top_stories_for_al,
)

router = Router(name="diamonds")


@router.message(Command("diamonds", "diamond", "al"))
async def cmd_diamonds(message: Message) -> None:
    await ensure_user_from_message(message)
    text = (
        "💎 <b>Калькулятор Алмазной Лихорадки (Diamond Planner)</b>\n\n"
        "Планируйте траты, рассчитывайте бюджет на любимых фаворитов "
        "и узнавайте, сколько алмазов вы сэкономите во время официальной акции <b>Алмазная Лихорадка</b>!\n\n"
        "✨ <b>Доступные функции:</b>\n"
        "• <b>Расчет по новеллам</b> — полная стоимость всех серий и сезонов\n"
        "• <b>Калькулятор ветки</b> — сколько 💎 нужно на конкретного фаворита\n"
        "• <b>Разбивка затрат</b> — гардероб vs романтика vs сюжет\n"
        "• <b>ТОП-10 историй</b> — самые дорогие новеллы, которые выгоднее всего проходить на АЛ\n\n"
        "Выберите действие ниже:"
    )
    await message.answer(text, reply_markup=diamonds_hub_kb())


@router.callback_query(F.data == "al:hub")
async def cb_diamonds_hub(callback: CallbackQuery) -> None:
    await ensure_user_from_callback(callback)
    text = (
        "💎 <b>Калькулятор Алмазной Лихорадки (Diamond Planner)</b>\n\n"
        "Планируйте траты, рассчитывайте бюджет на любимых фаворитов "
        "и узнавайте, сколько алмазов вы сэкономите во время официальной акции <b>Алмазная Лихорадка</b>!\n\n"
        "✨ <b>Доступные функции:</b>\n"
        "• <b>Расчет по новеллам</b> — полная стоимость всех серий и сезонов\n"
        "• <b>Калькулятор ветки</b> — сколько 💎 нужно на конкретного фаворита\n"
        "• <b>Разбивка затрат</b> — гардероб vs романтика vs сюжет\n"
        "• <b>ТОП-10 историй</b> — самые выгодные для АЛ новеллы\n\n"
        "Выберите действие ниже:"
    )
    if callback.message:
        await callback.message.edit_text(text, reply_markup=diamonds_hub_kb())
    await callback.answer()


@router.callback_query(F.data.startswith("al:stories:"))
async def cb_diamonds_stories(callback: CallbackQuery) -> None:
    await ensure_user_from_callback(callback)
    page_str = callback.data.split(":")[-1] if callback.data else "1"
    page = int(page_str) if page_str.isdigit() else 1

    async with AsyncSessionFactory() as session:
        stories, total_pages = await content.list_stories(session, page=page)

    text = (
        f"📖 <b>Выберите новеллу для расчета алмазов</b> (Страница {page}/{total_pages}):\n\n"
        "Бот покажет общую стоимость прохождения, траты по сезонам "
        "и позволит рассчитать бюджет на любого фаворита."
    )
    if callback.message:
        await callback.message.edit_text(text, reply_markup=diamonds_stories_kb(stories, page, total_pages))
    await callback.answer()


@router.callback_query(F.data == "al:top")
async def cb_diamonds_top(callback: CallbackQuery) -> None:
    await ensure_user_from_callback(callback)
    async with AsyncSessionFactory() as session:
        top_stories = await get_top_stories_for_al(session, limit=10)

    lines = [
        "🏆 <b>ТОП-10 самых дорогих новелл в «Клубе Романтики»</b>\n",
        "<i>Именно эти истории выгоднее всего проходить во время Алмазной Лихорадки:</i>\n",
    ]
    for s in top_stories:
        lines.append(
            f"<b>#{s['rank']} {s['title']}</b>\n"
            f"   💎 Всего: <b>{s['total_diamonds']:,} 💎</b> ({s['choices_count']} платных выборов)\n"
            f"   📊 В среднем за серию: ~<b>{s['avg_per_episode']} 💎</b>\n"
        )

    text = "\n".join(lines).replace(",", " ")
    if callback.message:
        await callback.message.edit_text(text, reply_markup=diamonds_top_kb(top_stories))
    await callback.answer()


@router.callback_query(F.data == "al:tips")
async def cb_diamonds_tips(callback: CallbackQuery) -> None:
    await ensure_user_from_callback(callback)
    text = get_al_tips_text()
    if callback.message:
        await callback.message.edit_text(text, reply_markup=diamonds_tips_kb())
    await callback.answer()


@router.callback_query(F.data.startswith("al:story:"))
async def cb_diamonds_story(callback: CallbackQuery) -> None:
    await ensure_user_from_callback(callback)
    raw_id = callback.data.split(":")[-1] if callback.data else "0"
    story_id = int(raw_id) if raw_id.isdigit() else 0

    async with AsyncSessionFactory() as session:
        summary = await get_story_diamond_summary(session, story_id)
        if not summary:
            await callback.answer("История не найдена", show_alert=True)
            return

        # Check if story has characters
        chars_count = await session.scalar(
            select(Character.id).where(Character.story_id == story_id).limit(1)
        )

    text = (
        f"💎 <b>Калькулятор алмазов: «{summary.title}»</b>\n\n"
        f"📊 <b>Общая статистика:</b>\n"
        f"• Всего на историю: <b>{summary.total_diamonds:,} 💎</b>\n"
        f"• Платного контента: <b>{summary.diamond_choices_count}</b> выборов в {summary.total_episodes_count} сериях\n"
        f"• В среднем на серию: ~<b>{summary.avg_per_episode} 💎</b>\n\n"
        f"🎯 <b>Разбивка затрат:</b>\n"
        f"• 👗 Гардероб (наряды, прически, макияж): <b>{summary.wardrobe_diamonds:,} 💎</b>\n"
        f"• ❤️ Романтика и сцены с фаворитами: <b>{summary.romance_diamonds:,} 💎</b>\n"
        f"• 📜 Сюжетные развилки и статы: <b>{summary.plot_diamonds:,} 💎</b>\n\n"
        f"🎉 <b>Экономия на Алмазной Лихорадке:</b>\n"
        f"Вы экономите <b>100%</b> — все <b>{summary.total_diamonds:,} 💎</b> достанутся вам бесплатно!\n\n"
        f"<i>Выберите действие:</i>"
    ).replace(",", " ")

    if callback.message:
        await callback.message.edit_text(text, reply_markup=diamonds_story_menu_kb(story_id, bool(chars_count)))
    await callback.answer()


@router.callback_query(F.data.startswith("al:chars:"))
async def cb_diamonds_characters(callback: CallbackQuery) -> None:
    await ensure_user_from_callback(callback)
    raw_id = callback.data.split(":")[-1] if callback.data else "0"
    story_id = int(raw_id) if raw_id.isdigit() else 0

    async with AsyncSessionFactory() as session:
        story = await session.get(Story, story_id)
        chars = list((await session.scalars(
            select(Character)
            .where(Character.story_id == story_id)
            .order_by(Character.is_love_interest.desc(), Character.name)
        )).all())

    if not chars:
        await callback.answer("В этой истории пока нет списка персонажей", show_alert=True)
        return

    story_title = story.title if story else "истории"
    text = (
        f"❤️ <b>Калькулятор ветки: «{story_title}»</b>\n\n"
        "Выберите вашего фаворита, чтобы рассчитать точную стоимость любовной линии:"
    )
    if callback.message:
        await callback.message.edit_text(text, reply_markup=diamonds_characters_kb(story_id, chars))
    await callback.answer()


@router.callback_query(F.data.startswith("al:plan:"))
async def cb_diamonds_character_plan(callback: CallbackQuery) -> None:
    await ensure_user_from_callback(callback)
    parts = callback.data.split(":") if callback.data else []
    if len(parts) < 4:
        await callback.answer()
        return

    story_id = int(parts[2])
    character_id = int(parts[3])

    async with AsyncSessionFactory() as session:
        plan = await get_character_diamond_plan(session, story_id, character_id)

    if not plan:
        await callback.answer("Персонаж не найден", show_alert=True)
        return

    text = (
        f"❤️ <b>План прохождения ветки с {plan.character_name}</b>\n"
        f"📖 Новелла: <i>«{plan.story_title}»</i>\n"
        f"👤 Статус: <i>{plan.character_status}</i>\n\n"
        f"💎 <b>Бюджет любовной линии:</b>\n"
        f"• Личные сцены и улучшения: <b>{plan.total_route_diamonds:,} 💎</b> ({plan.character_choices_count} платных сцен)\n"
        f"• Полный гардероб новеллы: <b>{plan.wardrobe_estimate:,} 💎</b>\n"
        f"• Итого с нарядами: <b>{plan.total_route_diamonds + plan.wardrobe_estimate:,} 💎</b>\n\n"
        f"🎉 <b>Выгода Алмазной Лихорадки:</b>\n"
        f"Во время АЛ вы сэкономите <b>{plan.total_route_diamonds:,} 💎</b> на романтике с {plan.character_name}!\n\n"
        f"<i>Нажмите «Показать платные сцены», чтобы увидеть список серий с тратами.</i>"
    ).replace(",", " ")

    if callback.message:
        await callback.message.edit_text(
            text,
            reply_markup=diamonds_character_plan_kb(story_id, character_id, showing_list=False),
        )
    await callback.answer()


@router.callback_query(F.data.startswith("al:list:"))
async def cb_diamonds_character_list(callback: CallbackQuery) -> None:
    await ensure_user_from_callback(callback)
    parts = callback.data.split(":") if callback.data else []
    if len(parts) < 4:
        await callback.answer()
        return

    story_id = int(parts[2])
    character_id = int(parts[3])

    async with AsyncSessionFactory() as session:
        plan = await get_character_diamond_plan(session, story_id, character_id)

    if not plan:
        await callback.answer("Персонаж не найден", show_alert=True)
        return

    lines = [
        f"📋 <b>Платные сцены с {plan.character_name}</b> (Всего: {plan.total_route_diamonds} 💎):\n"
    ]

    if not plan.route_choices:
        lines.append("<i>В базе пока нет прямых платных сцен с именем этого персонажа.</i>")
    else:
        # Show top 12 scenes
        for item in plan.route_choices[:12]:
            s_num = item["season_number"]
            e_num = item["episode_number"]
            cost = item["cost_diamonds"]
            title = item["scene_title"] or item["text"]
            lines.append(f"• <b>С{s_num} Э{e_num}</b> ({cost} 💎): {title[:45]}...")

        if len(plan.route_choices) > 12:
            lines.append(f"\n<i>...и еще {len(plan.route_choices) - 12} сцен в последующих сериях.</i>")

    text = "\n".join(lines)
    if callback.message:
        await callback.message.edit_text(
            text,
            reply_markup=diamonds_character_plan_kb(story_id, character_id, showing_list=True),
        )
    await callback.answer()


@router.callback_query(F.data.startswith("al:seasons:"))
async def cb_diamonds_seasons(callback: CallbackQuery) -> None:
    await ensure_user_from_callback(callback)
    raw_id = callback.data.split(":")[-1] if callback.data else "0"
    story_id = int(raw_id) if raw_id.isdigit() else 0

    async with AsyncSessionFactory() as session:
        summary = await get_story_diamond_summary(session, story_id)

    if not summary:
        await callback.answer("История не найдена", show_alert=True)
        return

    lines = [
        f"📚 <b>Траты по сезонам: «{summary.title}»</b>\n",
        f"Всего: <b>{summary.total_diamonds} 💎</b> в {summary.total_episodes_count} сериях.\n",
    ]
    for s in summary.seasons:
        num = s["season_number"]
        cost = s["diamonds"]
        eps = s["episodes_count"]
        lines.append(f"• <b>Сезон {num}</b>: <b>{cost} 💎</b> ({eps} серий)")

    lines.append("\n<i>Нажмите на сезон ниже, чтобы посмотреть траты по каждой серии:</i>")
    text = "\n".join(lines)

    if callback.message:
        await callback.message.edit_text(text, reply_markup=diamonds_seasons_kb(story_id, summary.seasons))
    await callback.answer()


@router.callback_query(F.data.startswith("al:season_ep:"))
async def cb_diamonds_season_episodes(callback: CallbackQuery) -> None:
    await ensure_user_from_callback(callback)
    parts = callback.data.split(":") if callback.data else []
    if len(parts) < 4:
        await callback.answer()
        return

    story_id = int(parts[2])
    season_id = int(parts[3])

    async with AsyncSessionFactory() as session:
        season = await session.scalar(
            select(Season)
            .options(selectinload(Season.episodes).selectinload(Episode.choices), selectinload(Season.story))
            .where(Season.id == season_id)
        )

    if not season:
        await callback.answer("Сезон не найден", show_alert=True)
        return

    story_title = season.story.title if season.story else ""
    lines = [
        f"📖 <b>{story_title} — Сезон {season.number}</b>\n",
        "<b>Стоимость серий:</b>",
    ]

    total_season_d = 0
    for ep in sorted(season.episodes, key=lambda e: e.number):
        if not ep.is_published:
            continue
        ep_d = sum(c.cost_diamonds for c in ep.choices if c.cost_diamonds > 0)
        total_season_d += ep_d
        lines.append(f"• <b>Серия {ep.number}</b>: {ep_d} 💎")

    lines.append(f"\nИтого за сезон: <b>{total_season_d} 💎</b>")
    lines.append("\n<i>На АЛ все эти серии можно пройти абсолютно бесплатно!</i>")
    text = "\n".join(lines)

    from bot.keyboards.main import back_home
    if callback.message:
        await callback.message.edit_text(text, reply_markup=back_home(f"al:seasons:{story_id}"))
    await callback.answer()
