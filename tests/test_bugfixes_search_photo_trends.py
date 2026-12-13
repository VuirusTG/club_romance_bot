import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiogram import Bot, Dispatcher
from aiogram.types import Chat, Message, PhotoSize, Update, User as TgUser

from bot.config import get_settings
from bot.database.database import AsyncSessionFactory
from bot.database.repositories import content, social
from bot.handlers import register_handlers
from bot.handlers.admin_content import (
    _cached_generated_images,
    _cached_signals,
    _content_home_payload,
    _has_content_state,
    _post_preview_payload,
    _run_standalone_image_gen,
    _send_art_preview,
    content_fsm_message_handler,
    content_pick_signal_callback,
)
from bot.services.content_engine.image_providers import ImageGenerationResult
from bot.services.content_engine.types import PostStatus, SocialPlatform
from bot.services.search_service import search_results_payload
from bot.states.states import state_storage


def test_cyrillic_case_insensitive_search():
    async def _run():
        async with AsyncSessionFactory() as session:
            # Lowercase Cyrillic search for story & character
            res_story = await content.global_search(session, "секрет небес")
            assert len(res_story["stories"]) > 0
            assert any("Секрет Небес" in s.title for s in res_story["stories"])

            res_char = await content.global_search(session, "люцифер")
            assert len(res_char["characters"]) > 0
            assert any(c.name == "Люцифер" for c in res_char["characters"])

            # ё -> е normalization
            res_yo = await content.global_search(session, "рожденная луной")
            assert any("Рожд" in s.title for s in res_yo["stories"])

            # Formatted payload with HTML safety
            text, kb = await search_results_payload(session, "люцифер")
            assert "👤 <b>Персонажи:</b>" in text
            assert "Люцифер" in text
            cbs = [btn.callback_data for row in kb.inline_keyboard for btn in row]
            assert any(cb and cb.startswith("char:") for cb in cbs)

    asyncio.run(_run())


def test_search_router_not_blocked_by_admin_content_handler():
    """Ensure messages in 'search' state are NOT swallowed by admin_content router."""
    async def _run():
        admin_id = next(iter(get_settings().admin_id_set), 587512070)
        state_storage.set(admin_id, "search")
        try:
            msg = MagicMock(spec=Message)
            msg.from_user = TgUser(id=admin_id, is_bot=False, first_name="Admin")
            msg.text = "люцифер"

            # _has_content_state must return False during search state
            assert _has_content_state(msg) is False

            # Full Dispatcher routing check: search.router must receive the message
            dp = Dispatcher()
            register_handlers(dp)
            bot = MagicMock(spec=Bot)
            bot.id = 999999

            captured_texts: list[str] = []

            async def fake_answer(self_msg, text, **kwargs):
                captured_texts.append(text)
                return self_msg

            tg_user = TgUser(id=admin_id, is_bot=False, first_name="Admin")
            tg_chat = Chat(id=admin_id, type="private")
            real_msg = Message(
                message_id=101,
                date=1700000000,
                chat=tg_chat,
                from_user=tg_user,
                text="люцифер",
            )
            update = Update(update_id=1, message=real_msg)
            with patch.object(Message, "answer", new=fake_answer):
                await dp.feed_update(bot, update)

            assert len(captured_texts) == 1
            assert "Люцифер" in captured_texts[0]
            assert state_storage.get(admin_id) is None
        finally:
            state_storage.clear(admin_id)

    asyncio.run(_run())


