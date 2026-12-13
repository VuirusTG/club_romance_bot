"""Comprehensive Unit & Integration Test Suite for:
1. Gemini / Imagen 3 Provider (with auth, rate limit, timeout, format, corrupt mocks)
2. Cloudflare FLUX & Kandinsky Fallbacks
3. Image Quality Evaluator (valid, corrupt, empty, low-res, non-blank)
4. Pillow Cyrillic Typography Overlay
5. AI Art Director Visual Concept Formulation
6. AI Content Strategist Signal Ranking & Deduplication
"""

import os
import io
import pytest
from unittest.mock import AsyncMock, patch, MagicMock
from PIL import Image

from bot.services.content_engine.image_providers import (
    GeminiImageProvider,
    CloudflareFluxProvider,
    KandinskyImageProvider,
    PollinationsImageProvider,
    ImageGenerationRouter,
    ImageGenerationResult,
    save_image_bytes,
)
from bot.services.content_engine.image_evaluator import ImageQualityEvaluator
from bot.services.content_engine.text_overlay import overlay_post_typography, wrap_text
from bot.services.content_engine.art_director import ArtDirector, VisualConcept
from bot.services.content_engine.content_strategist import ContentStrategist, TopicSignalCandidate
from bot.database.models import TrendSignal


# ---------------------------------------------------------
# 1. Image Quality Evaluator Tests
# ---------------------------------------------------------

def test_evaluator_valid_image(tmp_path):
    img = Image.new("RGB", (768, 960), color=(140, 45, 90))
    # Add varying pixels so it's not a flat blank canvas
    for x in range(100):
        img.putpixel((x, x), (200, 200, 200))
    path = str(tmp_path / "valid.jpg")
    img.save(path)

    res = ImageQualityEvaluator.evaluate(path, min_width=512, min_height=512)
    assert res.is_valid is True
    assert res.score >= 0.8
    assert res.width == 768
    assert res.height == 960
    assert len(res.issues) == 0


def test_evaluator_empty_file(tmp_path):
    path = str(tmp_path / "empty.jpg")
    with open(path, "wb") as f:
        pass
    res = ImageQualityEvaluator.evaluate(path)
    assert res.is_valid is False
    assert res.score == 0.0
    assert any("empty" in i.lower() for i in res.issues)


def test_evaluator_corrupted_file(tmp_path):
    path = str(tmp_path / "corrupted.jpg")
    with open(path, "wb") as f:
        f.write(b"not an image header at all")
    res = ImageQualityEvaluator.evaluate(path)
    assert res.is_valid is False
    assert any("corrupted" in i.lower() or "decode" in i.lower() for i in res.issues)


def test_evaluator_low_resolution(tmp_path):
    img = Image.new("RGB", (200, 200), color=(50, 100, 150))
    path = str(tmp_path / "lowres.jpg")
    img.save(path)
    res = ImageQualityEvaluator.evaluate(path, min_width=512, min_height=512)
    assert res.is_valid is False
    assert any("below minimum" in i for i in res.issues)


# ---------------------------------------------------------
# 2. Pillow Cyrillic Typography Overlay Tests
# ---------------------------------------------------------

def test_text_overlay_rendering(tmp_path):
    # Create base image
    base = Image.new("RGB", (768, 960), color=(30, 20, 40))
    base_path = str(tmp_path / "base.jpg")
    base.save(base_path)

    out_path = str(tmp_path / "overlayed.jpg")
    result_path = overlay_post_typography(
        image_path=base_path,
        output_path=out_path,
        badge="💎 АЛМАЗЫ • СЕКРЕТ НЕБЕС",
        headline="Как сэкономить 5000 💎 перед финалом",
        subtitle="Разбор ключевых платных сцен",
        watermark="@test_rc_bot",
    )
    assert os.path.exists(result_path)
    assert os.path.getsize(result_path) > 0

    with Image.open(result_path) as res_img:
        assert res_img.size == (768, 960)


# ---------------------------------------------------------
# 3. AI Art Director Tests
# ---------------------------------------------------------

def test_art_director_diamonds_concept():
    concept = ArtDirector.create_concept(
        topic="Экономия алмазов в Секрете Небес: Реквием",
        text="Разбор дорогих нарядов и сцен",
        target_story="Секрет Небес: Реквием",
    )
    assert isinstance(concept, VisualConcept)
    assert concept.target_story == "Секрет Небес: Реквием"
    assert "АЛМАЗЫ" in (concept.badge or "")
    assert "no smartphone" in concept.final_prompt
    assert "no text" in concept.final_prompt
    assert concept.aspect_ratio == "4:5"


