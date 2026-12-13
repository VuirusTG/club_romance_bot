"""Text Overlay Engine using Pillow.

Draws elegant, contrast, legible Cyrillic text over visual novel art:
- Automatic gradient scrim / vignette to ensure 100% legibility on light/dark backgrounds
- Category chip / badge (e.g. «ГАЙД • СЕКРЕТ НЕБЕС 2»)
- Main title with dynamic word wrap and font-scaling
- Subtitle or hook
- Subtle bot branding watermark (@rc_walkthrough_bot) in the corner
- Safe margins preventing overlap with character faces
"""

from __future__ import annotations

import logging
import os
import re
from PIL import Image, ImageDraw, ImageFont

logger = logging.getLogger(__name__)

# Preferred Cyrillic system fonts on Windows / Linux
CANDIDATE_FONTS = [
    "C:/Windows/Fonts/segoeuib.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
    "C:/Windows/Fonts/calibrib.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
]

REGULAR_FONTS = [
    "C:/Windows/Fonts/segoeui.ttf",
    "C:/Windows/Fonts/arial.ttf",
    "C:/Windows/Fonts/calibri.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans.ttf",
]


def _get_font(candidates: list[str], size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
    try:
        return ImageFont.load_default(size=size)
    except Exception:
        return ImageFont.load_default()


def wrap_text(text: str, font: ImageFont.FreeTypeFont | ImageFont.ImageFont, max_width: int, draw: ImageDraw.ImageDraw) -> list[str]:
    """Wraps text into lines that fit within max_width pixels."""
    words = text.split()
    lines: list[str] = []
    current_line = []

    for word in words:
        test_line = " ".join(current_line + [word])
        bbox = draw.textbbox((0, 0), test_line, font=font)
        w = bbox[2] - bbox[0]
        if w <= max_width:
            current_line.append(word)
        else:
            if current_line:
                lines.append(" ".join(current_line))
                current_line = [word]
            else:
                lines.append(word)
                current_line = []

    if current_line:
        lines.append(" ".join(current_line))
    return lines


def _clean_overlay_text(text: str) -> str:
    """Strips astral Unicode emojis that render as tofu boxes in DejaVu/Linux fonts."""
    cleaned = re.sub(r"[\U00010000-\U0010ffff\u2600-\u27bf\ufe0f]", "", text or "")
    return " ".join(cleaned.split()).strip()


def overlay_post_typography(
    image_path: str,
    output_path: str | None = None,
    badge: str | None = None,
    headline: str | None = None,
    subtitle: str | None = None,
    watermark: str | None = None,
) -> str:
    """Overlays high-legibility Russian typography on top of generated art.

    Returns the path to the newly saved image.
    """
    if not os.path.exists(image_path):
        raise FileNotFoundError(f"Image file not found: {image_path}")

    img = Image.open(image_path).convert("RGBA")
    width, height = img.size

    # Create transparent overlay for gradients and text
    overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    # 1. Draw subtle bottom dark gradient scrim (last 45% of height)
    scrim_start = int(height * 0.55)
    for y in range(scrim_start, height):
        progress = (y - scrim_start) / (height - scrim_start)
        alpha = int(progress * progress * 215)  # Smooth quadratic alpha up to 215 (~85% opacity)
        draw.line([(0, y), (width, y)], fill=(12, 10, 16, alpha))

    # Optional top gradient for top badge if needed
    top_scrim_height = int(height * 0.15)
    for y in range(top_scrim_height):
        progress = 1.0 - (y / top_scrim_height)
        alpha = int(progress * 130)
        draw.line([(0, y), (width, y)], fill=(10, 8, 14, alpha))

    margin_x = int(width * 0.07)
    max_text_width = width - (2 * margin_x)

    # 2. Render Top Badge / Category Chip
    if badge:
        badge_text = _clean_overlay_text(badge).upper()
        if badge_text:
            badge_font = _get_font(CANDIDATE_FONTS, int(height * 0.024))
            badge_bbox = draw.textbbox((0, 0), badge_text, font=badge_font)
            badge_w = badge_bbox[2] - badge_bbox[0]
            badge_h = badge_bbox[3] - badge_bbox[1]

            chip_pad_x = 18
            chip_pad_y = 8
            chip_x = margin_x
            chip_y = int(height * 0.06)

            # Draw rounded chip container
            draw.rounded_rectangle(
                [chip_x, chip_y, chip_x + badge_w + (2 * chip_pad_x), chip_y + badge_h + (2 * chip_pad_y)],
                radius=12,
                fill=(255, 64, 129, 220),  # Romantic crimson accent
            )
            draw.text(
                (chip_x + chip_pad_x, chip_y + chip_pad_y - 2),
                badge_text,
                font=badge_font,
                fill=(255, 255, 255, 255),
            )

    # 3. Render Bottom Headline and Subtitle
    if headline:
        clean_headline = _clean_overlay_text(headline)
        if clean_headline:
            headline = clean_headline[:1].upper() + clean_headline[1:]
        else:
            headline = ""
    if headline:
        headline_size = int(height * 0.048)  # ~48px on 1000px image
        headline_font = _get_font(CANDIDATE_FONTS, headline_size)

        lines = wrap_text(headline, headline_font, max_text_width, draw)
        if len(lines) > 3:
            # Scale down if too long
            headline_size = int(height * 0.038)
            headline_font = _get_font(CANDIDATE_FONTS, headline_size)
            lines = wrap_text(headline, headline_font, max_text_width, draw)[:3]

        line_height = int(headline_size * 1.25)
        total_text_h = len(lines) * line_height

        subtitle_lines: list[str] = []
        sub_size = int(height * 0.026)
        sub_font = _get_font(REGULAR_FONTS, sub_size)
        if subtitle:
            subtitle_lines = wrap_text(subtitle, sub_font, max_text_width, draw)[:2]
            total_text_h += len(subtitle_lines) * int(sub_size * 1.3) + 15

        start_y = height - total_text_h - int(height * 0.08)

        # Draw Headline lines
        curr_y = start_y
        for line in lines:
            # Soft shadow
            draw.text((margin_x + 2, curr_y + 2), line, font=headline_font, fill=(0, 0, 0, 180))
            draw.text((margin_x, curr_y), line, font=headline_font, fill=(255, 255, 255, 255))
            curr_y += line_height

        # Draw Subtitle lines
        if subtitle_lines:
            curr_y += 12
            for sub_line in subtitle_lines:
                draw.text((margin_x + 1, curr_y + 1), sub_line, font=sub_font, fill=(0, 0, 0, 150))
                draw.text((margin_x, curr_y), sub_line, font=sub_font, fill=(225, 220, 235, 240))
                curr_y += int(sub_size * 1.3)

    # 4. Render Subtle Branding Watermark
    if watermark:
        wm_font = _get_font(REGULAR_FONTS, int(height * 0.018))
        wm_bbox = draw.textbbox((0, 0), watermark, font=wm_font)
        wm_w = wm_bbox[2] - wm_bbox[0]
        wm_x = width - wm_w - int(width * 0.05)
        wm_y = height - int(height * 0.035)
        draw.text((wm_x, wm_y), watermark, font=wm_font, fill=(255, 255, 255, 140))

    # Composite overlay on base image
    final_img = Image.alpha_composite(img, overlay).convert("RGB")

    out_file = output_path or image_path
    final_img.save(out_file, quality=92)
    return out_file
