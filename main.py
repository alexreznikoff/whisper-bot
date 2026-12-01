import asyncio
import logging
import mimetypes
import os
import sys
import tempfile

from contextlib import asynccontextmanager
from enum import StrEnum
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramRetryAfter
from aiogram.filters import CommandStart
from aiogram.methods import GetUpdates
from aiogram.types import Audio, BotCommand, Message, User, VideoNote, Voice
from groq import AsyncGroq, omit
from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class UserFormatter(logging.Formatter):
    @staticmethod
    def _format_arg(arg):
        if isinstance(arg, User):
            name = f"@{arg.username}" if arg.username else arg.full_name
            return f"User({arg.id}, {name})"
        return arg

    def format(self, record: logging.LogRecord) -> str:
        if record.args:
            if isinstance(record.args, tuple):
                record.args = tuple(self._format_arg(a) for a in record.args)
            elif isinstance(record.args, dict):
                record.args = {k: self._format_arg(v) for k, v in record.args.items()}
        return super().format(record)


class WhisperModel(StrEnum):
    LARGE_V3 = "whisper-large-v3"
    LARGE_V3_TURBO = "whisper-large-v3-turbo"


class Settings(BaseSettings):
    BOT_TOKEN: SecretStr
    ALLOWED_USERS: list[int] = []
    GROQ_API_KEY: SecretStr
    LOG_LEVEL: str = Field(default="info", pattern=r"(?i)^(debug|info|warning|error|critical)$")
    LANGUAGE: str = Field(default="ru", pattern=r"^(?:[a-z]{2,3}|auto)$")
    MAX_CONCURRENT_REQUESTS: int = Field(default=1, gt=0)
    WHISPER_MODEL: WhisperModel = WhisperModel.LARGE_V3_TURBO
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore"
    )


settings = Settings()

if not settings.ALLOWED_USERS:
    raise ValueError("Пустой allowed_users. Ограничь доступ!")


handler = logging.StreamHandler(sys.stdout)
handler.setFormatter(
    UserFormatter(
        fmt="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
)
logging.basicConfig(level=settings.LOG_LEVEL.upper(), handlers=[handler])
logger = logging.getLogger(__name__)


bot = Bot(token=settings.BOT_TOKEN.get_secret_value())
dp = Dispatcher()
semaphore = asyncio.Semaphore(settings.MAX_CONCURRENT_REQUESTS)
groq = AsyncGroq(api_key=settings.GROQ_API_KEY.get_secret_value())


@bot.session.middleware()
async def _retry_get_updates(make_request, bot, method):
    """Respect Telegram's retry_after instead of the polling backoff on 429."""
    if not isinstance(method, GetUpdates):
        return await make_request(bot, method)

    while True:
        try:
            return await make_request(bot, method)
        except TelegramRetryAfter as error:
            logger.warning("getUpdates: повтор через %s с. по запросу Telegram", error.retry_after)
            await asyncio.sleep(error.retry_after)


def _get_audio_suffix(media: Audio | Voice | VideoNote, file_path: str | None) -> str:
    suffix = Path(getattr(media, "file_name", None) or "").suffix
    if not suffix:
        suffix = Path(file_path or "").suffix
    if not suffix:
        suffix = mimetypes.guess_extension(getattr(media, "mime_type", None) or "") or ""
    if not suffix:
        if isinstance(media, Voice):
            suffix = ".ogg"
        elif isinstance(media, VideoNote):
            suffix = ".mp4"
    if suffix.lower() == ".oga":
        suffix = ".ogg"
    return suffix


@asynccontextmanager
async def _tmp_audio_file(suffix: str = ""):
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
    tmp_path = tmp.name
    tmp.close()
    try:
        yield tmp_path
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


async def _get_transcription(file_path: str) -> str:
    with open(file_path, "rb") as audio_file:
        transcription = await groq.audio.transcriptions.create(
            file=(file_path, audio_file.read()),
            model=settings.WHISPER_MODEL.value,
            language=settings.LANGUAGE if settings.LANGUAGE != "auto" else omit,
            response_format="text",
        )

    return transcription.strip() or "❌ Не удалось распознать речь."


@dp.message(CommandStart())
async def handle_start(message: Message):
    user = message.from_user
    is_allowed = user.id in settings.ALLOWED_USERS
    logger.info("Команда /start от %s, доступ=%s", user, is_allowed)

    text = f"👋 Привет!\n\nТвой Telegram ID: <code>{user.id}</code>"
    if not is_allowed:
        text += "\n\n⛔️ Нет доступа к боту."
    else:
        text += "\n\nПерешли мне голосовое сообщение, «кружок» или аудиофайл — я переведу их в текст."

    await message.answer(text, parse_mode=ParseMode.HTML)


@dp.message(F.voice | F.video_note | F.audio)
async def handle_audio(message: Message):
    user = message.from_user
    if user.id not in settings.ALLOWED_USERS:
        logger.warning("Отказ в доступе для %s", user)
        return

    media = message.voice or message.video_note or message.audio
    if media is None:
        logger.warning("Отсутствует аудиофайл")
        return

    logger.info("Получено аудио от %s, длительность=%s сек", user, getattr(media, "duration", "unknown"))

    status_msg = await message.reply("⏳ В очереди на расшифровку...")

    async with semaphore:
        await status_msg.edit_text("🎙 Расшифровываю...")
        try:
            file_info = await bot.get_file(media.file_id)
        except Exception:
            logger.exception("Не удалось получить файл от %s", user)
            await status_msg.edit_text("⚠️ Не удалось скачать файл.", parse_mode=None)
            return

        try:
            suffix = _get_audio_suffix(media, file_info.file_path)
            async with _tmp_audio_file(suffix=suffix) as file_path:
                try:
                    await bot.download_file(file_info.file_path, file_path)
                except Exception:
                    logger.exception("Не удалось скачать файл от %s", user)
                    await status_msg.edit_text("⚠️ Не удалось скачать файл.", parse_mode=None)
                    return

                text = await _get_transcription(file_path)

            if len(text) <= 4096:
                await status_msg.edit_text(text, parse_mode=None)
            else:
                for i in range(0, len(text), 4096):
                    await message.answer(text[i:i + 4096], parse_mode=None)
                await status_msg.delete()

        except Exception as e:
            logger.exception("Ошибка при обработке аудио от %s", user)
            await status_msg.edit_text(f"⚠️ Ошибка: {e}", parse_mode=None)


async def main():
    logger.info(
        "Settings: WHISPER_MODEL=%s, LANGUAGE=%s, MAX_CONCURRENT_REQUESTS=%s, ALLOWED_USERS=%s",
        settings.WHISPER_MODEL.value,
        settings.LANGUAGE,
        settings.MAX_CONCURRENT_REQUESTS,
        settings.ALLOWED_USERS,
    )
    logger.info("Запуск polling...")
    await bot.delete_webhook(drop_pending_updates=True)
    await bot.set_my_commands([BotCommand(command="start", description="Начать работу")])
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