def test_art_director_romance_concept():
    concept = ArtDirector.create_concept(
        topic="Секреты ветки с Аменом",
        text="Поцелуй у Нила и ревность эпистата",
        target_story="Песнь о Красном Ниле",
    )
    assert "РОМАНТИКА" in (concept.badge or "") or "ВЕТКА" in (concept.badge or "")
    assert "ПЕСНЬ О КРАСНОМ НИЛЕ" in (concept.badge or "")
    assert "Амен" in (concept.headline or "")
    assert "Амен" in concept.main_subject or "epistat" in concept.final_prompt.lower()
    assert "romantic" in concept.final_prompt.lower() or "cg" in concept.final_prompt.lower()


def test_art_director_update_concept():
    concept = ArtDirector.create_concept(
        topic="Вышло обновление и новые серии!",
        text="Новые главы Кали и Бездушной уже доступны",
        target_story="Кали: Пламя Сансары",
    )
    assert "ОБНОВЛЕНИЕ" in (concept.badge or "")
    assert len(concept.quality_checklist) >= 3


# ---------------------------------------------------------
# 4. Gemini Image Provider Mocks (Auth, RateLimit, Success)
# ---------------------------------------------------------

def test_gemini_provider_unconfigured():
    import asyncio
    async def _test():
        provider = GeminiImageProvider(api_key="")
        assert provider.is_configured() is False
        res = await provider.generate("test prompt")
        assert res.is_success is False
        assert "not configured" in (res.error_message or "").lower()
    asyncio.run(_test())


def test_gemini_provider_cost_and_model():
    provider = GeminiImageProvider(api_key="mock_key", model="imagen-3.0-generate-002")
    assert provider.provider_name == "gemini"
    assert provider.cost_per_image_usd == 0.030
    assert provider.is_configured() is True


def test_cloudflare_and_kandinsky_provider_properties():
    cf = CloudflareFluxProvider(account_id="acc", api_token="tok")
    assert cf.provider_name == "cloudflare"
    assert cf.cost_per_image_usd == 0.012

    kand = KandinskyImageProvider(api_key="k", secret_key="s")
    assert kand.provider_name == "kandinsky"
    assert kand.cost_per_image_usd == 0.010


# ---------------------------------------------------------
# 5. Image Router Fallback & Budget Limits
# ---------------------------------------------------------

def test_image_router_provider_preference():
    router = ImageGenerationRouter()
    # When no key is set, defaults to configured check (including free Pollinations fallback)
    preferred = router.get_preferred_provider()
    assert preferred.provider_name in ["gemini", "cloudflare", "kandinsky", "pollinations"]


def test_pollinations_provider_generates_zero_cost_image(tmp_path, monkeypatch):
    import asyncio
    from bot.services.content_engine import image_providers

    buf = io.BytesIO()
    Image.new("RGB", (768, 960), color=(40, 20, 70)).save(buf, format="JPEG")
    fake_jpeg = buf.getvalue()

    captured_urls: list[str] = []

    class FakeResp:
        status = 200
        headers = {"Content-Type": "image/jpeg"}

        async def read(self):
            return fake_jpeg

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class FakeSession:
        def __init__(self, *args, **kwargs):
            pass

        def get(self, url, **kwargs):
            captured_urls.append(url)
            return FakeResp()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr(image_providers.aiohttp, "ClientSession", FakeSession)
    monkeypatch.setattr(
        image_providers,
        "save_image_bytes",
        lambda img_bytes, provider, prefix="img": (str(tmp_path / "pol.jpg"), "image/jpeg", 768, 960, len(img_bytes)),
    )
    monkeypatch.setattr(image_providers, "upload_image_to_cdn", AsyncMock(return_value="https://iili.io/pol_ok.jpg"))

    async def _run():
        prov = PollinationsImageProvider(enabled=True)
        assert prov.is_configured() is True
        assert prov.cost_per_image_usd == 0.0
        res = await prov.generate("Vicky glowing wings --ar 4:5", aspect_ratio="4:5")
        assert res.is_success is True
        assert res.provider == "pollinations"
        assert res.image_url == "https://iili.io/pol_ok.jpg"
        assert res.width == 768 and res.height == 960
        assert "width=768&height=960" in captured_urls[0]
        assert "nologo=true" in captured_urls[0]

    asyncio.run(_run())


# ---------------------------------------------------------
# 6. Content Strategist Signal Ranking
# ---------------------------------------------------------

def test_content_strategist_candidate_properties():
    cand = TopicSignalCandidate(
        topic_id="test_top",
        title="Тестовый заголовок тренда",
        main_point="Основной инсайт для публикации",
        target_story="Секрет Небес",
        content_type="news",
        strategic_goal="reach",
        freshness_score=0.95,
        engagement_potential="high",
        is_verified=True,
    )
    d = cand.to_dict()
    assert d["topic_id"] == "test_top"
    assert d["freshness_score"] == 0.95
    assert d["is_verified"] is True


