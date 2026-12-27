"""Vertical 9:16 Video Generator for TikTok, Instagram Reels, YouTube Shorts, and VK Clips.

Pipeline designed for low RAM (compatible with Render Free 512 MB):
1. Build a 4-scene vertical video script (Hook -> Beat 1 -> Beat 2 -> CTA) via LLM or deterministic fallback.
2. Prepare 9:16 atmospheric backgrounds (reusing existing post art + generating vertical 9:16 AI frames).
3. Render crisp Cyrillic PIL overlays (story badge, scene progress bar, dark glass subtitle card).
4. Synthesize natural Russian voiceover per scene via free `edge-tts` (with silent fallback if offline).
5. Encode each scene separately with `imageio-ffmpeg` (lightweight Ken Burns + static overlay) and
   concatenate with `-c copy` for minimal memory footprint and exact audio/visual sync.
"""

from __future__ import annotations

import asyncio
import html as html_lib
import io
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import aiohttp
from aiogram import Bot
from PIL import Image, ImageDraw, ImageEnhance

from bot.config import get_settings
from bot.services.content_engine.art_director import ArtDirector
from bot.services.content_engine.image_providers import ImageGenerationRouter
from bot.services.content_engine.publishers.zernio_client import _strip_html, load_image_bytes
from bot.services.content_engine.story_lore import get_story_lore
from bot.services.content_engine.text_overlay import (
    CANDIDATE_FONTS,
    REGULAR_FONTS,
    _clean_overlay_text,
    _get_font,
    wrap_text,
)

logger = logging.getLogger(__name__)

_MOTION_STYLES = ("zoom_in", "pan_up", "zoom_out", "pan_down")


@dataclass
class VideoScene:
    index: int
    caption: str
    voiceover: str
    image_prompt: str
    motion: str = "zoom_in"


@dataclass
class VideoScript:
    hook_title: str
    story_badge: str
    scenes: list[VideoScene] = field(default_factory=list)
    hashtags: str = "#КлубРомантики #RomanceClub #КР"
    source_provider: str = "deterministic"


@dataclass
class VideoGenerationResult:
    is_success: bool
    video_path: str | None = None
    duration_seconds: float = 0.0
    width: int = 720
    height: int = 1280
    file_size_bytes: int = 0
    script: VideoScript | None = None
    has_voiceover: bool = False
    error_message: str | None = None
    work_dir: str | None = None


def cleanup_video_result(result: VideoGenerationResult | None) -> None:
    """Removes temporary working directory created during video assembly."""
    if not result or not result.work_dir:
        return
    try:
        shutil.rmtree(result.work_dir, ignore_errors=True)
    except Exception as e:
        logger.debug("Failed to remove video temp dir %s: %s", result.work_dir, e)


def _split_clean_sentences(raw_text: str) -> list[str]:
    plain = _strip_html(html_lib.unescape(raw_text or ""))
    plain = re.sub(r"#[\wа-яА-ЯёЁ_]+", "", plain)
    plain = _clean_overlay_text(plain)
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+", plain) if len(s.strip()) >= 12]
    return sentences


def _short_caption(text: str, max_words: int = 11, max_chars: int = 72) -> str:
    clean = _clean_overlay_text(text)
    words = clean.split()
    if len(words) > max_words:
        clean = " ".join(words[:max_words]).rstrip(",;:-") + "…"
    if len(clean) > max_chars:
        clean = clean[: max_chars - 1].rsplit(" ", 1)[0].rstrip(",;:-") + "…"
    return clean


def _parse_ffmpeg_duration(stderr_text: str) -> float | None:
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", stderr_text or "")
    if not m:
        return None
    hours, mins, secs = int(m.group(1)), int(m.group(2)), float(m.group(3))
    total = hours * 3600 + mins * 60 + secs
    return total if total > 0.05 else None


