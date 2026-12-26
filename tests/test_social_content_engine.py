import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch
import pytest

from bot.database.database import AsyncSessionFactory
from bot.database.models import SocialPost, SocialPostVariant
from bot.database.repositories import social
from bot.handlers.admin import _admin_home_keyboard
from bot.handlers.admin_content import _content_home_payload, _social_settings_keyboard
from bot.services.content_engine.ai_generator import ContentAIEngine
from bot.services.content_engine.attribution import generate_deep_link, parse_attribution_payload
from bot.services.content_engine.brand_voice import build_user_prompt
from bot.services.content_engine.publishers import (
    InstagramPublisher,
    TelegramPublisher,
    ThreadsPublisher,
    VkPublisher,
)
from bot.services.content_engine.scheduler import (
    dispatch_post,
    publish_single_variant,
    run_scheduled_publications_once,
)
from bot.services.content_engine.types import (
    PostStatus,
    PublishResult,
    SocialPlatform,
    VariantStatus,
)


def test_brand_voice_prompt_and_ai_fallback():
    prompt = build_user_prompt(
        topic="Экономия алмазов",
        main_point="В 3 серии можно пропустить платье",
        facts="Платье не дает статы",
        cta="Гайд в боте",
        target_story="7 Братьев",
    )
    assert "Экономия алмазов" in prompt
    assert "7 Братьев" in prompt
    assert "JSON" in prompt

    engine = ContentAIEngine(api_key=None)
    result = engine._generate_template_fallback(
        topic="Экономия алмазов",
        main_point="В 3 серии можно пропустить платье",
        facts="Платье не дает статы",
        cta="Гайд в боте",
        target_story="7 Братьев",
    )
    assert SocialPlatform.TELEGRAM in result.variants
    assert SocialPlatform.VK in result.variants
    assert SocialPlatform.INSTAGRAM in result.variants
    assert SocialPlatform.THREADS in result.variants
    assert result.image_prompt
    assert "--ar 4:5" in result.image_prompt

    # Verify platform-specific rules
    tg_text = result.variants[SocialPlatform.TELEGRAM].text
    assert "Экономия алмазов" in tg_text
    assert "Гайд" in tg_text

    ig_text = result.variants[SocialPlatform.INSTAGRAM].text
    assert "#клубромантики" in ig_text

    threads_text = result.variants[SocialPlatform.THREADS].text
    assert "?" in threads_text  # Ends with question/discussion prompt


def test_admin_keyboard_and_settings_display():
    kb = _admin_home_keyboard()
    all_texts = [btn.text for row in kb.inline_keyboard for btn in row]
    all_cbs = [btn.callback_data for row in kb.inline_keyboard for btn in row]
    assert "📱 Контент" in all_texts
    assert "admin:content:home" in all_cbs

    text, kb_settings = _social_settings_keyboard()
    assert "Telegram:" in text
    assert "VK:" in text
    assert "Instagram:" in text
    assert "Threads:" in text
    assert "Dry-Run:" in text
    # Ensure no secrets or tokens are ever leaked
    assert "token" not in text.lower() or "защищены" in text


def test_social_models_and_repository_crud():
    async def _test():
        async with AsyncSessionFactory() as session:
            # 1. Create Post
            post = await social.create_social_post(
                session=session,
                topic="Тестовая тема",
                source_text="Основная мысль",
                created_by=123456,
            )
            assert post.id is not None
            assert post.status == PostStatus.DRAFT.value

            # 2. Create Variants
            var_tg = await social.create_variant(
                session=session,
                post_id=post.id,
                platform=SocialPlatform.TELEGRAM.value,
                text="Текст для телеграм",
                image_prompt="A beautiful art prompt",
            )
            var_vk = await social.create_variant(
                session=session,
                post_id=post.id,
                platform=SocialPlatform.VK.value,
                text="Текст для вк",
            )
            assert var_tg.id is not None
            assert var_vk.id is not None

            # 3. Update variant text & image
            await social.update_variant_text(session, var_tg.id, "Обновленный текст для TG")
            await social.update_variant_image(session, var_tg.id, "https://example.com/cover.jpg")

            # 4. Fetch with relations
            fetched = await social.get_post_with_variants(session, post.id)
            assert fetched is not None
            assert len(fetched.variants) == 2
            tg_fetched = next(v for v in fetched.variants if v.platform == SocialPlatform.TELEGRAM.value)
            assert tg_fetched.text == "Обновленный текст для TG"
            assert tg_fetched.image_url == "https://example.com/cover.jpg"

            # 5. Cleanup
            await social.delete_social_post(session, post.id)
            assert await social.get_post_with_variants(session, post.id) is None

    asyncio.run(_test())


