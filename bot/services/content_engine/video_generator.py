"""Vertical 9:16 Video Generator for TikTok, Instagram Reels, YouTube Shorts, and VK Clips.

Memory-safe pipeline engineered for Render Free (512 MB RAM):
1. Build a 4-scene vertical script (Hook -> Beat 1 -> Beat 2 -> CTA) via LLM or deterministic fallback.
2. Prepare 4 distinct cropped/mood-graded 9:16 PNG frames by reusing existing post art (or generating
   at most 1 base image when the post has no art) and drawing crisp Cyrillic PIL typography directly
   onto each single-input frame (eliminating 2-stream overlay buffers in ffmpeg).
3. Synthesize natural Russian voiceover per scene via free `edge-tts` (with silent fallback if offline).
4. Encode each scene separately with `imageio-ffmpeg` single-input `zoompan` + `-threads 1`
   + low-lookahead x264 (~38 MB peak RSS) and concatenate via `-c copy`.
"""

from __future__ import annotations

import asyncio
import gc
import html as html_lib
import io
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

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

_MOTION_STYLES = ("zoom_in", "zoom_out", "zoom_in", "zoom_out")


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
    width: int = 540
    height: int = 960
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
                motion="zoom_out",
            ),
            VideoScene(
                index=2,
                caption=_short_caption(beat_2, max_words=11, max_chars=74),
                voiceover=beat_2[:220],
                image_prompt=mood_prompts[2],
                motion="zoom_in",
            ),
            VideoScene(
                index=3,
                caption="А что выберешь ты? Пиши в комментах!",
                voiceover=cta_voice,
                image_prompt=mood_prompts[3],
                motion="zoom_out",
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
                    model = "@cf/meta/llama-3.1-8b-instruct"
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
                            "max_tokens": 900,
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
        target_w: int = 540,
        target_h: int = 960,
        scene_idx: int = 0,
    ) -> str:
        """Center-crops image bytes with subtle per-scene framing & mood darkening."""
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
            # Apply slight framing variation per scene so reused post art looks dynamic
            zoom_factor = (1.0, 1.12, 1.06, 1.15)[scene_idx % 4]
            scale = max(target_w / max(1, src_w), target_h / max(1, src_h)) * zoom_factor
            new_w = int(round(src_w * scale))
            new_h = int(round(src_h * scale))
            img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
            max_left = max(0, new_w - target_w)
            max_top = max(0, new_h - target_h)
            x_ratios = (0.5, 0.35, 0.65, 0.5)
            y_ratios = (0.35, 0.18, 0.45, 0.30)
            left = int(round(max_left * x_ratios[scene_idx % 4]))
            top = int(round(max_top * y_ratios[scene_idx % 4]))
            img = img.crop((left, top, left + target_w, top + target_h))

        brightness = (0.90, 0.85, 0.82, 0.86)[scene_idx % 4]
        img = ImageEnhance.Brightness(img).enhance(brightness)
        img.save(out_path, format="PNG")
        img.close()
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
        """Renders crisp transparent overlay PNG (kept compatible for unit tests & compositing)."""
        canvas = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        VideoContentGenerator._draw_hud_onto_rgba(
            canvas,
            story_badge=story_badge,
            caption_text=caption_text,
            scene_idx=scene_idx,
            total_scenes=total_scenes,
        )
        canvas.save(out_path, format="PNG")
        canvas.close()
        return out_path

    @staticmethod
    def _draw_hud_onto_rgba(
        canvas: Image.Image,
        story_badge: str,
        caption_text: str,
        scene_idx: int,
        total_scenes: int,
    ) -> None:
        width, height = canvas.size
        draw = ImageDraw.Draw(canvas, "RGBA")

        # Keep inside safe 8%-92% vertical/horizontal zone so subtle 6% zoom never clips text
        margin_x = int(width * 0.075)
        gap = 7
        total = max(1, total_scenes)
        bar_w = (width - 2 * margin_x - gap * (total - 1)) // total
        bar_y = int(height * 0.055)
        for i in range(total):
            bx = margin_x + i * (bar_w + gap)
            fill = (255, 255, 255, 235) if i <= scene_idx else (255, 255, 255, 85)
            draw.rounded_rectangle([bx, bar_y, bx + bar_w, bar_y + 5], radius=3, fill=fill)

        badge_clean = (_clean_overlay_text(story_badge) or "КЛУБ РОМАНТИКИ").upper()
        badge_font = _get_font(CANDIDATE_FONTS, max(14, int(width * 0.030)))
        b_bbox = draw.textbbox((0, 0), badge_clean, font=badge_font)
        bw = b_bbox[2] - b_bbox[0]
        bh = b_bbox[3] - b_bbox[1]
        pad_x, pad_y = 16, 8
        pill_x = margin_x
        pill_y = bar_y + 18
        draw.rounded_rectangle(
            [pill_x, pill_y, min(width - margin_x, pill_x + bw + pad_x * 2), pill_y + bh + pad_y * 2],
            radius=16,
            fill=(218, 48, 118, 225),
        )
        draw.text((pill_x + pad_x, pill_y + pad_y - 2), badge_clean, font=badge_font, fill=(255, 255, 255, 255))

        clean_cap = _clean_overlay_text(caption_text) or "Клуб Романтики"
        card_pad_x = 20
        card_pad_y = 16
        text_max_w = width - 2 * margin_x - 2 * card_pad_x

        font_size = max(20, int(width * 0.048))
        wrapped: list[str] = []
        cap_font = _get_font(CANDIDATE_FONTS, font_size)
        while font_size >= 16:
            cap_font = _get_font(CANDIDATE_FONTS, font_size)
            wrapped = wrap_text(clean_cap, cap_font, text_max_w, draw)
            if len(wrapped) <= 4:
                break
            font_size -= 2
        wrapped = wrapped[:4]

        line_h = int(font_size * 1.28)
        block_h = len(wrapped) * line_h
        card_h = block_h + 2 * card_pad_y
        card_bottom = int(height * 0.87)
        card_top = max(int(height * 0.56), card_bottom - card_h)

        draw.rounded_rectangle(
            [margin_x, card_top, width - margin_x, card_top + card_h],
            radius=18,
            fill=(14, 11, 26, 210),
            outline=(235, 92, 152, 185),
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

        wm_font = _get_font(REGULAR_FONTS, max(12, int(width * 0.025)))
        wm_text = "@rc_walkthrough_bot"
        wb = draw.textbbox((0, 0), wm_text, font=wm_font)
        draw.text(
            ((width - (wb[2] - wb[0])) // 2, int(height * 0.90)),
            wm_text,
            font=wm_font,
            fill=(255, 255, 255, 170),
        )

    @classmethod
    def render_composed_scene_png(
        cls,
        raw_bytes: bytes | None,
        out_path: str,
        width: int,
        height: int,
        story_badge: str,
        caption_text: str,
        scene_idx: int,
        total_scenes: int,
    ) -> str:
        """Composites background + HUD into a single RGB PNG for ultra-low-RAM single-input ffmpeg."""
        tmp_bg = out_path + ".bg.png"
        cls.render_background_png(raw_bytes, tmp_bg, target_w=width, target_h=height, scene_idx=scene_idx)
        try:
            with Image.open(tmp_bg) as bg_img:
                canvas = bg_img.convert("RGBA")
        finally:
            if os.path.exists(tmp_bg):
                os.remove(tmp_bg)

        cls._draw_hud_onto_rgba(
            canvas,
            story_badge=story_badge,
            caption_text=caption_text,
            scene_idx=scene_idx,
            total_scenes=total_scenes,
        )
        canvas.convert("RGB").save(out_path, format="PNG")
        canvas.close()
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
        # Subtle 1.00 <-> 1.06 centered zoom keeps 8%-92% HUD safe while delivering smooth motion
        if motion == "zoom_out":
            z_expr = f"max(1.06-0.06*(on/{max(1, frames)}),1.0)"
        else:
            z_expr = f"min(1.0+0.06*(on/{max(1, frames)}),1.06)"
        return (
            f"zoompan=z='{z_expr}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
            f":d={frames}:s={out_w}x{out_h}:fps={fps},format=yuv420p"
        )

    @classmethod
    def encode_scene_clip(
        cls,
        ffmpeg_exe: str,
        composed_png: str,
        audio_mp3: str | None,
        duration_sec: float,
        out_clip_mp4: str,
        width: int = 540,
        height: int = 960,
        fps: int = 15,
        motion: str = "zoom_in",
    ) -> None:
        """Encodes one low-RAM MP4 clip (~38 MB peak RSS) using single-input zoompan + threads=1."""
        frames = max(fps, int(round(duration_sec * fps)))
        vf = cls._build_zoompan_filter(motion, frames, width, height, fps)

        cmd: list[str] = [ffmpeg_exe, "-y", "-i", composed_png]
        if audio_mp3 and os.path.exists(audio_mp3):
            cmd.extend(["-i", audio_mp3, "-filter_complex", f"[0:v]{vf}[vout];[1:a]apad=pad_dur=0.5[aout]"])
        else:
            cmd.extend([
                "-f",
                "lavfi",
                "-i",
                "anullsrc=channel_layout=stereo:sample_rate=44100",
                "-filter_complex",
                f"[0:v]{vf}[vout];[1:a]anull[aout]",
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
            "25",
            "-x264-params",
            "rc-lookahead=2:ref=1:bframes=0",
            "-threads",
            "1",
            "-r",
            str(fps),
            "-c:a",
            "aac",
            "-b:a",
            "96k",
            "-ar",
            "44100",
            "-ac",
            "2",
            out_clip_mp4,
        ])

        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=45, check=False)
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

    async def _prepare_base_image(
        self,
        scenes: list[VideoScene],
        existing_image_ref: str | None = None,
        max_ai_scenes: int | None = None,
    ) -> bytes | None:
        """Loads existing post art first; generates at most 1 image only when none is attached."""
        if existing_image_ref:
            loaded = await load_image_bytes(existing_image_ref, bot=self.bot)
            if loaded and loaded[0]:
                return loaded[0]

        gen_count = 1 if max_ai_scenes is None else max(0, min(1, max_ai_scenes))
        if gen_count and self.settings.image_generation_enabled and not self.settings.image_dry_run and scenes:
            try:
                res = await asyncio.wait_for(
                    self.image_router.generate_with_fallback(prompt=scenes[0].image_prompt, aspect_ratio="9:16"),
                    timeout=30,
                )
                if getattr(res, "is_success", False):
                    ref = getattr(res, "local_path", None) or getattr(res, "image_url", None)
                    if ref:
                        loaded = await load_image_bytes(ref, bot=self.bot)
                        if loaded and loaded[0]:
                            return loaded[0]
            except Exception as e:
                logger.warning("Video fallback image generation skipped: %s", e)
        return None

    async def generate_video_for_post(
        self,
        topic: str,
        source_text: str,
        target_story: str | None = None,
        existing_image_ref: str | None = None,
        max_ai_scenes: int | None = None,
        progress_cb: Callable[[str], Awaitable[None]] | None = None,
    ) -> VideoGenerationResult:
        """Full memory-safe pipeline: Script -> Frame cards -> Voiceover -> MP4."""
        if not getattr(self.settings, "video_generation_enabled", True):
            return VideoGenerationResult(is_success=False, error_message="Генерация видео отключена в настройках.")

        try:
            import imageio_ffmpeg  # type: ignore

            ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception as e:
            return VideoGenerationResult(is_success=False, error_message=f"FFmpeg недоступен: {e}")

        width = int(getattr(self.settings, "video_width", 540) or 540)
        height = int(getattr(self.settings, "video_height", 960) or 960)
        fps = int(getattr(self.settings, "video_fps", 15) or 15)
        voice = getattr(self.settings, "video_voice", "ru-RU-SvetlanaNeural") or "ru-RU-SvetlanaNeural"

        work_dir = tempfile.mkdtemp(prefix="rc_vid_")
        try:
            if progress_cb:
                await progress_cb("📝 [1/4] Пишу сценарий ролика...")
            script = await self.build_script(topic=topic, source_text=source_text, target_story=target_story)
            scenes = script.scenes
            total_scenes = len(scenes)

            if progress_cb:
                await progress_cb("🖼 [2/4] Подготавливаю кадры 9:16...")
            base_bytes = await self._prepare_base_image(
                scenes,
                existing_image_ref=existing_image_ref,
                max_ai_scenes=max_ai_scenes,
            )

            frame_paths: list[str] = []
            for i, scene in enumerate(scenes):
                frame_png = os.path.join(work_dir, f"frame_{i}.png")
                self.render_composed_scene_png(
                    raw_bytes=base_bytes,
                    out_path=frame_png,
                    width=width,
                    height=height,
                    story_badge=script.story_badge,
                    caption_text=scene.caption,
                    scene_idx=i,
                    total_scenes=total_scenes,
                )
                frame_paths.append(frame_png)
            del base_bytes
            gc.collect()

            if progress_cb:
                await progress_cb("🎙 [3/4] Озвучиваю сцены...")
            audio_paths = [os.path.join(work_dir, f"voice_{s.index}.mp3") for s in scenes]
            tts_flags = await asyncio.gather(
                *[self._synthesize_scene_voice(s.voiceover, audio_paths[i], voice=voice) for i, s in enumerate(scenes)]
            )
            has_voiceover = any(bool(f) for f in tts_flags)

            if progress_cb:
                await progress_cb("🎬 [4/4] Собираю MP4...")
            clip_paths: list[str] = []
            total_duration = 0.0

            for i, scene in enumerate(scenes):
                active_audio = audio_paths[i] if tts_flags[i] else None
                dur = (self._probe_audio_duration(ffmpeg_exe, active_audio) + 0.35) if active_audio else 3.5
                dur = max(2.4, min(9.0, dur))
                total_duration += dur

                clip_mp4 = os.path.join(work_dir, f"clip_{i}.mp4")
                await asyncio.to_thread(
                    self.encode_scene_clip,
                    ffmpeg_exe,
                    frame_paths[i],
                    active_audio,
                    dur,
                    clip_mp4,
                    width,
                    height,
                    fps,
                    scene.motion,
                )
                clip_paths.append(clip_mp4)
                gc.collect()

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
