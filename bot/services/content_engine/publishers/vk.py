import io
import json
import logging
import re
from typing import Any

from aiogram import Bot
import aiohttp
from PIL import Image

from bot.config import get_settings
from bot.database.models import SocialPostVariant
from bot.services.content_engine.publishers.base import BaseSocialPublisher
from bot.services.content_engine.publishers.zernio_client import _strip_html, load_image_bytes, publish_via_webhook
from bot.services.content_engine.types import PublishResult, SocialPlatform

logger = logging.getLogger(__name__)


class VkPublisher(BaseSocialPublisher):
    VK_API_VERSION = "5.199"

    def __init__(self, bot: Bot | None = None) -> None:
        self.settings = get_settings()
        self.bot = bot

    @property
    def platform_name(self) -> str:
        return SocialPlatform.VK.value

    def _has_webhook(self) -> bool:
        return bool((self.settings.vk_webhook_url or "").strip())

    def _has_direct_vk(self) -> bool:
        return bool(self.settings.vk_access_token and self.settings.vk_group_id)

    def _should_attach_photo(self) -> bool:
        return bool(getattr(self.settings, "vk_attach_photo", False))

    def is_configured(self) -> bool:
        return self._has_webhook() or self._has_direct_vk()

    def connection_label(self) -> str:
        if self._has_webhook():
            return "🟢 подключён (Make/Webhook)"
        if self._has_direct_vk():
            return "🟢 подключён (VK API)" if self._should_attach_photo() else "🟢 подключён (VK API, только текст)"
        return "🔴 не подключён"

    @staticmethod
    def _parse_group_id(raw_gid: str | None) -> int | None:
        gid_match = re.search(r"(\d+)$", str(raw_gid or "").strip())
        return int(gid_match.group(1)) if gid_match else None

    async def _vk_call(
        self,
        session: aiohttp.ClientSession,
        method: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        payload = {
            **params,
            "access_token": self.settings.vk_access_token,
            "v": self.VK_API_VERSION,
        }
        url = f"https://api.vk.com/method/{method}"
        async with session.post(url, data=payload, timeout=aiohttp.ClientTimeout(total=30)) as resp:
            raw_text = await resp.text()
            return json.loads(raw_text) if raw_text else {}

    @staticmethod
    def _normalize_vk_photo(file_bytes: bytes, filename: str, content_type: str) -> tuple[bytes, str, str]:
        """Converts WebP or arbitrary image formats to standard JPEG for VK upload compatibility."""
        try:
            with Image.open(io.BytesIO(file_bytes)) as img:
                fmt = (img.format or "").upper()
                if fmt in ("JPEG", "PNG"):
                    ext = "jpg" if fmt == "JPEG" else "png"
                    ctype = "image/jpeg" if fmt == "JPEG" else "image/png"
                    return file_bytes, f"wall_photo.{ext}", ctype
                rgb = img.convert("RGB")
                out = io.BytesIO()
                rgb.save(out, format="JPEG", quality=92)
                return out.getvalue(), "wall_photo.jpg", "image/jpeg"
        except Exception:
            # Keep raw bytes if non-Pillow test mock bytes are used
            safe_ext = "png" if "png" in content_type.lower() else "jpg"
            return file_bytes, f"wall_photo.{safe_ext}", content_type or "image/jpeg"

    async def _upload_wall_photo(
        self,
        session: aiohttp.ClientSession,
        group_id: int,
        image_ref: str,
    ) -> str | None:
        """Uploads an image to VK wall upload server and returns 'photo{owner_id}_{id}' attachment."""
        loaded = await load_image_bytes(image_ref, bot=self.bot, session=session)
        if not loaded:
            logger.warning("VK publisher could not load image bytes from ref=%r; skipping attachment.", image_ref)
            return None

        raw_bytes, filename, content_type = loaded
        file_bytes, filename, content_type = self._normalize_vk_photo(raw_bytes, filename, content_type)

        # Step 1: get upload server URL
        server_res = await self._vk_call(session, "photos.getWallUploadServer", {"group_id": group_id})
        if "error" in server_res:
            err = server_res["error"]
            err_code = err.get("error_code")
            err_msg = err.get("error_msg")
            if err_code == 27:
                raise RuntimeError(
                    "VK 27: указан ключ СООБЩЕСТВА! Нужен USER-токен админа группы с правами wall,photos,offline."
                )
            if err_code in (5, 15):
                raise RuntimeError(
                    f"Нет прав photos у VK_ACCESS_TOKEN (VK {err_code}: {err_msg}). Нужны права wall,photos,offline."
                )
            raise RuntimeError(f"VK photos.getWallUploadServer error {err_code}: {err_msg}")
        upload_url = server_res.get("response", {}).get("upload_url")
        if not upload_url:
            raise RuntimeError("VK photos.getWallUploadServer returned empty upload_url")

        # Step 2: upload multipart photo bytes
        form = aiohttp.FormData()
        form.add_field("photo", file_bytes, filename=filename, content_type=content_type)
        async with session.post(upload_url, data=form, timeout=aiohttp.ClientTimeout(total=45)) as upload_resp:
            upload_text = await upload_resp.text()
            upload_data = json.loads(upload_text) if upload_text else {}

        if not upload_data.get("photo") or upload_data.get("photo") == "[]":
            raise RuntimeError(f"VK photo upload failed: {upload_text[:200]}")

        # Step 3: save wall photo
        save_res = await self._vk_call(
            session,
            "photos.saveWallPhoto",
            {
                "group_id": group_id,
                "server": upload_data["server"],
                "photo": upload_data["photo"],
                "hash": upload_data["hash"],
            },
        )
        if "error" in save_res:
            err = save_res["error"]
            raise RuntimeError(f"VK photos.saveWallPhoto error {err.get('error_code')}: {err.get('error_msg')}")
        saved_list = save_res.get("response") or []
        if not saved_list:
            raise RuntimeError("VK photos.saveWallPhoto returned empty response")
        photo_info = saved_list[0]
        return f"photo{photo_info['owner_id']}_{photo_info['id']}"

    async def publish(self, variant: SocialPostVariant, dry_run: bool = False) -> PublishResult:
        if dry_run or self.settings.social_publish_dry_run:
            logger.info(f"[DRY-RUN] Publishing to VK Group ({self.settings.vk_group_id}): {variant.text[:60]}...")
            return PublishResult(
                success=True,
                external_post_id=f"dry_run_vk_{variant.id}",
                is_dry_run=True,
            )

        if not self.is_configured():
            return PublishResult(
                success=False,
                error_message="⚠️ VK не подключён (укажите VK_WEBHOOK_URL для Make.com или USER-токен VK_ACCESS_TOKEN + VK_GROUP_ID)",
            )

        if self._has_webhook():
            parsed_gid = self._parse_group_id(self.settings.vk_group_id)
            extra = {
                "group_id": parsed_gid,
                "owner_id": -parsed_gid if parsed_gid else None,
                "has_image": bool(variant.image_url and variant.image_url.strip()),
            }
            return await publish_via_webhook(
                self.settings.vk_webhook_url or "",
                SocialPlatform.VK.value,
                variant.text,
                variant.image_url,
                webhook_secret=self.settings.social_webhook_secret,
                bot=self.bot,
                extra_fields=extra,
            )

        try:
            group_id = self._parse_group_id(self.settings.vk_group_id)
            if not group_id:
                return PublishResult(
                    success=False,
                    error_message=f"Неверный формат VK_GROUP_ID: {self.settings.vk_group_id}",
                )
            owner_id = -group_id

            params: dict[str, Any] = {
                "owner_id": owner_id,
                "from_group": 1,
                "message": _strip_html(variant.text or ""),
            }

            async with aiohttp.ClientSession() as session:
                if self._should_attach_photo() and variant.image_url:
                    attachment = await self._upload_wall_photo(session, group_id, variant.image_url)
                    if attachment:
                        params["attachments"] = attachment

                data = await self._vk_call(session, "wall.post", params)
                if "error" in data:
                    err_msg = data["error"].get("error_msg", "Unknown VK error")
                    err_code = data["error"].get("error_code")
                    if err_code == 27:
                        human_err = "VK 27: указан ключ СООБЩЕСТВА! Для wall.post нужен USER-токен с правами wall,photos,offline."
                    else:
                        human_err = f"VK API error {err_code}: {err_msg}"
                    return PublishResult(
                        success=False,
                        error_message=human_err,
                        raw_response=str(data),
                    )
                post_id = data.get("response", {}).get("post_id")
                post_url = f"https://vk.com/wall{owner_id}_{post_id}" if post_id else None
                return PublishResult(
                    success=True,
                    external_post_id=f"{owner_id}_{post_id}",
                    is_dry_run=False,
                    raw_response=str(data),
                    post_url=post_url,
                )
        except Exception as e:
            logger.error(f"VK publishing exception: {e}", exc_info=True)
            return PublishResult(
                success=False,
                error_message=f"VK Network/System error: {str(e)}",
            )
