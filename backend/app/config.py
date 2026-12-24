from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def parse_search_domains(raw: str) -> list[str]:
    """Разобрать comma-separated whitelist доменов (пусто = весь интернет)."""
    return [d.strip().lower() for d in (raw or "").split(",") if d.strip()]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    ai_api_key: str = ""
    ai_folder_id: str = ""
    ai_base_url: str = "https://ai.api.cloud.yandex.net"
    ai_model: str = "yandexgpt-5.1"
    ai_search_model: str = "aliceai-llm"
    ai_realtime_model: str = "speech-realtime-max-tts-live/latest"
    ai_voice: str = "sofia"
    voice_sample_rate: int = 16000

    # Веб-поиск (единый whitelist для текста и голоса)
    search_enabled: bool = True
    search_domains: str = "cikrf.ru,gosuslugi.ru,izbirkom.ru,consultant.ru,garant.ru"
    search_context_size: str = "low"
    search_region: str = "213"

    session_secret: str = "change-me"
    cookie_secure: bool = True
    domain: str = "demo.example.com"
    app_port: int = 8000

    # limits
    chat_max_message_chars: int = 4000
    chat_max_messages: int = 30
    chat_max_total_chars: int = 24000
    chat_rate_limit_per_minute: int = 20
    login_rate_limit: int = 10
    login_rate_window_seconds: int = 900
    voice_max_duration_seconds: int = 900  # 15 minutes

    # derived
    users_file: str = "backend/users.json"

    @model_validator(mode="after")
    def _validate_search_settings(self):
        if self.search_context_size not in ("low", "medium", "high"):
            raise ValueError("SEARCH_CONTEXT_SIZE должен быть low, medium или high")
        if len(parse_search_domains(self.search_domains)) > 5:
            raise ValueError("SEARCH_DOMAINS: не более 5 доменов")
        return self


settings = Settings()