def test_publishers_dry_run():
    async def _test():
        v = SocialPostVariant(
            id=999,
            post_id=1,
            platform="telegram",
            text="Тестовый пост",
            image_url=None,
        )

        tg_pub = TelegramPublisher()
        vk_pub = VkPublisher()
        ig_pub = InstagramPublisher()
        th_pub = ThreadsPublisher()

        # Dry-run execution
        res_tg = await tg_pub.publish(v, dry_run=True)
        assert res_tg.success is True
        assert res_tg.is_dry_run is True
        assert "dry_run_tg" in res_tg.external_post_id

        res_vk = await vk_pub.publish(v, dry_run=True)
        assert res_vk.success is True
        assert res_vk.is_dry_run is True

        res_ig = await ig_pub.publish(v, dry_run=True)
        assert res_ig.success is True
        assert res_ig.is_dry_run is True

        res_th = await th_pub.publish(v, dry_run=True)
        assert res_th.success is True
        assert res_th.is_dry_run is True

    asyncio.run(_test())


def test_duplicate_publication_protection_and_idempotency():
    async def _test():
        async with AsyncSessionFactory() as session:
            post = await social.create_social_post(
                session=session,
                topic="Идемпотентность",
                source_text="Тест",
                created_by=111,
            )
            variant = await social.create_variant(
                session=session,
                post_id=post.id,
                platform=SocialPlatform.TELEGRAM.value,
                text="Пост для проверки дублей",
            )

            mock_pub = MagicMock()
            mock_pub.publish = AsyncMock(return_value=PublishResult(success=True, external_post_id="tg_12345"))

            # First call publishes
            res1 = await publish_single_variant(session, variant, mock_pub, dry_run=False)
            assert res1.success is True
            assert res1.external_post_id == "tg_12345"
            assert mock_pub.publish.call_count == 1

            # Second call on refreshed variant MUST skip publishing
            refreshed = await social.get_variant(session, variant.id)
            assert refreshed.status == VariantStatus.PUBLISHED.value
            assert refreshed.external_post_id == "tg_12345"

            res2 = await publish_single_variant(session, refreshed, mock_pub, dry_run=False)
            assert res2.success is True
            # Call count MUST remain 1 (no duplicate network call!)
            assert mock_pub.publish.call_count == 1

            await social.delete_social_post(session, post.id)

    asyncio.run(_test())


def test_partial_publishing_and_retry_limit():
    async def _test():
        async with AsyncSessionFactory() as session:
            post = await social.create_social_post(
                session=session,
                topic="Частичная публикация",
                source_text="Тест",
                created_by=111,
            )
            var_tg = await social.create_variant(session, post.id, SocialPlatform.TELEGRAM.value, "Текст TG")
            var_ig = await social.create_variant(session, post.id, SocialPlatform.INSTAGRAM.value, "Текст IG")

            pub_tg = MagicMock()
            pub_tg.publish = AsyncMock(return_value=PublishResult(success=True, external_post_id="tg_ok"))

            pub_ig = MagicMock()
            pub_ig.publish = AsyncMock(return_value=PublishResult(success=False, error_message="IG API token expired"))

            publishers = {
                SocialPlatform.TELEGRAM.value: pub_tg,
                SocialPlatform.INSTAGRAM.value: pub_ig,
            }

            full_post = await social.get_post_with_variants(session, post.id)
            results = await dispatch_post(session, full_post, publishers, dry_run=False)

            assert results[SocialPlatform.TELEGRAM.value].success is True
            assert results[SocialPlatform.INSTAGRAM.value].success is False

            # Post status must be PARTIALLY_PUBLISHED
            post_after = await social.get_post_with_variants(session, post.id)
            assert post_after.status == PostStatus.PARTIALLY_PUBLISHED.value

            # Retry failed IG variant 2 more times to trigger max limit of 3
            var_ig_refreshed = next(v for v in post_after.variants if v.platform == SocialPlatform.INSTAGRAM.value)
            assert var_ig_refreshed.retry_count == 1

            # Attempt 2
            await publish_single_variant(session, var_ig_refreshed, pub_ig, dry_run=False)
            var_ig_2 = await social.get_variant(session, var_ig_refreshed.id)
            assert var_ig_2.retry_count == 2
            assert var_ig_2.status == VariantStatus.APPROVED.value

            # Attempt 3 -> exceeds max retries, must transition to FAILED
            await publish_single_variant(session, var_ig_2, pub_ig, dry_run=False)
            var_ig_3 = await social.get_variant(session, var_ig_refreshed.id)
            assert var_ig_3.retry_count == 3
            assert var_ig_3.status == VariantStatus.FAILED.value

            await social.delete_social_post(session, post.id)

    asyncio.run(_test())


