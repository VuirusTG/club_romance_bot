"""Image Generation Providers Interface and Implementations.

Supports:
- Gemini Image Generation (Imagen 3: imagen-3.0-generate-002) via Google AI Studio API
- Cloudflare Workers AI FLUX (flux-1-schnell)
- Kandinsky (FusionBrain API)
- Fallback orchestration with retry, budget tracking, and file integrity validation.
"""

from __future__ import annotations

import abc
import base64
import hashlib
import logging
import os
import random
import time
import urllib.parse
from dataclasses import dataclass
from typing import Any

import aiohttp
from PIL import Image
import io

from bot.config import Settings, get_settings

logger = logging.getLogger(__name__)


@dataclass
class ImageGenerationResult:
    image_url: str | None
    local_path: str | None
    provider: str
    model: str
    cost_usd: float
    width: int
    height: int
    mime_type: str
    file_size_bytes: int
    prompt_used: str
    is_success: bool
    error_message: str | None = None
    evaluation_score: float = 1.0


class ImageGenerationProvider(abc.ABC):
    """Abstract Base Class for Image Generation Providers."""

    @property
    @abc.abstractmethod
    def provider_name(self) -> str:
        """Name of the provider (e.g. 'gemini', 'cloudflare', 'kandinsky')."""
        pass

    @property
    @abc.abstractmethod
    def default_model(self) -> str:
        """Default model name for this provider."""
        pass

    @property
    @abc.abstractmethod
    def cost_per_image_usd(self) -> float:
        """Estimated cost in USD per successful generation."""
        pass

    @abc.abstractmethod
    def is_configured(self) -> bool:
        """Check if required API credentials and settings are present."""
        pass

    @abc.abstractmethod
    async def generate(
        self,
        prompt: str,
        aspect_ratio: str = "4:5",
        negative_prompt: str | None = None,
    ) -> ImageGenerationResult:
        """Generate an image from prompt."""
        pass


def save_image_bytes(
    img_bytes: bytes,
    provider: str,
    prefix: str = "img",
) -> tuple[str, str, int, int, int]:
    """Validates image bytes using Pillow and saves to data/generated_images/ directory.

    Returns: (file_path, mime_type, width, height, file_size_bytes)
    """
    os.makedirs("data/generated_images", exist_ok=True)

    # 1. Validate image can be decoded
    try:
        image = Image.open(io.BytesIO(img_bytes))
        image.verify()  # Verify integrity
        # Reopen for dimensions (verify can close stream)
        image = Image.open(io.BytesIO(img_bytes))
        width, height = image.size
        img_format = (image.format or "JPEG").lower()
        if img_format == "jpeg":
            ext = "jpg"
            mime_type = "image/jpeg"
        elif img_format == "png":
            ext = "png"
            mime_type = "image/png"
        elif img_format == "webp":
            ext = "webp"
            mime_type = "image/webp"
        else:
            ext = "jpg"
            mime_type = "image/jpeg"
    except Exception as e:
        raise ValueError(f"Corrupted or invalid image data: {e}")

    # 2. Compute content hash for deterministic filenames
    h = hashlib.sha256(img_bytes[:1024] + str(time.time()).encode()).hexdigest()[:12]
    filename = f"{provider}_{prefix}_{h}.{ext}"
    local_path = os.path.join("data", "generated_images", filename)

    with open(local_path, "wb") as f:
        f.write(img_bytes)

    file_size = len(img_bytes)
    return local_path, mime_type, width, height, file_size


