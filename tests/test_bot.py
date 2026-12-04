import asyncio
import os
import tempfile

from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from aiogram.methods import DeleteMessage, EditMessageText, GetFile, SendMessage, SetMyCommands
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

    def test_timezone_defaults_to_moscow_and_can_be_set_from_environment(self):
        credentials = {"BOT_TOKEN": "123456789:TEST", "GROQ_API_KEY": "test", "ADMIN_ID": 111}
        with patch.dict(os.environ, {}, clear=True):
            assert Settings(_env_file=None, **credentials).TIMEZONE.key == "Europe/Moscow"
        with patch.dict(os.environ, {"TIMEZONE": "America/New_York"}, clear=True):
            assert Settings(_env_file=None, **credentials).TIMEZONE.key == "America/New_York"

    @pytest.mark.parametrize("timezone", ["Mars/Olympus", "", "../etc/passwd"])
    def test_invalid_timezone_is_rejected(self, timezone):
        with pytest.raises(ValidationError, match="TIMEZONE"):
            Settings(
                _env_file=None,
                BOT_TOKEN="123456789:TEST",
                GROQ_API_KEY="test",
                ADMIN_ID=111,
                TIMEZONE=timezone,
            )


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

    async def send(self, user_id=222, *, text=None, voice=False, anonymous=False, message_id=None):
        self.update_id += 1
        message = Message(
            message_id=message_id if message_id is not None else self.update_id,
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
        for text in ["/add", "/users", "/requests", "/stats", "/cancel", "444", "Привет"]:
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
        assert (await self.db.get_stats()).all_time.total == 0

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
        stats = (await self.db.get_stats(user_id=222)).all_time
        assert (stats.total, stats.successful, stats.failed) == (1, 1, 0)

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
        assert (await self.db.get_stats(user_id=user_id)).all_time.total == 2

    @pytest.mark.parametrize("user_id", [111, 222])
    async def test_success_and_repeated_message_are_counted_once(self, user_id):
        if user_id != 111:
            await self.db.add_user(user_id, active=True)
        with patch.object(main.groq.audio.transcriptions, "create", AsyncMock(return_value="  Расшифровка  ")):
            await self.send(user_id, voice=True, message_id=90)
            await self.send(user_id, voice=True, message_id=90)
            await self.send(user_id, voice=True, message_id=91)
        stats = (await self.db.get_stats(user_id=user_id)).all_time
        assert (stats.total, stats.successful, stats.failed) == (2, 2, 0)

    @pytest.mark.parametrize("stage", ["get_file", "download", "groq", "empty"])
    async def test_processing_failures_are_counted(self, stage, monkeypatch):
        await self.db.add_user(222, active=True)
        make_request = self.session.make_request

        async def telegram_request(bot, method, timeout=None):
            if stage == "get_file" and isinstance(method, GetFile):
                raise RuntimeError("file unavailable")
            return await make_request(bot, method, timeout=timeout)

        monkeypatch.setattr(self.session, "make_request", telegram_request)
        if stage == "download":
            monkeypatch.setattr(main.bot, "download_file", AsyncMock(side_effect=OSError("download failed")))
        reply = AsyncMock(return_value=" \n " if stage == "empty" else "Расшифровка")
        if stage == "groq":
            reply.side_effect = RuntimeError("Groq unavailable")
        monkeypatch.setattr(main.groq.audio.transcriptions, "create", reply)
        await self.send(voice=True)
        stats = (await self.db.get_stats(user_id=222)).all_time
        assert (stats.total, stats.successful, stats.failed) == (1, 0, 1)
        text = next(m.text for m in reversed(self.session.calls) if isinstance(m, EditMessageText))
        if stage in {"get_file", "download"}:
            assert text == "⚠️ Не удалось скачать файл."
        elif stage == "empty":
            assert text == "❌ Не удалось распознать речь."

    @pytest.mark.parametrize("stage", ["edit", "send", "delete"])
    async def test_delivery_errors_do_not_change_success(self, stage, monkeypatch):
        await self.db.add_user(222, active=True)
        text = "Расшифровка" if stage == "edit" else "x" * 5000
        monkeypatch.setattr(main.groq.audio.transcriptions, "create", AsyncMock(return_value=text))
        make_request = self.session.make_request

        async def reject_delivery(bot, method, timeout=None):
            if (
                stage == "edit"
                and isinstance(method, EditMessageText)
                and method.text == text
                or stage == "send"
                and isinstance(method, SendMessage)
                and method.text == "x" * 4096
                or stage == "delete"
                and isinstance(method, DeleteMessage)
            ):
                raise RuntimeError("Delivery failed")
            return await make_request(bot, method, timeout=timeout)

        monkeypatch.setattr(self.session, "make_request", reject_delivery)
        await self.send(voice=True)
        stats = (await self.db.get_stats(user_id=222)).all_time
        assert (stats.total, stats.successful, stats.failed) == (1, 1, 0)

    @pytest.mark.parametrize("queued", [True, False])
    async def test_unfinished_and_cancelled_audio_is_not_counted(self, queued, monkeypatch):
        await self.db.add_user(222, active=True)
        started = asyncio.Event()

        async def waiting_transcription(**kwargs):
            started.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(main.groq.audio.transcriptions, "create", waiting_transcription)
        if queued:
            main.semaphore = asyncio.Semaphore(0)
        task = asyncio.create_task(self.send(voice=True))
        try:
            async with asyncio.timeout(5):
                if queued:
                    while True:
                        call = await self.session.requests.get()
                        if isinstance(call, SendMessage) and "очереди" in call.text:
                            break
                else:
                    await started.wait()
            assert not task.done()
            assert (await self.db.get_stats()).all_time.total == 0
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert (await self.db.get_stats()).all_time.total == 0

    async def test_failed_processing_is_saved_before_error_reply(self, monkeypatch):
        await self.db.add_user(222, active=True)
        monkeypatch.setattr(
            main.groq.audio.transcriptions, "create", AsyncMock(side_effect=RuntimeError("Groq failed"))
        )
        make_request = self.session.make_request

        async def reject_error_reply(bot, method, timeout=None):
            if isinstance(method, EditMessageText) and method.text.startswith("⚠️"):
                raise RuntimeError("Reply failed")
            return await make_request(bot, method, timeout=timeout)

        monkeypatch.setattr(self.session, "make_request", reject_error_reply)
        with pytest.raises(RuntimeError, match="Reply failed"):
            await self.send(voice=True)
        stats = (await self.db.get_stats()).all_time
        assert (stats.total, stats.failed) == (1, 1)

    async def test_queued_audio_belongs_to_month_when_accepted(self):
        await self.db.add_user(222, active=True)
        main.semaphore = asyncio.Semaphore(0)
        with (
            patch.object(main, "datetime", create=True) as clock,
            patch.object(main.groq.audio.transcriptions, "create", AsyncMock(return_value="Расшифровка")),
        ):
            clock.now.return_value = datetime(2026, 11, 30, 20, 59, tzinfo=UTC)
            task = asyncio.create_task(self.send(voice=True))
            try:
                async with asyncio.timeout(5):
                    while True:
                        call = await self.session.requests.get()
                        if isinstance(call, SendMessage) and "очереди" in call.text:
                            break
                clock.now.return_value = datetime(2026, 12, 1, tzinfo=UTC)
                main.semaphore.release()
                await asyncio.wait_for(task, timeout=5)
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
        november = await self.db.get_stats(now=datetime(2026, 11, 15, tzinfo=UTC))
        december = await self.db.get_stats(now=datetime(2026, 12, 15, tzinfo=UTC))
        assert (november.month.total, december.month.total) == (1, 0)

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

    @pytest.mark.parametrize(
        ("stage", "expected"),
        [
            ("success", "Готовая расшифровка"),
            ("groq", "⚠️ Ошибка: Groq failed"),
            ("download", "⚠️ Не удалось скачать файл."),
        ],
    )
    async def test_statistics_write_failure_does_not_suppress_processing_reply(
        self, stage, expected, monkeypatch, caplog
    ):
        from sqlalchemy import text

        await self.db.add_user(222, active=True)
        async with self.db.engine.begin() as connection:
            await connection.execute(
                text(
                    "CREATE TRIGGER reject_statistics BEFORE INSERT ON transcriptions "
                    "BEGIN SELECT RAISE(FAIL, 'journal unavailable'); END"
                )
            )
        reply = AsyncMock(return_value="Готовая расшифровка")
        if stage == "groq":
            reply.side_effect = RuntimeError("Groq failed")
        if stage == "download":
            monkeypatch.setattr(main.bot, "download_file", AsyncMock(side_effect=OSError("download failed")))
        monkeypatch.setattr(main.groq.audio.transcriptions, "create", reply)
        with caplog.at_level("ERROR", logger=main.logger.name):
            await self.send(voice=True)
        messages = [call.text for call in self.session.calls if isinstance(call, EditMessageText)]
        assert messages[-1] == expected
        assert "Не удалось сохранить статистику" in caplog.text
        assert (await self.db.get_stats()).all_time.total == 0

    async def test_database_failure_is_reported_to_admin(self, caplog):
        async with self.db.engine.begin() as connection:
            from sqlalchemy import text

            await connection.execute(text("DROP TABLE users"))
        with caplog.at_level(level="ERROR", logger=main.logger.name):
            await self.send(111, text="/users")
        assert len(self.session.calls) == 1
        assert "Не удалось обратиться к базе" in self.session.calls[-1].text