def test_scheduler_due_posts_claiming():
    async def _test():
        async with AsyncSessionFactory() as session:
            due_time = datetime.now(timezone.utc) - timedelta(minutes=5)
            future_time = datetime.now(timezone.utc) + timedelta(hours=2)

            p_due = await social.create_social_post(
                session=session,
                topic="Срочный пост",
                source_text="Тест",
                created_by=111,
                status=PostStatus.SCHEDULED.value,
                scheduled_at=due_time,
            )
            p_future = await social.create_social_post(
                session=session,
                topic="Будущий пост",
                source_text="Тест",
                created_by=111,
                status=PostStatus.SCHEDULED.value,
                scheduled_at=future_time,
            )

            claimed = await social.claim_due_scheduled_posts(session)
            claimed_ids = [p.id for p in claimed]
            assert p_due.id in claimed_ids
            assert p_future.id not in claimed_ids

            # Cleanup
            await social.delete_social_post(session, p_due.id)
            await social.delete_social_post(session, p_future.id)

    asyncio.run(_test())



def test_utm_deep_link_generation_and_attribution_parsing():
    link_tg = generate_deep_link("RomanceClubBot", "tg", post_id=42)
    assert link_tg == "https://t.me/RomanceClubBot?start=from_tg_p42"

    link_vk = generate_deep_link("RomanceClubBot", "vk", campaign="summer2026")
    assert link_vk == "https://t.me/RomanceClubBot?start=from_vk_summer2026"

    parsed_tg = parse_attribution_payload("from_tg_p42")
    assert parsed_tg is not None
    assert parsed_tg["platform"] == "tg"
    assert parsed_tg["post_id"] == 42

    parsed_plain = parse_attribution_payload("from_instagram")
    assert parsed_plain is not None
    assert parsed_plain["platform"] == "instagram"
    assert parsed_plain["post_id"] is None

    assert parse_attribution_payload("unknown_link") is None


def test_post_preview_payload_character_limit():
    from bot.handlers.admin_content import _post_preview_payload

    async def _run():
        async with AsyncSessionFactory() as session:
            # Create a post with very long texts (1500+ chars each)
            post = await social.create_social_post(
                session=session,
                topic="Очень длинная тема для тестирования лимитов",
                source_text="Длинный исходный текст " * 50,
                created_by=1,
            )
            # Add variants with 1500 characters each and a 1000 char prompt
            for plat in ["telegram", "vk", "instagram", "threads"]:
                await social.create_variant(
                    session=session,
                    post_id=post.id,
                    platform=plat,
                    text=("Анализ новеллы и гайд с подробностями " * 40),
                    image_prompt=("Промпт для Midjourney со всеми деталями стиля, персонажами и атмосферой " * 15),
                )

            payload = await _post_preview_payload(post.id)
            assert payload is not None
            text, kb = payload
            # Must strictly not exceed Telegram limit (4096)
            assert len(text) <= 3900
            assert "💡 Нажмите кнопку с названием платформы ниже" in text
            # Ensure keyboard has buttons
            button_texts = [btn.text for row in kb.inline_keyboard for btn in row]
            assert "✏️ TELEGRAM" in button_texts
            assert "✏️ VK" in button_texts
            assert "✏️ INSTAGRAM" in button_texts
            assert "✏️ THREADS" in button_texts

            # Cleanup
            await social.delete_social_post(session, post.id)

    asyncio.run(_run())


def test_kandinsky_image_generator():
    from bot.services.content_engine.ai_generator import KandinskyImageGenerator, ContentAIEngine

    gen = KandinskyImageGenerator("mock_api_key", "mock_secret_key")
    built = gen._build_kandinsky_prompt("Молодая девушка у замка --ar 4:5")
    assert "--ar 4:5" not in built
    assert "Romance Club" in built
    assert "иллюстрация" in built

    # Without keys — generator is not created
    engine_no_keys = ContentAIEngine(api_key=None)
    assert engine_no_keys.kandinsky_generator is None

    # With both keys — generator is created
    engine = ContentAIEngine(api_key=None, kandinsky_api_key="mock_api_key", kandinsky_secret_key="mock_secret")
    assert engine.kandinsky_generator is not None
    assert engine.kandinsky_generator.api_key == "mock_api_key"
    assert engine.kandinsky_generator.secret_key == "mock_secret"