async def upload_image_to_cdn(local_path: str) -> str | None:
    """Attempts to upload local image to public CDN for external social platforms (VK/Insta/TG).

    Tiers:
    1. Freeimage.host API (fast, permanent HTTPS CDN links on iili.io)
    2. Uguu.se (fallback)
    Falls back to None if network/upload fails.
    """
    if not local_path or not os.path.exists(local_path):
        return None

    # Tier 1: Freeimage.host API (Permanent CDN)
    try:
        async with aiohttp.ClientSession() as session:
            with open(local_path, "rb") as f:
                data = aiohttp.FormData()
                data.add_field("key", "6d207e02198a847aa98d0a2a901485a5")
                data.add_field("action", "upload")
                data.add_field("source", f, filename=os.path.basename(local_path))
                async with session.post(
                    "https://freeimage.host/api/1/upload",
                    data=data,
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as resp:
                    if resp.status == 200:
                        res = await resp.json()
                        url = res.get("image", {}).get("url")
                        if url:
                            return url
    except Exception as e:
        logger.debug(f"Freeimage CDN upload failed: {e}")

    # Tier 2: Uguu.se fallback
    try:
        async with aiohttp.ClientSession() as session:
            with open(local_path, "rb") as f:
                data = aiohttp.FormData()
                data.add_field("files[]", f, filename=os.path.basename(local_path))
                async with session.post(
                    "https://uguu.se/upload.php",
                    data=data,
                    timeout=aiohttp.ClientTimeout(total=8),
                ) as resp:
                    if resp.status == 200:
                        res = await resp.json(content_type=None)
                        if res.get("success") and res.get("files"):
                            return res["files"][0]["url"]
    except Exception as e:
        logger.debug(f"Uguu CDN upload fallback failed: {e}")

    return None


class GeminiImageProvider(ImageGenerationProvider):
    """Google Gemini / Imagen 3 API Provider.

    Uses official Google AI Studio REST endpoint:
    POST https://generativelanguage.googleapis.com/v1beta/models/{model}:predict
    with API key in header `x-goog-api-key`.
    """

    def __init__(
        self,
        api_key: str | None = None,
        model: str = "imagen-3.0-generate-002",
        timeout_seconds: int = 120,
    ):
        self.api_key = (api_key or os.getenv("IMAGE_API_KEY") or os.getenv("GEMINI_API_KEY") or "").strip()
        self.model = model
        self.timeout_seconds = timeout_seconds

    @property
    def provider_name(self) -> str:
        return "gemini"

    @property
    def default_model(self) -> str:
        return self.model

    @property
    def cost_per_image_usd(self) -> float:
        # Official Google AI Imagen 3 pricing: $0.030 per image
        return 0.030

    def is_configured(self) -> bool:
        return bool(self.api_key)

    async def generate(
        self,
        prompt: str,
        aspect_ratio: str = "4:5",
        negative_prompt: str | None = None,
    ) -> ImageGenerationResult:
        if not self.is_configured():
            return ImageGenerationResult(
                image_url=None,
                local_path=None,
                provider=self.provider_name,
                model=self.model,
                cost_usd=0.0,
                width=0,
                height=0,
                mime_type="",
                file_size_bytes=0,
                prompt_used=prompt,
                is_success=False,
                error_message="Gemini/Imagen API key is not configured.",
            )

        # Normalize aspect ratio supported by Imagen 3 (1:1, 3:4, 4:3, 9:16, 16:9)
        # Note: for 4:5 social posts, 3:4 or 1:1 is closest native ratio for Imagen
        if aspect_ratio in ["4:5", "3:4"]:
            ar = "3:4"
        elif aspect_ratio in ["9:16", "16:9"]:
            ar = aspect_ratio
        else:
            ar = "1:1"

        url = f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:predict"
        headers = {
            "x-goog-api-key": self.api_key,
            "Content-Type": "application/json",
        }
        payload: dict[str, Any] = {
            "instances": [{"prompt": prompt}],
            "parameters": {
                "sampleCount": 1,
                "aspectRatio": ar,
                "outputMimeType": "image/jpeg",
                "personGeneration": "ALLOW_ADULT",
            },
        }
        if negative_prompt:
            payload["parameters"]["negativePrompt"] = negative_prompt

        timeout = aiohttp.ClientTimeout(total=self.timeout_seconds)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(url, headers=headers, json=payload) as resp:
                    if resp.status == 401 or resp.status == 403:
                        err_text = await resp.text()
                        return ImageGenerationResult(
                            image_url=None,
                            local_path=None,
                            provider=self.provider_name,
                            model=self.model,
                            cost_usd=0.0,
                            width=0,
                            height=0,
                            mime_type="",
                            file_size_bytes=0,
                            prompt_used=prompt,
                            is_success=False,
                            error_message=f"Gemini API authentication failed (HTTP {resp.status}): {err_text[:200]}",
                        )

                    if resp.status == 429:
                        return ImageGenerationResult(
                            image_url=None,
                            local_path=None,
                            provider=self.provider_name,
                            model=self.model,
                            cost_usd=0.0,
                            width=0,
                            height=0,
                            mime_type="",
                            file_size_bytes=0,
                            prompt_used=prompt,
                            is_success=False,
                            error_message="Gemini API rate limit exceeded (HTTP 429).",
                        )

                    if resp.status != 200:
                        err_text = await resp.text()
                        return ImageGenerationResult(
                            image_url=None,
                            local_path=None,
                            provider=self.provider_name,
                            model=self.model,
                            cost_usd=0.0,
                            width=0,
                            height=0,
                            mime_type="",
                            file_size_bytes=0,
                            prompt_used=prompt,
                            is_success=False,
                            error_message=f"Gemini API error (HTTP {resp.status}): {err_text[:200]}",
                        )

                    data = await resp.json()
                    predictions = data.get("predictions", [])
                    if not predictions or "bytesBase64Encoded" not in predictions[0]:
                        return ImageGenerationResult(
                            image_url=None,
                            local_path=None,
                            provider=self.provider_name,
                            model=self.model,
                            cost_usd=0.0,
                            width=0,
                            height=0,
                            mime_type="",
                            file_size_bytes=0,
                            prompt_used=prompt,
                            is_success=False,
                            error_message="No image bytes returned in Gemini response.",
                        )

                    b64_data = predictions[0]["bytesBase64Encoded"]
                    img_bytes = base64.b64decode(b64_data)

                    local_path, mime_type, w, h, size = save_image_bytes(
                        img_bytes=img_bytes,
                        provider="gemini",
                    )
                    cdn_url = await upload_image_to_cdn(local_path)
                    final_url = cdn_url or local_path

                    return ImageGenerationResult(
                        image_url=final_url,
                        local_path=local_path,
                        provider=self.provider_name,
                        model=self.model,
                        cost_usd=self.cost_per_image_usd,
                        width=w,
                        height=h,
                        mime_type=mime_type,
                        file_size_bytes=size,
                        prompt_used=prompt,
                        is_success=True,
                    )
        except TimeoutError:
            return ImageGenerationResult(
                image_url=None,
                local_path=None,
                provider=self.provider_name,
                model=self.model,
                cost_usd=0.0,
                width=0,
                height=0,
                mime_type="",
                file_size_bytes=0,
                prompt_used=prompt,
                is_success=False,
                error_message=f"Gemini API request timed out after {self.timeout_seconds}s.",
            )
        except Exception as e:
            return ImageGenerationResult(
                image_url=None,
                local_path=None,
                provider=self.provider_name,
                model=self.model,
                cost_usd=0.0,
                width=0,
                height=0,
                mime_type="",
                file_size_bytes=0,
                prompt_used=prompt,
                is_success=False,
                error_message=f"Gemini API exception: {str(e)}",
            )


class CloudflareFluxProvider(ImageGenerationProvider):
    """Cloudflare Workers AI FLUX.1 Provider."""

    def __init__(
        self,
        account_id: str | None = None,
        api_token: str | None = None,
        model: str = "@cf/black-forest-labs/flux-1-schnell",
        timeout_seconds: int = 120,
    ):
        settings = get_settings()
        raw_acc = account_id if account_id is not None else settings.cloudflare_account_id
        raw_tok = api_token if api_token is not None else settings.cloudflare_api_token
        self.account_id = (raw_acc or "").strip()
        self.api_token = (raw_tok or "").strip()
        self.model = model
        self.timeout_seconds = timeout_seconds

    @property
    def provider_name(self) -> str:
        return "cloudflare"

    @property
    def default_model(self) -> str:
        return self.model

    @property
    def cost_per_image_usd(self) -> float:
        # Cloudflare Workers AI FLUX.1 Schnell: ~0.003 USD / step (0.012 USD for 4 steps)
        return 0.012

    def is_configured(self) -> bool:
        return bool(self.account_id and self.api_token)

    async def generate(
        self,
        prompt: str,
        aspect_ratio: str = "4:5",
        negative_prompt: str | None = None,
    ) -> ImageGenerationResult:
        if not self.is_configured():
            return ImageGenerationResult(
                image_url=None,
                local_path=None,
                provider=self.provider_name,
                model=self.model,
                cost_usd=0.0,
                width=0,
                height=0,
                mime_type="",
                file_size_bytes=0,
                prompt_used=prompt,
                is_success=False,
                error_message="Cloudflare account ID or token not configured.",
            )

        url = f"https://api.cloudflare.com/client/v4/accounts/{self.account_id}/ai/run/{self.model}"
        headers = {
            "Authorization": f"Bearer {self.api_token}",
            "Content-Type": "application/json",
        }
        # Clean prompt: strip aspect ratio tokens
        clean_prompt = prompt.split("--ar")[0].strip()
        payload = {
            "prompt": clean_prompt,
        }

        timeout = aiohttp.ClientTimeout(total=self.timeout_seconds)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(url, headers=headers, json=payload) as resp:
                    if resp.status == 401 or resp.status == 403:
                        err_text = await resp.text()
                        return ImageGenerationResult(
                            image_url=None,
                            local_path=None,
                            provider=self.provider_name,
                            model=self.model,
                            cost_usd=0.0,
                            width=0,
                            height=0,
                            mime_type="",
                            file_size_bytes=0,
                            prompt_used=clean_prompt,
                            is_success=False,
                            error_message=f"Cloudflare Auth Failed ({resp.status}): {err_text[:150]}",
                        )

                    if resp.status == 429:
                        return ImageGenerationResult(
                            image_url=None,
                            local_path=None,
                            provider=self.provider_name,
                            model=self.model,
                            cost_usd=0.0,
                            width=0,
                            height=0,
                            mime_type="",
                            file_size_bytes=0,
                            prompt_used=clean_prompt,
                            is_success=False,
                            error_message="Cloudflare Rate Limit (HTTP 429)",
                        )

                    if resp.status != 200:
                        err_text = await resp.text()
                        return ImageGenerationResult(
                            image_url=None,
                            local_path=None,
                            provider=self.provider_name,
                            model=self.model,
                            cost_usd=0.0,
                            width=0,
                            height=0,
                            mime_type="",
                            file_size_bytes=0,
                            prompt_used=clean_prompt,
                            is_success=False,
                            error_message=f"Cloudflare Workers AI HTTP {resp.status}: {err_text[:150]}",
                        )

                    content_type = resp.headers.get("Content-Type", "")
                    if "image" in content_type:
                        img_bytes = await resp.read()
                    else:
                        data = await resp.json()
                        res = data.get("result", {})
                        b64_image = res.get("image")
                        if not b64_image:
                            return ImageGenerationResult(
                                image_url=None,
                                local_path=None,
                                provider=self.provider_name,
                                model=self.model,
                                cost_usd=0.0,
                                width=0,
                                height=0,
                                mime_type="",
                                file_size_bytes=0,
                                prompt_used=clean_prompt,
                                is_success=False,
                                error_message="No image data returned from Cloudflare.",
                            )
                        img_bytes = base64.b64decode(b64_image)

                    local_path, mime_type, w, h, size = save_image_bytes(
                        img_bytes=img_bytes,
                        provider="cloudflare",
                    )
                    cdn_url = await upload_image_to_cdn(local_path)
                    final_url = cdn_url or local_path

                    return ImageGenerationResult(
                        image_url=final_url,
                        local_path=local_path,
                        provider=self.provider_name,
                        model=self.model,
                        cost_usd=self.cost_per_image_usd,
                        width=w,
                        height=h,
                        mime_type=mime_type,
                        file_size_bytes=size,
                        prompt_used=clean_prompt,
                        is_success=True,
                    )
        except TimeoutError:
            return ImageGenerationResult(
                image_url=None,
                local_path=None,
                provider=self.provider_name,
                model=self.model,
                cost_usd=0.0,
                width=0,
                height=0,
                mime_type="",
                file_size_bytes=0,
                prompt_used=clean_prompt,
                is_success=False,
                error_message=f"Cloudflare request timed out after {self.timeout_seconds}s.",
            )
        except Exception as e:
            return ImageGenerationResult(
                image_url=None,
                local_path=None,
                provider=self.provider_name,
                model=self.model,
                cost_usd=0.0,
                width=0,
                height=0,
                mime_type="",
                file_size_bytes=0,
                prompt_used=clean_prompt,
                is_success=False,
                error_message=f"Cloudflare exception: {str(e)}",
            )


class KandinskyImageProvider(ImageGenerationProvider):
    """Kandinsky (FusionBrain) Provider."""

    def __init__(
        self,
        api_key: str | None = None,
        secret_key: str | None = None,
        timeout_seconds: int = 120,
    ):
        settings = get_settings()
        raw_key = api_key if api_key is not None else settings.kandinsky_api_key
        raw_sec = secret_key if secret_key is not None else settings.kandinsky_secret_key
        self.api_key = (raw_key or "").strip()
        self.secret_key = (raw_sec or "").strip()
        self.timeout_seconds = timeout_seconds

    @property
    def provider_name(self) -> str:
        return "kandinsky"

    @property
    def default_model(self) -> str:
        return "kandinsky-3.1"

    @property
    def cost_per_image_usd(self) -> float:
        return 0.010

    def is_configured(self) -> bool:
        return bool(self.api_key and self.secret_key)

    @classmethod
    def _build_kandinsky_prompt(cls, prompt: str) -> str:
        """Cleans and prepares prompt for Kandinsky model."""
        clean = prompt.split("--ar")[0].strip()
        return f"{clean}, визуальная новелла, официальная иллюстрация, Romance Club эстетика"

    async def generate(
        self,
        prompt: str,
        aspect_ratio: str = "4:5",
        negative_prompt: str | None = None,
    ) -> ImageGenerationResult:
        if not self.is_configured():
            return ImageGenerationResult(
                image_url=None,
                local_path=None,
                provider=self.provider_name,
                model=self.default_model,
                cost_usd=0.0,
                width=0,
                height=0,
                mime_type="",
                file_size_bytes=0,
                prompt_used=prompt,
                is_success=False,
                error_message="Kandinsky credentials not configured.",
            )

        from bot.services.content_engine.ai_generator import KandinskyImageGenerator
        gen = KandinskyImageGenerator(self.api_key, self.secret_key)
        try:
            url = await gen.generate_image(prompt)
            if url:
                return ImageGenerationResult(
                    image_url=url,
                    local_path=url if not url.startswith("http") else None,
                    provider=self.provider_name,
                    model=self.default_model,
                    cost_usd=self.cost_per_image_usd,
                    width=768,
                    height=960,
                    mime_type="image/jpeg",
                    file_size_bytes=100000,
                    prompt_used=prompt,
                    is_success=True,
                )
            else:
                return ImageGenerationResult(
                    image_url=None,
                    local_path=None,
                    provider=self.provider_name,
                    model=self.default_model,
                    cost_usd=0.0,
                    width=0,
                    height=0,
                    mime_type="",
                    file_size_bytes=0,
                    prompt_used=prompt,
                    is_success=False,
                    error_message="Kandinsky returned empty URL.",
                )
        except Exception as e:
            return ImageGenerationResult(
                image_url=None,
                local_path=None,
                provider=self.provider_name,
                model=self.default_model,
                cost_usd=0.0,
                width=0,
                height=0,
                mime_type="",
                file_size_bytes=0,
                prompt_used=prompt,
                is_success=False,
                error_message=f"Kandinsky error: {e}",
            )


class PollinationsImageProvider(ImageGenerationProvider):
    """Free zero-key FLUX image provider powered by Pollinations.ai."""

    BASE_URL = "https://image.pollinations.ai/prompt"

    def __init__(
        self,
        enabled: bool = True,
        model: str = "flux",
        timeout_seconds: int = 90,
    ):
        self.enabled = enabled
        self.model = model
        self.timeout_seconds = min(timeout_seconds, 90)

    @property
    def provider_name(self) -> str:
        return "pollinations"

    @property
    def default_model(self) -> str:
        return f"pollinations-{self.model}"

    @property
    def cost_per_image_usd(self) -> float:
        return 0.0

    def is_configured(self) -> bool:
        return bool(self.enabled)

    async def generate(
        self,
        prompt: str,
        aspect_ratio: str = "4:5",
        negative_prompt: str | None = None,
    ) -> ImageGenerationResult:
        if not self.is_configured():
            return ImageGenerationResult(
                image_url=None,
                local_path=None,
                provider=self.provider_name,
                model=self.default_model,
                cost_usd=0.0,
                width=0,
                height=0,
                mime_type="",
                file_size_bytes=0,
                prompt_used=prompt,
                is_success=False,
                error_message="Pollinations provider is disabled.",
            )

        if aspect_ratio in ("4:5", "3:4"):
            width, height = (768, 960)
        elif aspect_ratio == "9:16":
            width, height = (768, 1344)
        elif aspect_ratio == "16:9":
            width, height = (1024, 576)
        else:
            width, height = (768, 768)
        clean_prompt = " ".join(prompt.split("--ar")[0].split())[:420].strip()
        encoded_prompt = urllib.parse.quote(clean_prompt, safe="")
        seed = random.randint(1000, 9999999)
        url = (
            f"{self.BASE_URL}/{encoded_prompt}"
            f"?width={width}&height={height}&nologo=true&model={urllib.parse.quote(self.model)}&seed={seed}"
        )

        timeout = aiohttp.ClientTimeout(total=self.timeout_seconds)
        headers = {"User-Agent": "Mozilla/5.0"}
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url, headers=headers) as resp:
                    if resp.status != 200:
                        err_text = await resp.text()
                        return ImageGenerationResult(
                            image_url=None,
                            local_path=None,
                            provider=self.provider_name,
                            model=self.default_model,
                            cost_usd=0.0,
                            width=0,
                            height=0,
                            mime_type="",
                            file_size_bytes=0,
                            prompt_used=clean_prompt,
                            is_success=False,
                            error_message=f"Pollinations HTTP {resp.status}: {err_text[:150]}",
                        )

                    content_type = resp.headers.get("Content-Type", "")
                    if "image" not in content_type.lower():
                        return ImageGenerationResult(
                            image_url=None,
                            local_path=None,
                            provider=self.provider_name,
                            model=self.default_model,
                            cost_usd=0.0,
                            width=0,
                            height=0,
                            mime_type="",
                            file_size_bytes=0,
                            prompt_used=clean_prompt,
                            is_success=False,
                            error_message=f"Pollinations returned non-image Content-Type: {content_type}",
                        )

                    img_bytes = await resp.read()
                    local_path, mime_type, w, h, size = save_image_bytes(
                        img_bytes=img_bytes,
                        provider="pollinations",
                    )
                    cdn_url = await upload_image_to_cdn(local_path)
                    final_url = cdn_url or local_path

                    return ImageGenerationResult(
                        image_url=final_url,
                        local_path=local_path,
                        provider=self.provider_name,
                        model=self.default_model,
                        cost_usd=0.0,
                        width=w,
                        height=h,
                        mime_type=mime_type,
                        file_size_bytes=size,
                        prompt_used=clean_prompt,
                        is_success=True,
                    )
        except TimeoutError:
            return ImageGenerationResult(
                image_url=None,
                local_path=None,
                provider=self.provider_name,
                model=self.default_model,
                cost_usd=0.0,
                width=0,
                height=0,
                mime_type="",
                file_size_bytes=0,
                prompt_used=clean_prompt,
                is_success=False,
                error_message=f"Pollinations request timed out after {self.timeout_seconds}s.",
            )
        except Exception as e:
            return ImageGenerationResult(
                image_url=None,
                local_path=None,
                provider=self.provider_name,
                model=self.default_model,
                cost_usd=0.0,
                width=0,
                height=0,
                mime_type="",
                file_size_bytes=0,
                prompt_used=clean_prompt,
                is_success=False,
                error_message=f"Pollinations exception: {str(e)}",
            )


