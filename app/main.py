import asyncio
import logging
import mimetypes
import os
import tempfile

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

from aiogram import Bot, F
from aiogram.enums import ChatType, ParseMode
from aiogram.exceptions import TelegramRetryAfter
from aiogram.filters import CommandStart
from aiogram.filters.exception import ExceptionTypeFilter
from aiogram.fsm.context import FSMContext
from aiogram.methods import GetUpdates
from aiogram.types import Audio, ErrorEvent, Message, VideoNote, Voice
from groq import AsyncGroq, omit
from sqlalchemy.exc import SQLAlchemyError

from app.admin import configure_admin_commands, configure_commands
from app.config import Settings
from app.database import Database
from app.dispatcher import create_dispatcher
from app.log import configure_logging

settings = Settings()
configure_logging(settings.LOG_LEVEL)
logger = logging.getLogger(__name__)


bot = Bot(token=settings.BOT_TOKEN.get_secret_value())
dp = create_dispatcher(settings.ADMIN_ID)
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
async def _tmp_audio_file(suffix: str = "") -> AsyncGenerator[str]:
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
async def handle_start(message: Message, database: Database, state: FSMContext | None = None):
    user = message.from_user
    if user is None:
        return

    logger.info("Команда /start от %s", user)
    await database.add_user(user.id, active=user.id == settings.ADMIN_ID)
    await database.update_profile(user.id, user.username, user.full_name)
    text = f"👋 Привет!\n\nТвой Telegram ID: <code>{user.id}</code>"
    if await database.has_access(user.id, settings.ADMIN_ID):
        text += "\n\nПерешли мне голосовое сообщение, «кружок» или аудиофайл — я переведу их в текст."
    else:
        text += "\n\n⛔️ Нет доступа к боту."

    if user.id == settings.ADMIN_ID and message.chat.type == ChatType.PRIVATE:
        if state is not None:
            await state.clear()
        await configure_admin_commands(bot, settings.ADMIN_ID)

    await message.answer(text, parse_mode=ParseMode.HTML)


@dp.message(F.voice | F.video_note | F.audio)
async def handle_audio(message: Message, database: Database):
    user = message.from_user
    if user is None or not await database.has_access(user.id, settings.ADMIN_ID):
        logger.warning("Отказ в доступе для %s", user)
        return
    await database.update_profile(user.id, user.username, user.full_name)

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
                    await message.answer(text[i : i + 4096], parse_mode=None)
                await status_msg.delete()

        except Exception as e:
            logger.exception("Ошибка при обработке аудио от %s", user)
            await status_msg.edit_text(f"⚠️ Ошибка: {e}", parse_mode=None)


@dp.errors(ExceptionTypeFilter(SQLAlchemyError))
async def handle_database_error(event: ErrorEvent):
    logger.error("Ошибка при обращении к базе данных", exc_info=event.exception)
    text = "⚠️ Не удалось обратиться к базе данных. Попробуйте ещё раз."
    query = event.update.callback_query
    message = query.message if query else event.update.message
    user = query.from_user if query else message.from_user if message else None
    if user is None or user.id != settings.ADMIN_ID or message is None or message.chat.type != ChatType.PRIVATE:
        return True
    if query:
        await query.answer(text, show_alert=True)
    elif isinstance(message, Message):
        await message.answer(text)
    return True


async def main():
    logger.info(
        "WHISPER_MODEL=%s, LANGUAGE=%s, MAX_CONCURRENT_REQUESTS=%s, ADMIN_ID=%s",
        settings.WHISPER_MODEL.value,
        settings.LANGUAGE,
        settings.MAX_CONCURRENT_REQUESTS,
        settings.ADMIN_ID,
    )
    database = Database()
    try:
        await database.migrate()
        logger.info("Запуск polling...")
        await bot.delete_webhook(drop_pending_updates=True)
        await configure_commands(bot, settings.ADMIN_ID)
        await dp.start_polling(bot, database=database)
    finally:
        await database.close()
        await groq.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