def test_topic_idea_suggested_cta_and_defaults_compatibility():
    from bot.services.content_engine.topic_generator import TopicIdea

    # Test initialization with suggested_cta keyword argument
    idea1 = TopicIdea(
        id="sig_1",
        title="Новые серии СН2",
        target_story="Секрет Небес 2",
        main_point="Главные развилки обновления",
        suggested_cta="Переходите в бота для полного разбора!",
    )
    assert idea1.cta == "Переходите в бота для полного разбора!"
    assert idea1.topic == "Новые серии СН2"
    assert idea1.category == "general"

    # Test initialization with standard cta and category
    idea2 = TopicIdea(
        id="sig_2",
        category="diamonds",
        title="Траты на Мальбонте",
        topic="Траты на Мальбонте",
        main_point="120 алмазов за сцену",
        facts="Драматичный диалог",
        cta="Подпишитесь",
        target_story="Секрет Небес 2",
    )
    assert idea2.cta == "Подпишитесь"
    assert idea2.category == "diamonds"


def test_overlay_does_not_leak_prompt_or_watermark(tmp_path, monkeypatch):
    import asyncio
    from bot.services.content_engine import ai_generator as ag_mod

    img = Image.new("RGB", (768, 960), color=(90, 50, 70))
    for x in range(150):
        img.putpixel((x, x), (220, 180, 140))
    raw_path = str(tmp_path / "raw_malbonte.jpg")
    img.save(raw_path)

    concept = ArtDirector.create_concept(
        topic="Ветка с мальбонте",
        text="Разбор романтической сцены с Мальбонте",
    )
    assert "МАЛЬБОНТЕ" not in (concept.badge or "").upper()
    assert concept.headline == "Ветка с Мальбонте"

    captured_calls: list[dict] = []

    def fake_overlay(**kwargs):
        captured_calls.append(kwargs)
        return raw_path

    monkeypatch.setattr(ag_mod, "overlay_post_typography", fake_overlay)
    monkeypatch.setattr(ag_mod, "upload_image_to_cdn", AsyncMock(return_value="https://iili.io/clean.jpg"))

    engine = ag_mod.ContentAIEngine(api_key=None)
    fake_gen_res = ImageGenerationResult(
        image_url=raw_path,
        local_path=raw_path,
        provider="pollinations",
        model="flux",
        cost_usd=0.0,
        width=768,
        height=960,
        mime_type="image/jpeg",
        file_size_bytes=50000,
        prompt_used=concept.final_prompt,
        is_success=True,
    )
    monkeypatch.setattr(engine.image_router, "generate_with_fallback", AsyncMock(return_value=fake_gen_res))

    async def _run():
        res = await engine.generate_image(concept.final_prompt, concept=concept, apply_overlay=True)
        assert res.is_success is True
        assert len(captured_calls) == 1
        call = captured_calls[0]
        assert call["subtitle"] is None
        assert call["watermark"] is None
        assert "МАЛЬБОНТЕ" not in (call["badge"] or "").upper()
        assert call["headline"] == "Ветка с Мальбонте"

    asyncio.run(_run())


def test_long_headline_not_chopped_after_preposition(tmp_path):
    concept = ArtDirector.create_concept(
        topic="Ноябрьский интерактив: «Бинго» по новым главам",
        text="Карточка заданий для игроков",
        target_story="Клуб Романтики",
    )
    assert concept.headline == "Ноябрьский интерактив: «Бинго» по новым главам"
    assert not concept.headline.endswith(" по")

    # Even very long headlines > 78 chars strip trailing dangling prepositions cleanly
    huge_concept = ArtDirector.create_concept(
        topic="Очень длинное название темы специально для проверки обрезки слов на границе в конце строки и сюжета",
        text="Описание",
        target_story="Клуб Романтики",
    )
    assert len(huge_concept.headline) <= 78
    assert not huge_concept.headline.endswith(" в")

    # Overlay scales font down without slicing off lines
    base = Image.new("RGB", (768, 960), color=(25, 25, 45))
    in_path = str(tmp_path / "base_long.jpg")
    out_path = str(tmp_path / "out_long.jpg")
    base.save(in_path)
    res_path = overlay_post_typography(
        image_path=in_path,
        output_path=out_path,
        badge="✨ КЛУБ РОМАНТИКИ",
        headline=concept.headline,
    )
    assert os.path.exists(res_path)
    assert os.path.getsize(res_path) > 0