def test_default_image_generator_archetypes_and_key():
    from bot.services.content_engine.art_prompt_generator import ArtPromptGenerator
    from bot.services.content_engine.ai_generator import ContentAIEngine

    # Test archetype prompt translations
    sn_prompt = ArtPromptGenerator.build_visual_english_prompt("Секрет Небес ветка с Люцифером")
    assert "wings" in sn_prompt or "celestial" in sn_prompt or "divine" in sn_prompt
    assert "Romance Club" in sn_prompt

    nil_prompt = ArtPromptGenerator.build_visual_english_prompt("Песнь о Красном Ниле Амен")
    assert "Egyptian" in nil_prompt

    dil_prompt = ArtPromptGenerator.build_visual_english_prompt("Дракула История Любви замок")
    assert "gothic" in dil_prompt or "castle" in dil_prompt

    # Test ContentAIEngine router initialization
    engine = ContentAIEngine(api_key=None)
    assert engine.image_router is not None
    assert engine.image_router.gemini_provider is not None


def test_cloudflare_flux_image_generator():
    from bot.services.content_engine.image_providers import CloudflareFluxProvider
    from bot.services.content_engine.ai_generator import ContentAIEngine

    gen = CloudflareFluxProvider("cf_mock_acc", "cf_mock_token")
    assert gen.is_configured() is True
    assert gen.provider_name == "cloudflare"

    # ContentAIEngine initialization
    engine = ContentAIEngine(api_key=None, cloudflare_api_token="cf_tok", cloudflare_account_id="cf_acc")
    assert engine.image_router.cloudflare_provider.is_configured() is True
    assert engine.cloudflare_generator.api_token == "cf_tok"
    assert engine.cloudflare_generator.account_id == "cf_acc"