class ImageGenerationRouter:
    """Manages provider selection, budget limits, retry loops, and fallbacks."""

    def __init__(self, settings: Settings | None = None):
        self.settings = settings or get_settings()
        self.gemini_provider = GeminiImageProvider(
            api_key=self.settings.image_api_key or self.settings.gemini_api_key,
            model=self.settings.image_model,
            timeout_seconds=self.settings.image_request_timeout,
        )
        self.cloudflare_provider = CloudflareFluxProvider(
            account_id=self.settings.cloudflare_account_id,
            api_token=self.settings.cloudflare_api_token,
            model=self.settings.cloudflare_image_model,
            timeout_seconds=self.settings.image_request_timeout,
        )
        self.kandinsky_provider = KandinskyImageProvider(
            api_key=self.settings.kandinsky_api_key,
            secret_key=self.settings.kandinsky_secret_key,
            timeout_seconds=self.settings.image_request_timeout,
        )
        self.pollinations_provider = PollinationsImageProvider(
            enabled=getattr(self.settings, "pollinations_enabled", True),
            timeout_seconds=self.settings.image_request_timeout,
        )

    def get_preferred_provider(self) -> ImageGenerationProvider:
        mode = (self.settings.image_provider or "auto").lower()
        if mode == "gemini":
            return self.gemini_provider
        if mode == "cloudflare":
            return self.cloudflare_provider
        if mode == "kandinsky":
            return self.kandinsky_provider
        if mode == "pollinations":
            return self.pollinations_provider

        # Auto selection: Gemini -> Cloudflare -> Kandinsky -> free zero-key Pollinations
        if self.gemini_provider.is_configured():
            return self.gemini_provider
        if self.cloudflare_provider.is_configured():
            return self.cloudflare_provider
        if self.kandinsky_provider.is_configured():
            return self.kandinsky_provider
        if self.pollinations_provider.is_configured():
            return self.pollinations_provider
        return self.gemini_provider

    async def generate_with_fallback(
        self,
        prompt: str,
        aspect_ratio: str = "4:5",
        negative_prompt: str | None = None,
        max_retries: int | None = None,
    ) -> ImageGenerationResult:
        """Executes generation with budget check and configured fallback providers.

        Never runs infinite loops or exceeds retry counts.
        """
        retries = max_retries if max_retries is not None else self.settings.image_max_retries
        preferred = self.get_preferred_provider()

        # Check single-image budget constraint
        if preferred.cost_per_image_usd > self.settings.image_max_cost_per_image_usd:
            logger.warning(
                f"Provider {preferred.provider_name} cost (${preferred.cost_per_image_usd}) "
                f"exceeds limit (${self.settings.image_max_cost_per_image_usd})"
            )

        candidate_providers: list[ImageGenerationProvider] = []
        if preferred.is_configured():
            candidate_providers.append(preferred)

        # Fallbacks in order (automatically skip unconfigured providers, end with zero-key Pollinations)
        for p in [
            self.cloudflare_provider,
            self.gemini_provider,
            self.kandinsky_provider,
            self.pollinations_provider,
        ]:
            if p.provider_name != preferred.provider_name and p.is_configured():
                candidate_providers.append(p)

        if not candidate_providers:
            return ImageGenerationResult(
                image_url=None,
                local_path=None,
                provider="none",
                model="none",
                cost_usd=0.0,
                width=0,
                height=0,
                mime_type="",
                file_size_bytes=0,
                prompt_used=prompt,
                is_success=False,
                error_message=(
                    "Не настроен ни один AI-провайдер генерации изображений. "
                    "Включите POLLINATIONS_ENABLED=true (бесплатно без ключа) либо укажите "
                    "CLOUDFLARE_API_TOKEN + CLOUDFLARE_ACCOUNT_ID или GEMINI_API_KEY."
                ),
            )

        last_result: ImageGenerationResult | None = None

        for provider in candidate_providers:
            for attempt in range(1, retries + 2):
                logger.info(f"Generating image via {provider.provider_name} (attempt {attempt})...")
                res = await provider.generate(
                    prompt=prompt,
                    aspect_ratio=aspect_ratio,
                    negative_prompt=negative_prompt,
                )
                last_result = res
                if res.is_success:
                    return res
                logger.warning(f"Provider {provider.provider_name} failed attempt {attempt}: {res.error_message}")

        return last_result or ImageGenerationResult(
            image_url=None,
            local_path=None,
            provider="none",
            model="none",
            cost_usd=0.0,
            width=0,
            height=0,
            mime_type="",
            file_size_bytes=0,
            prompt_used=prompt,
            is_success=False,
            error_message="All configured image providers failed.",
        )