class VideoContentGenerator:
    """Generates vertical 9:16 short-form MP4 videos from Romance Club posts."""

    def __init__(self, bot: Bot | None = None, image_router: ImageGenerationRouter | None = None) -> None:
        self.settings = get_settings()
        self.bot = bot
        self.image_router = image_router or ImageGenerationRouter(self.settings)

    def _build_deterministic_script(
        self,
        topic: str,
        source_text: str,
        target_story: str | None = None,
    ) -> VideoScript:
        story_name = (target_story or "").strip() or "Клуб Романтики"
        lore = get_story_lore(story_name) if story_name != "Клуб Романтики" else None
        base_concept = ArtDirector.create_concept(topic=topic, text=source_text, target_story=story_name)
        sentences = _split_clean_sentences(source_text)

        hook = _short_caption(topic or (sentences[0] if sentences else "Секреты Клуба Романтики"), max_words=9, max_chars=58)
        beat_1 = sentences[0] if len(sentences) >= 1 else (
            lore.compelling_pitch if lore else "Новый разбор деталей и выборов, о которых спорят игроки."
        )
        beat_2 = sentences[1] if len(sentences) >= 2 else (
            lore.dramatic_dilemma if lore else "Одно неверное решение на развилке меняет отношения и финал."
        )
        cta_voice = "А какой выбор сделали бы вы? Пишите в комментариях и подписывайтесь!"

        mood_prompts = [
            base_concept.final_prompt,
            f"{base_concept.main_subject}, {base_concept.emotion}, close-up emotional portrait, dramatic rim lighting, no text",
            f"{base_concept.environment}, mysterious cinematic atmosphere, twilight glow, no text",
            f"{base_concept.visual_concept}, dramatic cliffhanger silhouette, glowing embers, no text",
        ]

        scenes = [
            VideoScene(
                index=0,
                caption=hook,
                voiceover=_clean_overlay_text(topic) or beat_1,
                image_prompt=mood_prompts[0],
                motion="zoom_in",
            ),
            VideoScene(
                index=1,
                caption=_short_caption(beat_1, max_words=11, max_chars=74),
                voiceover=beat_1[:220],
                image_prompt=mood_prompts[1],
                motion="pan_up",
            ),
            VideoScene(
                index=2,
                caption=_short_caption(beat_2, max_words=11, max_chars=74),
                voiceover=beat_2[:220],
                image_prompt=mood_prompts[2],
                motion="zoom_out",
            ),
            VideoScene(
                index=3,
                caption="А что выберешь ты? Пиши в комментах!",
                voiceover=cta_voice,
                image_prompt=mood_prompts[3],
                motion="pan_down",
            ),
        ]
        badge = story_name if story_name != "Клуб Романтики" else "КЛУБ РОМАНТИКИ"
        tag_story = re.sub(r"[^а-яА-ЯёЁa-zA-Z0-9]", "", story_name)
        hashtags = f"#КлубРомантики #{tag_story} #RomanceClub #ТикТокКР" if tag_story else "#КлубРомантики #RomanceClub"
        return VideoScript(
            hook_title=hook,
            story_badge=badge,
            scenes=scenes,
            hashtags=hashtags,
            source_provider="deterministic",
        )

    async def build_script(
        self,
        topic: str,
        source_text: str,
        target_story: str | None = None,
    ) -> VideoScript:
        """Builds a 4-scene TikTok/Reels script using configured LLM or deterministic fallback."""
        fallback = self._build_deterministic_script(topic, source_text, target_story)
        has_cf = bool(self.settings.cloudflare_api_token and self.settings.cloudflare_account_id)
        has_oai = bool(self.settings.openai_api_key)
        if not has_cf and not has_oai:
            return fallback

        story_name = (target_story or "").strip() or "Клуб Романтики"
        sys_prompt = (
            "Ты сценарист коротких вертикальных роликов (TikTok / Reels / Shorts, 20-35 сек) о визуальных новеллах «Клуб Романтики». "
            "Разбей тему ровно на 4 динамичные сцены (1: цепляющий хук, 2-3: главные факты/интрига, 4: вопрос аудитории и CTA). "
            "Каждая сцена: `caption` (короткий титр на экран до 10 слов), `voiceover` (естественная русская озвучка 1-2 предложения), "
            "`image_prompt` (описание вертикальной сцены на английском без текста и водяных знаков). "
            "Верни ТОЛЬКО JSON: "
            '{"hook_title":"...","scenes":[{"caption":"...","voiceover":"...","image_prompt":"..."}]}'
        )
        user_msg = (
            f"Новелла: {story_name}\n"
            f"Тема: {topic}\n"
            f"Факты/контекст:\n{_strip_html(source_text)[:900]}"
        )

        raw_content = ""
        provider_used = "deterministic"
        try:
            timeout = aiohttp.ClientTimeout(total=10)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                if has_oai:
                    base_url = (self.settings.openai_base_url or "https://api.openai.com/v1").rstrip("/")
                    async with session.post(
                        f"{base_url}/chat/completions",
                        headers={
                            "Authorization": f"Bearer {self.settings.openai_api_key}",
                            "Content-Type": "application/json",
                        },
                        json={
                            "model": self.settings.openai_model or "gpt-4o-mini",
                            "messages": [
                                {"role": "system", "content": sys_prompt},
                                {"role": "user", "content": user_msg},
                            ],
                            "response_format": {"type": "json_object"},
                            "temperature": 0.5,
                        },
                    ) as resp:
                        if resp.status == 200:
                            data = await resp.json()
                            raw_content = data["choices"][0]["message"]["content"]
                            provider_used = "openai_compatible"
                elif has_cf:
                    model = self.settings.cloudflare_text_model or "@cf/meta/llama-3.3-70b-instruct-fp8-fast"
                    url = f"https://api.cloudflare.com/client/v4/accounts/{self.settings.cloudflare_account_id}/ai/run/{model}"
                    async with session.post(
                        url,
                        headers={
                            "Authorization": f"Bearer {self.settings.cloudflare_api_token}",
                            "Content-Type": "application/json",
                        },
                        json={
                            "messages": [
                                {"role": "system", "content": sys_prompt},
                                {"role": "user", "content": user_msg},
                            ],
                            "temperature": 0.5,
                            "max_tokens": 1100,
                        },
                    ) as resp:
                        if resp.status == 200:
                            data = await resp.json()
                            res_obj = data.get("result", {})
                            raw_content = res_obj.get("response", "") or (res_obj.get("choices") or [{}])[0].get("text", "")
                            provider_used = "cloudflare_llm"
        except Exception as e:
            logger.debug("Video script LLM generation failed, using deterministic fallback: %s", e)
            return fallback

        if not raw_content:
            return fallback

        try:
            start = raw_content.find("{")
            end = raw_content.rfind("}")
            if start == -1 or end <= start:
                return fallback
            parsed = json.loads(raw_content[start : end + 1])
            raw_scenes = parsed.get("scenes") or []
            if len(raw_scenes) < 3:
                return fallback
            scenes: list[VideoScene] = []
            for idx, item in enumerate(raw_scenes[:4]):
                if not isinstance(item, dict):
                    continue
                cap = _short_caption(str(item.get("caption") or fallback.scenes[min(idx, 3)].caption))
                vo = _clean_overlay_text(str(item.get("voiceover") or cap))
                ip = str(item.get("image_prompt") or fallback.scenes[min(idx, 3)].image_prompt).strip()
                if not cap or not vo:
                    continue
                scenes.append(
                    VideoScene(
                        index=len(scenes),
                        caption=cap,
                        voiceover=vo[:240],
                        image_prompt=ip,
                        motion=_MOTION_STYLES[len(scenes) % len(_MOTION_STYLES)],
                    )
                )
            if len(scenes) >= 3:
                hook_title = _short_caption(str(parsed.get("hook_title") or scenes[0].caption), max_words=9, max_chars=58)
                return VideoScript(
                    hook_title=hook_title,
                    story_badge=fallback.story_badge,
                    scenes=scenes,
                    hashtags=fallback.hashtags,
                    source_provider=provider_used,
                )
        except Exception as e:
            logger.debug("Failed to parse LLM video script JSON: %s", e)

        return fallback

    @staticmethod
    def _create_fallback_gradient(width: int, height: int, scene_idx: int) -> Image.Image:
        palettes = [
            ((34, 14, 48), (112, 24, 68)),
            ((18, 22, 52), (56, 42, 108)),
            ((42, 18, 28), (128, 52, 46)),
            ((20, 32, 44), (48, 86, 104)),
        ]
        c1, c2 = palettes[scene_idx % len(palettes)]
        grad = Image.new("RGB", (1, height))
        for y in range(height):
            t = y / max(1, height - 1)
            r = int(c1[0] * (1 - t) + c2[0] * t)
            g = int(c1[1] * (1 - t) + c2[1] * t)
            b = int(c1[2] * (1 - t) + c2[2] * t)
            grad.putpixel((0, y), (r, g, b))
        return grad.resize((width, height), Image.Resampling.BILINEAR)

    @classmethod
    def render_background_png(
        cls,
        raw_bytes: bytes | None,
        out_path: str,
        target_w: int = 800,
        target_h: int = 1422,
        scene_idx: int = 0,
    ) -> str:
        """Center-crops image bytes to oversized 9:16 canvas with subtle contrast scrim."""
        img: Image.Image | None = None
        if raw_bytes:
            try:
                with Image.open(io.BytesIO(raw_bytes)) as opened:
                    img = opened.convert("RGB")
            except Exception:
                img = None

        if img is None:
            img = cls._create_fallback_gradient(target_w, target_h, scene_idx)
        else:
            src_w, src_h = img.size
            scale = max(target_w / max(1, src_w), target_h / max(1, src_h))
            new_w = int(round(src_w * scale))
            new_h = int(round(src_h * scale))
            img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
            left = max(0, (new_w - target_w) // 2)
            top = max(0, (new_h - target_h) // 2)
            img = img.crop((left, top, left + target_w, top + target_h))

        # Slight mood darkening for high subtitle readability
        img = ImageEnhance.Brightness(img).enhance(0.88)
        img.save(out_path, format="PNG", optimize=True)
        return out_path

    @staticmethod
    def render_overlay_png(
        out_path: str,
        width: int,
        height: int,
        story_badge: str,
        caption_text: str,
        scene_idx: int,
        total_scenes: int,
    ) -> str:
        """Renders crisp transparent PNG with story badge, step progress bar, and subtitle card."""
        canvas = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        draw = ImageDraw.Draw(canvas, "RGBA")

        # 1. Top progress bars (TikTok story style)
        margin_x = int(width * 0.06)
        gap = 8
        total = max(1, total_scenes)
        bar_w = (width - 2 * margin_x - gap * (total - 1)) // total
        bar_y = int(height * 0.032)
        for i in range(total):
            bx = margin_x + i * (bar_w + gap)
            fill = (255, 255, 255, 235) if i <= scene_idx else (255, 255, 255, 85)
            draw.rounded_rectangle([bx, bar_y, bx + bar_w, bar_y + 6], radius=3, fill=fill)

        # 2. Top story pill badge
        badge_clean = (_clean_overlay_text(story_badge) or "КЛУБ РОМАНТИКИ").upper()
        badge_font = _get_font(CANDIDATE_FONTS, max(16, int(width * 0.029)))
        b_bbox = draw.textbbox((0, 0), badge_clean, font=badge_font)
        bw = b_bbox[2] - b_bbox[0]
        bh = b_bbox[3] - b_bbox[1]
        pad_x, pad_y = 20, 10
        pill_x = margin_x
        pill_y = bar_y + 22
        draw.rounded_rectangle(
            [pill_x, pill_y, min(width - margin_x, pill_x + bw + pad_x * 2), pill_y + bh + pad_y * 2],
            radius=20,
            fill=(218, 48, 118, 225),
        )
        draw.text((pill_x + pad_x, pill_y + pad_y - 2), badge_clean, font=badge_font, fill=(255, 255, 255, 255))

        # 3. Bottom translucent subtitle card
        clean_cap = _clean_overlay_text(caption_text) or "Клуб Романтики"
        card_pad_x = 26
        card_pad_y = 22
        text_max_w = width - 2 * margin_x - 2 * card_pad_x

        font_size = max(24, int(width * 0.048))
        wrapped: list[str] = []
        cap_font = _get_font(CANDIDATE_FONTS, font_size)
        while font_size >= 20:
            cap_font = _get_font(CANDIDATE_FONTS, font_size)
            wrapped = wrap_text(clean_cap, cap_font, text_max_w, draw)
            if len(wrapped) <= 4:
                break
            font_size -= 3
        wrapped = wrapped[:4]

        line_h = int(font_size * 1.28)
        block_h = len(wrapped) * line_h
        card_h = block_h + 2 * card_pad_y
        card_bottom = int(height * 0.88)
        card_top = max(int(height * 0.56), card_bottom - card_h)

        draw.rounded_rectangle(
            [margin_x, card_top, width - margin_x, card_top + card_h],
            radius=22,
            fill=(14, 11, 26, 205),
            outline=(235, 92, 152, 180),
            width=2,
        )

        cur_y = card_top + card_pad_y
        for line in wrapped:
            lb = draw.textbbox((0, 0), line, font=cap_font)
            lw = lb[2] - lb[0]
            lx = (width - lw) // 2
            draw.text((lx + 2, cur_y + 2), line, font=cap_font, fill=(0, 0, 0, 180))
            draw.text((lx, cur_y), line, font=cap_font, fill=(255, 255, 255, 255))
            cur_y += line_h

        # Subtle bot watermark at very bottom
        wm_font = _get_font(REGULAR_FONTS, max(14, int(width * 0.024)))
        wm_text = "@rc_walkthrough_bot"
        wb = draw.textbbox((0, 0), wm_text, font=wm_font)
        draw.text(
            ((width - (wb[2] - wb[0])) // 2, int(height * 0.915)),
            wm_text,
            font=wm_font,
            fill=(255, 255, 255, 165),
        )

        canvas.save(out_path, format="PNG")
        return out_path

    @staticmethod
    async def _synthesize_scene_voice(text: str, out_mp3: str, voice: str) -> bool:
        spoken = _clean_overlay_text(text)
        if not spoken:
            return False
        try:
            import edge_tts  # type: ignore

            comm = edge_tts.Communicate(spoken, voice)
            await asyncio.wait_for(comm.save(out_mp3), timeout=15)
            return os.path.exists(out_mp3) and os.path.getsize(out_mp3) > 256
        except Exception as e:
            logger.debug("edge-tts voiceover skipped (%s): %s", voice, e)
            return False

    @staticmethod
    def _probe_audio_duration(ffmpeg_exe: str, audio_path: str) -> float:
        res = subprocess.run(
            [ffmpeg_exe, "-i", audio_path],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=10,
            check=False,
        )
        parsed = _parse_ffmpeg_duration(res.stderr)
        return parsed if parsed is not None else 3.2

    @staticmethod
    def _build_zoompan_filter(motion: str, frames: int, out_w: int, out_h: int, fps: int) -> str:
        # Lightweight 9:16 pan/zoom on 800x1422 oversized input -> out_w x out_h
        if motion == "zoom_out":
            z_expr = f"max(1.12-0.12*(on/{max(1, frames)}),1.0)"
            x_expr = "iw/2-(iw/zoom/2)"
            y_expr = "ih/2-(ih/zoom/2)"
        elif motion == "pan_up":
            z_expr = "1.08"
            x_expr = "iw/2-(iw/zoom/2)"
            y_expr = f"(ih-ih/zoom)*(1-on/{max(1, frames)})"
        elif motion == "pan_down":
            z_expr = "1.08"
            x_expr = "iw/2-(iw/zoom/2)"
            y_expr = f"(ih-ih/zoom)*(on/{max(1, frames)})"
        else:  # zoom_in
            z_expr = f"min(1.0+0.12*(on/{max(1, frames)}),1.12)"
            x_expr = "iw/2-(iw/zoom/2)"
            y_expr = "ih/2-(ih/zoom/2)"
        return f"zoompan=z='{z_expr}':x='{x_expr}':y='{y_expr}':d={frames}:s={out_w}x{out_h}:fps={fps}"

    @classmethod
    def encode_scene_clip(
        cls,
        ffmpeg_exe: str,
        bg_png: str,
        overlay_png: str,
        audio_mp3: str | None,
        duration_sec: float,
        out_clip_mp4: str,
        width: int = 720,
        height: int = 1280,
        fps: int = 24,
        motion: str = "zoom_in",
    ) -> None:
        """Encodes one self-contained MP4 clip with animated background + static overlay + audio."""
        frames = max(fps, int(round(duration_sec * fps)))
        zp = cls._build_zoompan_filter(motion, frames, width, height, fps)
        filter_complex = f"[0:v]{zp}[bg];[bg][1:v]overlay=0:0,format=yuv420p[vout]"

        cmd: list[str] = [
            ffmpeg_exe,
            "-y",
            "-i",
            bg_png,
            "-loop",
            "1",
            "-t",
            f"{duration_sec:.2f}",
            "-i",
            overlay_png,
        ]
        if audio_mp3 and os.path.exists(audio_mp3):
            cmd.extend(["-i", audio_mp3, "-filter_complex", f"{filter_complex};[2:a]apad=pad_dur=0.5[aout]"])
        else:
            cmd.extend([
                "-f",
                "lavfi",
                "-i",
                "anullsrc=channel_layout=stereo:sample_rate=44100",
                "-filter_complex",
                f"{filter_complex};[2:a]anull[aout]",
            ])

        cmd.extend([
            "-map",
            "[vout]",
            "-map",
            "[aout]",
            "-t",
            f"{duration_sec:.2f}",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "24",
            "-threads",
            "2",
            "-r",
            str(fps),
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-ar",
            "44100",
            "-ac",
            "2",
            out_clip_mp4,
        ])

        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60, check=False)
        if proc.returncode != 0 or not os.path.exists(out_clip_mp4):
            raise RuntimeError(f"ffmpeg scene encode failed ({proc.returncode}): {proc.stderr[-300:]}")

    @staticmethod
    def concat_scene_clips(ffmpeg_exe: str, clip_paths: list[str], out_mp4: str, work_dir: str) -> None:
        concat_file = os.path.join(work_dir, "concat.txt")
        with open(concat_file, "w", encoding="utf-8") as fh:
            for p in clip_paths:
                escaped = p.replace("\\", "/").replace("'", "'\\''")
                fh.write(f"file '{escaped}'\n")

        cmd = [
            ffmpeg_exe,
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            concat_file,
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            out_mp4,
        ]
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30, check=False)
        if proc.returncode != 0 or not os.path.exists(out_mp4):
            raise RuntimeError(f"ffmpeg concat failed ({proc.returncode}): {proc.stderr[-300:]}")

    async def _prepare_backgrounds(
        self,
        scenes: list[VideoScene],
        work_dir: str,
        existing_image_ref: str | None = None,
        max_ai_scenes: int = 2,
    ) -> list[str]:
        """Loads existing art and generates up to `max_ai_scenes` extra 9:16 frames concurrently."""
        loaded_pool: list[bytes] = []
        if existing_image_ref:
            loaded = await load_image_bytes(existing_image_ref, bot=self.bot)
            if loaded and loaded[0]:
                loaded_pool.append(loaded[0])

        # Generate up to `max_ai_scenes` new vertical arts (scenes 1..N) in parallel for visual variety
        gen_targets = [s for s in scenes[1 : 1 + max_ai_scenes]] if loaded_pool else scenes[:max_ai_scenes]
        if self.settings.image_generation_enabled and not self.settings.image_dry_run and gen_targets:
            gen_results = await asyncio.gather(
                *[self.image_router.generate_with_fallback(prompt=s.image_prompt, aspect_ratio="9:16") for s in gen_targets],
                return_exceptions=True,
            )
            for res in gen_results:
                if isinstance(res, Exception) or not getattr(res, "is_success", False):
                    continue
                ref = getattr(res, "local_path", None) or getattr(res, "image_url", None)
                if ref:
                    loaded = await load_image_bytes(ref, bot=self.bot)
                    if loaded and loaded[0]:
                        loaded_pool.append(loaded[0])

        bg_paths: list[str] = []
        for idx, _scene in enumerate(scenes):
            raw_bytes = loaded_pool[idx % len(loaded_pool)] if loaded_pool else None
            out_bg = os.path.join(work_dir, f"bg_{idx}.png")
            self.render_background_png(raw_bytes, out_bg, target_w=800, target_h=1422, scene_idx=idx)
            bg_paths.append(out_bg)
        return bg_paths

    async def generate_video_for_post(
        self,
        topic: str,
        source_text: str,
        target_story: str | None = None,
        existing_image_ref: str | None = None,
        max_ai_scenes: int = 2,
    ) -> VideoGenerationResult:
        """Full pipeline: Script -> Vertical Arts -> Overlays -> Voiceover -> MP4."""
        if not getattr(self.settings, "video_generation_enabled", True):
            return VideoGenerationResult(is_success=False, error_message="Генерация видео отключена в настройках.")

        try:
            import imageio_ffmpeg  # type: ignore

            ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception as e:
            return VideoGenerationResult(is_success=False, error_message=f"FFmpeg недоступен: {e}")

        width = int(getattr(self.settings, "video_width", 720) or 720)
        height = int(getattr(self.settings, "video_height", 1280) or 1280)
        fps = int(getattr(self.settings, "video_fps", 24) or 24)
        voice = getattr(self.settings, "video_voice", "ru-RU-SvetlanaNeural") or "ru-RU-SvetlanaNeural"

        work_dir = tempfile.mkdtemp(prefix="rc_vid_")
        try:
            script = await self.build_script(topic=topic, source_text=source_text, target_story=target_story)
            scenes = script.scenes
            total_scenes = len(scenes)

            # Prepare vertical images & voiceovers concurrently
            audio_paths = [os.path.join(work_dir, f"voice_{s.index}.mp3") for s in scenes]
            bg_task = self._prepare_backgrounds(
                scenes,
                work_dir=work_dir,
                existing_image_ref=existing_image_ref,
                max_ai_scenes=max_ai_scenes,
            )
            tts_tasks = [
                self._synthesize_scene_voice(s.voiceover, audio_paths[i], voice=voice)
                for i, s in enumerate(scenes)
            ]
            bg_paths, tts_flags = await asyncio.gather(bg_task, asyncio.gather(*tts_tasks))

            has_voiceover = any(bool(f) for f in tts_flags)
            clip_paths: list[str] = []
            total_duration = 0.0

            for i, scene in enumerate(scenes):
                overlay_png = os.path.join(work_dir, f"overlay_{i}.png")
                self.render_overlay_png(
                    out_path=overlay_png,
                    width=width,
                    height=height,
                    story_badge=script.story_badge,
                    caption_text=scene.caption,
                    scene_idx=i,
                    total_scenes=total_scenes,
                )

                active_audio = audio_paths[i] if tts_flags[i] else None
                if active_audio:
                    dur = self._probe_audio_duration(ffmpeg_exe, active_audio) + 0.35
                else:
                    dur = 3.5
                dur = max(2.4, min(9.0, dur))
                total_duration += dur

                clip_mp4 = os.path.join(work_dir, f"clip_{i}.mp4")
                await asyncio.to_thread(
                    self.encode_scene_clip,
                    ffmpeg_exe,
                    bg_paths[i],
                    overlay_png,
                    active_audio,
                    dur,
                    clip_mp4,
                    width,
                    height,
                    fps,
                    scene.motion,
                )
                clip_paths.append(clip_mp4)

            final_mp4 = os.path.join(work_dir, "club_romance_9x16.mp4")
            await asyncio.to_thread(self.concat_scene_clips, ffmpeg_exe, clip_paths, final_mp4, work_dir)
            size_bytes = os.path.getsize(final_mp4)

            return VideoGenerationResult(
                is_success=True,
                video_path=final_mp4,
                duration_seconds=round(total_duration, 1),
                width=width,
                height=height,
                file_size_bytes=size_bytes,
                script=script,
                has_voiceover=has_voiceover,
                work_dir=work_dir,
            )
        except Exception as e:
            logger.exception("Video generation failed: %s", e)
            shutil.rmtree(work_dir, ignore_errors=True)
            return VideoGenerationResult(
                is_success=False,
                error_message=f"Ошибка сборки видео: {str(e)[:250]}",
            )