def test_free_zernio_and_webhook_publishers_dispatch(tmp_path, monkeypatch):
    import json
    from bot.services.content_engine.publishers import zernio_client

    img_file = tmp_path / "cover.png"
    img_file.write_bytes(b"\x89PNG\r\n\x1a\nfake_png_bytes")

    calls: list[tuple[str, str, dict, object]] = []

    class FakeResp:
        def __init__(self, status: int, body: dict | str):
            self.status = status
            self._body = json.dumps(body) if isinstance(body, dict) else body

        async def json(self, **kwargs):
            return json.loads(self._body)

        async def text(self, **kwargs):
            return self._body

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class FakeClientSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def get(self, url, headers=None, **kwargs):
            calls.append(("GET", url, headers or {}, None))
            return FakeResp(
                200,
                {
                    "accounts": [
                        {"_id": "acc_ig_01", "platform": "instagram", "isActive": True},
                        {"_id": "acc_th_02", "platform": "threads", "isActive": True},
                    ]
                },
            )

        def post(self, url, json=None, headers=None, **kwargs):
            calls.append(("POST", url, headers or {}, json))
            if url.endswith("/media/presign"):
                return FakeResp(
                    200,
                    {
                        "uploadUrl": "https://storage.example.com/upload/123",
                        "publicUrl": "https://cdn.example.com/cover.png",
                    },
                )
            if url.endswith("/posts"):
                return FakeResp(201, {"post": {"_id": "zpost_777"}})
            return FakeResp(200, {"id": "hook_post_42"})

        def put(self, url, data=None, headers=None, **kwargs):
            calls.append(("PUT", url, headers or {}, data))
            return FakeResp(200, "")

    monkeypatch.setattr(zernio_client.aiohttp, "ClientSession", FakeClientSession)

    async def _run():
        # 1. Test Zernio mode for Instagram with local file presign upload
        mock_settings_zernio = MagicMock(
            meta_access_token=None,
            instagram_business_account_id=None,
            threads_access_token=None,
            threads_user_id=None,
            zernio_api_key="sk_zernio_test",
            zernio_instagram_account_id=None,
            zernio_threads_account_id=None,
            social_webhook_url=None,
            social_webhook_secret=None,
            social_publish_dry_run=False,
        )
        monkeypatch.setattr("bot.services.content_engine.publishers.instagram.get_settings", lambda: mock_settings_zernio)
        monkeypatch.setattr("bot.services.content_engine.publishers.threads.get_settings", lambda: mock_settings_zernio)

        ig_pub = InstagramPublisher()
        th_pub = ThreadsPublisher()
        assert ig_pub.is_configured() is True
        assert th_pub.is_configured() is True
        assert ig_pub.connection_label() == "🟢 подключён (Zernio)"
        assert th_pub.connection_label() == "🟢 подключён (Zernio)"

        ig_var = SocialPostVariant(id=1, post_id=1, platform="instagram", text="<b>Новый пост</b> по гайду!", image_url=str(img_file))
        ig_res = await ig_pub.publish(ig_var, dry_run=False)
        assert ig_res.success is True
        assert ig_res.external_post_id == "zernio_zpost_777"

        # Verify presign PUT did NOT forward Authorization header and stripped HTML in content
        put_call = next(c for c in calls if c[0] == "PUT")
        assert "Authorization" not in put_call[2]
        post_call = next(c for c in calls if c[0] == "POST" and c[1].endswith("/posts"))
        assert post_call[3]["content"] == "Новый пост по гайду!"
        assert post_call[3]["platforms"] == [{"platform": "instagram", "accountId": "acc_ig_01"}]
        assert post_call[3]["mediaItems"] == [{"type": "image", "url": "https://cdn.example.com/cover.png"}]

        # 2. Test Zernio Threads text-only post
        th_var = SocialPostVariant(id=2, post_id=1, platform="threads", text="Обсуждаем финал!", image_url=None)
        th_res = await th_pub.publish(th_var, dry_run=False)
        assert th_res.success is True
        assert th_res.external_post_id == "zernio_zpost_777"

        # 3. Test generic Webhook fallback mode
        calls.clear()
        mock_settings_hook = MagicMock(
            meta_access_token=None,
            instagram_business_account_id=None,
            threads_access_token=None,
            threads_user_id=None,
            zernio_api_key=None,
            zernio_instagram_account_id=None,
            zernio_threads_account_id=None,
            social_webhook_url="https://hook.eu2.make.com/test123",
            social_webhook_secret="sec_abc",
            social_publish_dry_run=False,
        )
        monkeypatch.setattr("bot.services.content_engine.publishers.threads.get_settings", lambda: mock_settings_hook)
        th_hook_pub = ThreadsPublisher()
        assert th_hook_pub.connection_label() == "🟢 подключён (Webhook)"
        hook_res = await th_hook_pub.publish(th_var, dry_run=False)
        assert hook_res.success is True
        assert hook_res.external_post_id == "hook_post_42"
        assert calls[0][1] == "https://hook.eu2.make.com/test123"
        assert calls[0][2]["X-Webhook-Secret"] == "sec_abc"
        assert calls[0][3]["platform"] == "threads"
        assert calls[0][3]["text"] == "Обсуждаем финал!"

    asyncio.run(_run())


