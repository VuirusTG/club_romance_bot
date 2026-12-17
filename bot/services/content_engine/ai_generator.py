"""Unified AI Content Generation Engine.

Integrates:
- Modern Text Generation via Cloudflare Workers AI LLM / OpenAI API / Canonical Lore Fallback
- AI Art Director (scene, emotion, composition, canonical characters)
- Pluggable ImageGenerationRouter (Google Gemini / Imagen 3, Cloudflare FLUX, Kandinsky)
- Image Quality Evaluator (file integrity, resolution, contrast, non-blank)
- Text Overlay Engine (Pillow Russian typography and contrast gradient scrim)
"""

from __future__ import annotations

import json
import logging
import re
import aiohttp
from typing import Any

from bot.config import get_settings
from bot.services.content_engine.art_director import ArtDirector, VisualConcept
from bot.services.content_engine.art_prompt_generator import ArtPromptGenerator
from bot.services.content_engine.brand_voice import BRAND_VOICE_SYSTEM_PROMPT, build_user_prompt
from bot.services.content_engine.image_evaluator import ImageQualityEvaluator
from bot.services.content_engine.image_providers import (
    ImageGenerationResult,
    ImageGenerationRouter,
    KandinskyImageProvider as KandinskyImageGenerator,
    CloudflareFluxProvider as CloudflareFluxImageGenerator,
    upload_image_to_cdn,
)
from bot.services.content_engine.story_lore import STORY_LORE_DATABASE as LORE_DATABASE
from bot.services.content_engine.text_overlay import overlay_post_typography
from bot.services.content_engine.types import AIGenerationResult, GeneratedVariant, SocialPlatform

logger = logging.getLogger(__name__)


