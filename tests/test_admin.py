import asyncio
import tempfile

from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage, SetMyCommands
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from app.admin import Action, UserAction, configure_commands
from app.database import Database
from app.dispatcher import create_dispatcher
from tests.telegram import TelegramSession


class TestAdmin:
    @pytest.fixture(autouse=True)
    async def setup(self) -> AsyncGenerator[None]:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "whisperbot.db")
        await self.db.migrate()
        self.session = TelegramSession()
        self.bot = Bot("123456789:TEST", session=self.session)
        self.dp = create_dispatcher(111)
        self.update_id = 0
        yield
        await self.dp.storage.close()
        await self.bot.session.close()
        await self.db.close()
        self.tmp.cleanup()

    async def send(self, text, user_id=111, chat_type="private"):
        self.update_id += 1
        message = Message(
            message_id=self.update_id,
            date=datetime.now(UTC),
            chat=Chat(id=user_id if chat_type == "private" else -100, type=chat_type),
            from_user=User(id=user_id, is_bot=False, first_name="Admin"),
            text=text,
        )
        return await self.dp.feed_update(self.bot, Update(update_id=self.update_id, message=message), database=self.db)

    async def click(self, action: Action, *, user_id=0, page=0, sender=111, chat_type="private"):
        self.update_id += 1
        message = Message(
            message_id=100,
            date=datetime.now(UTC),
            text="Previous view",
            chat=Chat(id=111 if chat_type == "private" else -100, type=chat_type),
        )
        query = CallbackQuery(
            id=str(self.update_id),
            from_user=User(id=sender, is_bot=False, first_name="Sender"),
            chat_instance="fixture",
            message=message,
            data=UserAction(action=action, user_id=user_id, page=page).pack(),
        )
        return await self.dp.feed_update(
            self.bot, Update(update_id=self.update_id, callback_query=query), database=self.db
        )

    async def click_stats(self, payload="stats:users:1:0", *, sender=111, chat_type="private", inline=False):
        self.update_id += 1
        message = Message(
            message_id=100,
            date=datetime.now(UTC),
            text="Статистика",
            chat=Chat(id=111 if chat_type == "private" else -100, type=chat_type),
        )
        query = CallbackQuery(
            id=str(self.update_id),
            from_user=User(id=sender, is_bot=False, first_name="Admin"),
            chat_instance="fixture",
            message=None if inline else message,
            inline_message_id="inline" if inline else None,
            data=payload,
        )
        return await self.dp.feed_update(
            self.bot, Update(update_id=self.update_id, callback_query=query), database=self.db
        )

    def last_message(self):
        return next(call for call in reversed(self.session.calls) if isinstance(call, (SendMessage, EditMessageText)))

    async def test_add_from_menu_then_separate_id_and_duplicate(self):
        await self.send("/add")
        assert self.last_message().reply_markup is not None
        await self.send("222")
        assert await self.db.has_access(222, 111)
        await self.send("/add")
        await self.send("222")
        assert (await self.db.list_users(0)).total == 1
        assert "уже есть доступ" in self.last_message().text

    async def test_invalid_id_keeps_input_active(self):
        await self.send("/add")
        for value in ["0", "-1", "abc", "１２３", "9223372036854775808", "9" * 100]:
            await self.send(value)
        assert (await self.db.list_users(0)).total == 0
        await self.send("222")
        assert await self.db.get_user(222) is not None

    async def test_one_add_accepts_only_one_of_two_concurrent_ids(self):
        await self.send("/add")
        await asyncio.gather(self.send("222"), self.send("333"))

        page = await self.db.list_users(0)
        assert page.total == 1
        assert page.users[0].telegram_id in {222, 333}
        confirmations = [
            call for call in self.session.calls if isinstance(call, SendMessage) and "добавлен." in call.text
        ]
        assert len(confirmations) == 1

        await self.send("/add")
        await self.send("444")
        assert await self.db.get_user(444) is not None

    async def test_admin_can_be_added_and_viewed_but_access_cannot_be_revoked(self):
        await self.send("/add")
        await self.send("111")
        admin = await self.db.get_user(111)
        assert admin.full_name == "Admin"
        await self.send("/users")
        row = self.last_message().reply_markup.inline_keyboard[0][0]
        assert UserAction.unpack(row.callback_data).user_id == 111
        assert row.text == "👑 Admin · 111"
        await self.click(Action.VIEW, user_id=111)
        assert self.last_message().text.startswith("👑 ")
        assert "Администратор" not in self.last_message().text
        buttons = self.last_message().reply_markup.inline_keyboard
        assert len(buttons) == 2
        assert buttons[0][0].url == "tg://user?id=111"
        assert UserAction.unpack(buttons[-1][0].callback_data).action == Action.LIST
        await self.click(Action.REVOKE, user_id=111)
        assert await self.db.get_user(111) is not None
        assert await self.db.has_access(111, 111)

    async def test_users_refreshes_existing_admin_profile(self):
        await self.db.add_user(111, active=True)
        await self.db.update_profile(111, "old_username", "Old name")
        await self.send("/users")
        admin = await self.db.get_user(111)
        assert admin.full_name == "Admin"
        assert admin.username is None
        row = self.last_message().reply_markup.inline_keyboard[0][0]
        assert "Admin" in row.text
        assert "old_username" not in row.text

    async def test_callback_refreshes_admin_profile_from_sender(self):
        await self.db.add_user(111, active=True)
        await self.click(Action.LIST)
        admin = await self.db.get_user(111)
        assert admin.full_name == "Sender"
        assert "Sender" in self.last_message().reply_markup.inline_keyboard[0][0].text

    async def test_cancel_and_users_end_id_input(self):
        for cancel in ["button", "/cancel", "/users", "/requests", "/stats"]:
            await self.send("/add")
            if cancel == "button":
                await self.click(Action.CANCEL)
            else:
                await self.send(cancel)
            await self.send("222")
            assert await self.db.get_user(222) is None

    async def test_non_admin_and_group_cannot_manage_users(self):
        await self.db.add_user(222, active=True)
        await self.db.add_user(555)
        for sender, chat_type in [(222, "private"), (333, "private"), (111, "group")]:
            self.session.calls.clear()
            await self.send("/add", user_id=sender, chat_type=chat_type)
            await self.send("444", user_id=sender, chat_type=chat_type)
            await self.send("/users", user_id=sender, chat_type=chat_type)
            await self.send("/requests", user_id=sender, chat_type=chat_type)
            await self.send("/stats", user_id=sender, chat_type=chat_type)
            await self.send("/cancel", user_id=sender, chat_type=chat_type)
            await self.send("Обычный текст", user_id=sender, chat_type=chat_type)
            assert await self.db.get_user(444) is None
            assert self.session.calls == []
            for action in Action:
                await self.click(action, user_id=222, sender=sender, chat_type=chat_type)
                assert self.session.calls == []
            assert await self.db.get_user(222) is not None
            await self.click(Action.ACTIVATE, user_id=555, sender=sender, chat_type=chat_type)
            assert not await self.db.has_access(555, 111)
            assert self.session.calls == []

    async def test_users_list_card_and_revoke(self):
        await self.db.add_user(222, active=True)
        await self.db.update_profile(222, "anna", "Анна <admin>")
        await self.send("/users")
        row = self.last_message().reply_markup.inline_keyboard[0][0]
        assert row.text == "@anna · 222"
        assert UserAction.unpack(row.callback_data).user_id == 222
        await self.click(Action.VIEW, user_id=222)
        assert "Анна &lt;admin&gt;" in self.last_message().text
        assert "Доступ разрешён" not in self.last_message().text
        assert self.last_message().parse_mode == "HTML"
        assert len(self.last_message().reply_markup.inline_keyboard) == 3
        await self.click(Action.REVOKE, user_id=222)
        assert not await self.db.has_access(222, 111)
        assert "Список пуст" in self.last_message().text
        await self.click(Action.VIEW, user_id=222)
        assert "Список пуст" in self.last_message().text
        await self.click(Action.REVOKE, user_id=111)
        assert await self.db.has_access(111, 111)

    async def test_requests_card_and_activation_move_user_to_active_list(self):
        await self.db.add_user(222)
        await self.db.update_profile(222, "anna", "Анна <admin>")
        await self.send("/users")
        assert "Пользователи с доступом: 0" in self.last_message().text
        await self.send("/requests")
        assert "Ожидают одобрения: 1" in self.last_message().text
        row = self.last_message().reply_markup.inline_keyboard[0][0]
        assert row.text == "@anna · 222"
        assert UserAction.unpack(row.callback_data).action == Action.REQUEST
        await self.click(Action.REQUEST, user_id=222)
        assert "Анна &lt;admin&gt;" in self.last_message().text
        rows = self.last_message().reply_markup.inline_keyboard
        assert rows[1][0].text == "Активировать"
        assert UserAction.unpack(rows[1][0].callback_data).action == Action.ACTIVATE
        assert UserAction.unpack(rows[2][0].callback_data).action == Action.REQUESTS
        assert not await self.db.has_access(222, 111)
        await self.click(Action.ACTIVATE, user_id=222)
        assert await self.db.has_access(222, 111)
        assert "Новых заявок нет" in self.last_message().text
        await self.send("/users")
        assert "Пользователи с доступом: 1" in self.last_message().text
        assert self.last_message().reply_markup.inline_keyboard[0][0].text == "@anna · 222"

    async def test_requests_navigation_and_activation_on_last_page(self):
        for user_id in range(200, 206):
            await self.db.add_user(user_id)
        await self.db.add_user(999, active=True)
        await self.send("/requests")
        next_page = UserAction.unpack(self.last_message().reply_markup.inline_keyboard[-1][-1].callback_data)
        assert (next_page.action, next_page.page) == (Action.REQUESTS, 1)
        await self.click(Action.REQUESTS, page=1)
        assert self.last_message().reply_markup.inline_keyboard[0][0].text == "205"
        assert UserAction.unpack(self.last_message().reply_markup.inline_keyboard[0][0].callback_data).user_id == 205
        await self.click(Action.ACTIVATE, user_id=205, page=1)
        assert "Ожидают одобрения: 5" in self.last_message().text
        assert len(self.last_message().reply_markup.inline_keyboard) == 5

    async def test_add_approves_existing_request(self):
        await self.db.add_user(222)
        await self.db.update_profile(222, "anna", "Анна")
        await self.send("/add")
        await self.send("222")
        assert await self.db.has_access(222, 111)
        assert (await self.db.get_user(222)).full_name == "Анна"
        assert "добавлен" in self.last_message().text

    async def test_stale_requests_do_not_create_users_or_change_active_access(self):
        await self.db.add_user(222, active=True)
        for user_id in [222, 333]:
            await self.click(Action.REQUEST, user_id=user_id)
            assert "Новых заявок нет" in self.last_message().text
            await self.click(Action.ACTIVATE, user_id=user_id)
            assert "Новых заявок нет" in self.last_message().text
        assert await self.db.has_access(222, 111)
        assert await self.db.get_user(333) is None

    @pytest.mark.parametrize(
        ("username", "expected_url", "expected_label"),
        [
            ("anna", "https://t.me/anna", "Открыть чат"),
            (None, "tg://user?id=222", "Открыть профиль"),
        ],
    )
    async def test_chat_link_is_in_user_card_only(self, username, expected_url, expected_label):
        await self.db.add_user(222, active=True)
        await self.db.update_profile(222, username, "Анна")
        await self.send("/users")
        assert all(button.url is None for row in self.last_message().reply_markup.inline_keyboard for button in row)
        await self.click(Action.VIEW, user_id=222)
        rows = self.last_message().reply_markup.inline_keyboard
        assert rows[0][0].url == expected_url
        assert rows[0][0].text == expected_label
        assert rows[0][0].callback_data is None
        assert UserAction.unpack(rows[1][0].callback_data).action == Action.REVOKE
        assert UserAction.unpack(rows[2][0].callback_data).action == Action.LIST

    async def test_rejected_id_link_does_not_prevent_access_management(self, monkeypatch):
        await self.db.add_user(222, active=True)
        make_request = self.session.make_request

        async def reject_id_link(bot, method, timeout=None):
            if isinstance(method, EditMessageText) and method.reply_markup:
                for row in method.reply_markup.inline_keyboard:
                    if any(button.url == "tg://user?id=222" for button in row):
                        raise TelegramBadRequest(method=method, message="Bad Request: BUTTON_USER_PRIVACY_RESTRICTED")
            return await make_request(bot, method, timeout=timeout)

        monkeypatch.setattr(self.session, "make_request", reject_id_link)
        await self.click(Action.VIEW, user_id=222)
        rows = self.last_message().reply_markup.inline_keyboard
        assert len(rows) == 2
        assert UserAction.unpack(rows[0][0].callback_data).action == Action.REVOKE
        await self.click(Action.REVOKE, user_id=222)
        assert await self.db.get_user(222) is None

    async def test_page_navigation_and_revoke_last_user_on_page(self):
        for user_id in range(200, 206):
            await self.db.add_user(user_id, active=True)
        await self.send("/users")
        markup = self.last_message().reply_markup
        assert len(markup.inline_keyboard) == 6
        assert UserAction.unpack(markup.inline_keyboard[-1][-1].callback_data).page == 1
        await self.click(Action.LIST, page=1)
        assert self.last_message().reply_markup.inline_keyboard[0][0].text == "205"
        assert UserAction.unpack(self.last_message().reply_markup.inline_keyboard[0][0].callback_data).user_id == 205
        await self.click(Action.REVOKE, user_id=205, page=1)
        assert "Пользователи с доступом: 5" in self.last_message().text
        assert len(self.last_message().reply_markup.inline_keyboard) == 5

    @pytest.mark.parametrize(
        ("command", "active", "action"),
        [
            ("/users", True, Action.VIEW),
            ("/requests", False, Action.REQUEST),
        ],
    )
    async def test_list_buttons_show_username_or_name_and_always_id(self, command, active, action):
        await self.db.add_user(472186134, active=active)
        full_name = "Алексей Резников с длинным именем <тест> & проверка"
        await self.db.update_profile(472186134, "reznikoff", full_name)
        await self.db.add_user(34512312312, active=active)
        await self.db.update_profile(34512312312, None, "Анна Иванова")
        await self.db.add_user(98098098098, active=active)
        await self.send(command)
        message = self.last_message()
        expected = ["@reznikoff · 472186134", "Анна Иванова · 34512312312", "98098098098"]
        assert message.text == ("Пользователи с доступом: 3" if active else "Ожидают одобрения: 3")
        assert message.parse_mode is None
        rows = message.reply_markup.inline_keyboard
        assert all(len(row) == 1 for row in rows)
        buttons = [row[0] for row in rows]
        assert [button.text for button in buttons] == expected
        for button, user_id in zip(buttons, [472186134, 34512312312, 98098098098], strict=True):
            data = UserAction.unpack(button.callback_data)
            assert (data.action, data.user_id, data.page) == (action, user_id, 0)
        await self.click(action, user_id=472186134)
        await self.click(Action.LIST if active else Action.REQUESTS)
        message = self.last_message()
        assert [row[0].text for row in message.reply_markup.inline_keyboard] == expected
        assert message.parse_mode is None

    async def test_revoke_notification_is_the_same_when_access_is_already_revoked(self):
        await self.db.add_user(222, active=True)
        for _ in range(2):
            self.session.calls.clear()
            await self.click(Action.REVOKE, user_id=222)
            answers = [call for call in self.session.calls if isinstance(call, AnswerCallbackQuery)]
            assert len(answers) == 1
            assert answers[0].text == "Доступ отозван"
            assert await self.db.get_user(222) is None

    @pytest.mark.parametrize("payload", ["users:revoke:222:0", "users:unknown:222:0"])
    async def test_callback_payload_validation(self, payload):
        await self.db.add_user(222, active=True)
        query = CallbackQuery(
            id="payload",
            from_user=User(id=111, is_bot=False, first_name="Admin"),
            chat_instance="fixture",
            message=Message(message_id=100, date=datetime.now(UTC), chat=Chat(id=111, type="private"), text="Users"),
            data=payload,
        )
        await self.dp.feed_update(self.bot, Update(update_id=1, callback_query=query), database=self.db)
        if payload == "users:revoke:222:0":
            assert await self.db.get_user(222) is None
        else:
            assert await self.db.get_user(222) is not None
            assert self.session.calls == []

    async def test_menu_contains_management_commands_only_for_admin_chat(self):
        await configure_commands(self.bot, 111)
        commands = [call for call in self.session.calls if isinstance(call, SetMyCommands)]
        assert len(commands) == 2
        assert commands[0].scope is None
        assert [c.command for c in commands[0].commands] == ["start"]
        assert commands[1].scope.chat_id == 111
        assert [c.command for c in commands[1].commands] == ["start", "add", "users", "requests", "stats"]

    async def test_stats_summary_refresh_and_user_card_share_compact_format(self):
        await self.db.add_user(222, active=True)
        await self.db.record_transcription(222, 222, 1, created_at=datetime(2000, 1, 1, tzinfo=UTC), success=True)
        await self.db.record_transcription(222, 222, 2, created_at=datetime.now(UTC), success=False)
        await self.send("/stats")
        summary = self.last_message()
        assert "Статистика бота" in summary.text
        assert "За всё время</b>\nВсего: 2 · ✅ 1 · ❌ 1" in summary.text
        assert "Всего: 1 · ✅ 0 · ❌ 1" in summary.text
        buttons = [b for row in summary.reply_markup.inline_keyboard for b in row]
        assert [b.text for b in buttons] == ["По пользователям", "Обновить"]
        refresh = buttons[1].callback_data
        await self.db.record_transcription(222, 222, 3, created_at=datetime.now(UTC), success=True)
        await self.click_stats(refresh)
        assert isinstance(self.last_message(), EditMessageText)
        assert "Всего: 3 · ✅ 2 · ❌ 1" in self.last_message().text
        await self.click(Action.VIEW, user_id=222)
        assert "Всего: 3 · ✅ 2 · ❌ 1" in self.last_message().text
        assert "Всего: 2 · ✅ 1 · ❌ 1" in self.last_message().text

    async def test_user_stats_pages_have_five_people_and_no_user_buttons(self):
        now = datetime.now(UTC)
        for user_id in range(200, 211):
            await self.db.add_user(user_id, active=True)
            await self.db.update_profile(user_id, f"user{user_id}", f"User {user_id}")
            await self.db.record_transcription(user_id, user_id, 1, created_at=now, success=True)
        await self.db.remove_user(200)
        await self.click_stats()
        first = self.last_message()
        assert "Пользователи 1–5 из 11" in first.text
        assert "<b>200</b>" in first.text
        assert "@user204" in first.text
        assert "@user205" not in first.text
        assert first.text.count("Всего: 1 · ✅ 1 · ❌ 0") == 5
        rows = first.reply_markup.inline_keyboard
        assert len(rows) == 3
        assert [b.text for b in rows[1]] == ["1 / 3", "Далее ▶"]
        assert all(b.callback_data.startswith("stats:") for row in rows for b in row)
        assert all(b.url is None and not b.text.startswith("@") for row in rows for b in row)
        await self.click_stats(rows[1][-1].callback_data)
        second = self.last_message()
        assert "Пользователи 6–10 из 11" in second.text
        assert second.text.count("Всего: 1 · ✅ 1 · ❌ 0") == 5
        await self.click_stats(second.reply_markup.inline_keyboard[1][-1].callback_data)
        last = self.last_message()
        assert "Пользователи 11–11 из 11" in last.text
        assert last.text.count("Всего: 1 · ✅ 1 · ❌ 0") == 1
        await self.click_stats(last.reply_markup.inline_keyboard[0][1].callback_data)
        all_time = self.last_message()
        assert "За всё время" in all_time.text
        assert "Пользователи 1–5 из 11" in all_time.text
        await self.click_stats(all_time.reply_markup.inline_keyboard[-1][0].callback_data)
        assert "Статистика бота" in self.last_message().text

    async def test_stats_empty_period_and_noop(self):
        await self.click_stats("stats:users:1:99")
        message = self.last_message()
        assert "За этот период обработок нет." in message.text
        assert len(message.reply_markup.inline_keyboard) == 2
        assert "В обработке" not in message.text
        self.session.calls.clear()
        await self.click_stats("stats:noop:1:0")
        assert len(self.session.calls) == 1
        assert isinstance(self.session.calls[0], AnswerCallbackQuery)

    @pytest.mark.parametrize(
        "sender,chat_type,inline", [(222, "private", False), (111, "group", False), (111, "private", True)]
    )
    async def test_stats_callbacks_require_admin_private_chat(self, sender, chat_type, inline):
        await self.click_stats(sender=sender, chat_type=chat_type, inline=inline)
        assert self.session.calls == []

    async def test_stats_escapes_user_names(self):
        await self.db.add_user(222, active=True)
        await self.db.update_profile(222, None, "Анна <admin> & тест")
        await self.db.record_transcription(222, 222, 1, created_at=datetime.now(UTC), success=True)
        await self.click_stats()
        assert "Анна &lt;admin&gt; &amp; тест" in self.last_message().text
        assert self.last_message().parse_mode == "HTML"

    async def test_menu_setup_allows_admin_who_has_not_started_bot_yet(self, caplog):

        class NoAdminChatSession(TelegramSession):
            async def make_request(self, bot, method, timeout=None):
                if isinstance(method, SetMyCommands) and method.scope is not None:
                    raise TelegramBadRequest(method=method, message="Bad Request: chat not found")
                return await super().make_request(bot, method, timeout=timeout)

        bot = Bot("123456789:TEST", session=NoAdminChatSession())
        try:
            with caplog.at_level(level="WARNING", logger="admin"):
                await configure_commands(bot, 111)
            assert [c.command for c in bot.session.calls[0].commands] == ["start"]
        finally:
            await bot.session.close()

    async def test_inline_callback_without_chat_is_rejected(self):
        await self.db.add_user(222, active=True)
        query = CallbackQuery(
            id="inline",
            from_user=User(id=111, is_bot=False, first_name="Admin"),
            chat_instance="fixture",
            inline_message_id="inline-message",
            data=UserAction(action=Action.REVOKE, user_id=222).pack(),
        )
        await self.dp.feed_update(self.bot, Update(update_id=1, callback_query=query), database=self.db)
        assert await self.db.get_user(222) is not None
        assert self.session.calls == []
