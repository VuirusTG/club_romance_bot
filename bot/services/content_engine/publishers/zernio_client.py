"""Free publishing bridge for Instagram and Threads without a Meta Developer App.

Supports:
1. Zernio (zernio.com, formerly getlate.dev): permanently free tier for 2 connected
   accounts (Instagram + Threads) with unlimited posts, REST API key, and presigned
   media uploads for local / Telegram photos.
2. Generic Webhook (Make.com Free, Activepieces, Pipedream, n8n): sends structured
   JSON payloads so users can connect Instagram/Threads in a visual workflow.
"""

from __future__ import annotations

import base64
import html as html_lib
import io
import json
import logging
import mimetypes
import os
import re
from typing import Any

from aiogram import Bot
import aiohttp

from bot.services.content_engine.types import PublishResult

logger = logging.getLogger(__name__)

ZERNIO_API_BASE = "https://zernio.com/api/v1"


def _strip_html(raw: str) -> str:
    """Removes Telegram HTML formatting tags for plain-text social networks."""
    cleaned = re.sub(r"<[^>]+>", "", raw or "")
    return html_lib.unescape(cleaned).strip()


async def _load_media_bytes(image_ref: str, bot: Bot | None = None) -> tuple[bytes, str, str] | None:
    """Loads bytes, filename, and MIME type from a local file or Telegram file_id."""
    ref = (image_ref or "").strip()
    if not ref or ref.startswith(("http://", "https://")):
        return None

    abs_path = os.path.abspath(ref)
    if os.path.isfile(abs_path):
        mime_type, _ = mimetypes.guess_type(abs_path)
        content_type = mime_type if (mime_type and mime_type.startswith("image/")) else "image/jpeg"
        with open(abs_path, "rb") as f:
            return f.read(), os.path.basename(abs_path), content_type

    if bot is not None and "/" not in ref and "\\" not in ref:
        tg_file = await bot.get_file(ref)
        if not tg_file.file_path:
            return None
        buf = io.BytesIO()
        await bot.download_file(tg_file.file_path, destination=buf)
        ext = os.path.splitext(tg_file.file_path)[1].lower() or ".jpg"
        mime_type, _ = mimetypes.guess_type(f"image{ext}")
        content_type = mime_type if (mime_type and mime_type.startswith("image/")) else "image/jpeg"
        return buf.getvalue(), f"upload{ext}", content_type

    return None


async def load_image_bytes(
    image_ref: str,
    bot: Bot | None = None,
    session: aiohttp.ClientSession | None = None,
) -> tuple[bytes, str, str] | None:
    """Loads image bytes, filename, and MIME type from HTTP URL, local file, or Telegram file_id."""
    ref = (image_ref or "").strip()
    if not ref:
        return None

    if ref.startswith(("http://", "https://")):
        own_session = session is None
        client = session or aiohttp.ClientSession()
        try:
            async with client.get(
                ref,
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=aiohttp.ClientTimeout(total=30),
            ) as resp:
                if resp.status >= 400:
                    return None
                raw = await resp.read()
                ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                if not ctype.startswith("image/"):
                    ctype = "image/jpeg"
                ext = mimetypes.guess_extension(ctype) or ".jpg"
                if ext == ".jpe":
                    ext = ".jpg"
                return raw, f"image{ext}", ctype
        finally:
            if own_session:
                await client.close()

    return await _load_media_bytes(ref, bot=bot)


async def _upload_bytes_via_presign(
    session: aiohttp.ClientSession,
    api_key: str,
    file_bytes: bytes,
    filename: str,
    content_type: str,
) -> str:
    """Uploads binary image bytes via Zernio's 2-step presigned URL and returns publicUrl."""
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    presign_payload = {
        "filename": filename,
        "contentType": content_type,
        "size": len(file_bytes),
    }
    async with session.post(
        f"{ZERNIO_API_BASE}/media/presign",
        json=presign_payload,
        headers=headers,
        timeout=aiohttp.ClientTimeout(total=30),
    ) as resp:
        data = await resp.json()
        if resp.status >= 400:
            raise RuntimeError(f"Zernio presign error ({resp.status}): {data}")

    upload_url = data.get("uploadUrl")
    public_url = data.get("publicUrl")
    if not upload_url or not public_url:
        raise RuntimeError(f"Zernio presign response missing URLs: {data}")

    # Do not pass Zernio Authorization header when uploading directly to cloud storage.
    async with session.put(
        upload_url,
        data=file_bytes,
        headers={"Content-Type": content_type},
        timeout=aiohttp.ClientTimeout(total=60),
    ) as put_resp:
        if put_resp.status >= 400:
            err_body = await put_resp.text()
            raise RuntimeError(f"Zernio media upload error ({put_resp.status}): {err_body[:200]}")

    return str(public_url)