class ContentAIEngine:
    """Enterprise AI Content Engine for Romance Club Social Media."""

    def __init__(
        self,
        api_key: str | None = None,
        kandinsky_api_key: str | None = None,
        kandinsky_secret_key: str | None = None,
        cloudflare_api_token: str | None = None,
        cloudflare_account_id: str | None = None,
        image_router: ImageGenerationRouter | None = None,
    ) -> None:
        settings = get_settings()
        self.api_key = api_key or settings.openai_api_key
        self.openai_base_url = settings.openai_base_url
        self.openai_model = settings.openai_model
        self.kandinsky_api_key = kandinsky_api_key or settings.kandinsky_api_key
        self.kandinsky_secret_key = kandinsky_secret_key or settings.kandinsky_secret_key
        self.cloudflare_api_token = cloudflare_api_token or settings.cloudflare_api_token
        self.cloudflare_account_id = cloudflare_account_id or settings.cloudflare_account_id
        self.cloudflare_text_model = settings.cloudflare_text_model

        # Pluggable image router (Gemini, Cloudflare, Kandinsky)
        self.image_router = image_router or ImageGenerationRouter(settings)
        # Configure providers with explicit parameters if supplied
        if cloudflare_api_token and cloudflare_account_id:
            self.image_router.cloudflare_provider.api_token = cloudflare_api_token
            self.image_router.cloudflare_provider.account_id = cloudflare_account_id
        if kandinsky_api_key and kandinsky_secret_key:
            self.image_router.kandinsky_provider.api_key = kandinsky_api_key
            self.image_router.kandinsky_provider.secret_key = kandinsky_secret_key

        self.cloudflare_generator = self.image_router.cloudflare_provider
        self.kandinsky_generator = self.image_router.kandinsky_provider if self.image_router.kandinsky_provider.is_configured() else None
        self.text_overlay_mode = getattr(settings, "image_text_mode", "OVERLAY_TEXT_MODE")

    async def generate_image(
        self,
        prompt: str,
        concept: VisualConcept | None = None,
        apply_overlay: bool = True,
    ) -> ImageGenerationResult:
        """Generates a high-quality image using configured provider with evaluation & optional Pillow typography."""
        settings = get_settings()
        if not settings.image_generation_enabled:
            return ImageGenerationResult(
                image_url=None,
                local_path=None,
                provider="disabled",
                model="disabled",
                cost_usd=0.0,
                width=0,
                height=0,
                mime_type="",
                file_size_bytes=0,
                prompt_used=prompt,
                is_success=False,
                error_message="Image generation is disabled in settings.",
            )

        if settings.image_dry_run:
            logger.info("Image dry-run enabled: returning simulated generation result")
            return ImageGenerationResult(
                image_url="https://images.unsplash.com/photo-1518709268805-4e9042af9f23?q=80&w=1200",
                local_path=None,
                provider="dry_run",
                model="dry_run",
                cost_usd=0.0,
                width=768,
                height=960,
                mime_type="image/jpeg",
                file_size_bytes=102400,
                prompt_used=prompt,
                is_success=True,
            )

        # 1. Generate image via Router
        negative_prompt = concept.negative_constraints if concept else None
        res = await self.image_router.generate_with_fallback(
            prompt=prompt,
            aspect_ratio="4:5",
            negative_prompt=negative_prompt,
        )

        if not res.is_success or not res.local_path:
            return res

        # 2. Evaluate Image Quality
        eval_res = ImageQualityEvaluator.evaluate(res.local_path)
        res.evaluation_score = eval_res.score
        if not eval_res.is_valid:
            logger.warning(f"Image quality evaluation reported issues: {eval_res.issues}")
            # If severely invalid, record error
            if eval_res.score < 0.4:
                res.is_success = False
                res.error_message = f"Quality check failed: {'; '.join(eval_res.issues)}"
                return res

        # 3. Optional Russian Typography Overlay (Pillow)
        if apply_overlay and self.text_overlay_mode == "OVERLAY_TEXT_MODE" and concept:
            try:
                watermark_val = (getattr(settings, "image_watermark", None) or "").strip() or None
                overlay_path = overlay_post_typography(
                    image_path=res.local_path,
                    badge=concept.badge,
                    headline=concept.headline,
                    subtitle=None,
                    watermark=watermark_val,
                )
                res.local_path = overlay_path
                cdn_url = await upload_image_to_cdn(overlay_path)
                res.image_url = cdn_url or overlay_path
            except Exception as e:
                logger.warning(f"Typography overlay skipped due to error: {e}")

        return res

    async def generate_variants(
        self,
        topic: str,
        main_point: str,
        facts: str = "",
        cta: str = "Полный гайд доступен в нашем Telegram-боте!",
        target_story: str = "",
        skip_image: bool = False,
    ) -> AIGenerationResult:
        """Full pipeline: generates multi-platform text variants, builds Art Director concept, and renders matching art."""
        res: AIGenerationResult | None = None

        # Tier 1: Cloudflare Workers AI LLM (Llama 3.3 70B / 3.1 8B)
        if self.cloudflare_api_token and self.cloudflare_account_id:
            try:
                res = await self._generate_with_cloudflare_llm(topic, main_point, facts, cta, target_story)
                if res:
                    logger.info("Social variants generated via Cloudflare Workers AI LLM")
            except Exception as e:
                logger.warning(f"Cloudflare Workers AI text generation failed: {e}. Trying next provider.")

        # Tier 2: OpenAI / OpenAI-compatible API
        if not res and self.api_key:
            try:
                res = await self._generate_with_openai(topic, main_point, facts, cta, target_story)
                if res:
                    logger.info("Social variants generated via OpenAI / compatible API")
            except Exception as e:
                logger.warning(f"OpenAI text generation failed: {e}. Trying next provider.")

        # Tier 3: Template lore engine (Reliable fallback with canonical story facts)
        if not res:
            logger.info("Using template lore engine fallback for text generation")
            res = self._generate_template_fallback(topic, main_point, facts, cta, target_story)

        # Build Visual Concept via Art Director
        sample_text = res.variants[SocialPlatform.TELEGRAM].text if SocialPlatform.TELEGRAM in res.variants else main_point
        concept = ArtDirector.create_concept(
            topic=topic,
            text=sample_text,
            target_story=target_story,
        )
        res.image_prompt = concept.final_prompt

        # Generate matching image unless caller already provides one
        if not skip_image:
            try:
                img_result = await self.generate_image(concept.final_prompt, concept=concept, apply_overlay=True)
                if img_result.is_success and (img_result.image_url or img_result.local_path):
                    final_img = img_result.image_url or img_result.local_path
                    res.image_url = final_img
                    for var in res.variants.values():
                        var.image_url = final_img
                        var.image_prompt = concept.final_prompt
                else:
                    logger.warning(f"Image generation was not successful: {img_result.error_message}")
            except Exception as e:
                logger.warning(f"Failed to generate auto image: {e}")

        return res

    async def _generate_with_cloudflare_llm(
        self,
        topic: str,
        main_point: str,
        facts: str,
        cta: str,
        target_story: str,
    ) -> AIGenerationResult | None:
        if not self.cloudflare_api_token or not self.cloudflare_account_id:
            return None

        model = self.cloudflare_text_model or "@cf/meta/llama-3.3-70b-instruct-fp8-fast"
        url = f"https://api.cloudflare.com/client/v4/accounts/{self.cloudflare_account_id}/ai/run/{model}"
        headers = {
            "Authorization": f"Bearer {self.cloudflare_api_token}",
            "Content-Type": "application/json",
        }

        user_prompt = build_user_prompt(topic, main_point, facts, cta, target_story)
        system_content = (
            BRAND_VOICE_SYSTEM_PROMPT
            + "\n\nВАЖНО: Ответ ДОЛЖЕН БЫТЬ строго валидным JSON-объектом со следующими ключами:\n"
            + "{\n"
            + '  "telegram": "текст для Telegram с HTML-тегами <b>, <i>, <code>",\n'
            + '  "vk": "текст для ВКонтакте с эмодзи и хэштегами",\n'
            + '  "instagram": "текст для Instagram с эмодзи и хэштегами",\n'
            + '  "threads": "текст для Threads с вопросом для обсуждения в конце",\n'
            + '  "image_prompt": "детализированное описание арта на русском языке для 4:5 вертикальной иллюстрации"\n'
            + "}\n"
            + "Ответь ТОЛЬКО чистым JSON без каких-либо вводных слов или пояснений до или после объекта."
        )

        payload = {
            "messages": [
                {"role": "system", "content": system_content},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.6,
            "max_tokens": 2048,
        }

        async with aiohttp.ClientSession() as session:
            async with session.post(url, headers=headers, json=payload, timeout=aiohttp.ClientTimeout(total=45)) as resp:
                if resp.status != 200:
                    err = await resp.text()
                    # Try fallback to 8B model if 70B was busy/unavailable
                    if model != "@cf/meta/llama-3.1-8b-instruct":
                        logger.warning(f"Cloudflare {model} failed ({resp.status}): {err[:150]}. Retrying with Llama 3.1 8B...")
                        fb_url = f"https://api.cloudflare.com/client/v4/accounts/{self.cloudflare_account_id}/ai/run/@cf/meta/llama-3.1-8b-instruct"
                        async with session.post(fb_url, headers=headers, json=payload, timeout=aiohttp.ClientTimeout(total=30)) as fb_resp:
                            if fb_resp.status == 200:
                                data = await fb_resp.json()
                                res_obj = data.get("result", {})
                                content = res_obj.get("response", "")
                                if not content and "choices" in res_obj:
                                    content = res_obj["choices"][0].get("text", "")
                                return self._extract_and_parse_json(content, topic, target_story)
                    return None

                data = await resp.json()
                res_obj = data.get("result", {})
                content = res_obj.get("response", "")
                if not content and "choices" in res_obj:
                    content = res_obj["choices"][0].get("text", "")
                return self._extract_and_parse_json(content, topic, target_story)

    async def _generate_with_openai(
        self,
        topic: str,
        main_point: str,
        facts: str,
        cta: str,
        target_story: str,
    ) -> AIGenerationResult | None:
        user_prompt = build_user_prompt(topic, main_point, facts, cta, target_story)
        system_content = (
            BRAND_VOICE_SYSTEM_PROMPT
            + "\n\nВАЖНО: Верни ответ ТОЛЬКО в формате JSON с полями: telegram, vk, instagram, threads, image_prompt."
        )

        base_url = (self.openai_base_url or "https://api.openai.com/v1").rstrip("/")
        url = f"{base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self.openai_model or "gpt-4o-mini",
            "messages": [
                {"role": "system", "content": system_content},
                {"role": "user", "content": user_prompt},
            ],
            "response_format": {"type": "json_object"},
            "temperature": 0.7,
        }

        async with aiohttp.ClientSession() as session:
            async with session.post(url, headers=headers, json=payload, timeout=aiohttp.ClientTimeout(total=35)) as resp:
                if resp.status != 200:
                    err = await resp.text()
                    logger.warning(f"OpenAI API returned status {resp.status}: {err[:150]}")
                    return None
                data = await resp.json()
                content = data["choices"][0]["message"]["content"]
                return self._extract_and_parse_json(content, topic, target_story)

    def _extract_and_parse_json(self, raw_input: Any, topic: str, target_story: str) -> AIGenerationResult:
        """Safely parses JSON payload from string or deserialized dict."""
        parsed: dict[str, Any] = {}
        if isinstance(raw_input, dict):
            parsed = raw_input
        elif isinstance(raw_input, str):
            raw_text = raw_input.strip()
            # Try direct load
            try:
                parsed = json.loads(raw_text)
            except Exception:
                # Find JSON block inside markdown or curly braces
                match = re.search(r"\{.*\}", raw_text, re.DOTALL)
                if match:
                    try:
                        parsed = json.loads(match.group(0))
                    except Exception as e:
                        logger.warning(f"Could not parse matched JSON: {e}")

        tg_text = self._format_readable_post(
            str(parsed.get("telegram") or "").strip() or fallback.variants[SocialPlatform.TELEGRAM].text,
            topic,
            SocialPlatform.TELEGRAM,
        )
        vk_text = self._format_readable_post(
            str(parsed.get("vk") or "").strip() or fallback.variants[SocialPlatform.VK].text,
            topic,
            SocialPlatform.VK,
        )
        ig_text = self._format_readable_post(
            str(parsed.get("instagram") or "").strip() or fallback.variants[SocialPlatform.INSTAGRAM].text,
            topic,
            SocialPlatform.INSTAGRAM,
        )
        th_text = self._format_readable_post(
            str(parsed.get("threads") or "").strip() or fallback.variants[SocialPlatform.THREADS].text,
            topic,
            SocialPlatform.THREADS,
        )
        img_prompt = str(parsed.get("image_prompt") or "").strip()

        variants = {
            SocialPlatform.TELEGRAM: GeneratedVariant(
                platform=SocialPlatform.TELEGRAM,
                text=tg_text,
                image_prompt=img_prompt or fallback.image_prompt,
            ),
            SocialPlatform.VK: GeneratedVariant(
                platform=SocialPlatform.VK,
                text=vk_text,
                image_prompt=img_prompt or fallback.image_prompt,
            ),
            SocialPlatform.INSTAGRAM: GeneratedVariant(
                platform=SocialPlatform.INSTAGRAM,
                text=ig_text,
                image_prompt=img_prompt or fallback.image_prompt,
            ),
            SocialPlatform.THREADS: GeneratedVariant(
                platform=SocialPlatform.THREADS,
                text=th_text,
                image_prompt=img_prompt or fallback.image_prompt,
            ),
        }
        return AIGenerationResult(
            variants=variants,
            image_prompt=img_prompt or fallback.image_prompt,
        )

    @staticmethod
    def _format_readable_post(raw_text: str, topic: str, platform: SocialPlatform) -> str:
        """Ensures generated posts always have a headline, blank-line separation, and readable layout."""
        text = (raw_text or "").replace("\r\n", "\n").strip()
        if not text:
            return text

        # Put inline bullet points on separate indented lines
        text = re.sub(r"[ \t]+([•🔹💎📌✨])\s+", r"\n   \1 ", text)
        text = re.sub(r"(?m)^([•\-])\s+", "   • ", text)

        # Pull trailing hashtag block after a blank line
        text = re.sub(r"[ \t]+(#[\wа-яА-ЯёЁ]+(?:\s+#[\wа-яА-ЯёЁ]+)*)$", r"\n\n\1", text)

        # If text came back from LLM as one solid wall without paragraph breaks, split sentences cleanly
        if "\n\n" not in text and len(text) > 150:
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            if len(lines) == 1:
                sents = [s.strip() for s in re.split(r"(?<=[.!?])\s+", lines[0]) if s.strip()]
                if len(sents) >= 3:
                    headline = sents[0]
                    if platform == SocialPlatform.TELEGRAM and "<b>" not in headline:
                        headline = f"✨ <b>{headline}</b>"
                    elif not re.match(r"^[^\wа-яА-ЯёЁ]", headline):
                        headline = f"✨ {headline}"
                    chunks = [headline]
                    rest = sents[1:]
                    for i in range(0, len(rest), 2):
                        chunks.append(" ".join(rest[i : i + 2]))
                    text = "\n\n".join(chunks)
            else:
                text = "\n\n".join(lines)

        # Collapse 3+ blank lines cleanly
        text = re.sub(r"\n{3,}", "\n\n", text).strip()
        return text

    @staticmethod
    def _format_bullets(raw_facts: str) -> str:
        """Formats multi-line facts into indented visual bullets for airy layout."""
        lines = []
        for raw_line in (raw_facts or "").splitlines():
            clean_ln = raw_line.strip().lstrip("•-–—🔹📌 ").strip()
            if clean_ln:
                lines.append(f"   🔹 {clean_ln}")
        return "\n".join(lines)

    @staticmethod
    def _clean_input(text: str) -> str:
        """Strips technical prefixes like 'Факты:', 'СТА:', 'CTA:', 'Topic:' from input."""
        cleaned = text.strip()
        prefixes = [
            r"^(?:факты|facts)\s*:\s*",
            r"^(?:ста|cta)\s*:\s*",
            r"^(?:тема|topic)\s*:\s*",
            r"^(?:мысль|main_point|point)\s*:\s*",
        ]
        for p in prefixes:
            cleaned = re.sub(p, "", cleaned, flags=re.IGNORECASE).strip()
        return cleaned

    def _generate_template_fallback(
        self,
        topic: str,
        main_point: str,
        facts: str = "",
        cta: str = "Полный гайд доступен в нашем Telegram-боте!",
        target_story: str = "",
    ) -> AIGenerationResult:
        """High-quality canonical template fallback when LLM is unavailable."""
        clean_facts = self._clean_input(facts)
        clean_cta = self._clean_input(cta)
        clean_main = self._clean_input(main_point)
        formatted_bullets = self._format_bullets(clean_facts)

        story_label = f"\n📖 <i>Новелла: «{target_story}»</i>" if target_story else ""
        story_tag = "#" + re.sub(r"[^\w]", "", target_story) if target_story else "#клубромантики"
        story_upper = f"«{target_story}»" if target_story else "«Клубе Романтики»"

        tg_facts = f"\n\n📌 <b>Что важно знать:</b>\n{formatted_bullets}" if formatted_bullets else ""
        tg_text = (
            f"✨ <b>{topic}</b>{story_label}\n\n"
            f"{clean_main}{tg_facts}\n\n"
            f"💡 {clean_cta}\n\n"
            f"💬 А как бы вы поступили на месте героини? Делитесь в комментариях!\n\n"
            f"#клубромантики {story_tag} #гайды #кр"
        )

        vk_facts = f"\n\n📌 Главные детали из гайда:\n{formatted_bullets}" if formatted_bullets else ""
        vk_text = (
            f"🔥 {topic.upper()}\n\n"
            f"Разбираемся, что происходит в {story_upper} и какие решения реально влияют на финал.\n\n"
            f"{clean_main}{vk_facts}\n\n"
            f"👉 {clean_cta}\n"
            f"💬 Расскажите в комментариях, по какому пути или с каким фаворитом проходите эту историю!\n\n"
            f"#клубромантики {story_tag} #кр_гайды #визуальныеновеллы"
        )

        ig_facts = f"\n\n💎 Кратко о главном:\n{formatted_bullets}" if formatted_bullets else ""
        ig_text = (
            f"💫 {topic}\n\n"
            f"{clean_main}{ig_facts}\n\n"
            f"🔖 Сохраняй подборку, чтобы не потерять перед Алмазной Лихорадкой!\n\n"
            f"👉 {clean_cta}\n\n"
            f"#клубромантики {story_tag} #romanceclub #кргайды #кр"
        )

        th_text = (
            f"🔥 {topic}\n\n"
            f"{clean_main}\n\n"
            f"А какой выбор в этой ситуации сделали бы вы? Делитесь в комментариях! 👇"
        )

        art_prompt = ArtPromptGenerator.generate_art_prompt(topic, target_story)

        variants = {
            SocialPlatform.TELEGRAM: GeneratedVariant(
                platform=SocialPlatform.TELEGRAM,
                text=tg_text,
                image_prompt=art_prompt,
            ),
            SocialPlatform.VK: GeneratedVariant(
                platform=SocialPlatform.VK,
                text=vk_text,
                image_prompt=art_prompt,
            ),
            SocialPlatform.INSTAGRAM: GeneratedVariant(
                platform=SocialPlatform.INSTAGRAM,
                text=ig_text,
                image_prompt=art_prompt,
            ),
            SocialPlatform.THREADS: GeneratedVariant(
                platform=SocialPlatform.THREADS,
                text=th_text,
                image_prompt=art_prompt,
            ),
        }

        return AIGenerationResult(
            variants=variants,
            image_prompt=art_prompt,
        )