def test_custom_photo_attachment_and_draft_reopen(tmp_path):
    """Ensure attaching a Telegram file_id, local path, or HTTP URL never crashes _post_preview_payload."""
    async def _run():
        async with AsyncSessionFactory() as session:
            post = await social.create_social_post(
                session=session,
                topic="Пост с <тегом> & фото",
                source_text="Текст",
                created_by=123,
            )
            # Create long HTML text that would break if truncated mid-tag
            long_html = "<b>Очень длинный заголовок новости Клуба Романтики " + ("слово " * 60) + "</b>"
            for plat in ["telegram", "vk", "instagram", "threads"]:
                await social.create_variant(
                    session=session,
                    post_id=post.id,
                    platform=plat,
                    text=long_html,
                    image_prompt="Prompt <test>",
                )

            try:
                # 1. Attach Telegram file_id directly
                fetched = await social.get_post_with_variants(session, post.id)
                for v in fetched.variants:
                    await social.update_variant_image(session, v.id, "AgACAgIAAxkBAAIBZ2TestFileId123")

                payload1 = await _post_preview_payload(post.id)
                assert payload1 is not None
                text1, kb1 = payload1
                assert "Прикреплённое фото (Telegram)" in text1
                # Must not contain unclosed <b> from truncated variant text
                assert text1.count("<b>") == text1.count("</b>")
                cbs1 = [btn.callback_data for row in kb1.inline_keyboard for btn in row]
                assert f"admin:content:show_art:{post.id}" in cbs1

                # _send_art_preview should send Telegram file_id without failing
                mock_msg = MagicMock(spec=Message)
                mock_msg.chat = SimpleNamespace(id=587512070)
                mock_msg.bot = MagicMock()
                mock_msg.bot.send_photo = AsyncMock()
                sent = await _send_art_preview(mock_msg, post.id)
                assert sent is True
                mock_msg.bot.send_photo.assert_awaited_once()

                # 2. Attach local file path
                img_file = tmp_path / "custom.jpg"
                img_file.write_bytes(b"\xff\xd8\xff\xe0test")
                for v in fetched.variants:
                    await social.update_variant_image(session, v.id, str(img_file))

                payload2 = await _post_preview_payload(post.id)
                assert payload2 is not None
                assert "Сохранён локально" in payload2[0]

                # 3. Test FSM handler content_set_image_url with Telegram Photo
                admin_id = next(iter(get_settings().admin_id_set), 587512070)
                state_storage.set(admin_id, "content_set_image_url", post_id=post.id)
                fsm_msg = MagicMock(spec=Message)
                fsm_msg.from_user = TgUser(id=admin_id, is_bot=False, first_name="Admin")
                fsm_msg.chat = Chat(id=admin_id, type="private")
                fsm_msg.text = None
                fsm_msg.document = None
                fsm_msg.photo = [PhotoSize(file_id="AgACTestPhotoId", file_unique_id="u1", width=800, height=1000)]
                fsm_msg.bot = MagicMock()
                fsm_msg.bot.download = AsyncMock(side_effect=RuntimeError("mock offline"))
                fsm_msg.bot.send_photo = AsyncMock()
                fsm_msg.answer = AsyncMock()

                await content_fsm_message_handler(fsm_msg)
                assert state_storage.get(admin_id) is None
                # Should reply with confirmation AND the updated draft preview!
                assert fsm_msg.answer.await_count >= 2
                preview_call_text = fsm_msg.answer.await_args_list[1].args[0]
                assert f"Пост #{post.id}" in preview_call_text
                fsm_msg.bot.send_photo.assert_awaited_once()
            finally:
                await social.delete_social_post(session, post.id)

    asyncio.run(_run())


def test_content_home_has_image_gen_button_and_standalone_generation():
    async def _run():
        text, kb = await _content_home_payload()
        cbs = [btn.callback_data for row in kb.inline_keyboard for btn in row]
        assert "admin:content:gen_image" in cbs

        mock_res = ImageGenerationResult(
            image_url="https://iili.io/test_art.jpg",
            local_path=None,
            provider="cloudflare",
            model="flux",
            cost_usd=0.012,
            width=768,
            height=960,
            mime_type="image/jpeg",
            file_size_bytes=50000,
            prompt_used="test prompt",
            is_success=True,
        )
        with patch("bot.handlers.admin_content.ai_engine.generate_image", AsyncMock(return_value=mock_res)):
            img_key, url, prompt_used, err = await _run_standalone_image_gen("Люцифер на балконе")
            assert err is None
            assert img_key is not None
            assert url == "https://iili.io/test_art.jpg"
            assert img_key in _cached_generated_images
            _cached_generated_images.pop(img_key, None)

    asyncio.run(_run())