def test_vk_publisher_uploads_photo_from_url_and_local_file(tmp_path, monkeypatch):
    import json
    from bot.services.content_engine.publishers import vk as vk_mod

    local_img = tmp_path / "vk_art.jpg"
    local_img.write_bytes(b"\xff\xd8\xff\xe0fake_jpg_bytes")

    requests_log: list[tuple[str, str, object]] = []

    class FakeResp:
        def __init__(self, status: int, body: bytes | str, headers: dict | None = None):
            self.status = status
            self._bytes = body.encode("utf-8") if isinstance(body, str) else body
            self.headers = headers or {}

        async def read(self):
            return self._bytes

        async def text(self, **kwargs):
            return self._bytes.decode("utf-8", errors="ignore")

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class FakeClientSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def get(self, url, **kwargs):
            requests_log.append(("GET", url, None))
            return FakeResp(200, b"\x89PNGfake_remote_img", headers={"Content-Type": "image/png"})

        def post(self, url, data=None, **kwargs):
            requests_log.append(("POST", url, data))
            if url.endswith("photos.getWallUploadServer"):
                return FakeResp(200, json.dumps({"response": {"upload_url": "https://pu.vk.com/upload123"}}))
            if url == "https://pu.vk.com/upload123":
                return FakeResp(200, json.dumps({"server": 77, "photo": "[{\"sizes\":[]}]", "hash": "h123"}))
            if url.endswith("photos.saveWallPhoto"):
                return FakeResp(200, json.dumps({"response": [{"id": 9876, "owner_id": -123456}]}))
            if url.endswith("wall.post"):
                return FakeResp(200, json.dumps({"response": {"post_id": 555}}))
            return FakeResp(404, "{}")

    monkeypatch.setattr(vk_mod.aiohttp, "ClientSession", FakeClientSession)
    mock_settings = MagicMock(
        vk_access_token="vk_tok",
        vk_group_id="-123456",
        vk_webhook_url=None,
        vk_attach_photo=True,
        social_publish_dry_run=False,
    )
    monkeypatch.setattr("bot.services.content_engine.publishers.vk.get_settings", lambda: mock_settings)

    async def _run():
        pub = VkPublisher()

        # 1. Public HTTPS image URL
        var_url = SocialPostVariant(
            id=10,
            post_id=1,
            platform="vk",
            text="Пост с фото по URL",
            image_url="https://iili.io/sample.png",
        )
        res_url = await pub.publish(var_url, dry_run=False)
        assert res_url.success is True
        assert res_url.external_post_id == "-123456_555"
        assert res_url.post_url == "https://vk.com/wall-123456_555"

        wall_call = next(r for r in requests_log if r[1].endswith("wall.post"))
        assert wall_call[2]["attachments"] == "photo-123456_9876"
        assert wall_call[2]["owner_id"] == -123456
        assert any(r[0] == "GET" and r[1] == "https://iili.io/sample.png" for r in requests_log)

        # 2. Local image file
        requests_log.clear()
        var_local = SocialPostVariant(
            id=11,
            post_id=1,
            platform="vk",
            text="Пост с локальным фото",
            image_url=str(local_img),
        )
        res_local = await pub.publish(var_local, dry_run=False)
        assert res_local.success is True
        wall_local = next(r for r in requests_log if r[1].endswith("wall.post"))
        assert wall_local[2]["attachments"] == "photo-123456_9876"

        # 3. Text-only post still omits attachments cleanly
        requests_log.clear()
        var_txt = SocialPostVariant(id=12, post_id=1, platform="vk", text="Текстовый пост", image_url=None)
        res_txt = await pub.publish(var_txt, dry_run=False)
        assert res_txt.success is True
        wall_txt = next(r for r in requests_log if r[1].endswith("wall.post"))
        assert "attachments" not in wall_txt[2]

    asyncio.run(_run())


def test_publish_results_report_with_links_and_delete_old_message():
    from bot.handlers.admin_content import (
        _build_publish_results_report,
        _send_publish_report_and_replace_old,
    )

    post = SocialPost(id=77, topic="Секреты финала в «Кали»", source_text="src", created_by=1)
    post.variants = [
        SocialPostVariant(id=1, post_id=77, platform="telegram", text="tg", status=VariantStatus.PUBLISHED.value, external_post_id="901"),
        SocialPostVariant(id=2, post_id=77, platform="vk", text="vk", status=VariantStatus.APPROVED.value, error_message="Нет прав photos", retry_count=1),
        SocialPostVariant(id=3, post_id=77, platform="instagram", text="ig", status=VariantStatus.PUBLISHED.value, external_post_id="zernio_ig_1"),
    ]
    results = {
        "telegram": PublishResult(success=True, external_post_id="901", post_url="https://t.me/rc_news/901"),
        "vk": PublishResult(success=False, error_message="Нет прав photos у VK_ACCESS_TOKEN"),
        "instagram": PublishResult(success=True, external_post_id="zernio_ig_1", post_url="https://www.instagram.com/p/ABC123/"),
    }

    report_text, report_kb = _build_publish_results_report(post, results)
    assert "https://t.me/rc_news/901" in report_text
    assert "https://www.instagram.com/p/ABC123/" in report_text
    assert "Нет прав photos" in report_text
    cbs = [b.callback_data for row in report_kb.inline_keyboard for b in row]
    assert "admin:content:retry:77:vk" in cbs
    assert "admin:content:post:77" in cbs

    async def _run():
        cb = MagicMock()
        cb.message = MagicMock()
        cb.message.chat = MagicMock(id=555)
        cb.message.delete = AsyncMock()
        cb.bot = MagicMock()
        cb.bot.send_message = AsyncMock()

        await _send_publish_report_and_replace_old(cb, post, results)
        cb.bot.send_message.assert_awaited_once()
        cb.message.delete.assert_awaited_once()

    asyncio.run(_run())