async def _discover_zernio_account_id(
    session: aiohttp.ClientSession,
    api_key: str,
    platform: str,
) -> str | None:
    """Queries GET /v1/accounts to find the first active accountId for the target platform."""
    headers = {"Authorization": f"Bearer {api_key}"}
    async with session.get(
        f"{ZERNIO_API_BASE}/accounts",
        headers=headers,
        timeout=aiohttp.ClientTimeout(total=20),
    ) as resp:
        if resp.status >= 400:
            err_txt = await resp.text()
            raise RuntimeError(f"Zernio accounts lookup failed ({resp.status}): {err_txt[:200]}")
        data = await resp.json()

    accounts = data.get("accounts", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
    target = platform.lower().strip()
    for acc in accounts:
        if not isinstance(acc, dict):
            continue
        if str(acc.get("platform", "")).lower().strip() != target:
            continue
        if acc.get("isActive") is False:
            continue
        acc_id = acc.get("_id") or acc.get("id") or acc.get("accountId")
        if acc_id:
            return str(acc_id)
    return None


async def _resolve_public_media_url(
    session: aiohttp.ClientSession,
    api_key: str,
    image_ref: str | None,
    bot: Bot | None = None,
) -> str | None:
    """Resolves an image URL, local file path, or Telegram file_id to a public URL."""
    ref = (image_ref or "").strip()
    if not ref:
        return None
    if ref.startswith(("http://", "https://")):
        return ref

    loaded = await _load_media_bytes(ref, bot=bot)
    if not loaded:
        return None
    file_bytes, filename, content_type = loaded
    return await _upload_bytes_via_presign(session, api_key, file_bytes, filename, content_type)


async def publish_via_zernio(
    platform: str,
    text: str,
    image_ref: str | None = None,
    *,
    api_key: str,
    account_id: str | None = None,
    bot: Bot | None = None,
) -> PublishResult:
    """Publishes a post to Instagram or Threads via Zernio REST API (no Meta Developer App required)."""
    clean_text = _strip_html(text)
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    try:
        async with aiohttp.ClientSession() as session:
            target_account_id = (account_id or "").strip()
            if not target_account_id:
                target_account_id = await _discover_zernio_account_id(session, api_key, platform) or ""

            if not target_account_id:
                return PublishResult(
                    success=False,
                    error_message=(
                        f"⚠️ В Zernio не найден подключённый аккаунт {platform.upper()}. "
                        "Подключите его в кабинете zernio.com или укажите ID вручную."
                    ),
                )

            public_media_url = await _resolve_public_media_url(session, api_key, image_ref, bot=bot)
            if platform == "instagram" and not public_media_url:
                return PublishResult(
                    success=False,
                    error_message="Instagram требует изображение для публикации (прикрепите фото или URL).",
                )

            payload: dict[str, Any] = {
                "content": clean_text,
                "publishNow": True,
                "platforms": [{"platform": platform, "accountId": target_account_id}],
            }
            if public_media_url:
                payload["mediaItems"] = [{"type": "image", "url": public_media_url}]

            async with session.post(
                f"{ZERNIO_API_BASE}/posts",
                json=payload,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=45),
            ) as resp:
                raw_text = await resp.text()
                try:
                    data: Any = json.loads(raw_text) if raw_text else {}
                except ValueError:
                    data = {"raw": raw_text}

                if resp.status >= 400:
                    err_msg = (
                        data.get("message") or data.get("error") if isinstance(data, dict) else raw_text
                    ) or f"HTTP {resp.status}"
                    return PublishResult(
                        success=False,
                        error_message=f"Zernio {platform.upper()} error: {err_msg}",
                        raw_response=raw_text[:500],
                    )

                post_obj = data.get("post", data) if isinstance(data, dict) else {}
                ext_id = (
                    post_obj.get("_id") or post_obj.get("id") or data.get("id")
                    if isinstance(post_obj, dict) and isinstance(data, dict)
                    else None
                )
                post_url = None
                if isinstance(post_obj, dict):
                    for p_entry in post_obj.get("platforms") or []:
                        if isinstance(p_entry, dict) and str(p_entry.get("platform", "")).lower() == platform:
                            post_url = p_entry.get("platformPostUrl") or p_entry.get("postUrl") or p_entry.get("url")
                            if post_url:
                                break
                    if not post_url:
                        post_url = post_obj.get("platformPostUrl") or post_obj.get("postUrl") or post_obj.get("url")
                return PublishResult(
                    success=True,
                    external_post_id=f"zernio_{ext_id or platform}",
                    is_dry_run=False,
                    raw_response=raw_text[:500],
                    post_url=str(post_url) if post_url else None,
                )
    except Exception as e:
        logger.error("Zernio %s publishing exception: %s", platform, e, exc_info=True)
        return PublishResult(
            success=False,
            error_message=f"Zernio {platform.upper()} Network/API error: {e}",
        )


