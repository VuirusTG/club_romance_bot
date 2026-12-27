from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    bot_token: str = ""
    admin_ids: str = ""
    database_url: str = "sqlite+aiosqlite:///./club_romance.db"
    log_level: str = "INFO"
    port: int = 10000
    enable_web: bool = True

    # Social Media Content Engine
    telegram_channel_id: str | None = None
    vk_group_id: str | None = None
    vk_access_token: str | None = None
    vk_webhook_url: str | None = None
    vk_attach_photo: bool = False
    vk_service_token: str | None = None
    trend_telegram_channels: str = "official_romanceclub,rc_official,tgpkr,sueta_rc,lediclubromance"
    trend_vk_domains: str = "romanceclubofficial,podslushanoklubromantiki"
    meta_access_token: str | None = None
    instagram_business_account_id: str | None = None
    threads_user_id: str | None = None
    threads_access_token: str | None = None
    zernio_api_key: str | None = None
    zernio_instagram_account_id: str | None = None
    zernio_threads_account_id: str | None = None
    social_webhook_url: str | None = None
    social_webhook_secret: str | None = None
    openai_api_key: str | None = None
    openai_base_url: str | None = None
    openai_model: str = "gpt-4o-mini"
    kandinsky_api_key: str | None = None
    kandinsky_secret_key: str | None = None

    # Image Generation Provider Configuration
    image_provider: str = "auto"  # "auto", "cloudflare", "gemini", "kandinsky", "pollinations"
    image_model: str = "imagen-3.0-generate-002"
    image_api_key: str | None = None
    image_generation_enabled: bool = True
    pollinations_enabled: bool = True
    image_dry_run: bool = False
    image_max_retries: int = 2
    image_request_timeout: int = 120
    image_max_cost_per_image_usd: float = 0.06
    monthly_image_budget_usd: float = 10.0

    # Gemini API
    gemini_api_key: str | None = None

    # Text / Image Overlay Settings
    image_text_mode: str = "OVERLAY_TEXT_MODE"  # "OVERLAY_TEXT_MODE" or "AI_TEXT_MODE"
    image_watermark: str | None = None

    # Video Generation (TikTok / Reels / Shorts 9:16)
    video_generation_enabled: bool = True
    video_voice: str = "ru-RU-SvetlanaNeural"
    video_width: int = 720
    video_height: int = 1280
    video_fps: int = 24

    # Cloudflare Workers AI
    cloudflare_api_token: str | None = None
    cloudflare_account_id: str | None = None
    cloudflare_text_model: str = "@cf/meta/llama-3.3-70b-instruct-fp8-fast"
    cloudflare_image_model: str = "@cf/black-forest-labs/flux-1-schnell"
    social_publish_dry_run: bool = True

    # Auto-Sync & Official News Monitor
    auto_sync_enabled: bool = True
    guides_sync_interval_minutes: int = 360
    news_check_interval_minutes: int = 30
    notify_subscribers_on_guide_update: bool = True
    notify_users_on_official_news: bool = True
    notify_admins_on_sync_changes: bool = True

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    @property
    def admin_id_set(self) -> set[int]:
        values: set[int] = set()
        for raw_id in self.admin_ids.split(","):
            raw_id = raw_id.strip()
            if raw_id:
                values.add(int(raw_id))
        return values


@lru_cache
def get_settings() -> Settings:
    return Settings()