def test_post_copy_formatting_avoids_flat_wall_of_text():
    engine = ContentAIEngine(api_key=None)
    res = engine._generate_template_fallback(
        topic="Экономия алмазов",
        main_point="Разбираем самые дорогие сцены обновления.",
        facts="Пункт один.\nПункт два.\nПункт три.",
        cta="Полный гайд в боте!",
        target_story="Секрет Небес 2",
    )
    for plat in (SocialPlatform.TELEGRAM, SocialPlatform.VK, SocialPlatform.INSTAGRAM, SocialPlatform.THREADS):
        txt = res.variants[plat].text
        assert "\n\n" in txt
        if plat in (SocialPlatform.TELEGRAM, SocialPlatform.VK, SocialPlatform.INSTAGRAM):
            assert "   🔹 " in txt

    # Flat single-line LLM output gets structured cleanly too
    flat = (
        "Секреты новой серии уже здесь! Первое важное наблюдение по сюжету. "
        "Вторая ключевая развилка с фаворитом. Третий совет на финал! #клубромантики #кр"
    )
    structured = engine._format_readable_post(flat, "Секреты новой серии", SocialPlatform.VK)
    assert "\n\n" in structured
    assert "\n\n#клубромантики #кр" in structured


def test_vk_normalize_webp_to_jpeg():
    import io
    from PIL import Image
    from bot.services.content_engine.publishers.vk import VkPublisher

    buf = io.BytesIO()
    Image.new("RGB", (64, 64), color=(120, 40, 80)).save(buf, format="WEBP")
    norm_bytes, fname, ctype = VkPublisher._normalize_vk_photo(buf.getvalue(), "art.webp", "image/webp")
    assert ctype == "image/jpeg"
    assert fname.endswith(".jpg")
    with Image.open(io.BytesIO(norm_bytes)) as converted:
        assert converted.format == "JPEG"


def test_partially_published_posts_appear_in_published_list():
    async def _run():
        async with AsyncSessionFactory() as session:
            before_overview = await social.get_social_overview(session)
            p_partial = await social.create_social_post(
                session=session,
                topic="Частично опубликованный пост",
                source_text="src",
                created_by=123,
                status=PostStatus.PARTIALLY_PUBLISHED.value,
            )
            p_full = await social.create_social_post(
                session=session,
                topic="Полностью опубликованный пост",
                source_text="src",
                created_by=123,
                status=PostStatus.PUBLISHED.value,
            )

            overview = await social.get_social_overview(session)
            listed, total = await social.list_posts_by_status(
                session,
                status=PostStatus.PUBLISHED.value,
                page=1,
                page_size=20,
            )
            assert total == before_overview["published"] + 2
            assert total == overview["published"]
            listed_ids = {p.id for p in listed}
            assert p_partial.id in listed_ids
            assert p_full.id in listed_ids

            await social.delete_social_post(session, p_partial.id)
            await social.delete_social_post(session, p_full.id)

    asyncio.run(_run())


def test_vk_error_27_explains_community_vs_user_token(monkeypatch):
    import json
    from bot.services.content_engine.publishers import vk as vk_mod

    class FakeResp:
        status = 200

        async def text(self, **kwargs):
            return json.dumps({
                "error": {
                    "error_code": 27,
                    "error_msg": "Group authorization failed: method is unavailable with group auth.",
                }
            })

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def post(self, url, **kwargs):
            return FakeResp()

    monkeypatch.setattr(vk_mod.aiohttp, "ClientSession", FakeSession)
    mock_settings = MagicMock(
        vk_access_token="vk1.a.community_tok",
        vk_group_id="-241828932",
        vk_webhook_url=None,
        social_publish_dry_run=False,
    )
    monkeypatch.setattr("bot.services.content_engine.publishers.vk.get_settings", lambda: mock_settings)

    async def _run():
        pub = VkPublisher()
        var = SocialPostVariant(id=50, post_id=1, platform="vk", text="Тест", image_url=None)
        res = await pub.publish(var, dry_run=False)
        assert res.success is False
        assert "ключ СООБЩЕСТВА" in (res.error_message or "")
        assert "USER-токен" in (res.error_message or "")

    asyncio.run(_run())