async def publish_via_webhook(
    webhook_url: str,
    platform: str,
    text: str,
    image_ref: str | None = None,
    *,
    webhook_secret: str | None = None,
    bot: Bot | None = None,
    extra_fields: dict[str, Any] | None = None,
) -> PublishResult:
    """Dispatches a social post to a user-configured free Webhook (Make.com, Activepieces, Pipedream, n8n)."""
    clean_text = _strip_html(text)
    payload: dict[str, Any] = {
        "platform": platform,
        "text": clean_text,
        "image_url": image_ref if (image_ref and image_ref.startswith(("http://", "https://"))) else None,
    }

    if image_ref and not payload["image_url"]:
        loaded = await _load_media_bytes(image_ref, bot=bot)
        if loaded:
            file_bytes, filename, content_type = loaded
            # Upload local/Telegram photo to CDN so Make.com HTTP Get-a-file always receives a public HTTPS URL
            from bot.services.content_engine.image_providers import upload_image_to_cdn

            abs_local = os.path.abspath(image_ref.strip())
            if os.path.isfile(abs_local):
                cdn_url = await upload_image_to_cdn(abs_local)
                if cdn_url:
                    payload["image_url"] = cdn_url
            elif len(file_bytes) <= 4 * 1024 * 1024:
                import tempfile

                ext = os.path.splitext(filename)[1] or ".jpg"
                with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tmp:
                    tmp.write(file_bytes)
                    tmp_path = tmp.name
                try:
                    cdn_url = await upload_image_to_cdn(tmp_path)
                    if cdn_url:
                        payload["image_url"] = cdn_url
                finally:
                    try:
                        os.remove(tmp_path)
                    except OSError:
                        pass

            if len(file_bytes) <= 4 * 1024 * 1024:
                payload["image_filename"] = filename
                payload["image_mime_type"] = content_type
                payload["image_base64"] = base64.b64encode(file_bytes).decode("ascii")

    if extra_fields:
        payload.update(extra_fields)

    if platform == "instagram" and not payload.get("image_url") and not payload.get("image_base64"):
        return PublishResult(
            success=False,
            error_message="Instagram требует изображение для публикации (прикрепите фото или URL).",
        )

    headers = {"Content-Type": "application/json"}
    if webhook_secret:
        headers["X-Webhook-Secret"] = webhook_secret

    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(
                webhook_url.strip(),
                json=payload,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=30),
            ) as resp:
                raw_text = await resp.text()
                if resp.status >= 400:
                    return PublishResult(
                        success=False,
                        error_message=f"Webhook {platform.upper()} error ({resp.status}): {raw_text[:200]}",
                        raw_response=raw_text[:500],
                    )
                ext_id = f"webhook_{platform}"
                post_url = None
                try:
                    data = json.loads(raw_text) if raw_text else {}
                    if isinstance(data, dict):
                        if data.get("id") or data.get("post_id"):
                            ext_id = str(data.get("id") or data.get("post_id"))
                        raw_url = data.get("post_url") or data.get("url")
                        if raw_url:
                            post_url = str(raw_url)
                except ValueError:
                    pass
                return PublishResult(
                    success=True,
                    external_post_id=ext_id,
                    is_dry_run=False,
                    raw_response=raw_text[:500],
                    post_url=post_url,
                )
    except Exception as e:
        logger.error("Webhook %s publishing exception: %s", platform, e, exc_info=True)
        return PublishResult(
            success=False,
            error_message=f"Webhook {platform.upper()} Network error: {e}",
        )
