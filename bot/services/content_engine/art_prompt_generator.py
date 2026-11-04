"""
Art Prompt Generator for Romance Club social media posts.
Constructs breathtaking, high-aesthetic Visual Novel CG cutscene prompts
tailored specifically for Romance Club fan posts across Telegram, VK, and Instagram.

STRICTLY ANTI-SLOP:
- No modern smartphones, couches, or bedrooms in historical/fantasy stories.
- No floating buttons, no health bars, no floating emojis, no fake UI.
- No text, no letters, no watermarks rendered into the image.
- Only cinematic, wallpaper-quality visual novel CG art with canonical characters and settings.
"""

import re
from bot.services.content_engine.story_lore import get_story_lore, is_generic_heroine, CANONICAL_HEROINES


class ArtPromptGenerator:
    """Generates authentic, high-aesthetic Visual Novel CG cutscene prompts for Romance Club posts."""

    FAVORITES_VISUALS: dict[str, str] = {
        # Песнь о Красном Ниле
        "амен": "handsome imposing tall silver-white haired Egyptian epistat commander with piercing red-tinted eyes, sharp jawline, muscular build, wearing white and gold linen robes with heavy gold collar and leather harness",
        "ливий": "charismatic handsome Greek physician with wavy honey-brown hair, warm amber eyes, olive skin, white Greek chiton with gold laurel embroidery",
        "сет": "enigmatic red-haired Egyptian god with smoldering golden eyes, sharp aristocratic features, dark linen robes with crimson accents and obsidian jewelry",
        "рэймсс": "athletic young dark-haired Egyptian scribe with clever dark eyes, linen tunic with turquoise beads",
        "агния": "fierce gorgeous dark-haired Egyptian warrior maiden with athletic build, piercing eyes and bronze armlets",

        # Секрет Небес / СН2 / Реквием
        "люцифер": "strikingly handsome demon prince with jet-black messy hair, intense glowing crimson-amber eyes, muscular physique, majestic large black obsidian demon wings, dark tailored velvet and leather attire",
        "мальбонте": "tall powerful half-angel half-demon with dark hair, intense heterochromia eyes, one black feathered wing and one white feathered wing, brooding regal presence, ornate dark fantasy armor",
        "дино": "noble handsome angel with long silky blonde hair, clear blue eyes, majestic white feathered wings, white and gold celestial robes",
        "мими": "playful gorgeous demoness with long wavy crimson hair, seductive amber eyes, stylish dark gothic fantasy dress with small demon wings",
        "астарот": "rebellious brooding half-breed with tousled dark curls, silver earrings, intense gaze, leather fantasy jacket",
        "голод": "ethereal pale horseman of the apocalypse with long flowing silver-white hair, haunting sorrowful eyes, high-collared dark coat with silver embroidery",
        "воин": "imposing dark-armored warrior with heavy broadsword and stoic gaze",
        "дмитрий": "stoic handsome military commander in fur-collared winter tactical coat with cold grey eyes and short dark hair",
        "каин": "mysterious angelic youth with unruly white hair, feathered wings, and enigmatic smile",

        # Дракула. История Любви
        "влад": "breathtaking dark gothic Romanian prince with wavy raven-black hair, piercing sapphire blue eyes, tailored dark Victorian velvet coat with silver chains, aristocratic elegance",
        "лео": "charming athletic warrior with thick wavy copper-red hair, warm honey eyes, rugged smile, leather and linen historical tunic",
        "аслан": "noble Ottoman era warrior with wavy reddish-brown hair, amber eyes, and richly embroidered royal guard armor",
        "ноэ": "charismatic illusionist demon with slicked dark hair, mischievous violet eyes, theatrical stylish vest with gold pocket watch",
        "мехмед": "commanding Ottoman sultan with dark hair, sharp dark eyes, luxurious embroidered royal kaftan with ermine fur and rubies",

        # Легенда Ивы
        "кадзу": "lean stealthy Japanese shinobi with raven hair tied in high warrior ponytail, observant dark eyes, discreet black ninja robes, katana on his back",
        "масамунэ": "noble stoic ronin samurai with long dark hair, calm honorable gaze, traditional samurai armor and haori, dual katanas",
        "такао": "wise enigmatic Kitsune clan jounin, silver-gray hair, piercing amber eyes, graceful dark silk kimono with cloud motifs",
        "сино-одо": "cheerful playful Youkai maiden with long black hair adorned with red ribbons, porcelain skin and bright kimono",

        # Кали: Зов Тьмы / Кали: Пламя Сансары
        "амрит": "regal aristocratic Indian high priest with silky black hair, piercing hypnotic amber eyes, opulent embroidered crimson silk kurta with heavy gold necklaces",
        "киллиан": "rugged handsome British military officer with short cropped brown hair, hazel eyes, athletic build, colonial military uniform with rolled sleeves",
        "рейтан": "divine avatar with long flowing raven hair, otherworldly glowing eyes, ethereal serene expression, traditional black silk Indian angrakha with silver runes",
        "кристиан": "refined handsome English lord and governor with styled chestnut hair, pale blue eyes, elegant Victorian wool coat with velvet lapels and gold pocket watch",
        "рам": "mysterious young high priest seer with dark hair, deep enigmatic eyes, ornate black and gold Indian robes with sacred rudraksha beads",
        "камал": "commanding powerful Indian warrior with broad shoulders, dark hair and trimmed beard, noble posture, traditional crimson and gold warrior sherwani",
        "доран": "fierce imposing dark-haired Indian executioner warrior, intense wild gaze, muscular build, traditional dark armor with gold trim",

        # Разбитое сердце Астреи
        "кассиэль": "intense athletic detective with tousled dark hair, piercing grey eyes, rugged stubble, black leather jacket over open shirt",
        "давид": "charismatic elegant detective with wavy dark hair, captivating smile, bespoke tailored charcoal suit and silk tie",
        "микаэль": "serene angelic detective leader with neat blonde hair, calm azure eyes, pristine cream coat, gentle commanding presence",
        "рафаэль": "delicate poetic detective with wavy dark hair, melancholic soft brown eyes, artistically loose white linen shirt and dark vest",

        # Я Охочусь на Тебя
        "александр": "witty handsome Swedish aristocrat with styled blonde hair, piercing blue eyes, sarcastic charming smirk, tailored modern designer suit",
        "сэм": "calm reliable Japanese-American detective with dark hair, warm eyes, athletic build in leather jacket",

        # Эдемов сад
        "кастиэль": "rebellious charismatic K-pop idol with styled messy dark hair, silver ear cuffs, smoldering gaze, designer leather stage jacket",
        "сонхва": "gentle handsome K-pop idol with soft dark wavy hair, warm dark eyes, chic oversized pastel knit sweater",
        "дин": "flirtatious stylish idol with dyed blonde hair, sharp playful eyes, luxury streetwear outfit",

        # И поглотит нас морок
        "волот": "tall rugged Slavic warrior with braided dark hair, beard, bear-fur cloak and ancient rune tattoos",
        "озар": "mysterious charismatic Slavic priest/sorcerer with long white hair, piercing blue eyes, white embroidered linen shirt with solar amulets",
    }

    HEROINES_VISUALS: dict[str, str] = {
        "Песнь о Красном Ниле": "breathtaking young Egyptian sorceress Eva with long wavy raven-black hair, striking dark kohl-lined almond eyes, delicate gold lotus hairpins, flowing linen gown with gold waist chain",
        "Секрет Небес": "gorgeous visual novel heroine Vicky Walker with long wavy chestnut hair, captivating expressive hazel eyes, feathered wings, elegant fantasy dress",
        "Секрет Небес 2": "gorgeous visual novel heroine Vicky Walker with long wavy chestnut hair, captivating expressive hazel eyes, feathered wings, elegant fantasy dress",
        "Секрет Небес: Реквием": "stunning mysterious young heroine Lane with pale complexion, long wavy silver-tinted hair, deep melancholy eyes, stylish fur-trimmed winter coat",
        "Легенда Ивы": "exquisite Japanese beauty Mei with long glossy dark hair adorned with floral kanzashi hairpins, porcelain skin, graceful silk kimono",
        "Кали: Зов Тьмы": "radiant Anglo-Indian beauty Amala Khan with cascading dark curls, sharp brown eyes, royal embroidered emerald silk saree with intricate gold embroidery",
        "Кали: Пламя Сансары": "fierce noble Indian heiress Devi with thick dark braid woven with gold thread, proud dark eyes, luxurious embroidered silk lehenga with heritage jewelry",
        "Арканум": "captivating proud beauty Selena with long dark waves, sharp piercing gaze, ornate dark vintage ballgown with lace and gemstones",
        "Дракула. История Любви": "graceful romantic beauty Laia with long soft brown curls, deep emotional eyes, elegant Victorian velvet gown",
        "Пси": "edgy cyberpunk psionic heroine Lou Reed with sleek modern haircut, cool grey eyes, sleek black leather jacket with glowing neon collar",
        "Покоряя Версаль": "elegant French court noblewoman Renee with styled blonde/chestnut updo with pearls, delicate rococo corset gown with rich embroidery and lace",
        "Разбитое сердце Астреи": "intelligent elegant psychologist heroine Audrey with wavy auburn hair, thoughtful green eyes, stylish Victorian trench coat and delicate gold pendant",
        "Эдемов сад": "glamorous fashionable modern Korean heroine Doyeon with silky dark hair, captivating idol stage makeup, chic designer outfit",
        "Бездушная": "gorgeous seductive demoness heroine Vyxaria with long voluminous dark curls, alluring glowing eyes, stylish dark elegant dress",
        "Цветок из Огня Тиамат": "spirited fiery heroine Nikkal with wild red hair, golden eyes, and agile fantasy adventurer tunic with daggers",
        "И поглотит нас морок": "gentle mystical Slavic maiden Lada with long wheat-blonde braid, blue eyes, traditional embroidered white linen dress and floral wreath",
        "Роза пустыни": "radiant Moroccan beauty Yasmin with long dark waves, honey skin, expressive dark eyes, and flowing silk caftan with golden embroidery",
        "Сердце Треспии": "noble benevolent queen Ellaira with golden-brown hair, crown, and royal velvet gown with ermine trim",
    }

    SETTINGS_VISUALS: dict[str, str] = {
        "Песнь о Красном Ниле": "ancient Egyptian temple palace with towering carved lotus columns, flickering golden oil lamps, view of moonlit Nile river and distant pyramids under starry desert night",
        "Секрет Небес": "floating celestial citadel with marble balconies, blooming divine gardens, glowing clouds and dramatic twilight sky with floating feathers",
        "Секрет Небес 2": "shattered floating citadel amidst stormy apocalyptic skies, dark ruins, burning embers and divine twilight",
        "Секрет Небес: Реквием": "mysterious frozen abandoned research base in Siberian snowy mountains under eerie celestial northern lights",
        "Покоряя Версаль": "grand Versailles palace hall with gilded arches, crystal chandeliers, mirrors and tall French windows overlooking twilight gardens",
        "Легенда Ивы": "atmospheric ancient Japanese garden with blooming pink sakura cherry blossoms, stone lanterns, wooden pagoda veranda, gentle night mist",
        "Кали: Зов Тьмы": "majestic historic Indian palace terrace with carved marble arches, marigold flower garlands, glowing brass lanterns, warm star-filled tropical night",
        "Кали: Пламя Сансары": "opulent Victorian-era Indian estate courtyard, royal tents with silk drapes, torchlight, lush banyan trees and dark starry sky",
        "Дракула. История Любви": "gothic castle balcony overlooking Romanian Carpathian mist-covered mountains, full moon, antique stone balustrade, velvet curtains",
        "Пси": "neon-drenched cyberpunk city overlook with holographic billboards, rain-slicked glass, futuristic flying vehicles in distance",
        "И поглотит нас морок": "mystical twilight ancient Slavic forest with white birch trees, gentle glowing moss, wooden carved idol temple in distance",
        "Разбитое сердце Астреи": "antique Victorian occult detective office with high bookshelves, grimoires, candle chandeliers, rain on tall arched windows",
        "Эдемов сад": "chic modern Seoul skyline at night, backstage concert hallway with neon spotlights and reflective surfaces",
        "Бездушная": "glamorous modern nocturnal penthouse balcony overlooking glowing city skyscrapers with red velvet and champagne",
    }

    @classmethod
    def _find_matching_key(cls, lookup_dict: dict[str, str], text: str) -> str | None:
        t_clean = re.sub(r"[^\w\s]", " ", text.lower())
        for k, v in lookup_dict.items():
            k_clean = re.sub(r"[^\w\s]", " ", k.lower())
            if k_clean in t_clean or t_clean in k_clean:
                return v
            # Match by primary words (e.g. "дракула" in "дракула история любви")
            k_words = [w for w in k_clean.split() if len(w) > 3]
            if k_words and all(w in t_clean for w in k_words[:2]):
                return v
        return None

    @classmethod
    def get_heroine_visual(cls, story_title: str) -> str:
        res = cls._find_matching_key(cls.HEROINES_VISUALS, story_title)
        if res:
            return res
        return "breathtaking gorgeous young visual novel heroine with long wavy hair and captivating eyes in elegant fantasy attire"

    @classmethod
    def get_favorite_visual(cls, character_name: str) -> str | None:
        if not character_name:
            return None
        c_low = character_name.lower().strip()
        # 1. Exact match
        if c_low in cls.FAVORITES_VISUALS:
            return cls.FAVORITES_VISUALS[c_low]

        # 2. Match with Russian declensions using word boundaries, longest names first
        for k in sorted(cls.FAVORITES_VISUALS.keys(), key=len, reverse=True):
            pattern = r"(?<![а-яёa-z])" + re.escape(k) + r"(?:а|у|ом|е|ы|и|я|ю|ем|й)?(?![а-яёa-z])"
            if re.search(pattern, c_low, re.IGNORECASE):
                return cls.FAVORITES_VISUALS[k]
        return None

    @classmethod
    def generate_art_prompt(cls, topic: str, target_story: str = "") -> str:
        """Alias for build_art_prompt."""
        return cls.build_art_prompt(topic, target_story)

    @classmethod
    def get_setting_visual(cls, story_title: str) -> str:
        res = cls._find_matching_key(cls.SETTINGS_VISUALS, story_title)
        if res:
            return res
        return "majestic fairytale palace courtyard under dramatic twilight sky with soft cinematic lighting"

    @classmethod
    def build_visual_english_prompt(
        cls,
        story_title: str = "",
        topic: str = "",
        category: str = "",
        character_name: str = "",
        main_point: str = "",
    ) -> str:
        """
        Creates a pristine, high-aesthetic English prompt for diffusion models (FLUX.1 / SDXL / Midjourney).
        Generates a romantic or dramatic visual novel CG cutscene without any AI slop.
        """
        st_clean = story_title.strip() if story_title else ""
        full_context = f"{story_title} {topic} {category} {main_point}".lower()

        # Detect story title from topic/context if not provided directly
        lore = None
        if not st_clean:
            for s_name in cls.SETTINGS_VISUALS.keys():
                if s_name.lower() in full_context:
                    st_clean = s_name
                    break
        if st_clean:
            lore = get_story_lore(st_clean)

        # Detect character name if omitted
        if not character_name and lore and lore.key_favorites:
            for fav in lore.key_favorites:
                if fav.lower() in full_context:
                    character_name = fav
                    break

        heroine = cls.get_heroine_visual(st_clean)
        fav_desc = cls.get_favorite_visual(character_name) if character_name else None
        setting = cls.get_setting_visual(st_clean)

        # 1. Subject & Composition
        if fav_desc:
            scene_action = (
                f"intimate romantic visual novel CG cutscene, passionate eye contact and tender proximity, "
                f"{fav_desc} standing close to {heroine}, tender emotional tension, dramatic romantic atmosphere"
            )
        elif any(w in full_context for w in ["дилемм", "развилк", "выбор", "тайна", "секрет"]):
            scene_action = (
                f"dramatic visual novel story CG cutscene, {heroine} facing a pivotal moment, "
                f"expressive emotional gaze, dramatic dynamic wind blowing through hair and clothes, intense cinematic tension"
            )
        else:
            scene_action = (
                f"breathtaking visual novel key visual CG cutscene, {heroine} in center composition, "
                f"captivating graceful posture, delicate cinematic lighting, pure story immersion"
            )

        # 2. Complete prompt formulation with strict negative aesthetic constraints
        prompt_en = (
            f"vertical 4:5 visual novel romantic CG cutscene, Romance Club aesthetic, official key visual art style, "
            f"{scene_action}, {setting} in background, "
            f"volumetric cinematic lighting, soft glowing atmospheric particles, rich harmonious color palette, "
            f"semi-realistic 2.5D anime digital painting, painterly masterpiece, highly detailed faces and eyes, ArtStation trending, 8k resolution, "
            f"clean composition, no text, no watermark, no captions, no subtitles, no floating UI buttons, no game interface, no smartphone"
        )
        return prompt_en

    @classmethod
    def build_art_prompt(
        cls,
        story_title: str = "",
        topic: str = "",
        category: str = "",
        character_name: str = "",
        main_point: str = "",
    ) -> str:
        """
        Builds a rich, cinematic Russian concept description for admin preview in Telegram,
        accompanied by the clean visual novel CG parameters.
        """
        st_clean = story_title.strip() if story_title else ""
        full_context = f"{story_title} {topic} {category} {main_point}".lower()

        # Detect story title from topic/context if not provided directly
        lore = None
        if not st_clean:
            for s_name in cls.SETTINGS_VISUALS.keys():
                if s_name.lower() in full_context:
                    st_clean = s_name
                    break
        if st_clean:
            lore = get_story_lore(st_clean)

        if not character_name and lore and lore.key_favorites:
            for fav in lore.key_favorites:
                if fav.lower() in full_context:
                    character_name = fav
                    break

        canonical_h = CANONICAL_HEROINES.get(st_clean, "героиня")
        story_label = f" «{st_clean}»" if st_clean else ""

        if character_name:
            scene_desc = (
                f"Романтическая CG-катсцена по новелле{story_label}: чувственная сцена между героиней ({canonical_h}) "
                f"и фаворитом {character_name}. Взаимный зрительный контакт, романтическое напряжение, "
                f"аутентичные наряды эпохи и атмосферный сеттинг истории в сумерках."
            )
        elif any(w in full_context for w in ["дилемм", "развилк", "выбор", "тайн"]):
            scene_desc = (
                f"Драматическая сюжетная CG-катсцена по новелле{story_label}: героиня {canonical_h} "
                f"в кульминационный момент развилки. Экспрессивный взгляд, развевающиеся одежды, "
                f"кинематографическое освещение и детализированный исторический/фэнтезийный антураж."
            )
        else:
            scene_desc = (
                f"Атмосферная визуальная CG-иллюстрация по новелле{story_label}: выразительный портрет героини {canonical_h} "
                f"в роскошном наряде на фоне ключевой локации истории при вечернем кинематографичном свете."
            )

        style_part = "Стиль: официальный 2.5D visual novel CG digital art, романтическая эстетика «Клуба Романтики», чистая композиция без текста и элементов интерфейса. --ar 4:5"
        return f"{scene_desc} {style_part}"


CANONICAL_FAVORITES: dict[str, str] = ArtPromptGenerator.FAVORITES_VISUALS

