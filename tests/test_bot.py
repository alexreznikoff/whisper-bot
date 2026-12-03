import asyncio
import os
import tempfile

from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from aiogram.methods import EditMessageText, SendMessage, SetMyCommands
from aiogram.types import CallbackQuery, Chat, Message, Update, User, Voice
from pydantic import ValidationError

from app.admin import Action, UserAction
from app.config import Settings
from app.database import Database
from app.dispatcher import create_dispatcher
from tests.telegram import TelegramSession

with patch.dict(
    os.environ,
    {
        "BOT_TOKEN": "123456789:TEST",
        "ADMIN_ID": "111",
        "GROQ_API_KEY": "test",
        "LOG_LEVEL": "critical",
    },
):
    from app import main


class TestSettings:
    def test_admin_is_required_and_must_be_valid(self):
        credentials = {"BOT_TOKEN": "123456789:TEST", "GROQ_API_KEY": "test"}
        with patch.dict(os.environ, {}, clear=True):
            for value in [None, 0, -1, 2**63, "abc"]:
                kwargs = credentials if value is None else {**credentials, "ADMIN_ID": value}
                with pytest.raises(ValidationError):
                    Settings(_env_file=None, **kwargs)


class TestBot:
    @pytest.fixture(autouse=True)
    async def setup(self) -> AsyncGenerator[None]:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "whisperbot.db")
        await self.db.migrate()
        self.session = TelegramSession()
        self.original_session = main.bot.session
        main.bot.session = self.session
        self.original_semaphore = main.semaphore
        main.semaphore = asyncio.Semaphore(1)
        self.dp = create_dispatcher(111)
        self.dp.message.register(main.handle_start, main.CommandStart())
        self.dp.message.register(main.handle_audio, main.F.voice | main.F.video_note | main.F.audio)
        self.dp.errors.register(main.handle_database_error, main.ExceptionTypeFilter(main.SQLAlchemyError))
        self.update_id = 0
        yield
        main.bot.session = self.original_session
        main.semaphore = self.original_semaphore
        await self.dp.storage.close()
        await self.session.close()
        await self.db.close()
        self.tmp.cleanup()

    async def send(self, user_id=222, *, text=None, voice=False, anonymous=False):
        self.update_id += 1
        message = Message(
            message_id=self.update_id,
            date=datetime.now(UTC),
            chat=Chat(id=user_id, type="private"),
            from_user=None if anonymous else User(id=user_id, is_bot=False, first_name="Анна", username="anna"),
            text=text,
            voice=Voice(file_id="voice", file_unique_id="audio", duration=1) if voice else None,
        )
        return await self.dp.feed_update(main.bot, Update(update_id=self.update_id, message=message), database=self.db)

    @pytest.mark.parametrize("has_access", [False, True])
    async def test_non_admin_commands_and_text_are_silently_ignored(self, has_access):
        if has_access:
            await self.db.add_user(222, active=True)
        for text in ["/add", "/users", "/requests", "/cancel", "444", "Привет"]:
            await self.send(text=text)
        assert self.session.calls == []
        assert await self.db.get_user(444) is None

    @pytest.mark.parametrize("has_access", [False, True])
    async def test_start_shows_id_to_non_admin_without_management_commands(self, has_access):
        if has_access:
            await self.db.add_user(222, active=True)
        await self.send(text="/start")
        assert len(self.session.calls) == 1
        assert "222" in self.session.calls[-1].text
        assert "Telegram ID" in self.session.calls[-1].text
        assert "/add" not in self.session.calls[-1].text
        assert "/users" not in self.session.calls[-1].text
        assert ("Нет доступа" in self.session.calls[-1].text) is not has_access
        assert ("Перешли мне голосовое сообщение" in self.session.calls[-1].text) is has_access

    async def test_admin_start_ends_id_input_and_refreshes_menu(self):
        await self.send(111, text="/add")
        await self.send(111, text="/start")
        await self.send(111, text="222")
        assert await self.db.get_user(222) is None
        menus = [c for c in self.session.calls if isinstance(c, SetMyCommands)]
        assert menus[-1].scope.chat_id == 111
        assert "Перешли мне голосовое сообщение" in self.session.calls[-1].text

    async def test_start_registers_profile_without_access_and_keeps_existing_response(self):
        for _ in range(2):
            await self.send(text="/start")
            user = await self.db.get_user(222)
            assert (user.username, user.full_name, user.active) == ("anna", "Анна", False)
            assert self.session.calls[-1].text == (
                "👋 Привет!\n\nТвой Telegram ID: <code>222</code>\n\n⛔️ Нет доступа к боту."
            )
        assert (await self.db.list_users(0, active=False)).total == 1
        count = len(self.session.calls)
        await self.send(voice=True)
        assert len(self.session.calls) == count
        await self.send(111, text="/requests")
        await self.dp.feed_update(
            main.bot,
            Update(
                update_id=100,
                callback_query=CallbackQuery(
                    id="activation",
                    from_user=User(id=111, is_bot=False, first_name="Admin"),
                    chat_instance="fixture",
                    message=Message(
                        message_id=100, date=datetime.now(UTC), chat=Chat(id=111, type="private"), text="Заявка"
                    ),
                    data=UserAction(action=Action.ACTIVATE, user_id=222).pack(),
                ),
            ),
            database=self.db,
        )
        await self.send(text="/start")
        assert "Перешли мне голосовое сообщение" in self.session.calls[-1].text
        assert await self.db.has_access(222, 111)

        async def transcription(path):
            return "Готовая расшифровка"

        with patch.object(main, "_get_transcription", transcription):
            await self.send(voice=True)
        assert any(
            isinstance(call, EditMessageText) and call.text == "Готовая расшифровка" for call in self.session.calls
        )

    async def test_denied_and_anonymous_audio_are_not_queued(self):
        await self.send(voice=True)
        await self.send(voice=True, anonymous=True)
        await self.send(text="/start", anonymous=True)
        assert self.session.calls == []

    async def test_revoking_queued_user_does_not_cancel_accepted_audio(self):
        await self.db.add_user(222, active=True)
        main.semaphore = asyncio.Semaphore(0)

        async def transcription(path):
            assert Path(path).read_bytes() == b"audio fixture"
            return "Готовая расшифровка"

        with patch.object(main, "_get_transcription", transcription):
            task = asyncio.create_task(self.send(voice=True))
            try:
                async with asyncio.timeout(5):
                    while True:
                        method = await self.session.requests.get()
                        if isinstance(method, SendMessage) and "очереди" in method.text:
                            break
                assert not task.done()
                await self.db.remove_user(222)
                main.semaphore.release()
                await asyncio.wait_for(task, timeout=5)
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
        results = [m.text for m in self.session.calls if isinstance(m, EditMessageText)]
        assert "Готовая расшифровка" in results
        count = len(self.session.calls)
        await self.send(voice=True)
        assert len(self.session.calls) == count

    @pytest.mark.parametrize("user_id", [111, 222])
    async def test_audio_from_same_user_runs_in_parallel_without_blocking_admin(self, user_id):
        await self.db.add_user(user_id, active=True)
        main.semaphore = asyncio.Semaphore(2)
        started = asyncio.Queue()
        release = asyncio.Event()

        async def transcription(path):
            assert Path(path).read_bytes() == b"audio fixture"
            started.put_nowait(None)
            await release.wait()
            return "Готовая расшифровка"

        await self.send(111, text="/add")
        with patch.object(main, "_get_transcription", transcription):
            tasks = [asyncio.create_task(self.send(user_id, voice=True)) for _ in range(2)]
            try:
                async with asyncio.timeout(5):
                    await started.get()
                    await started.get()
                    await self.send(111, text="333")
                    assert await self.db.get_user(333) is not None
                    assert all(not task.done() for task in tasks)
            finally:
                release.set()
                await asyncio.wait_for(asyncio.gather(*tasks), timeout=5)

        results = [call for call in self.session.calls if isinstance(call, EditMessageText)]
        assert sum(call.text == "Готовая расшифровка" for call in results) == 2

    @pytest.mark.parametrize("user_id", [111, 222])
    async def test_allowed_audio_still_refreshes_profile(self, user_id):
        await self.db.add_user(user_id, active=True)

        async def transcription(path):
            return "Готовая расшифровка"

        with patch.object(main, "_get_transcription", transcription):
            await self.send(user_id, voice=True)
        user = await self.db.get_user(user_id)
        assert (user.username, user.full_name) == ("anna", "Анна")
        assert any(
            isinstance(call, EditMessageText) and call.text == "Готовая расшифровка" for call in self.session.calls
        )

    async def test_database_failure_does_not_queue_audio(self, caplog):
        async with self.db.engine.begin() as connection:
            from sqlalchemy import text

            await connection.execute(text("DROP TABLE users"))
        with caplog.at_level(level="ERROR", logger=main.logger.name):
            await self.send(voice=True)
        assert self.session.calls == []

    async def test_database_failure_is_reported_to_admin(self, caplog):
        async with self.db.engine.begin() as connection:
            from sqlalchemy import text

            await connection.execute(text("DROP TABLE users"))
        with caplog.at_level(level="ERROR", logger=main.logger.name):
            await self.send(111, text="/users")
        assert len(self.session.calls) == 1
        assert "Не удалось обратиться к базе" in self.session.calls[-1].text
