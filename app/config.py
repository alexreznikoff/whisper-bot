from enum import StrEnum
from zoneinfo import ZoneInfo

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

MAX_USER_ID = 2**63 - 1
DEFAULT_TIMEZONE = ZoneInfo("Europe/Moscow")


class WhisperModel(StrEnum):
    LARGE_V3 = "whisper-large-v3"
    LARGE_V3_TURBO = "whisper-large-v3-turbo"


class Settings(BaseSettings):
    BOT_TOKEN: SecretStr
    ADMIN_ID: int = Field(gt=0, le=MAX_USER_ID)
    GROQ_API_KEY: SecretStr
    LOG_LEVEL: str = Field(default="info", pattern=r"(?i)^(debug|info|warning|error|critical)$")
    LANGUAGE: str = Field(default="ru", pattern=r"^(?:[a-z]{2,3}|auto)$")
    TIMEZONE: ZoneInfo = DEFAULT_TIMEZONE
    MAX_CONCURRENT_REQUESTS: int = Field(default=1, gt=0)
    WHISPER_MODEL: WhisperModel = WhisperModel.LARGE_V3_TURBO
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")