def test_vk_make_com_webhook_publisher(tmp_path, monkeypatch):
    import json
    from bot.services.content_engine import image_providers
    from bot.services.content_engine.publishers import zernio_client

    local_img = tmp_path / "make_vk.jpg"
    local_img.write_bytes(b"\xff\xd8\xff\xe0fake_jpg_for_make")

    posted_calls: list[tuple[str, dict, dict]] = []
    resp_mode = {"body": "Accepted"}

    class FakeResp:
        status = 200

        async def text(self, **kwargs):
            return resp_mode["body"]

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def post(self, url, json=None, headers=None, **kwargs):
            posted_calls.append((url, json or {}, headers or {}))
            return FakeResp()

    monkeypatch.setattr(zernio_client.aiohttp, "ClientSession", FakeSession)
    monkeypatch.setattr(image_providers, "upload_image_to_cdn", AsyncMock(return_value="https://iili.io/make_vk.jpg"))

    mock_settings = MagicMock(
        vk_access_token="vk1.a.old_community_tok",
        vk_group_id="-241828932",
        vk_webhook_url="https://hook.eu2.make.com/vk12345",
        social_webhook_secret="vk_sec",
        social_publish_dry_run=False,
    )
    monkeypatch.setattr("bot.services.content_engine.publishers.vk.get_settings", lambda: mock_settings)

    async def _run():
        pub = VkPublisher()
        assert pub.is_configured() is True
        assert pub.connection_label() == "🟢 подключён (Make/Webhook)"

        # 1. Local image -> auto-uploaded to CDN HTTPS URL, Make default 'Accepted' response succeeds
        var1 = SocialPostVariant(
            id=60,
            post_id=1,
            platform="vk",
            text="<b>Пост для VK через Make.com</b>",
            image_url=str(local_img),
        )
        res1 = await pub.publish(var1, dry_run=False)
        assert res1.success is True
        assert res1.external_post_id == "webhook_vk"
        url, payload, headers = posted_calls[0]
        assert url == "https://hook.eu2.make.com/vk12345"
        assert headers["X-Webhook-Secret"] == "vk_sec"
        assert payload["platform"] == "vk"
        assert payload["text"] == "Пост для VK через Make.com"
        assert payload["image_url"] == "https://iili.io/make_vk.jpg"
        assert payload["group_id"] == 241828932
        assert payload["owner_id"] == -241828932
        assert payload["has_image"] is True

        # 2. Optional JSON response with post_url & post_id is parsed cleanly
        posted_calls.clear()
        resp_mode["body"] = json.dumps({"post_id": 888, "post_url": "https://vk.com/wall-241828932_888"})
        var2 = SocialPostVariant(id=61, post_id=1, platform="vk", text="Текстовый пост", image_url=None)
        res2 = await pub.publish(var2, dry_run=False)
        assert res2.success is True
        assert res2.external_post_id == "888"
        assert res2.post_url == "https://vk.com/wall-241828932_888"
        assert posted_calls[0][1]["has_image"] is False

    asyncio.run(_run())


def test_vk_text_only_mode_skips_photo_upload_and_strips_html(monkeypatch):
    import json
    from bot.config import Settings
    from bot.services.content_engine.publishers import vk as vk_mod

    assert Settings(_env_file=None).vk_attach_photo is False

    calls: list[tuple[str, dict]] = []

    class FakeResp:
        status = 200

        async def text(self, **kwargs):
            return json.dumps({"response": {"post_id": 707}})

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def post(self, url, data=None, **kwargs):
            calls.append((url, dict(data or {})))
            return FakeResp()

    monkeypatch.setattr(vk_mod.aiohttp, "ClientSession", FakeSession)
    mock_settings = MagicMock(
        vk_access_token="vk1.a.community_tok",
        vk_group_id="241828932",
        vk_webhook_url=None,
        vk_attach_photo=False,
        social_publish_dry_run=False,
    )
    monkeypatch.setattr("bot.services.content_engine.publishers.vk.get_settings", lambda: mock_settings)

    async def _run():
        pub = VkPublisher()
        assert pub.connection_label() == "🟢 подключён (VK API, только текст)"

        var = SocialPostVariant(
            id=70,
            post_id=1,
            platform="vk",
            text="<b>Секрет Небес</b>\n\nЧисто текстовый пост",
            image_url="https://iili.io/ignored_when_text_only.jpg",
        )
        res = await pub.publish(var, dry_run=False)
        assert res.success is True
        assert res.external_post_id == "-241828932_707"
        assert res.post_url == "https://vk.com/wall-241828932_707"
        assert len(calls) == 1
        assert calls[0][0].endswith("/method/wall.post")
        assert "attachments" not in calls[0][1]
        assert calls[0][1]["message"] == "Секрет Небес\n\nЧисто текстовый пост"

    asyncio.run(_run())


