"""AI Art Director Module.

Transforms post texts, topics, themes, and emotional tones into a professional,
cinematic Visual Concept and exact prompt for Imagen 3 / FLUX / Kandinsky.

Never outputs generic AI-slop (no smartphones, no floating buttons, no random castles).
Grounds every visual in canonical Romance Club characters, exact settings, emotions, and conflicts.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from bot.services.content_engine.art_prompt_generator import CANONICAL_FAVORITES
from bot.services.content_engine.story_lore import CANONICAL_HEROINES, STORY_LORE_DATABASE as LORE_DATABASE


@dataclass
class VisualConcept:
    topic: str
    target_story: str | None
    visual_concept: str
    main_subject: str
    character_description: str
    emotion: str
    action: str
    environment: str
    composition: str
    lighting: str
    color_palette: str
    art_style: str
    story_connection: str
    headline: str | None
    badge: str | None
    aspect_ratio: str = "4:5"
    negative_constraints: str = (
        "no text, no watermark, no logo, no smartphones, no modern UI buttons, "
        "no distorted hands, no extra limbs, no bad anatomy, no low resolution, no blurry"
    )
    final_prompt: str = ""
    quality_checklist: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "topic": self.topic,
            "target_story": self.target_story,
            "visual_concept": self.visual_concept,
            "main_subject": self.main_subject,
            "character_description": self.character_description,
            "emotion": self.emotion,
            "action": self.action,
            "environment": self.environment,
            "composition": self.composition,
            "lighting": self.lighting,
            "color_palette": self.color_palette,
            "art_style": self.art_style,
            "story_connection": self.story_connection,
            "headline": self.headline,
            "badge": self.badge,
            "aspect_ratio": self.aspect_ratio,
            "negative_constraints": self.negative_constraints,
            "final_prompt": self.final_prompt,
            "quality_checklist": self.quality_checklist,
        }


class ArtDirector:
    """Intelligent Art Director for Romance Club SMM content."""

    @classmethod
    def detect_story_and_characters(cls, topic: str, text: str) -> tuple[str | None, str | None, str | None]:
        """Identifies story title, favorite, and heroine from topic and text."""
        combined = f"{topic} {text}".lower()

        # 1. Match Story
        matched_story = None
        for story_title, lore in LORE_DATABASE.items():
            if story_title.lower() in combined:
                matched_story = story_title
                break

        # 2. Match Favorite Character
        matched_fav = None
        for fav_name in sorted(CANONICAL_FAVORITES.keys(), key=len, reverse=True):
            # Regex boundary match
            pattern = rf"(?<![а-яёa-z]){fav_name.lower()}(?:а|у|ом|е|я|ю|ем)?(?![а-яёa-z])"
            if re.search(pattern, combined):
                matched_fav = fav_name
                break

        # 3. Match Heroine Character
        matched_heroine = None
        for h_name in sorted(CANONICAL_HEROINES.keys(), key=len, reverse=True):
            pattern = rf"(?<![а-яёa-z]){h_name.lower()}(?:ы|е|у|ой|а|и|ю)?(?![а-яёa-z])"
            if re.search(pattern, combined):
                matched_heroine = h_name
                break

        # If story is matched but heroine is not, default to story's canonical heroine
        if matched_story and not matched_heroine:
            lore = LORE_DATABASE.get(matched_story)
            if lore and lore.heroine in CANONICAL_HEROINES:
                matched_heroine = lore.heroine

        return matched_story, matched_fav, matched_heroine

    @classmethod
    def determine_content_type(cls, topic: str, text: str) -> str:
        """Determines content category: diamonds, romance, update, guide, plot."""
        t = f"{topic} {text}".lower()
        if any(w in t for w in ["алмаз", "лихорадк", "экономи", "трат", "дорого", "гардероб"]):
            return "diamonds"
        if any(w in t for w in ["ветк", "роман", "любов", "поцелу", "фаворит", "интим"]):
            return "romance"
        if any(w in t for w in ["обновлен", "расписан", "выход", "новые сери", "верси"]):
            return "update"
        if any(w in t for w in ["выбор", "стат", "путь", "развилк", "последств"]):
            return "guide"
        return "story"

    @classmethod
    def create_concept(
        cls,
        topic: str,
        text: str,
        target_story: str | None = None,
        target_platform: str = "telegram",
    ) -> VisualConcept:
        """Generates a complete Art Director visual concept tailored to the specific post."""
        detected_story, fav_name, heroine_name = cls.detect_story_and_characters(topic, text)
        story = target_story or detected_story or "Секрет Небес"
        content_type = cls.determine_content_type(topic, text)

        lore = LORE_DATABASE.get(story)
        setting_desc = lore.setting if lore else "mystical gothic visual novel fantasy realm"
        fav_desc = CANONICAL_FAVORITES.get(fav_name, "") if fav_name else ""
        heroine_desc = CANONICAL_HEROINES.get(heroine_name, "") if heroine_name else ""

        # Construct specific scene concept based on content_type
        if content_type == "diamonds":
            badge = f"💎 АЛМАЗЫ • {story.upper()}"
            headline = "Секреты выбора и экономии"
            visual_concept = (
                f"Tense, dramatic choice scene in {story}. The protagonist contemplates an expensive, game-changing decision. "
                "Crystalline glowing ethereal light illuminates a split path with mystical blue and purple gemstone aura."
            )
            main_subject = heroine_desc or "elegant visual novel heroine"
            action = "holding a glowing mystical crystal amulet while weighing her fate"
            emotion = "deep concentration, hesitation, determination"
            environment = f"an ornate chamber inside {setting_desc}, velvet drapery, antique mirror, shimmering particles"
            composition = "Medium close-up shot, character off-center, dramatic cinematic rim lighting"
            lighting = "Dim moody atmospheric lighting with vibrant cyan-blue and violet gemstone bioluminescence"
            color_palette = "Deep sapphire blue, dark velvet violet, silver and soft crystal cyan"
            art_style = "High-end semi-realistic 2.5D visual novel CG cutscene, painted digital art"
            story_connection = f"Reflects the critical diamond decision in {story}"

        elif content_type == "romance" and fav_name:
            fav_display = fav_name[:1].upper() + fav_name[1:]
            badge = f"❤️ РОМАНТИКА • {story.upper()}"
            headline = f"Ветка с {fav_display}"
            visual_concept = (
                f"Romantic and emotionally charged encounter between {fav_name} and the heroine in {story}. "
                "Intense gaze, palpable romantic tension in a private setting."
            )
            main_subject = f"{fav_name} ({fav_desc}) and the heroine ({heroine_desc})"
            action = f"{fav_name} gently holding the heroine's hand, intense romantic eye contact"
            emotion = "tender passion, unspoken longing, subtle romantic warmth"
            environment = f"a quiet, secluded balcony overlooking {setting_desc}, warm evening breeze"
            composition = "Over-the-shoulder medium shot, intimate cinematic framing, soft bokeh depth of field"
            lighting = "Golden hour warm sunset backlighting with soft glowing ambient fill"
            color_palette = "Warm amber gold, twilight crimson, deep navy shadows"
            art_style = "Premium official Romance Club CG art style, detailed painterly rendering"
            story_connection = f"Illustrates the romantic bond with {fav_name}"

        elif content_type == "update":
            badge = f"🆕 ОБНОВЛЕНИЕ • {story.upper()}"
            headline = "Новые серии и ключевые развилки"
            visual_concept = (
                f"Epic grand visual novel key art representing the climax of {story}. "
                "Majestic scenery revealing new uncharted territory."
            )
            main_subject = heroine_desc or f"key characters of {story}"
            action = "standing resolutely against a breathtaking panoramic vista"
            emotion = "anticipation, awe, courageous readiness for new chapters"
            environment = f"grand majestic view of {setting_desc}, dramatic clouds and glowing celestial skies"
            composition = "Wide cinematic shot, heroic center framing, epic vanishing perspective"
            lighting = "Dramatic dawn rays piercing through storm clouds, volumetric god rays"
            color_palette = "Radiant gold, deep indigo, royal amethyst"
            art_style = "Visual novel promotional key art illustration, highly detailed matte painting"
            story_connection = f"Celebrates the release of new chapters in {story}"

        elif content_type == "guide":
            badge = f"📖 ГАЙД • {story.upper()}"
            headline = "Разбор ключевого выбора"
            visual_concept = (
                f"A pivotal turning point in {story}. The protagonist faces two distinct destinies."
            )
            main_subject = heroine_desc or "visual novel protagonist"
            action = "pausing before dual ancient paths illuminated by contrasting elemental lights"
            emotion = "serious resolve, calculating tactical mind"
            environment = f"ancient crossroads temple in {setting_desc}, carved statues representing destiny"
            composition = "Rule of thirds, strong vertical framing, high depth of field"
            lighting = "Dual contrasting lighting (warm flame on the left, cool moonbeam on the right)"
            color_palette = "Crimson amber against midnight cobalt"
            art_style = "Masterpiece digital illustration, visual novel cinematic CG"
            story_connection = "Highlights the consequences of pivotal walkthrough choices"

        else:
            badge = f"✨ {story.upper()}"
            raw_topic = " ".join((topic or "").split())
            if raw_topic and raw_topic.lower() != story.lower():
                clean_hl = raw_topic[:1].upper() + raw_topic[1:]
                if len(clean_hl) > 78:
                    clean_hl = clean_hl[:78].rsplit(" ", 1)[0].rstrip(",;:- ")
                    # Strip dangling prepositions if trimmed
                    trailing_preps = {"в", "на", "по", "с", "к", "о", "и", "от", "до", "из", "для", "про"}
                    parts = clean_hl.split()
                    while len(parts) > 2 and parts[-1].lower() in trailing_preps:
                        parts.pop()
                    clean_hl = " ".join(parts)
                headline = clean_hl or "Секреты истории"
            else:
                headline = "Разбор сюжета и выборов"
            visual_concept = f"Atmospheric story scene set in {story} ({setting_desc})."
            main_subject = (f"{fav_name} and " if fav_name else "") + (heroine_desc or "protagonist")
            action = "interacting within the story's signature atmosphere"
            emotion = "compelling storytelling expression, immersive drama"
            environment = setting_desc
            composition = "Cinematic 4:5 vertical portrait composition"
            lighting = "Volumetric cinematic mood lighting"
            color_palette = "Rich saturated atmospheric palette"
            art_style = "Visual novel digital masterpiece, 2.5D illustration"
            story_connection = f"General lore and world of {story}"

        # Build English final prompt for AI diffusion models (FLUX / Imagen 3)
        final_prompt_parts = [
            f"Masterpiece 2.5D visual novel cinematic CG cutscene in 4:5 vertical portrait aspect ratio.",
            f"Scene: {visual_concept}.",
            f"Characters: {main_subject}, {action}.",
            f"Expression: {emotion}.",
            f"Environment: {environment}.",
            f"Composition: {composition}.",
            f"Lighting: {lighting}.",
            f"Palette: {color_palette}.",
            f"Style: {art_style}, detailed facial features, clean digital painting, expressive eyes, intricate clothing textures.",
            "Strict rules: no text, no watermark, no logo, no smartphone, no modern UI buttons, no distorted anatomy.",
        ]
        final_prompt = " ".join(final_prompt_parts)

        checklist = [
            f"Matches story setting: {story}",
            f"Features canonical appearance: {fav_name or heroine_name or 'heroine'}",
            "Zero AI-slop (no modern phones or buttons in fantasy/ancient settings)",
            "Strong emotional expression and clear subject focus",
            "Aspect ratio 4:5 optimized for mobile social feeds",
        ]

        return VisualConcept(
            topic=topic,
            target_story=story,
            visual_concept=visual_concept,
            main_subject=main_subject,
            character_description=f"{fav_desc} | {heroine_desc}".strip(" |"),
            emotion=emotion,
            action=action,
            environment=environment,
            composition=composition,
            lighting=lighting,
            color_palette=color_palette,
            art_style=art_style,
            story_connection=story_connection,
            headline=headline,
            badge=badge,
            aspect_ratio="4:5",
            final_prompt=final_prompt,
            quality_checklist=checklist,
        )
