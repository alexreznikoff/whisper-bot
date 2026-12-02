import asyncio

from collections.abc import AsyncGenerator
from datetime import UTC, datetime

from aiogram.client.session.base import BaseSession
from aiogram.methods import (
    AnswerCallbackQuery,
    DeleteMessage,
    EditMessageText,
    GetFile,
    SendMessage,
    SetMyCommands,
)
from aiogram.types import Chat, File, Message


class TelegramSession(BaseSession):
    """Keep the actual dispatcher/Telegram models, replace only network I/O."""

    def __init__(self):
        super().__init__()
        self.calls = []
        self.requests = asyncio.Queue()
        self.next_message_id = 100

    async def close(self):
        pass

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        self.requests.put_nowait(method)
        if isinstance(method, (SendMessage, EditMessageText)):
            self.next_message_id += 1
            return Message(
                message_id=getattr(method, "message_id", None) or self.next_message_id,
                date=datetime.now(UTC),
                chat=Chat(id=method.chat_id, type="private"),
                text=method.text,
                reply_markup=method.reply_markup,
            ).as_(bot)
        if isinstance(method, (AnswerCallbackQuery, SetMyCommands, DeleteMessage)):
            return True
        if isinstance(method, GetFile):
            return File(file_id=method.file_id, file_unique_id="audio", file_path="voice/audio.ogg")
        raise AssertionError(f"Unexpected Telegram request: {type(method).__name__}")

    async def stream_content(self, url, **kwargs) -> AsyncGenerator[bytes]:
        yield b"audio fixture"
