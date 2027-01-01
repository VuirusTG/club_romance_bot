import asyncio
import json
import os
from unittest.mock import AsyncMock, MagicMock, patch

from aiogram.types import Chat, FSInputFile, Message, User as TgUser
from PIL import Image

from bot.config import get_settings
from bot.database.database import AsyncSessionFactory
from bot.database.repositories import social
from bot.handlers.admin_content import _post_preview_payload, content_make_video_callback
from bot.services.content_engine.image_providers import ImageGenerationResult
from bot.services.content_engine.video_generator import (
    VideoContentGenerator,
    VideoGenerationResult,
    cleanup_video_result,
)


def test_video_script_deterministic_and_llm(monkeypatch):
    gen = VideoContentGenerator()
    monkeypatch.setattr(
        gen,
        "settings",
        MagicMock(
            cloudflare_api_token="",
            cloudflare_account_id="",
            openai_api_key="",
        ),
    )

    async def _run():
        script = await gen.build_script(
            topic="Секреты ветки с Аменом",
            source_text="В новой серии «Песнь о Красном Ниле» скрыта важная развилка с Аменом. Выбор за алмазы открывает тайную сцену.",
            target_story="Песнь о Красном Ниле",
        )
        assert script.source_provider == "deterministic"
        assert len(script.scenes) == 4
        assert script.story_badge == "Песнь о Красном Ниле"
        assert all(s.caption and s.voiceover and s.image_prompt for s in script.scenes)

    asyncio.run(_run())


def test_video_frame_render_and_real_mp4_assembly(tmp_path, monkeypatch):
    from bot.services.content_engine import video_generator as vg_mod

    src_img = Image.new("RGB", (600, 600), color=(110, 40, 85))
    src_path = str(tmp_path / "src_art.jpg")
    src_img.save(src_path, format="JPEG")

    bg_path = str(tmp_path / "bg.png")
    VideoContentGenerator.render_background_png(None, bg_path, target_w=540, target_h=960, scene_idx=0)
    with Image.open(bg_path) as b:
        assert b.size == (540, 960)

    ov_path = str(tmp_path / "ov.png")
    VideoContentGenerator.render_overlay_png(
        out_path=ov_path,
        width=540,
        height=960,
        story_badge="Секрет Небес 2",
        caption_text="Какой выбор за алмазы спасёт отношения?",
        scene_idx=1,
        total_scenes=4,
    )
    with Image.open(ov_path) as ov:
        assert ov.size == (540, 960)
        assert ov.mode == "RGBA"

    comp_path = str(tmp_path / "composed.png")
    with open(src_path, "rb") as fh:
        VideoContentGenerator.render_composed_scene_png(
            raw_bytes=fh.read(),
            out_path=comp_path,
            width=540,
            height=960,
            story_badge="Секрет Небес 2",
            caption_text="Проверяем встроенный HUD",
            scene_idx=0,
            total_scenes=4,
        )
    with Image.open(comp_path) as comp:
        assert comp.size == (540, 960)
        assert comp.mode == "RGB"

    # End-to-end MP4 assembly using real imageio-ffmpeg binary (short 4-scene silent fallback)
    mock_router = MagicMock()
    mock_router.generate_with_fallback = AsyncMock(
        return_value=ImageGenerationResult(
            image_url=src_path,
            local_path=src_path,
            provider="mock",
            model="mock",
            cost_usd=0.0,
            width=600,
            height=600,
            mime_type="image/jpeg",
            file_size_bytes=5000,
            prompt_used="prompt",
            is_success=True,
        )
    )

    gen = VideoContentGenerator(image_router=mock_router)
    monkeypatch.setattr(
        gen,
        "settings",
        MagicMock(
            video_generation_enabled=True,
            video_width=360,
            video_height=640,
            video_fps=12,
            video_voice="ru-RU-SvetlanaNeural",
            image_generation_enabled=True,
            image_dry_run=False,
            cloudflare_api_token="",
            cloudflare_account_id="",
            openai_api_key="",
        ),
    )
    monkeypatch.setattr(vg_mod.VideoContentGenerator, "_synthesize_scene_voice", AsyncMock(return_value=False))

    async def _run():
        stages: list[str] = []

        async def _progress(msg: str) -> None:
            stages.append(msg)

        res = await gen.generate_video_for_post(
            topic="Развилка в Секрете Небес 2",
            source_text="Цена сцены 50 алмазов. Разбираем последствия выбора.",
            target_story="Секрет Небес 2",
            existing_image_ref=src_path,
            max_ai_scenes=0,
            progress_cb=_progress,
        )
        assert len(stages) == 4
        assert res.is_success is True, res.error_message
        assert res.video_path and os.path.exists(res.video_path)
        assert res.file_size_bytes > 1000
        assert res.width == 360 and res.height == 640
        assert res.has_voiceover is False
        assert res.work_dir and os.path.isdir(res.work_dir)

        work_dir = res.work_dir
        cleanup_video_result(res)
        assert not os.path.exists(work_dir)

    asyncio.run(_run())


def test_admin_make_video_button_and_callback(tmp_path):
    async def _run():
        admin_id = next(iter(get_settings().admin_id_set), 587512070)
        async with AsyncSessionFactory() as session:
            post = await social.create_social_post(
                session=session,
                topic="Тестовый пост для видео 9:16",
                source_text="Детали истории и выборов для ролика.",
                created_by=admin_id,
            )
            await social.create_variant(session, post.id, "telegram", "Текст поста")
            post_id = post.id

        try:
            payload = await _post_preview_payload(post_id)
            assert payload is not None
            _, kb = payload
            cbs = [btn.callback_data for row in kb.inline_keyboard for btn in row if btn.callback_data]
            assert f"admin:content:make_video:{post_id}" in cbs

            work_dir = tmp_path / "vid_out"
            work_dir.mkdir()
            fake_mp4 = work_dir / "out.mp4"
            fake_mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42fakevideo")

            fake_res = VideoGenerationResult(
                is_success=True,
                video_path=str(fake_mp4),
                duration_seconds=14.2,
                width=720,
                height=1280,
                file_size_bytes=fake_mp4.stat().st_size,
                has_voiceover=True,
                work_dir=str(work_dir),
            )

            status_msg = MagicMock()
            status_msg.edit_text = AsyncMock()
            status_msg.delete = AsyncMock()

            cb = MagicMock()
            cb.from_user = TgUser(id=admin_id, is_bot=False, first_name="Admin")
            cb.data = f"admin:content:make_video:{post_id}"
            cb.answer = AsyncMock()
            cb.message = MagicMock(spec=Message)
            cb.message.chat = Chat(id=admin_id, type="private")
            cb.message.bot = MagicMock()
            cb.message.answer = AsyncMock(return_value=status_msg)
            cb.message.answer_video = AsyncMock()

            with patch(
                "bot.handlers.admin_content.VideoContentGenerator.generate_video_for_post",
                AsyncMock(return_value=fake_res),
            ):
                await content_make_video_callback(cb)

            cb.message.answer_video.assert_awaited_once()
            call_kwargs = cb.message.answer_video.await_args.kwargs
            assert isinstance(call_kwargs["video"], FSInputFile)
            assert call_kwargs["width"] == 720
            assert call_kwargs["height"] == 1280
            assert "TikTok" in call_kwargs["caption"]
            assert not os.path.exists(work_dir)
        finally:
            async with AsyncSessionFactory() as session:
                await social.delete_social_post(session, post_id)

    asyncio.run(_run())
