"""Keyboards for Diamond Rush Calculator and Wishlist Planner."""

from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot.database.models import Character, Story


def diamonds_hub_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📖 Выбрать историю для расчета", callback_data="al:stories:1")],
            [
                InlineKeyboardButton(text="🏆 ТОП историй для АЛ", callback_data="al:top"),
                InlineKeyboardButton(text="💡 Советы к АЛ", callback_data="al:tips"),
            ],
            [InlineKeyboardButton(text="🏠 Главное меню", callback_data="main")],
        ]
    )


def diamonds_stories_kb(stories: list[Story], page: int, total_pages: int) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=f"📖 {story.title}", callback_data=f"al:story:{story.id}")]
        for story in stories
    ]
    # Pagination
    nav_row = [
        InlineKeyboardButton(text="⬅️", callback_data=f"al:stories:{max(1, page - 1)}"),
        InlineKeyboardButton(text=f"{page}/{total_pages}", callback_data="noop"),
        InlineKeyboardButton(text="➡️", callback_data=f"al:stories:{min(total_pages, page + 1)}"),
    ]
    rows.append(nav_row)
    rows.append([
        InlineKeyboardButton(text="🔙 В калькулятор", callback_data="al:hub"),
        InlineKeyboardButton(text="🏠 Меню", callback_data="main"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def diamonds_story_menu_kb(story_id: int, has_characters: bool = True) -> InlineKeyboardMarkup:
    rows = []
    if has_characters:
        rows.append([InlineKeyboardButton(text="❤️ Рассчитать траты по фавориту", callback_data=f"al:chars:{story_id}")])
    rows.append([InlineKeyboardButton(text="📚 Траты по сезонам и сериям", callback_data=f"al:seasons:{story_id}")])
    rows.append([
        InlineKeyboardButton(text="📖 Другая история", callback_data="al:stories:1"),
        InlineKeyboardButton(text="🏠 Меню", callback_data="main"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def diamonds_characters_kb(story_id: int, characters: list[Character]) -> InlineKeyboardMarkup:
    rows = []
    # Two buttons per row for compact view
    row: list[InlineKeyboardButton] = []
    for char in characters:
        icon = "❤️" if char.is_love_interest else "👤"
        row.append(InlineKeyboardButton(text=f"{icon} {char.name}", callback_data=f"al:plan:{story_id}:{char.id}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)

    rows.append([
        InlineKeyboardButton(text="🔙 К истории", callback_data=f"al:story:{story_id}"),
        InlineKeyboardButton(text="🏠 Меню", callback_data="main"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def diamonds_character_plan_kb(story_id: int, character_id: int, showing_list: bool = False) -> InlineKeyboardMarkup:
    rows = []
    if not showing_list:
        rows.append([InlineKeyboardButton(text="📋 Показать платные сцены", callback_data=f"al:list:{story_id}:{character_id}")])
    else:
        rows.append([InlineKeyboardButton(text="🔼 Скрыть список сцен", callback_data=f"al:plan:{story_id}:{character_id}")])

    rows.append([InlineKeyboardButton(text="🔄 Другой фаворит", callback_data=f"al:chars:{story_id}")])
    rows.append([
        InlineKeyboardButton(text="🔙 К истории", callback_data=f"al:story:{story_id}"),
        InlineKeyboardButton(text="🏠 Меню", callback_data="main"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def diamonds_seasons_kb(story_id: int, seasons_data: list[dict]) -> InlineKeyboardMarkup:
    rows = []
    for s in seasons_data:
        num = s["season_number"]
        cost = s["diamonds"]
        rows.append([InlineKeyboardButton(text=f"Сезон {num} • {cost} 💎", callback_data=f"al:season_ep:{story_id}:{s['season_id']}")])

    rows.append([
        InlineKeyboardButton(text="🔙 К истории", callback_data=f"al:story:{story_id}"),
        InlineKeyboardButton(text="🏠 Меню", callback_data="main"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def diamonds_top_kb(top_stories: list[dict]) -> InlineKeyboardMarkup:
    rows = []
    for s in top_stories[:6]:
        rows.append([InlineKeyboardButton(
            text=f"#{s['rank']} {s['title']} — {s['total_diamonds']} 💎",
            callback_data=f"al:story:{s['story_id']}",
        )])
    rows.append([
        InlineKeyboardButton(text="🔙 В калькулятор", callback_data="al:hub"),
        InlineKeyboardButton(text="🏠 Меню", callback_data="main"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def diamonds_tips_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📖 Выбрать историю для расчета", callback_data="al:stories:1")],
            [
                InlineKeyboardButton(text="🔙 В калькулятор", callback_data="al:hub"),
                InlineKeyboardButton(text="🏠 Меню", callback_data="main"),
            ],
        ]
    )
