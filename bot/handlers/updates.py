import html

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from bot.database.database import AsyncSessionFactory
from bot.database.repositories import content
from bot.handlers.common import ensure_user_from_callback, ensure_user_from_message
from bot.services.news_processor import format_news_entry_parts


router = Router(name="updates")


def _updates_keyboard(posts) -> InlineKeyboardMarkup:
    rows = []
    for post in posts:
        if post.source_url:
            rows.append([InlineKeyboardButton(text=f"🔗 Источник: {post.source_name or 'официально'}"[:48], url=post.source_url)])
    rows.append([InlineKeyboardButton(text="🏠 Главное меню", callback_data="main")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _updates_payload():
    async with AsyncSessionFactory() as session:
        posts = await content.list_updates(session, limit=6)
    if not posts:
        return "🆕 <b>Обновления игры</b>\n\nОфициальных новостей пока нет.", InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="🏠 Главное меню", callback_data="main")]]
        )

    lines = ["🆕 <b>Обновления игры «Клуб Романтики»</b>", ""]
    for post in posts:
        lines.append(f"📅 <b>{post.created_at:%d.%m.%Y}</b>")
        if post.game_version:
            lines.append(f"📱 Версия: <code>{html.escape(post.game_version)}</code>")
        title_text, body_snippet = format_news_entry_parts(
            post.title,
            post.body,
            post.source_name or "",
            post.game_version,
            max_body_len=450,
        )
        lines.append(f"📢 <b>{html.escape(title_text)}</b>")
        if body_snippet:
            lines.append(html.escape(body_snippet))
        if post.source_name:
            lines.append(f"<i>Источник: {html.escape(post.source_name)}</i>")
        lines.append("")
    text = "\n".join(lines).strip()
    if len(text) > 3900:
        text = text[:3890] + "\n..."
    return text, _updates_keyboard(posts)


@router.message(Command("updates"))
async def updates_command(message: Message) -> None:
    await ensure_user_from_message(message)
    text, keyboard = await _updates_payload()
    await message.answer(text, reply_markup=keyboard)


@router.callback_query(F.data == "updates")
async def updates_callback(callback: CallbackQuery) -> None:
    await ensure_user_from_callback(callback)
    text, keyboard = await _updates_payload()
    if callback.message:
        try:
            await callback.message.edit_text(text, reply_markup=keyboard)
        except TelegramBadRequest as e:
            if "message is not modified" not in str(e).lower():
                raise
    await callback.answer()

