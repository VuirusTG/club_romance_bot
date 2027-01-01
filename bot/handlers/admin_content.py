from datetime import datetime, timezone
import html
import logging
import os
import re
import time
import uuid

from aiogram import F, Router
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, Message

from bot.config import get_settings
from bot.database.database import AsyncSessionFactory
from bot.database.models import Character, Choice, Episode, Season, Story
from bot.database.repositories import content, social
from bot.handlers.common import ensure_user_from_callback, ensure_user_from_message
from bot.services.content_engine.ai_generator import ContentAIEngine
from bot.services.content_engine.art_director import ArtDirector, VisualConcept
from bot.services.content_engine.content_strategist import ContentStrategist, TopicSignalCandidate
from bot.services.content_engine.image_providers import upload_image_to_cdn
from bot.services.content_engine.publishers import (
    InstagramPublisher,
    TelegramPublisher,
    ThreadsPublisher,
    VkPublisher,
)
from bot.services.content_engine.scheduler import dispatch_post, get_platform_publishers
from bot.services.content_engine.text_overlay import overlay_post_typography
from bot.services.content_engine.topic_generator import AutoContentSuggester, TopicIdea
from bot.services.content_engine.types import PostStatus, PublishResult, SocialPlatform, VariantStatus
from bot.services.content_engine.video_generator import VideoContentGenerator, cleanup_video_result
from bot.states.states import state_storage
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)
router = Router(name="admin_content")
settings = get_settings()
ai_engine = ContentAIEngine()
_cached_ideas: dict[str, TopicIdea] = {}
_cached_signals: dict[str, TopicSignalCandidate] = {}
_cached_generated_images: dict[str, dict[str, str]] = {}


def _is_admin(user_id: int | None) -> bool:
    return bool(user_id and user_id in settings.admin_id_set)


def _has_content_state(message: Message) -> bool:
    if not message.from_user or not _is_admin(message.from_user.id):
        return False
    if message.text and message.text.startswith("/"):
        return False
    state = state_storage.get(message.from_user.id)
    return bool(state and state.name.startswith("content_"))