def test_trends_pick_signal_recovers_empty_cache_and_handles_html():
    """Ensure picking a trend signal works even if _cached_signals was cleared (e.g. after restart)."""
    async def _run():
        admin_id = next(iter(get_settings().admin_id_set), 587512070)
        _cached_signals.clear()

        cb = MagicMock()
        cb.from_user = TgUser(id=admin_id, is_bot=False, first_name="Admin")
        cb.data = "admin:content:pick_signal:diamond_secret_sn2"
        cb.answer = AsyncMock()
        cb.message = MagicMock(spec=Message)
        cb.message.chat = Chat(id=admin_id, type="private")
        cb.message.edit_text = AsyncMock()
        cb.message.bot = MagicMock()
        cb.message.bot.send_photo = AsyncMock()

        created_post_id: list[int] = []
        orig_create = None

        from bot.handlers import admin_content as ac_mod
        orig_create = ac_mod._create_post_from_idea

        async def wrapped_create(*args, **kwargs):
            pid = await orig_create(*args, **kwargs)
            created_post_id.append(pid)
            return pid

        mock_img_res = ImageGenerationResult(
            image_url="data/generated_images/missing_local_test.jpg",
            local_path="data/generated_images/missing_local_test.jpg",
            provider="cloudflare",
            model="flux",
            cost_usd=0.01,
            width=768,
            height=960,
            mime_type="image/jpeg",
            file_size_bytes=1000,
            prompt_used="prompt",
            is_success=True,
        )

        with (
            patch("bot.handlers.admin_content.ai_engine.generate_image", AsyncMock(return_value=mock_img_res)),
            patch("bot.handlers.admin_content.ai_engine._generate_with_cloudflare_llm", AsyncMock(return_value=None)),
            patch("bot.handlers.admin_content.ai_engine._generate_with_openai", AsyncMock(return_value=None)),
            patch("bot.handlers.admin_content._create_post_from_idea", side_effect=wrapped_create),
        ):
            await content_pick_signal_callback(cb)

        assert len(created_post_id) == 1
        # Must NOT fail with NameError or edit_text error
        last_edit = cb.message.edit_text.await_args_list[-1]
        assert f"Пост #{created_post_id[0]}" in last_edit.args[0]

        async with AsyncSessionFactory() as session:
            await social.delete_social_post(session, created_post_id[0])

    asyncio.run(_run())


def test_image_router_skips_unconfigured_gemini_and_reports_missing_keys():
    from bot.config import Settings
    from bot.services.content_engine.image_providers import ImageGenerationRouter

    async def _run():
        # Case 1: No keys configured anywhere & Pollinations disabled -> clear diagnostic message
        s_empty = Settings(
            image_provider="gemini",
            gemini_api_key="",
            image_api_key="",
            cloudflare_api_token="",
            cloudflare_account_id="",
            kandinsky_api_key="",
            kandinsky_secret_key="",
            pollinations_enabled=False,
        )
        router_empty = ImageGenerationRouter(s_empty)
        res_empty = await router_empty.generate_with_fallback("test prompt")
        assert res_empty.is_success is False
        assert "CLOUDFLARE_API_TOKEN" in (res_empty.error_message or "")
        assert "GEMINI_API_KEY" in (res_empty.error_message or "")

        # Case 1b: No keys configured anywhere, default pollinations_enabled=True -> falls back to free Pollinations
        s_free = Settings(
            image_provider="auto",
            gemini_api_key="",
            image_api_key="",
            cloudflare_api_token="",
            cloudflare_account_id="",
            kandinsky_api_key="",
            kandinsky_secret_key="",
            pollinations_enabled=True,
        )
        router_free = ImageGenerationRouter(s_free)
        mock_pol_res = ImageGenerationResult(
            image_url="https://iili.io/pol_ok.jpg",
            local_path=None,
            provider="pollinations",
            model="pollinations-flux",
            cost_usd=0.0,
            width=768,
            height=960,
            mime_type="image/jpeg",
            file_size_bytes=12345,
            prompt_used="test prompt",
            is_success=True,
        )
        with patch.object(router_free.pollinations_provider, "generate", AsyncMock(return_value=mock_pol_res)):
            res_free = await router_free.generate_with_fallback("test prompt")
            assert res_free.is_success is True
            assert res_free.provider == "pollinations"

        # Case 2: image_provider='gemini' without key, but Cloudflare IS configured -> falls back to Cloudflare
        s_cf = Settings(
            image_provider="gemini",
            gemini_api_key="",
            image_api_key="",
            cloudflare_api_token="cf_tok",
            cloudflare_account_id="cf_acc",
            kandinsky_api_key="",
            kandinsky_secret_key="",
        )
        router_cf = ImageGenerationRouter(s_cf)
        mock_cf_res = ImageGenerationResult(
            image_url="https://iili.io/cf_ok.jpg",
            local_path=None,
            provider="cloudflare",
            model="flux",
            cost_usd=0.012,
            width=768,
            height=960,
            mime_type="image/jpeg",
            file_size_bytes=12345,
            prompt_used="test prompt",
            is_success=True,
        )
        with patch.object(router_cf.cloudflare_provider, "generate", AsyncMock(return_value=mock_cf_res)):
            res_cf = await router_cf.generate_with_fallback("test prompt")
            assert res_cf.is_success is True
            assert res_cf.provider == "cloudflare"

    asyncio.run(_run())