def _btn(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def _menu(rows: list[list[InlineKeyboardButton]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _deny(callback: CallbackQuery) -> None:
    await callback.answer("Недостаточно прав.", show_alert=True)


async def _safe_edit_text(
    message: Message | None,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    if not message:
        return
    try:
        await message.edit_text(text, reply_markup=reply_markup)
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e).lower():
            raise


def _strip_html_tags(raw: str) -> str:
    cleaned = re.sub(r"<[^>]+>", "", raw or "")
    return html.unescape(cleaned).strip()


def _classify_image_ref(image_ref: str | None) -> tuple[str, str] | None:
    """Classifies an image reference into ('url' | 'file' | 'file_id' | 'missing', value)."""
    if not image_ref:
        return None
    ref = image_ref.strip()
    if not ref:
        return None
    if ref.startswith("http://") or ref.startswith("https://"):
        return ("url", ref)
    abs_path = os.path.abspath(ref)
    if os.path.isfile(abs_path):
        return ("file", abs_path)
    # Local file path that no longer exists on disk (e.g. after ephemeral restart)
    if "/" in ref or "\\" in ref or ref.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
        return ("missing", ref)
    # Telegram file_id (no path separators or file extensions)
    return ("file_id", ref)


# --- Keyboards ---

async def _content_home_payload() -> tuple[str, InlineKeyboardMarkup]:
    async with AsyncSessionFactory() as session:
        overview = await social.get_social_overview(session)

    text = (
        "📱 <b>Управление контентом для соцсетей</b>\n\n"
        "Централизованный хаб создания, AI-адаптации и публикации постов в Telegram, VK, Instagram и Threads.\n\n"
        f"📝 Черновики: <b>{overview['drafts']}</b>\n"
        f"📅 Запланировано: <b>{overview['scheduled']}</b>\n"
        f"✅ Опубликовано: <b>{overview['published']}</b>\n"
        f"❌ Ошибки: <b>{overview['failed']}</b>\n"
        f"🔗 Переходов по UTM: <b>{overview['attributions']}</b>"
    )
    kb = _menu([
        [_btn("🔥 Стратег Трендов (AI Signals)", "admin:content:trends")],
        [_btn("📚 Пост + Арт из базы БД", "admin:content:db_stories:1")],
        [_btn("🎨 Сгенерировать фото (AI)", "admin:content:gen_image")],
        [_btn("💡 Создать по теме (1 шаг)", "admin:content:smart_create"), _btn("🛠 По шагам", "admin:content:create")],
        [_btn(f"📝 Черновики ({overview['drafts']})", f"admin:content:list:{PostStatus.DRAFT.value}:1"), _btn(f"📅 Запланированные ({overview['scheduled']})", f"admin:content:list:{PostStatus.SCHEDULED.value}:1")],
        [_btn(f"✅ Опубликованные ({overview['published']})", f"admin:content:list:{PostStatus.PUBLISHED.value}:1"), _btn(f"❌ Ошибки ({overview['failed']})", f"admin:content:list:{PostStatus.FAILED.value}:1")],
        [_btn("⚙️ Соцсети & Провайдеры", "admin:content:settings")],
        [_btn("🔙 В админ-панель", "admin")],
    ])
    return text, kb


def _social_settings_keyboard() -> tuple[str, InlineKeyboardMarkup]:
    tg_pub = TelegramPublisher()
    vk_pub = VkPublisher()
    ig_pub = InstagramPublisher()
    th_pub = ThreadsPublisher()
    curr_settings = get_settings()

    tg_icon = "🟢 подключён" if tg_pub.is_configured() else "🔴 не подключён"
    vk_icon = vk_pub.connection_label()
    ig_icon = ig_pub.connection_label()
    th_icon = th_pub.connection_label()

    img_router = ai_engine.image_router
    cf_icon = "🟢 настроен" if img_router.cloudflare_provider.is_configured() else "🔴 нет ключей"
    pol_icon = "🟢 готов (бесплатно, без ключа)" if img_router.pollinations_provider.is_configured() else "🔴 выключен"
    gem_icon = "🟢 настроен" if img_router.gemini_provider.is_configured() else "🔴 нет ключа"
    kand_icon = "🟢 настроен" if img_router.kandinsky_provider.is_configured() else "🔴 нет ключей"
    img_mode = html.escape(curr_settings.image_provider or "auto")

    dry_run_text = "⚠️ <b>ВКЛЮЧЁН (Безопасный режим)</b>" if curr_settings.social_publish_dry_run else "🟢 ВЫКЛЮЧЕН (Реальные публикации)"
    dry_run_btn_title = "🟢 Выключить Dry-Run (Боевой режим)" if curr_settings.social_publish_dry_run else "⚠️ Включить Dry-Run (Безопасный режим)"

    text = (
        "⚙️ <b>Состояние подключения площадок</b>\n\n"
        f"• Telegram: {tg_icon}\n"
        f"• VK: {vk_icon}\n"
        f"• Instagram: {ig_icon}\n"
        f"• Threads: {th_icon}\n\n"
        f"🎨 <b>AI-генерация фото</b> (режим: <code>{img_mode}</code>):\n"
        f"• Cloudflare FLUX: {cf_icon}\n"
        f"• Pollinations FLUX: {pol_icon}\n"
        f"• Gemini Imagen: {gem_icon}\n"
        f"• Kandinsky: {kand_icon}\n\n"
        f"🛡 Dry-Run: {dry_run_text}\n\n"
        "<i>Нажмите «Тест», чтобы отправить проверочное сообщение на подключенную площадку.</i>"
    )
    rows = [
        [_btn(dry_run_btn_title, "admin:content:toggle_dry_run")],
        [_btn("🧪 Тест Telegram", "admin:content:test_channel:telegram"), _btn("🧪 Тест VK", "admin:content:test_channel:vk")],
        [_btn("🧪 Тест Instagram", "admin:content:test_channel:instagram"), _btn("🧪 Тест Threads", "admin:content:test_channel:threads")],
        [_btn("🔙 К контенту", "admin:content:home")],
    ]
    return text, _menu(rows)



async def _send_art_preview(message: Message, post_id: int) -> bool:
    try:
        async with AsyncSessionFactory() as session:
            post = await social.get_post_with_variants(session, post_id)
            if not post:
                return False
            sample_prompt = next((v.image_prompt for v in post.variants if v.image_prompt), "")
            sample_url = next((v.image_url for v in post.variants if v.image_url), None)
            classified = _classify_image_ref(sample_url)
            if not classified:
                return False

        kind, resolved_val = classified
        if kind == "missing":
            logger.warning(f"Local art file is missing for post {post_id}: {resolved_val}")
            return False

        photo_val: str | FSInputFile = FSInputFile(resolved_val) if kind == "file" else resolved_val

        escaped_prompt = html.escape(sample_prompt[:180]) if sample_prompt else ""
        caption = f"🎨 <b>Арт для поста #{post_id}</b>"
        if escaped_prompt:
            caption += f"\n<code>{escaped_prompt}...</code>"

        bot_client = message.bot
        if bot_client:
            await bot_client.send_photo(
                chat_id=message.chat.id,
                photo=photo_val,
                caption=caption,
                parse_mode=ParseMode.HTML,
            )
        else:
            await message.answer_photo(
                photo=photo_val,
                caption=caption,
                parse_mode=ParseMode.HTML,
            )
        return True
    except Exception as pe:
        logger.warning(f"Could not send art preview photo for post {post_id}: {pe}")
        return False


async def _post_preview_payload(post_id: int) -> tuple[str, InlineKeyboardMarkup] | None:
    async with AsyncSessionFactory() as session:
        post = await social.get_post_with_variants(session, post_id)
    if not post:
        return None

    story_info = f" • Новелла: «{html.escape(post.target_story.title)}»" if post.target_story else ""
    sched_info = f"\n⏰ Запланирован на: <b>{post.scheduled_at.strftime('%Y-%m-%d %H:%M UTC')}</b>" if post.scheduled_at else ""

    lines = [
        f"📄 <b>Пост #{post.id}: {html.escape(post.topic)}</b>{story_info}",
        f"Статус: <b>{html.escape(post.status)}</b>{sched_info}",
        "──────────────────────",
    ]

    edit_buttons: list[InlineKeyboardButton] = []
    retry_buttons: list[InlineKeyboardButton] = []

    for v in post.variants:
        has_err = bool(v.error_message) and v.status != VariantStatus.PUBLISHED.value
        status_icon = "✅" if v.status == VariantStatus.PUBLISHED.value else ("❌" if (v.status == VariantStatus.FAILED.value or has_err) else "📝")
        plat_title = v.platform.upper()
        # Strip HTML tags before truncating so preview never breaks Telegram HTML entity parsing
        text_preview = _strip_html_tags(v.text)
        if len(text_preview) > 280:
            text_preview = text_preview[:277] + "..."
        status_label = f"ошибка, попытка {v.retry_count}/3" if (has_err and v.status != VariantStatus.FAILED.value) else v.status
        lines.append(f"\n{status_icon} <b>{plat_title}</b> ({html.escape(status_label)}):\n{html.escape(text_preview)}")
        if v.error_message:
            lines.append(f"⚠️ <i>Ошибка: {html.escape(v.error_message[:200])}</i>")

        edit_buttons.append(_btn(f"✏️ {plat_title}", f"admin:content:edit_var:{v.id}"))

        if v.status == VariantStatus.FAILED.value or has_err:
            retry_buttons.append(_btn(f"🔄 Повторить {plat_title}", f"admin:content:retry:{post.id}:{v.platform}"))

    # Image Prompt & Generated Art
    sample_prompt = next((v.image_prompt for v in post.variants if v.image_prompt), "Не сформирован")
    sample_url = next((v.image_url for v in post.variants if v.image_url), None)
    classified = _classify_image_ref(sample_url)
    has_viewable_photo = False
    if classified:
        kind, resolved_val = classified
        if kind == "url":
            image_url_info = f'\n🖼 <b>Арт:</b> <a href="{html.escape(resolved_val)}">Открыть арт</a>'
            has_viewable_photo = True
        elif kind == "file":
            image_url_info = '\n🖼 <b>Арт:</b> <i>Сохранён локально и прикреплён к посту 📸</i>'
            has_viewable_photo = True
        elif kind == "file_id":
            image_url_info = '\n🖼 <b>Арт:</b> <i>Прикреплённое фото (Telegram) 📸</i>'
            has_viewable_photo = True
        else:
            image_url_info = '\n🖼 <b>Арт:</b> <i>Локальный файл не найден (прикрепите заново или перегенерируйте)</i>'
    else:
        image_url_info = '\n🖼 <b>Арт:</b> <i>Не сгенерирован (нажмите «🎨 Перегенерировать Арт»)</i>'

    prompt_snippet = sample_prompt[:300] + "..." if len(sample_prompt) > 300 else sample_prompt

    lines.append("\n──────────────────────")
    lines.append(f"🎨 <b>ПРОМПТ ДЛЯ АРТА:</b>\n<code>{html.escape(prompt_snippet)}</code>{image_url_info}")
    lines.append("\n<i>💡 Нажмите кнопку с названием платформы ниже, чтобы просмотреть или отредактировать полный текст.</i>")

    rows: list[list[InlineKeyboardButton]] = []
    if edit_buttons:
        # 2 per row
        for i in range(0, len(edit_buttons), 2):
            rows.append(edit_buttons[i:i+2])

    if retry_buttons:
        for i in range(0, len(retry_buttons), 2):
            rows.append(retry_buttons[i:i+2])

    art_row = [_btn("🎨 Перегенерировать Арт", f"admin:content:regen_art:{post.id}")]
    if has_viewable_photo:
        art_row.append(_btn("👁 Показать фото", f"admin:content:show_art:{post.id}"))
    rows.append(art_row)
    if classified and classified[0] == "url":
        rows.append([InlineKeyboardButton(text="🖼 Открыть арт в браузере", url=classified[1])])
    rows.append([
        _btn("🔄 Полный AI Реген", f"admin:content:regen:{post.id}"),
        _btn("🖼 Свой URL / Фото", f"admin:content:set_img:{post.id}"),
    ])
    rows.append([
        _btn("🎬 Видео (TikTok / Reels 9:16)", f"admin:content:make_video:{post.id}"),
    ])

    if post.status in [
        PostStatus.DRAFT.value,
        PostStatus.SCHEDULED.value,
        PostStatus.FAILED.value,
        PostStatus.PARTIALLY_PUBLISHED.value,
    ]:
        rows.append([
            _btn("📅 Запланировать", f"admin:content:sched_prompt:{post.id}"),
            _btn("🚀 Опубликовать сейчас", f"admin:content:pub_now:{post.id}"),
        ])

    rows.append([
        _btn("🗑 Удалить пост", f"admin:content:del:{post.id}"),
        _btn("🔙 К списку", f"admin:content:list:{post.status}:1"),
    ])
    rows.append([_btn("📱 Главное меню контента", "admin:content:home")])

    full_text = "\n".join(lines)
    if len(full_text) > 3900:
        full_text = full_text[:3890] + "\n..."

    return full_text, _menu(rows)


# --- Handlers ---

@router.callback_query(F.data == "admin:content:home")
async def content_home_callback(callback: CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        await _deny(callback)
        return
    state_storage.clear(callback.from_user.id)
    text, kb = await _content_home_payload()
    await _safe_edit_text(callback.message, text, reply_markup=kb)
    await callback.answer()


@router.callback_query(F.data == "admin:content:settings")
async def content_settings_callback(callback: CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        await _deny(callback)
        return
    text, kb = _social_settings_keyboard()
    if callback.message:
        await callback.message.edit_text(text, reply_markup=kb)
    await callback.answer()


@router.callback_query(F.data == "admin:content:toggle_dry_run")
async def content_toggle_dry_run_callback(callback: CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        await _deny(callback)
        return
    curr_settings = get_settings()
    curr_settings.social_publish_dry_run = not curr_settings.social_publish_dry_run
    mode_name = "ВКЛЮЧЁН (эмуляция)" if curr_settings.social_publish_dry_run else "ВЫКЛЮЧЕН (боевой режим)"
    await callback.answer(f"Dry-run переключен: {mode_name}", show_alert=True)
    text, kb = _social_settings_keyboard()
    if callback.message:
        await callback.message.edit_text(text, reply_markup=kb)


@router.callback_query(F.data.startswith("admin:content:test_channel:"))
async def content_test_channel_callback(callback: CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        await _deny(callback)
        return
    channel = callback.data.split(":")[3]
    publishers = get_platform_publishers(callback.bot)
    pub = publishers.get(channel)
    if not pub:
        await callback.answer("Публикатор не найден.", show_alert=True)
        return

    curr_settings = get_settings()
    if not pub.is_configured() and not curr_settings.social_publish_dry_run:
        await callback.answer(f"Площадка {channel.upper()} не настроена в .env", show_alert=True)
        return

    now_str = datetime.now(timezone.utc).strftime("%d.%m.%Y %H:%M:%S UTC")
    from bot.database.models import SocialPostVariant

    test_variant = SocialPostVariant(
        id=0,
        post_id=0,
        platform=channel,
        text=(
            f"🧪 <b>Тестовое сообщение от бота «Клуб Романтики»</b>\n\n"
            f"Канал интеграции: <b>{channel.upper()}</b>\n"
            f"Время отправки: {now_str}\n\n"
            "Связь успешно установлена! 🎉"
        ),
    )
    result = await pub.publish(test_variant, dry_run=curr_settings.social_publish_dry_run)
    if result.success:
        dry_note = " [DRY-RUN]" if result.is_dry_run else ""
        msg = f"✅ Успешно отправлено в {channel.upper()}{dry_note}!\nID: {result.external_post_id}"
        await callback.answer(msg, show_alert=True)
    else:
        msg = f"❌ Ошибка в {channel.upper()}:\n{result.error_message}"
        await callback.answer(msg, show_alert=True)



@router.callback_query(F.data.startswith("admin:content:list:"))
async def content_list_callback(callback: CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        await _deny(callback)
        return
    _, _, _, status, page_str = callback.data.split(":")
    page = int(page_str)
    page_size = 6

    async with AsyncSessionFactory() as session:
        posts, total = await social.list_posts_by_status(session, status=status, page=page, page_size=page_size)

    total_pages = max(1, (total + page_size - 1) // page_size)
    status_names = {
        PostStatus.DRAFT.value: "📝 Черновики",
        PostStatus.SCHEDULED.value: "📅 Запланированные",
        PostStatus.PUBLISHED.value: "✅ Опубликованные",
        PostStatus.FAILED.value: "❌ Ошибки",
    }
    title = status_names.get(status, f"Посты: {status}")

    rows: list[list[InlineKeyboardButton]] = []
    for p in posts:
        sched = f" ({p.scheduled_at.strftime('%d.%m %H:%M')})" if p.scheduled_at else ""
        prefix = "⚠️ " if p.status == PostStatus.PARTIALLY_PUBLISHED.value else ""
        rows.append([_btn(f"{prefix}#{p.id} {p.topic[:28]}{sched}", f"admin:content:post:{p.id}")])

    nav_row = [
        _btn("⬅️", f"admin:content:list:{status}:{max(1, page - 1)}"),
        _btn(f"{page}/{total_pages}", "admin:noop"),
        _btn("➡️", f"admin:content:list:{status}:{min(total_pages, page + 1)}"),
    ]
    rows.append(nav_row)
    rows.append([_btn("🔙 К контенту", "admin:content:home")])

    text = f"<b>{title}</b> (Всего: {total})\n\nВыберите пост для просмотра или редактирования:"
    if callback.message:
        await callback.message.edit_text(text, reply_markup=_menu(rows))
    await callback.answer()


@router.callback_query(F.data.startswith("admin:content:post:"))
async def content_view_post_callback(callback: CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        await _deny(callback)
        return
    post_id = int(callback.data.split(":")[3])
    payload = await _post_preview_payload(post_id)
    if payload and callback.message:
        text, kb = payload
        await _safe_edit_text(callback.message, text, reply_markup=kb)
    else:
        await callback.answer("Пост не найден.")
        return
    await callback.answer()


@router.callback_query(F.data.startswith("admin:content:show_art:"))
async def content_show_art_callback(callback: CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        await _deny(callback)
        return
    post_id = int(callback.data.split(":")[3])
    if callback.message:
        sent = await _send_art_preview(callback.message, post_id)
        if sent:
            await callback.answer("Фото отправлено в чат.")
            return
    await callback.answer("Прикреплённое фото недоступно.", show_alert=True)


# --- Autopilot & Smart Post Creation ---

async def _create_post_from_idea(
    session: AsyncSession,
    user_id: int,
    idea: TopicIdea,
    preset_image_url: str | None = None,
    preset_image_prompt: str | None = None,
) -> int:
    story_id = None
    if idea.target_story:
        st_res = await session.execute(select(Story).where(Story.title == idea.target_story).limit(1))
        st = st_res.scalar_one_or_none()
        if st:
            story_id = st.id

    ai_res = await ai_engine.generate_variants(
        topic=idea.topic,
        main_point=idea.main_point,
        facts=idea.facts,
        cta=idea.cta,
        target_story=idea.target_story,
        skip_image=bool(preset_image_url),
    )

    clean_source = idea.main_point
    if idea.facts:
        clean_source += f"\n\n{idea.facts}"

    post = await social.create_social_post(
        session=session,
        topic=idea.topic,
        source_text=clean_source,
        created_by=user_id,
        target_story_id=story_id,
    )

    for plat in [SocialPlatform.TELEGRAM, SocialPlatform.VK, SocialPlatform.INSTAGRAM, SocialPlatform.THREADS]:
        v = ai_res.variants[plat]
        await social.create_variant(
            session=session,
            post_id=post.id,
            platform=plat.value,
            text=v.text,
            image_prompt=preset_image_prompt or v.image_prompt,
            image_url=preset_image_url or v.image_url,
        )

    return post.id


@router.callback_query(F.data == "admin:content:trends")
async def content_trends_callback(callback: CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        await _deny(callback)
        return
    await callback.answer("Сканирую внешние сообщества и соцсети...")
    await _safe_edit_text(
        callback.message,
        "📡 Сканирую внешние Telegram-каналы, VK, Google News, Fandom и App Store...",
    )

    try:
        async with AsyncSessionFactory() as session:
            candidates = await ContentStrategist.analyze_and_rank_topics(session, limit=6)

        for c in candidates:
            _cached_signals[c.topic_id] = c

        type_icons = {
            "news": "📰",
            "diamonds": "💎",
            "spoilers": "🔮",
            "theories": "🧠",
            "romance": "💘",
            "fandom": "📚",
            "interactive": "💬",
        }
        goal_labels = {
            "reach": "Охват",
            "saves": "Сохранения",
            "comments": "Комментарии",
            "engagement": "Вовлечённость",
            "subscriptions": "Подписки",
        }

        rows = []
        digest_lines = [
            "🔥 <b>AI Content Strategist — Внешние тренды</b>\n",
            "<i>Источники: внешние Telegram-каналы, VK, Google News, Fandom и App Store (без вашей БД гайдов).</i>\n",
        ]
        for idx, c in enumerate(candidates, start=1):
            icon = "✅" if c.is_verified else type_icons.get(c.content_type, "🔥")
            btn_title = c.title if len(c.title) <= 38 else c.title[:37].rstrip() + "…"
            rows.append([_btn(f"{idx}. {icon} {btn_title}", f"admin:content:pick_signal:{c.topic_id}")])

            src_str = html.escape(", ".join(c.sources[:2]) or "внешняя лента")
            goal_ru = goal_labels.get(c.strategic_goal, c.strategic_goal.upper())
            eng = f" | {html.escape(c.engagement_label)}" if c.engagement_label else ""
            digest_lines.append(
                f"{idx}. {icon} <b>{html.escape(c.title)}</b>\n"
                f"   📡 <i>{src_str}</i>{eng} | 🎯 {goal_ru} ({c.freshness_score:.2f})\n"
                f"   💡 {html.escape(c.main_point[:140])}"
            )

        rows.append([_btn("🔄 Обновить тренды", "admin:content:trends"), _btn("🔙 К контенту", "admin:content:home")])
        digest_lines.append("\n👇 Выберите тему для генерации постов и арта:")
        await _safe_edit_text(callback.message, "\n".join(digest_lines), reply_markup=_menu(rows))
    except Exception as e:
        logger.exception("Failed to analyze trend signals: %s", e)
        await _safe_edit_text(
            callback.message,
            f"❌ <b>Ошибка сбора трендов:</b>\n<code>{html.escape(str(e)[:300])}</code>",
            reply_markup=_menu([[_btn("🔙 К контенту", "admin:content:home")]]),
        )


@router.callback_query(F.data.startswith("admin:content:pick_signal:"))
async def content_pick_signal_callback(callback: CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        await _deny(callback)
        return
    topic_id = callback.data.split(":")[3]
    candidate = _cached_signals.get(topic_id)
    if not candidate:
        # Rebuild signal cache automatically (e.g., after bot restart)
        try:
            async with AsyncSessionFactory() as session:
                fresh = await ContentStrategist.analyze_and_rank_topics(session, limit=10)
            for c in fresh:
                _cached_signals[c.topic_id] = c
            candidate = _cached_signals.get(topic_id) or (fresh[0] if fresh else None)
        except Exception as e:
            logger.exception("Failed to rebuild trend signals cache: %s", e)
            candidate = None

    if not candidate:
        await callback.answer("Не удалось загрузить тему, обновите список трендов.", show_alert=True)
        return

    await callback.answer("Создаю пост по тренду...")
    await _safe_edit_text(
        callback.message,
        f"⏳ Создаю пост:\n<b>{html.escape(candidate.title)}</b>\n\n"
        f"🎯 Цель: <i>{html.escape(candidate.strategic_goal.upper())}</i> | Новелла: <i>{html.escape(candidate.target_story)}</i>\n"
        "Генерирую тексты и арт...",
    )

    try:
        async with AsyncSessionFactory() as session:
            # Map candidate to TopicIdea structure for _create_post_from_idea
            idea = TopicIdea(
                id=candidate.topic_id,
                category=candidate.content_type or "trends",
                title=candidate.title,
                topic=candidate.title,
                main_point=candidate.main_point,
                facts=candidate.facts or candidate.main_point,
                cta=candidate.suggested_cta or "Делитесь мнением в комментариях!",
                target_story=candidate.target_story,
            )
            post_id = await _create_post_from_idea(session, callback.from_user.id, idea)

        payload = await _post_preview_payload(post_id)
        if payload and callback.message:
            text, kb = payload
            await _safe_edit_text(callback.message, text, reply_markup=kb)
            await _send_art_preview(callback.message, post_id)
    except Exception as e:
        logger.exception("Failed to generate post from signal %s: %s", topic_id, e)
        await _safe_edit_text(
            callback.message,
            f"❌ <b>Ошибка генерации:</b>\n<code>{html.escape(str(e)[:300])}</code>",
            reply_markup=_menu([[_btn("🔙 К трендам", "admin:content:trends")], [_btn("🔙 К контенту", "admin:content:home")]]),
        )


@router.callback_query(F.data == "admin:content:auto_ideas")
async def content_auto_ideas_callback(callback: CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        await _deny(callback)
        return
    await callback.answer("Подбираю горячие темы из базы...")

    async with AsyncSessionFactory() as session:
        ideas = await AutoContentSuggester.suggest_topic_ideas(session, count=4)

    for idea in ideas:
        _cached_ideas[idea.id] = idea

    rows = []
    for idea in ideas:
        rows.append([_btn(f"{idea.title}", f"admin:content:pick_idea:{idea.id}")])

    rows.append([_btn("🎲 Случайный пост в 1 клик", "admin:content:instant_random")])
    rows.append([_btn("🔄 Обновить темы", "admin:content:auto_ideas"), _btn("🔙 К контенту", "admin:content:home")])

    text = (
        "✨ <b>Автопилот тем из базы Клуба Романтики</b>\n\n"
        "Я проанализировал истории, фаворитов и ключевые развилки. "
        "Выберите тему — я сразу сформирую готовые посты для Telegram, VK, Instagram и Threads:\n"
    )
    if callback.message:
        await callback.message.edit_text(text, reply_markup=_menu(rows))


@router.callback_query(F.data.startswith("admin:content:pick_idea:"))
async def content_pick_idea_callback(callback: CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        await _deny(callback)
        return
    idea_id = callback.data.split(":")[3]
    idea = _cached_ideas.get(idea_id)
    if not idea:
        async with AsyncSessionFactory() as session:
            idea = await AutoContentSuggester.get_random_topic(session)

    await callback.answer("Генерирую посты...")
    if callback.message:
        await callback.message.edit_text("⏳ Создаю и адаптирую пост под все платформы...")

    try:
        async with AsyncSessionFactory() as session:
            post_id = await _create_post_from_idea(session, callback.from_user.id, idea)

        payload = await _post_preview_payload(post_id)
        if payload and callback.message:
            text, kb = payload
            await callback.message.edit_text(text, reply_markup=kb)
            await _send_art_preview(callback.message, post_id)
    except Exception as e:
        logger.exception("Failed to generate post from idea: %s", e)
        await _safe_edit_text(
            callback.message,
            f"❌ <b>Ошибка при создании поста:</b>\n<code>{html.escape(str(e)[:300])}</code>",
            reply_markup=_menu([[_btn("🔙 К контенту", "admin:content:home")]]),
        )


@router.callback_query(F.data == "admin:content:instant_random")
async def content_instant_random_callback(callback: CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        await _deny(callback)
        return
    await callback.answer("Придумываю пост в 1 клик...")
    await _safe_edit_text(callback.message, "🎲 Выбираю интересную тему из базы и генерирую посты...")

    try:
        async with AsyncSessionFactory() as session:
            idea = await AutoContentSuggester.get_random_topic(session)
            post_id = await _create_post_from_idea(session, callback.from_user.id, idea)

        payload = await _post_preview_payload(post_id)
        if payload and callback.message:
            text, kb = payload
            await _safe_edit_text(callback.message, text, reply_markup=kb)
            await _send_art_preview(callback.message, post_id)
    except Exception as e:
        logger.exception("Failed in instant random post: %s", e)
        await _safe_edit_text(
            callback.message,
            f"❌ <b>Ошибка при создании поста:</b>\n<code>{html.escape(str(e)[:300])}</code>",
            reply_markup=_menu([[_btn("🔙 К контенту", "admin:content:home")]]),
        )


@router.callback_query(F.data == "admin:content:smart_create")
async def content_smart_create_start(callback: CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        await _deny(callback)
        return
    state_storage.set(callback.from_user.id, "content_create_smart")
    if callback.message:
        await callback.message.edit_text(
            "💡 <b>Создание поста по свободной теме (в 1 шаг)</b>\n\n"
            "Напишите любую тему, имя фаворита или мысль следующим сообщением в чат.\n\n"
            "<i>Примеры:</i>\n"
            "• <code>Люцифер</code>\n"
            "• <code>Ветка с Аменом в ПОКН</code>\n"
            "• <code>Дорогие выборы в Кали</code>\n"
            "• <code>Как копить алмазы перед обновой</code>\n\n"
            "Бот сам определит историю, подберёт факты, сделает хук, вопрос для комментариев и CTA!",
            reply_markup=_menu([[_btn("❌ Отмена", "admin:content:home")]]),
        )
    await callback.answer()


# --- Classic Step-by-Step Creation (FSM) ---

@router.callback_query(F.data == "admin:content:create")
async def content_create_start(callback: CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        await _deny(callback)
        return
    state_storage.set(callback.from_user.id, "content_create_topic", mode="manual")
    if callback.message:
        await callback.message.edit_text(
            "➕ <b>Создание нового поста (Вручную)</b>\n\n"
            "Шаг 1 из 4: Введите <b>Тему поста</b> (например: <i>Как экономить алмазы в 7 братьях</i>):",
            reply_markup=_menu([[_btn("❌ Отмена", "admin:content:home")]]),
        )
    await callback.answer()


@router.callback_query(F.data == "admin:content:ai_create")
async def content_ai_create_start(callback: CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        await _deny(callback)
        return
    state_storage.set(callback.from_user.id, "content_create_topic", mode="ai")
    if callback.message:
        await callback.message.edit_text(
            "🤖 <b>Создание поста с помощью AI</b>\n\n"
            "Шаг 1 из 4: Введите <b>Тему поста</b> (например: <i>Секреты ветки с Люцифером в СН</i>):",
            reply_markup=_menu([[_btn("❌ Отмена", "admin:content:home")]]),
        )
    await callback.answer()


# --- Post Actions: Schedule, Publish, Edit, Delete ---

@router.callback_query(F.data.startswith("admin:content:sched_prompt:"))
async def content_schedule_prompt_callback(callback: CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        await _deny(callback)
        return
    post_id = int(callback.data.split(":")[3])
    state_storage.set(callback.from_user.id, "content_schedule_datetime", post_id=post_id)
    if callback.message:
        await callback.message.edit_text(
            f"📅 <b>Планирование публикации поста #{post_id}</b>\n\n"
            "Введите дату и время в формате: <code>YYYY-MM-DD HH:MM</code> (по UTC)\n"
            "Пример: <code>2026-09-30 18:00</code>",
            reply_markup=_menu([[_btn("🔙 Назад", f"admin:content:post:{post_id}")]])
        )
    await callback.answer()


_PLATFORM_LABELS = {
    SocialPlatform.TELEGRAM.value: "Telegram",
    SocialPlatform.VK.value: "ВКонтакте",
    SocialPlatform.INSTAGRAM.value: "Instagram",
    SocialPlatform.THREADS.value: "Threads",
}


def _resolve_published_post_url(variant, res: PublishResult | None) -> str | None:
    """Returns direct post URL from PublishResult or reconstructs it from external_post_id."""
    if res and res.post_url:
        return res.post_url
    ext_id = (res.external_post_id if res else None) or variant.external_post_id or ""
    if not ext_id or ext_id.startswith("dry_run"):
        return None
    if variant.platform == SocialPlatform.VK.value and "_" in ext_id and not ext_id.startswith("zernio_"):
        return f"https://vk.com/wall{ext_id}"
    if variant.platform == SocialPlatform.TELEGRAM.value and ext_id.isdigit():
        curr_ch = (get_settings().telegram_channel_id or "").strip()
        if curr_ch.startswith("@"):
            return f"https://t.me/{curr_ch.lstrip('@')}/{ext_id}"
        if curr_ch.startswith("-100"):
            return f"https://t.me/c/{curr_ch[4:]}/{ext_id}"
    return None


def _build_publish_results_report(
    post,
    results: dict[str, PublishResult],
) -> tuple[str, InlineKeyboardMarkup]:
    """Formats a summary report of per-network publication outcomes and links."""
    lines = [
        f"📊 <b>Результаты публикации поста #{post.id}</b>",
        f"📝 <i>{html.escape(post.topic)}</i>",
        "",
    ]
    retry_buttons: list[InlineKeyboardButton] = []

    for v in post.variants:
        res = results.get(v.platform)
        label = _PLATFORM_LABELS.get(v.platform, v.platform.upper())
        if v.status == VariantStatus.PUBLISHED.value or (res and res.success):
            dry_badge = " <code>[DRY-RUN]</code>" if (res and res.is_dry_run) else ""
            post_url = _resolve_published_post_url(v, res)
            if post_url:
                lines.append(
                    f"✅ <b>{label}</b> — опубликовано{dry_badge}\n"
                    f"   🔗 <a href=\"{html.escape(post_url)}\">Открыть пост</a>"
                )
            else:
                ext_id = (res.external_post_id if res else None) or v.external_post_id or "ok"
                lines.append(
                    f"✅ <b>{label}</b> — опубликовано{dry_badge}\n"
                    f"   🆔 <code>{html.escape(str(ext_id))}</code>"
                )
        else:
            err = (res.error_message if res and res.error_message else v.error_message) or "Не удалось опубликовать"
            lines.append(
                f"❌ <b>{label}</b> — ошибка публикации\n"
                f"   ⚠️ <i>{html.escape(err[:240])}</i>"
            )
            retry_buttons.append(_btn(f"🔄 Повторить {v.platform.upper()}", f"admin:content:retry:{post.id}:{v.platform}"))

    rows: list[list[InlineKeyboardButton]] = []
    for i in range(0, len(retry_buttons), 2):
        rows.append(retry_buttons[i:i + 2])
    rows.append([
        _btn("📄 Карточка поста", f"admin:content:post:{post.id}"),
        _btn("📱 К контенту", "admin:content:home"),
    ])
    return "\n".join(lines), _menu(rows)


async def _send_publish_report_and_replace_old(
    callback: CallbackQuery,
    post,
    results: dict[str, PublishResult],
) -> None:
    report_text, report_kb = _build_publish_results_report(post, results)
    if callback.message:
        chat_id = callback.message.chat.id
        if callback.bot:
            await callback.bot.send_message(
                chat_id=chat_id,
                text=report_text,
                reply_markup=report_kb,
                disable_web_page_preview=True,
            )
        else:
            await callback.message.answer(report_text, reply_markup=report_kb, disable_web_page_preview=True)
        try:
            await callback.message.delete()
        except Exception:
            pass


@router.callback_query(F.data.startswith("admin:content:pub_now:"))
async def content_publish_now_callback(callback: CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        await _deny(callback)
        return
    post_id = int(callback.data.split(":")[3])
    await callback.answer("Запускаю публикацию...")

    async with AsyncSessionFactory() as session:
        post = await social.get_post_with_variants(session, post_id)
        if not post:
            return
        publishers = get_platform_publishers(callback.bot)
        results = await dispatch_post(session, post, publishers)
        refreshed = await social.get_post_with_variants(session, post_id)

    if refreshed:
        await _send_publish_report_and_replace_old(callback, refreshed, results)


@router.callback_query(F.data.startswith("admin:content:retry:"))
async def content_retry_callback(callback: CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        await _deny(callback)
        return
    _, _, _, post_id_str, platform = callback.data.split(":")
    post_id = int(post_id_str)
    await callback.answer(f"Повторяю публикацию для {platform.upper()}...")

    async with AsyncSessionFactory() as session:
        post = await social.get_post_with_variants(session, post_id)
        if not post:
            return
        publishers = get_platform_publishers(callback.bot)
        results = await dispatch_post(session, post, publishers, target_platform=platform)
        refreshed = await social.get_post_with_variants(session, post_id)

    if refreshed:
        await _send_publish_report_and_replace_old(callback, refreshed, results)


@router.callback_query(F.data.startswith("admin:content:edit_var:"))
async def content_edit_variant_prompt(callback: CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        await _deny(callback)
        return
    variant_id = int(callback.data.split(":")[3])
    async with AsyncSessionFactory() as session:
        variant = await social.get_variant(session, variant_id)
    if not variant:
        await callback.answer("Вариант не найден.")
        return

    state_storage.set(callback.from_user.id, "content_edit_variant_text", variant_id=variant_id, post_id=variant.post_id)
    await _safe_edit_text(
        callback.message,
        f"✏️ <b>Редактирование версии для {variant.platform.upper()}</b> (Пост #{variant.post_id})\n\n"
        f"Текущий текст:\n\n<code>{html.escape(variant.text[:3500])}</code>\n\n"
        "Отправьте новый текст следующим сообщением в чат:",
        reply_markup=_menu([[_btn("🔙 Отмена", f"admin:content:post:{variant.post_id}")]]),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("admin:content:set_img:"))
async def content_set_image_prompt(callback: CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        await _deny(callback)
        return
    post_id = int(callback.data.split(":")[3])
    state_storage.set(callback.from_user.id, "content_set_image_url", post_id=post_id)
    if callback.message:
        await callback.message.edit_text(
            f"🖼 <b>Прикрепление изображения к посту #{post_id}</b>\n\n"
            "Отправьте публичный <b>URL изображения</b> или пришлите фото в этот чат:",
            reply_markup=_menu([[_btn("🔙 Отмена", f"admin:content:post:{post_id}")]])
        )
    await callback.answer()


@router.callback_query(F.data.startswith("admin:content:del:"))
async def content_delete_post_callback(callback: CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        await _deny(callback)
        return
    post_id = int(callback.data.split(":")[3])
    async with AsyncSessionFactory() as session:
        await social.delete_social_post(session, post_id)
    await callback.answer("Пост удален.", show_alert=True)
    text, kb = await _content_home_payload()
    if callback.message:
        await callback.message.edit_text(text, reply_markup=kb)


@router.callback_query(F.data.startswith("admin:content:regen_art:"))
async def content_regenerate_art_callback(callback: CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        await _deny(callback)
        return
    post_id = int(callback.data.split(":")[3])
    await callback.answer("Генерирую новый арт...")

    try:
        async with AsyncSessionFactory() as session:
            post = await social.get_post_with_variants(session, post_id)
            if not post:
                return
            story_title = post.target_story.title if post.target_story else ""
            sample_text = post.source_text
            for v in post.variants:
                if v.text:
                    sample_text = v.text
                    break

            concept = ArtDirector.create_concept(
                topic=post.topic,
                text=sample_text,
                target_story=story_title,
            )

            img_res = await ai_engine.generate_image(
                prompt=concept.final_prompt,
                concept=concept,
                apply_overlay=True,
            )

            if not (img_res.is_success and (img_res.image_url or img_res.local_path)):
                err_msg = img_res.error_message or "Не удалось сгенерировать изображение."
                logger.warning(f"Failed to generate art for post {post_id}: {err_msg}")
                await _safe_edit_text(
                    callback.message,
                    f"⚠️ <b>Ошибка генерации изображения для поста #{post_id}:</b>\n\n"
                    f"<code>{html.escape(err_msg[:300])}</code>\n\n"
                    "<i>Проверьте доступность провайдеров (Cloudflare Workers AI / Pollinations / Gemini) в настройках.</i>",
                    reply_markup=_menu([
                        [_btn("🔄 Попробовать снова", f"admin:content:regen_art:{post_id}")],
                        [_btn("🔙 К посту", f"admin:content:post:{post_id}")],
                    ]),
                )
                return

            final_img = img_res.image_url or img_res.local_path
            for var in post.variants:
                await social.update_variant_image(session, var.id, final_img, concept.final_prompt)

        payload = await _post_preview_payload(post_id)
        if payload and callback.message:
            text, kb = payload
            await _safe_edit_text(callback.message, text, reply_markup=kb)
            await _send_art_preview(callback.message, post_id)
    except Exception as e:
        logger.exception("Failed to regenerate art for post %s: %s", post_id, e)
        await _safe_edit_text(
            callback.message,
            f"❌ <b>Ошибка генерации арта:</b>\n<code>{html.escape(str(e)[:300])}</code>",
            reply_markup=_menu([[_btn("🔙 К посту", f"admin:content:post:{post_id}")]]),
        )


@router.callback_query(F.data.startswith("admin:content:make_video:"))
async def content_make_video_callback(callback: CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        await _deny(callback)
        return
    if not callback.message:
        return
    post_id = int(callback.data.split(":")[3])
    await callback.answer("Запускаю сборку вертикального видео 9:16...")

    status_msg = await callback.message.answer(
        f"🎬 <b>Создаю вертикальное видео (9:16) для поста #{post_id}</b>\n\n"
        "⏳ Инициализация...",
    )

    vid_res = None
    try:
        async with AsyncSessionFactory() as session:
            post = await social.get_post_with_variants(session, post_id)
            if not post:
                await _safe_edit_text(
                    status_msg,
                    "❌ <b>Пост не найден.</b>\n"
                    "<i>Если бот недавно перезапускался на Render, временная база данных могла сброситься — создайте пост заново в меню контента.</i>",
                    reply_markup=_menu([[_btn("📋 В меню контента", "admin:content:home")]]),
                )
                return

            story_title = post.target_story.title if post.target_story else ""
            sample_text = post.source_text or ""
            for v in post.variants:
                if v.text:
                    sample_text = v.text
                    break
            existing_ref = next((v.image_url for v in post.variants if v.image_url), None)

        async def _update_progress(stage_text: str) -> None:
            await _safe_edit_text(
                status_msg,
                f"🎬 <b>Создаю вертикальное видео (9:16) для поста #{post_id}</b>\n\n{html.escape(stage_text)}",
            )

        vid_gen = VideoContentGenerator(bot=callback.message.bot)
        vid_res = await vid_gen.generate_video_for_post(
            topic=post.topic,
            source_text=sample_text,
            target_story=story_title,
            existing_image_ref=existing_ref,
            progress_cb=_update_progress,
        )

        if not (vid_res.is_success and vid_res.video_path and os.path.exists(vid_res.video_path)):
            err_msg = vid_res.error_message or "Не удалось собрать видео."
            await _safe_edit_text(
                status_msg,
                f"⚠️ <b>Ошибка генерации видео для поста #{post_id}:</b>\n<code>{html.escape(err_msg[:300])}</code>",
                reply_markup=_menu([
                    [_btn("🔄 Попробовать снова", f"admin:content:make_video:{post_id}")],
                    [_btn("🔙 К посту", f"admin:content:post:{post_id}")],
                ]),
            )
            return

        voice_note = "🎙 С русской озвучкой" if vid_res.has_voiceover else "🔇 Без озвучки (резервный режим)"
        hook_line = html.escape(vid_res.script.hook_title) if vid_res.script else html.escape(post.topic)
        tags_line = html.escape(vid_res.script.hashtags) if vid_res.script else "#КлубРомантики"
        caption = (
            f"🎬 <b>Видео для TikTok / Reels / Shorts (пост #{post_id})</b>\n"
            f"📌 <b>{hook_line}</b>\n"
            f"⏱ {vid_res.duration_seconds} сек • {vid_res.width}×{vid_res.height} • {voice_note}\n\n"
            f"<i>{tags_line}</i>"
        )

        await callback.message.answer_video(
            video=FSInputFile(vid_res.video_path),
            caption=caption,
            width=vid_res.width,
            height=vid_res.height,
            supports_streaming=True,
            reply_markup=_menu([[_btn("🔙 К посту", f"admin:content:post:{post_id}")]]),
        )
        try:
            await status_msg.delete()
        except Exception:
            pass
    except Exception as e:
        logger.exception("Failed to generate video for post %s: %s", post_id, e)
        await _safe_edit_text(
            status_msg,
            f"❌ <b>Ошибка генерации видео:</b>\n<code>{html.escape(str(e)[:300])}</code>",
            reply_markup=_menu([[_btn("🔙 К посту", f"admin:content:post:{post_id}")]]),
        )
    finally:
        cleanup_video_result(vid_res)


@router.callback_query(F.data.startswith("admin:content:regen:"))
async def content_regenerate_callback(callback: CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        await _deny(callback)
        return
    post_id = int(callback.data.split(":")[3])
    await callback.answer("Перегенерирую контент...")

    try:
        async with AsyncSessionFactory() as session:
            post = await social.get_post_with_variants(session, post_id)
            if not post:
                return
            story_title = post.target_story.title if post.target_story else ""
            ai_res = await ai_engine.generate_variants(
                topic=post.topic,
                main_point=post.source_text,
                target_story=story_title,
            )
            for var in post.variants:
                gen_var = ai_res.variants.get(SocialPlatform(var.platform))
                if gen_var:
                    await social.update_variant_text(session, var.id, gen_var.text)
                    await social.update_variant_image(session, var.id, gen_var.image_url or var.image_url, gen_var.image_prompt)

        payload = await _post_preview_payload(post_id)
        if payload and callback.message:
            text, kb = payload
            await callback.message.edit_text(text, reply_markup=kb)
            await _send_art_preview(callback.message, post_id)
    except Exception as e:
        logger.exception("Failed to regenerate post %s: %s", post_id, e)
        await _safe_edit_text(
            callback.message,
            f"❌ <b>Ошибка при регенерации поста:</b>\n<code>{html.escape(str(e)[:300])}</code>",
            reply_markup=_menu([[_btn("🔙 К посту", f"admin:content:post:{post_id}")]]),
        )


# --- Standalone AI Image Generation ---

def _build_standalone_image_kb(img_key: str, image_url: str | None = None) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [
            _btn("🔄 Сгенерировать ещё", f"admin:content:regen_img:{img_key}"),
            _btn("🏷 Добавить заголовок", f"admin:content:overlay_img:{img_key}"),
        ],
        [_btn("📝 Создать пост с этим фото", f"admin:content:post_from_img:{img_key}")],
    ]
    if image_url and image_url.startswith("http"):
        rows.append([InlineKeyboardButton(text="🖼 Открыть в браузере", url=image_url)])
    rows.append([_btn("🎨 Новый промпт", "admin:content:gen_image"), _btn("🔙 К контенту", "admin:content:home")])
    return _menu(rows)


async def _run_image_generation_from_concept(
    query: str,
    concept: VisualConcept,
    *,
    prompt_override: str | None = None,
    apply_overlay: bool = False,
    story_id: int | None = None,
    character_id: int | None = None,
    scene_type: str = "",
) -> tuple[str | None, str | None, str, str | None]:
    """Generates and caches an AI image from a prepared VisualConcept."""
    prompt_to_use = prompt_override or concept.final_prompt
    img_res = await ai_engine.generate_image(
        prompt=prompt_to_use,
        concept=concept if apply_overlay else None,
        apply_overlay=apply_overlay,
    )
    if not (img_res.is_success and (img_res.image_url or img_res.local_path)):
        return None, None, prompt_to_use, (img_res.error_message or "Не удалось сгенерировать изображение.")

    final_img = img_res.image_url or img_res.local_path or ""
    img_key = uuid.uuid4().hex[:10]
    if len(_cached_generated_images) >= 50:
        oldest_key = next(iter(_cached_generated_images))
        _cached_generated_images.pop(oldest_key, None)

    _cached_generated_images[img_key] = {
        "query": query,
        "prompt": prompt_to_use,
        "image_url": final_img,
        "local_path": img_res.local_path or "",
        "story": concept.target_story or "",
        "badge": concept.badge or "",
        "headline": concept.headline or query[:75],
        "story_id": str(story_id) if story_id else "",
        "character_id": str(character_id) if character_id else "",
        "scene_type": scene_type,
    }
    return img_key, final_img, prompt_to_use, None


async def _run_standalone_image_gen(query: str, apply_overlay: bool = False) -> tuple[str | None, str | None, str, str | None]:
    """Generates an AI image from a free-form Russian or English prompt."""
    has_cyrillic = bool(re.search(r"[а-яА-ЯёЁ]", query))
    concept = ArtDirector.create_concept(topic=query, text=query)
    prompt_override = None
    if not has_cyrillic:
        prompt_override = (
            f"{query.strip()}, vertical 4:5 visual novel romantic CG cutscene, "
            "highly detailed digital painting, cinematic lighting, clean composition, no text, no watermark"
        )
    return await _run_image_generation_from_concept(
        query,
        concept,
        prompt_override=prompt_override,
        apply_overlay=apply_overlay,
    )


async def _send_generated_photo_result(
    message: Message,
    img_key: str,
    final_img: str,
    query: str,
    prompt_used: str,
) -> None:
    classified = _classify_image_ref(final_img)
    photo_val: str | FSInputFile = (
        FSInputFile(classified[1]) if (classified and classified[0] == "file") else final_img
    )
    caption = (
        f"🎨 <b>Сгенерированное фото</b>\n"
        f"Запрос: <i>{html.escape(query[:120])}</i>\n"
        f"<code>{html.escape(prompt_used[:180])}...</code>"
    )
    kb = _build_standalone_image_kb(img_key, final_img if final_img.startswith("http") else None)
    await message.answer_photo(photo=photo_val, caption=caption, reply_markup=kb, parse_mode=ParseMode.HTML)


@router.callback_query(F.data == "admin:content:gen_image")
async def content_gen_image_start(callback: CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        await _deny(callback)
        return
    state_storage.set(callback.from_user.id, "content_generate_image")
    await _safe_edit_text(
        callback.message,
        "🎨 <b>Генерация фото / арта (AI)</b>\n\n"
        "Опишите сцену, персонажа или историю на русском или английском:\n\n"
        "<i>Примеры:</i>\n"
        "• <code>Люцифер и Вики на балконе в лунном свете</code>\n"
        "• <code>Амен в древнем египетском храме</code>\n"
        "• <code>Романтическая сцена в Кали: Пламя Сансары</code>\n\n"
        "Бот сгенерирует арт в стиле Клуба Романтики, а затем вы сможете сразу создать с ним пост!",
        reply_markup=_menu([
            [_btn("📚 Выбрать историю/персонажа из БД", "admin:content:db_stories:1")],
            [_btn("❌ Отмена", "admin:content:home")],
        ]),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("admin:content:regen_img:"))
async def content_regen_standalone_image(callback: CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        await _deny(callback)
        return
    img_key = callback.data.split(":")[3]
    cached = _cached_generated_images.get(img_key)
    if not cached:
        await callback.answer("Запрос устарел, введите новый промпт.", show_alert=True)
        return
    await callback.answer("Генерирую новый вариант...")
    if not callback.message:
        return
    wait_msg = await callback.message.answer("🎨 Генерирую новый вариант фото...")
    if cached.get("story_id"):
        async with AsyncSessionFactory() as session:
            built = await AutoContentSuggester.build_image_concept_from_db(
                session,
                int(cached["story_id"]),
                character_id=int(cached["character_id"]) if cached.get("character_id") else None,
                scene_type=cached.get("scene_type") or "story",
            )
        if built:
            _, _, concept = built
            new_key, final_img, prompt_used, err = await _run_image_generation_from_concept(
                cached["query"],
                concept,
                apply_overlay=False,
                story_id=int(cached["story_id"]),
                character_id=int(cached["character_id"]) if cached.get("character_id") else None,
                scene_type=cached.get("scene_type") or "story",
            )
        else:
            new_key, final_img, prompt_used, err = await _run_standalone_image_gen(cached["query"], apply_overlay=False)
    else:
        new_key, final_img, prompt_used, err = await _run_standalone_image_gen(cached["query"], apply_overlay=False)
    if not new_key or not final_img:
        await _safe_edit_text(
            wait_msg,
            f"⚠️ <b>Ошибка генерации фото:</b>\n<code>{html.escape((err or '')[:300])}</code>",
            reply_markup=_menu([[_btn("🎨 Новый промпт", "admin:content:gen_image")], [_btn("🔙 К контенту", "admin:content:home")]]),
        )
        return
    await wait_msg.delete()
    await _send_generated_photo_result(callback.message, new_key, final_img, cached["query"], prompt_used)


@router.callback_query(F.data.startswith("admin:content:overlay_img:"))
async def content_overlay_standalone_image(callback: CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        await _deny(callback)
        return
    img_key = callback.data.split(":")[3]
    cached = _cached_generated_images.get(img_key)
    if not cached or not cached.get("local_path") or not os.path.isfile(cached["local_path"]):
        await callback.answer("Локальный исходник фото не найден.", show_alert=True)
        return
    await callback.answer("Накладываю заголовок...")
    try:
        out_path = cached["local_path"].rsplit(".", 1)[0] + "_overlay.jpg"
        curr_settings = get_settings()
        watermark_val = (getattr(curr_settings, "image_watermark", None) or "").strip() or None
        overlay_path = overlay_post_typography(
            image_path=cached["local_path"],
            output_path=out_path,
            badge=cached.get("badge") or "✨ КЛУБ РОМАНТИКИ",
            headline=cached.get("headline") or cached["query"][:75],
            watermark=watermark_val,
        )
        cdn_url = await upload_image_to_cdn(overlay_path)
        final_img = cdn_url or overlay_path
        new_key = uuid.uuid4().hex[:10]
        _cached_generated_images[new_key] = {**cached, "image_url": final_img, "local_path": overlay_path}
        if callback.message:
            await _send_generated_photo_result(callback.message, new_key, final_img, cached["query"], cached["prompt"])
    except Exception as e:
        logger.exception("Overlay failed: %s", e)
        await callback.answer(f"Ошибка наложения: {str(e)[:100]}", show_alert=True)


@router.callback_query(F.data.startswith("admin:content:post_from_img:"))
async def content_post_from_standalone_image(callback: CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        await _deny(callback)
        return
    img_key = callback.data.split(":")[3]
    cached = _cached_generated_images.get(img_key)
    if not cached:
        await callback.answer("Данные фото устарели, сгенерируйте заново.", show_alert=True)
        return
    await callback.answer("Создаю пост с этим фото...")
    if not callback.message:
        return
    wait_msg = await callback.message.answer("⏳ Создаю пост и прикрепляю сгенерированное фото...")
    try:
        async with AsyncSessionFactory() as session:
            if cached.get("story_id"):
                char_id_val = int(cached["character_id"]) if cached.get("character_id") else None
                idea = await AutoContentSuggester.build_post_idea_for_story(
                    session,
                    int(cached["story_id"]),
                    category="favorite" if char_id_val else "auto",
                    character_id=char_id_val,
                )
            else:
                idea = None
            if not idea:
                idea = await AutoContentSuggester.expand_user_query(session, cached["query"])
            post_id = await _create_post_from_idea(
                session,
                callback.from_user.id,
                idea,
                preset_image_url=cached["image_url"],
                preset_image_prompt=cached["prompt"],
            )
        payload = await _post_preview_payload(post_id)
        if payload:
            text_p, kb_p = payload
            await _safe_edit_text(wait_msg, text_p, reply_markup=kb_p)
    except Exception as e:
        logger.exception("Failed creating post from standalone image: %s", e)
        await _safe_edit_text(
            wait_msg,
            f"❌ <b>Ошибка при создании поста:</b>\n<code>{html.escape(str(e)[:300])}</code>",
            reply_markup=_menu([[_btn("🔙 К контенту", "admin:content:home")]]),
        )


# --- FSM Message Handler ---

@router.message(_has_content_state)
async def content_fsm_message_handler(message: Message) -> None:
    if not message.from_user or not _is_admin(message.from_user.id):
        return
    state = state_storage.get(message.from_user.id)
    if not state or not state.name.startswith("content_"):
        return

    text = (message.text or "").strip()

    # Standalone image generation
    if state.name == "content_generate_image":
        if not text:
            await message.answer("Пожалуйста, введите текстовое описание сцены или промпт.")
            return
        state_storage.clear(message.from_user.id)
        wait_msg = await message.answer("🎨 Генерирую фото по вашему описанию, подождите 5–15 секунд...")
        try:
            img_key, final_img, prompt_used, err = await _run_standalone_image_gen(text, apply_overlay=False)
            if not img_key or not final_img:
                await _safe_edit_text(
                    wait_msg,
                    f"⚠️ <b>Ошибка генерации фото:</b>\n\n<code>{html.escape((err or '')[:300])}</code>\n\n"
                    "<i>Проверьте доступность провайдеров (Cloudflare Workers AI / Pollinations / Gemini) в настройках.</i>",
                    reply_markup=_menu([
                        [_btn("🔄 Попробовать снова", "admin:content:gen_image")],
                        [_btn("🔙 К контенту", "admin:content:home")],
                    ]),
                )
                return
            try:
                await wait_msg.delete()
            except Exception:
                pass
            await _send_generated_photo_result(message, img_key, final_img, text, prompt_used)
        except Exception as e:
            logger.exception("Failed in content_generate_image: %s", e)
            await _safe_edit_text(
                wait_msg,
                f"❌ <b>Ошибка генерации фото:</b>\n<code>{html.escape(str(e)[:300])}</code>",
                reply_markup=_menu([[_btn("🔙 К контенту", "admin:content:home")]]),
            )
        return

    # Step 1: Topic
    if state.name == "content_create_topic":
        mode = state.data.get("mode", "manual")
        state_storage.set(message.from_user.id, "content_create_point", mode=mode, topic=text)
        await message.answer(
            f"Тема: <b>{html.escape(text)}</b>\n\n"
            "Шаг 2 из 4: Введите <b>Основную мысль</b> поста:\n"
            "(Например: <i>В некоторых сериях не обязательно покупать все платные выборы.</i>)",
            reply_markup=_menu([[_btn("❌ Отмена", "admin:content:home")]])
        )
        return

    # Step 2: Main Point
    if state.name == "content_create_point":
        mode = state.data.get("mode", "manual")
        topic = state.data.get("topic", "")
        state_storage.set(message.from_user.id, "content_create_facts", mode=mode, topic=topic, main_point=text)
        await message.answer(
            "Шаг 3 из 4: Введите <b>Дополнительные факты / условия</b> (или отправьте <code>-</code>, если нет):",
            reply_markup=_menu([[_btn("❌ Отмена", "admin:content:home")]])
        )
        return

    # Step 3: Facts
    if state.name == "content_create_facts":
        mode = state.data.get("mode", "manual")
        topic = state.data.get("topic", "")
        main_point = state.data.get("main_point", "")
        facts = "" if text == "-" else text
        state_storage.set(message.from_user.id, "content_create_cta", mode=mode, topic=topic, main_point=main_point, facts=facts)
        await message.answer(
            "Шаг 4 из 4: Введите <b>Призыв к действию (CTA)</b>:\n"
            "(Или отправьте <code>-</code> для дефолтного <i>«Полный гайд доступен в нашем Telegram-боте»</i>):",
            reply_markup=_menu([[_btn("❌ Отмена", "admin:content:home")]])
        )
        return

    # Smart 1-step creation
    if state.name == "content_create_smart":
        state_storage.clear(message.from_user.id)
        wait_msg = await message.answer("⏳ Анализирую запрос, подбираю лор и генерирую посты...")
        try:
            async with AsyncSessionFactory() as session:
                idea = await AutoContentSuggester.expand_user_query(session, text)
                post_id = await _create_post_from_idea(session, message.from_user.id, idea)

            payload = await _post_preview_payload(post_id)
            if payload:
                text_p, kb_p = payload
                await wait_msg.edit_text(text_p, reply_markup=kb_p)
                await _send_art_preview(wait_msg, post_id)
        except Exception as e:
            logger.exception("Failed in content_create_smart: %s", e)
            await _safe_edit_text(
                wait_msg,
                f"❌ <b>Ошибка при создании поста:</b>\n<code>{html.escape(str(e)[:300])}</code>",
                reply_markup=_menu([[_btn("🔙 К контенту", "admin:content:home")]]),
            )
        return

    # Step 4: CTA -> Generate post & variants
    if state.name == "content_create_cta":
        mode = state.data.get("mode", "manual")
        topic = str(state.data.get("topic", ""))
        main_point = str(state.data.get("main_point", ""))
        facts = str(state.data.get("facts", ""))
        cta = "Полный гайд доступен в нашем Telegram-боте!" if text == "-" else text
        state_storage.clear(message.from_user.id)

        wait_msg = await message.answer("⏳ Создаю пост и адаптирую под платформы...")
        try:
            async with AsyncSessionFactory() as session:
                idea = TopicIdea(
                    id="manual",
                    category="manual",
                    title=topic,
                    topic=topic,
                    main_point=main_point,
                    facts=facts,
                    cta=cta,
                    target_story="",
                )
                post_id = await _create_post_from_idea(session, message.from_user.id, idea)

            payload = await _post_preview_payload(post_id)
            if payload:
                text_p, kb_p = payload
                await wait_msg.edit_text(text_p, reply_markup=kb_p)
                await _send_art_preview(wait_msg, post_id)
        except Exception as e:
            logger.exception("Failed in content_create_cta: %s", e)
            await _safe_edit_text(
                wait_msg,
                f"❌ <b>Ошибка при создании поста:</b>\n<code>{html.escape(str(e)[:300])}</code>",
                reply_markup=_menu([[_btn("🔙 К контенту", "admin:content:home")]]),
            )
        return

    # Edit single variant text
    if state.name == "content_edit_variant_text":
        variant_id = int(state.data["variant_id"])
        post_id = int(state.data["post_id"])
        state_storage.clear(message.from_user.id)
        async with AsyncSessionFactory() as session:
            await social.update_variant_text(session, variant_id, text)
        await message.answer("✅ Версия обновлена!")
        payload = await _post_preview_payload(post_id)
        if payload:
            text_p, kb_p = payload
            await message.answer(text_p, reply_markup=kb_p)
        return

    # Set image URL or photo
    if state.name == "content_set_image_url":
        post_id = int(state.data["post_id"])
        image_url: str | None = None
        if message.photo or (message.document and (message.document.mime_type or "").startswith("image/")):
            file_obj = message.photo[-1] if message.photo else message.document
            file_id = file_obj.file_id
            os.makedirs("data/generated_images", exist_ok=True)
            local_path = os.path.join("data", "generated_images", f"custom_{post_id}_{int(time.time())}.jpg")
            downloaded_ok = False
            if message.bot:
                try:
                    await message.bot.download(file_obj, destination=local_path)
                    downloaded_ok = os.path.isfile(local_path) and os.path.getsize(local_path) > 0
                except Exception as dl_err:
                    logger.warning(f"Failed to download attached Telegram photo for post {post_id}: {dl_err}")
            if downloaded_ok:
                cdn_url = await upload_image_to_cdn(local_path)
                image_url = cdn_url or local_path
            else:
                image_url = file_id
        elif text.startswith("http://") or text.startswith("https://"):
            image_url = text
        else:
            await message.answer("Пожалуйста, отправьте корректный URL (http/https) или фото.")
            return

        state_storage.clear(message.from_user.id)
        async with AsyncSessionFactory() as session:
            post = await social.get_post_with_variants(session, post_id)
            if post:
                for v in post.variants:
                    await social.update_variant_image(session, v.id, image_url)
        await message.answer("✅ Изображение прикреплено ко всем вариантам!")
        payload = await _post_preview_payload(post_id)
        if payload:
            text_p, kb_p = payload
            await message.answer(text_p, reply_markup=kb_p)
            await _send_art_preview(message, post_id)
        return

    # Schedule datetime
    if state.name == "content_schedule_datetime":
        post_id = int(state.data["post_id"])
        try:
            scheduled_dt = datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
        except ValueError:
            await message.answer("Неверный формат даты. Используйте <code>YYYY-MM-DD HH:MM</code>, например: <code>2026-09-30 18:00</code>")
            return

        state_storage.clear(message.from_user.id)
        async with AsyncSessionFactory() as session:
            await social.update_post_status(session, post_id, PostStatus.SCHEDULED.value, scheduled_at=scheduled_dt)
        await message.answer(f"✅ Публикация запланирована на {scheduled_dt.strftime('%Y-%m-%d %H:%M UTC')}!")
        payload = await _post_preview_payload(post_id)
        if payload:
            text_p, kb_p = payload
            await message.answer(text_p, reply_markup=kb_p)
        return


# --- Database-Driven Post & Image Generator ---

async def _db_stories_payload(session: AsyncSession, page: int = 1, page_size: int = 8) -> tuple[str, InlineKeyboardMarkup]:
    total = int((await session.scalar(select(func.count(Story.id)).where(Story.is_published.is_(True)))) or 0)
    if total == 0:
        total = int((await session.scalar(select(func.count(Story.id)))) or 0)
        base_stmt = select(Story).order_by(Story.views_count.desc(), Story.id.desc())
    else:
        base_stmt = select(Story).where(Story.is_published.is_(True)).order_by(Story.views_count.desc(), Story.id.desc())

    total_pages = max(1, (total + page_size - 1) // page_size)
    page = max(1, min(page, total_pages))
    stories = list((await session.scalars(base_stmt.offset((page - 1) * page_size).limit(page_size))).all())

    rows: list[list[InlineKeyboardButton]] = [
        [_btn(f"📖 {st.title}", f"admin:content:db_story:{st.id}")] for st in stories
    ]
    if total_pages > 1:
        rows.append([
            _btn("⬅️", f"admin:content:db_stories:{max(1, page - 1)}"),
            _btn(f"{page}/{total_pages}", "admin:content:db_noop"),
            _btn("➡️", f"admin:content:db_stories:{min(total_pages, page + 1)}"),
        ])
    rows.append([_btn("🎲 Случайный пост + фото из БД", "admin:content:instant_random")])
    rows.append([_btn("🔙 К контенту", "admin:content:home")])

    text = (
        "📚 <b>Генерация постов и картинок из базы бота</b>\n\n"
        f"Историй в каталоге: <b>{total}</b> (стр. {page}/{total_pages}).\n"
        "Выберите историю — бот достанет реальные серии, цены выборов в алмазах, статы и персонажей из базы, "
        "сделает пост и сгенерирует подходящий арт:"
    )
    return text, _menu(rows)


async def _db_story_detail_payload(session: AsyncSession, story_id: int) -> tuple[str, InlineKeyboardMarkup] | None:
    story = await session.get(Story, story_id)
    if not story:
        return None
    ctx = await AutoContentSuggester.mine_story_db_context(session, story)
    latest_line = ""
    if ctx["latest_season"] and ctx["latest_episode"]:
        ep_t = f" «{ctx['latest_episode_title']}»" if ctx["latest_episode_title"] else ""
        latest_line = f"\n• Крайняя серия в БД: <b>{ctx['latest_season']} сез. {ctx['latest_episode']} сер.{html.escape(ep_t)}</b>"

    text = (
        f"📖 <b>{html.escape(story.title)}</b>\n"
        f"<i>{html.escape(story.genre or 'Интерактивная новелла')}</i>\n\n"
        f"• Сезонов: <b>{ctx['seasons_count']}</b> | Серий: <b>{ctx['episodes_count']}</b>\n"
        f"• Выборов в гайде: <b>{ctx['choices_count']}</b> (платных: {ctx['paid_choices_count']}, ~{ctx['total_diamonds']} 💎)\n"
        f"• Персонажей в БД: <b>{len(ctx['characters'])}</b> (фаворитов: {len(ctx['love_interests'])})"
        f"{latest_line}\n\n"
        "Выберите, что сгенерировать на основе данных из БД:"
    )
    rows = [
        [_btn("✨ Авто-пост + фото (из БД)", f"admin:content:db_gen_post:{story.id}:auto")],
        [
            _btn("💎 Алмазы и траты", f"admin:content:db_gen_post:{story.id}:diamonds"),
            _btn("⚖️ Статы и баланс", f"admin:content:db_gen_post:{story.id}:stats"),
        ],
        [
            _btn("🎬 Свежая серия", f"admin:content:db_gen_post:{story.id}:latest_episode"),
            _btn("🎭 Сложный выбор", f"admin:content:db_gen_post:{story.id}:dilemma"),
        ],
        [
            _btn("📖 Обзор новеллы", f"admin:content:db_gen_post:{story.id}:overview"),
            _btn("❤️ Пост про фаворита", f"admin:content:db_chars:{story.id}:post"),
        ],
        [
            _btn("🎨 Картинка (история)", f"admin:content:db_gen_img:{story.id}:story"),
            _btn("🖼 Картинка (персонаж)", f"admin:content:db_chars:{story.id}:image"),
        ],
        [_btn("🔙 К списку историй", "admin:content:db_stories:1"), _btn("🏠 Контент", "admin:content:home")],
    ]
    return text, _menu(rows)


async def _db_characters_payload(
    session: AsyncSession,
    story_id: int,
    mode: str = "post",
) -> tuple[str, InlineKeyboardMarkup] | None:
    story = await session.get(Story, story_id)
    if not story:
        return None
    ctx = await AutoContentSuggester.mine_story_db_context(session, story)
    chars: list[Character] = ctx["characters"]
    if not chars:
        return None

    is_image_mode = mode == "image"
    action_prefix = "admin:content:db_gen_char_img" if is_image_mode else "admin:content:db_gen_char_post"
    rows: list[list[InlineKeyboardButton]] = []
    for ch in chars[:16]:
        icon = "❤️" if ch.is_love_interest else "👤"
        rows.append([_btn(f"{icon} {ch.name}", f"{action_prefix}:{story.id}:{ch.id}")])
    rows.append([_btn("🔙 К истории", f"admin:content:db_story:{story.id}"), _btn("🏠 Контент", "admin:content:home")])

    purpose = "генерации картинки для поста" if is_image_mode else "генерации поста и арта"
    text = (
        f"👥 <b>Персонажи истории «{html.escape(story.title)}»</b>\n\n"
        f"Всего в базе: <b>{len(chars)}</b>.\n"
        f"Выберите персонажа для {purpose}:"
    )
    return text, _menu(rows)


@router.callback_query(F.data == "admin:content:db_noop")
async def content_db_noop(callback: CallbackQuery) -> None:
    await callback.answer()


@router.callback_query(F.data.startswith("admin:content:db_stories:"))
async def content_db_stories_callback(callback: CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        await _deny(callback)
        return
    page = int(callback.data.split(":")[3])
    async with AsyncSessionFactory() as session:
        text, kb = await _db_stories_payload(session, page=page)
    await _safe_edit_text(callback.message, text, reply_markup=kb)
    await callback.answer()


@router.callback_query(F.data.startswith("admin:content:db_story:"))
async def content_db_story_detail_callback(callback: CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        await _deny(callback)
        return
    story_id = int(callback.data.split(":")[3])
    async with AsyncSessionFactory() as session:
        payload = await _db_story_detail_payload(session, story_id)
    if not payload:
        await callback.answer("История не найдена в базе.", show_alert=True)
        return
    await _safe_edit_text(callback.message, payload[0], reply_markup=payload[1])
    await callback.answer()


@router.callback_query(F.data.startswith("admin:content:db_chars:"))
async def content_db_chars_callback(callback: CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        await _deny(callback)
        return
    _, _, _, story_id_str, mode = callback.data.split(":")
    story_id = int(story_id_str)
    async with AsyncSessionFactory() as session:
        payload = await _db_characters_payload(session, story_id, mode=mode)
    if not payload:
        await callback.answer("Персонажи для этой истории пока не добавлены в базу.", show_alert=True)
        return
    await _safe_edit_text(callback.message, payload[0], reply_markup=payload[1])
    await callback.answer()


async def _handle_db_post_generation(
    callback: CallbackQuery,
    story_id: int,
    *,
    category: str = "auto",
    character_id: int | None = None,
) -> None:
    await callback.answer("Собираю данные из БД и генерирую пост + арт...")
    await _safe_edit_text(
        callback.message,
        "⏳ <b>Генерирую пост и картинку по базе бота...</b>\n"
        "<i>Достаю серии, выборы, статы и формирую иллюстрацию.</i>",
    )
    try:
        async with AsyncSessionFactory() as session:
            idea = await AutoContentSuggester.build_post_idea_for_story(
                session,
                story_id,
                category=category,
                character_id=character_id,
            )
            if not idea:
                await _safe_edit_text(
                    callback.message,
                    "❌ История не найдена в базе.",
                    reply_markup=_menu([[_btn("🔙 К историям", "admin:content:db_stories:1")]]),
                )
                return
            post_id = await _create_post_from_idea(session, callback.from_user.id, idea)

        payload = await _post_preview_payload(post_id)
        if payload and callback.message:
            text, kb = payload
            await _safe_edit_text(callback.message, text, reply_markup=kb)
            await _send_art_preview(callback.message, post_id)
    except Exception as e:
        logger.exception("Failed DB post generation story=%s cat=%s: %s", story_id, category, e)
        await _safe_edit_text(
            callback.message,
            f"❌ <b>Ошибка генерации поста из БД:</b>\n<code>{html.escape(str(e)[:300])}</code>",
            reply_markup=_menu([[_btn("🔙 К истории", f"admin:content:db_story:{story_id}")]]),
        )


@router.callback_query(F.data.startswith("admin:content:db_gen_post:"))
async def content_db_gen_post_callback(callback: CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        await _deny(callback)
        return
    _, _, _, story_id_str, category = callback.data.split(":")
    await _handle_db_post_generation(callback, int(story_id_str), category=category)


@router.callback_query(F.data.startswith("admin:content:db_gen_char_post:"))
async def content_db_gen_char_post_callback(callback: CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        await _deny(callback)
        return
    _, _, _, story_id_str, char_id_str = callback.data.split(":")
    await _handle_db_post_generation(
        callback,
        int(story_id_str),
        category="favorite",
        character_id=int(char_id_str),
    )


async def _handle_db_image_generation(
    callback: CallbackQuery,
    story_id: int,
    *,
    character_id: int | None = None,
    scene_type: str = "story",
) -> None:
    await callback.answer("Генерирую картинку по базе данных...")
    if not callback.message:
        return
    wait_msg = await callback.message.answer("🎨 Генерирую картинку для поста по данным из базы бота...")
    try:
        async with AsyncSessionFactory() as session:
            built = await AutoContentSuggester.build_image_concept_from_db(
                session,
                story_id,
                character_id=character_id,
                scene_type=scene_type,
            )
        if not built:
            await _safe_edit_text(
                wait_msg,
                "❌ История не найдена в базе.",
                reply_markup=_menu([[_btn("🔙 К историям", "admin:content:db_stories:1")]]),
            )
            return

        story, character, concept = built
        query_label = f"{story.title} — {character.name}" if character else story.title
        img_key, final_img, prompt_used, err = await _run_image_generation_from_concept(
            query_label,
            concept,
            apply_overlay=False,
            story_id=story.id,
            character_id=character.id if character else None,
            scene_type=scene_type,
        )
        if not img_key or not final_img:
            await _safe_edit_text(
                wait_msg,
                f"⚠️ <b>Ошибка генерации фото из БД:</b>\n<code>{html.escape((err or '')[:300])}</code>",
                reply_markup=_menu([[_btn("🔙 К истории", f"admin:content:db_story:{story_id}")]]),
            )
            return
        try:
            await wait_msg.delete()
        except Exception:
            pass
        await _send_generated_photo_result(callback.message, img_key, final_img, query_label, prompt_used)
    except Exception as e:
        logger.exception("Failed DB image generation story=%s char=%s: %s", story_id, character_id, e)
        await _safe_edit_text(
            wait_msg,
            f"❌ <b>Ошибка генерации картинки из БД:</b>\n<code>{html.escape(str(e)[:300])}</code>",
            reply_markup=_menu([[_btn("🔙 К истории", f"admin:content:db_story:{story_id}")]]),
        )


@router.callback_query(F.data.startswith("admin:content:db_gen_img:"))
async def content_db_gen_img_callback(callback: CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        await _deny(callback)
        return
    _, _, _, story_id_str, scene_type = callback.data.split(":")
    await _handle_db_image_generation(callback, int(story_id_str), scene_type=scene_type)


@router.callback_query(F.data.startswith("admin:content:db_gen_char_img:"))
async def content_db_gen_char_img_callback(callback: CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        await _deny(callback)
        return
    _, _, _, story_id_str, char_id_str = callback.data.split(":")
    await _handle_db_image_generation(
        callback,
        int(story_id_str),
        character_id=int(char_id_str),
        scene_type="romance",
    )
