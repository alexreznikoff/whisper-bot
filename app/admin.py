import logging

from enum import StrEnum
from html import escape

from aiogram import Bot, F, Router
from aiogram.enums import ChatType, ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BotCommand,
    BotCommandScopeChat,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from app.config import MAX_USER_ID
from app.database import Database
from app.statistics import PAGE_SIZE, format_counts, format_summary

logger = logging.getLogger(__name__)

INVALID_TELEGRAM_ID_MESSAGE = "Некорректный Telegram ID. Пришли корректный ID или нажми «Отмена»."


async def configure_commands(bot: Bot, admin_id: int) -> None:
    await bot.set_my_commands([BotCommand(command="start", description="Начать работу")])
    await configure_admin_commands(bot, admin_id)


async def configure_admin_commands(bot: Bot, admin_id: int) -> None:
    try:
        await bot.set_my_commands(
            [
                BotCommand(command="start", description="Начать работу"),
                BotCommand(command="add", description="Добавить пользователя"),
                BotCommand(command="users", description="Пользователи"),
                BotCommand(command="requests", description="Заявки на доступ"),
                BotCommand(command="stats", description="Статистика"),
            ],
            scope=BotCommandScopeChat(chat_id=admin_id),
        )
    except TelegramBadRequest as error:
        if "chat not found" not in str(error).lower():
            raise
        logger.warning("Чат администратора не найден. Меню появится после команды /start.")


class AddUser(StatesGroup):
    waiting_for_id = State()


class Action(StrEnum):
    CANCEL = "cancel"
    NOOP = "noop"
    LIST = "list"
    VIEW = "view"
    REVOKE = "revoke"
    REQUESTS = "requests"
    REQUEST = "request"
    ACTIVATE = "activate"


class UserAction(CallbackData, prefix="users"):
    action: Action
    user_id: int = 0
    page: int = 0


class StatsAction(StrEnum):
    SUMMARY = "summary"
    USERS = "users"
    NOOP = "noop"


class StatsCallback(CallbackData, prefix="stats"):
    action: StatsAction
    monthly: bool = True
    page: int = 0


def stats_button(text: str, action: StatsAction, *, monthly: bool = True, page: int = 0) -> InlineKeyboardButton:
    return InlineKeyboardButton(
        text=text, callback_data=StatsCallback(action=action, monthly=monthly, page=page).pack()
    )


async def show_stats(message: Message, database: Database, *, edit=False):
    summary = await database.get_stats()
    text = f"<b>Статистика бота</b>\n\n{format_summary(summary)}"
    markup = InlineKeyboardMarkup(
        inline_keyboard=[
            [stats_button("По пользователям", StatsAction.USERS)],
            [stats_button("Обновить", StatsAction.SUMMARY)],
        ]
    )
    if edit:
        await edit_message(message, text, reply_markup=markup, parse_mode=ParseMode.HTML)
    else:
        await message.answer(text, reply_markup=markup, parse_mode=ParseMode.HTML)


async def show_user_stats(message: Message, database: Database, page: int = 0, *, monthly=True):
    result = await database.list_user_stats(page, monthly=monthly)
    lines = ["<b>Статистика по пользователям</b>", f"<b>{result.period_label}</b>"]
    if result.total:
        first = result.page * PAGE_SIZE + 1
        last = first + len(result.users) - 1
        lines.append(f"Пользователи {first}–{last} из {result.total}")
        for user in result.users:
            identity = f"@{user.username}" if user.username else " ".join((user.full_name or "").split())
            lines.extend(["", f"<b>{escape(identity or str(user.user_id))}</b>", format_counts(user.counts)])
    else:
        lines.extend(["", "За этот период обработок нет."])
    rows = [
        [
            stats_button("✓ Этот месяц" if monthly else "Этот месяц", StatsAction.USERS),
            stats_button("Всё время" if monthly else "✓ Всё время", StatsAction.USERS, monthly=False),
        ]
    ]
    if result.pages > 1:
        navigation = []
        if result.page:
            navigation.append(stats_button("◀ Назад", StatsAction.USERS, monthly=monthly, page=result.page - 1))
        navigation.append(stats_button(f"{result.page + 1} / {result.pages}", StatsAction.NOOP))
        if result.page + 1 < result.pages:
            navigation.append(stats_button("Далее ▶", StatsAction.USERS, monthly=monthly, page=result.page + 1))
        rows.append(navigation)
    rows.append([stats_button("Назад к сводке", StatsAction.SUMMARY)])
    await edit_message(
        message, "\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode=ParseMode.HTML
    )


def button(text: str, action: Action, *, user_id: int = 0, page: int = 0) -> InlineKeyboardButton:
    return InlineKeyboardButton(
        text=text,
        callback_data=UserAction(action=action, user_id=user_id, page=page).pack(),
    )


async def show_users(message: Message, database: Database, admin_id: int, page: int = 0, *, active=True, edit=False):
    result = await database.list_users(page, active=active)
    list_action = Action.LIST if active else Action.REQUESTS
    view_action = Action.VIEW if active else Action.REQUEST
    rows = []
    for user in result.users:
        name = " ".join((user.full_name or "").split())
        identity = f"@{user.username}" if user.username else name
        label = f"{identity} · {user.telegram_id}" if identity else str(user.telegram_id)
        if user.telegram_id == admin_id:
            label = f"👑 {label}"
        rows.append([button(label, view_action, user_id=user.telegram_id, page=result.page)])
    if result.pages > 1:
        navigation = []
        if result.page:
            navigation.append(button("◀ Назад", list_action, page=result.page - 1))
        navigation.append(button(f"{result.page + 1} / {result.pages}", Action.NOOP))
        if result.page + 1 < result.pages:
            navigation.append(button("Далее ▶", list_action, page=result.page + 1))
        rows.append(navigation)

    text = f"Пользователи с доступом: {result.total}" if active else f"Ожидают одобрения: {result.total}"
    if not result.total:
        text += (
            "\n\nСписок пуст. Выберите /add в меню, чтобы добавить пользователя." if active else "\n\nНовых заявок нет."
        )
    markup = InlineKeyboardMarkup(inline_keyboard=rows) if rows else None
    if edit:
        await edit_message(message, text, reply_markup=markup, parse_mode=None)
    else:
        await message.answer(text, reply_markup=markup, parse_mode=None)


async def edit_message(message: Message, text: str, **kwargs):
    try:
        await message.edit_text(text, **kwargs)
    except TelegramBadRequest as error:
        if "message is not modified" not in str(error).lower():
            raise


async def _cancel(query: CallbackQuery, message: Message, state: FSMContext) -> None:
    await state.clear()
    await query.answer()
    await edit_message(message, "Действие отменено.", reply_markup=None)


async def _noop(query: CallbackQuery) -> None:
    await query.answer()


async def _list_users(
    query: CallbackQuery,
    message: Message,
    state: FSMContext,
    callback_data: UserAction,
    database: Database,
    admin_id: int,
) -> None:
    await state.clear()
    await query.answer()
    await show_users(
        message, database, admin_id, callback_data.page, active=callback_data.action == Action.LIST, edit=True
    )


async def _validate_user_id(query: CallbackQuery, user_id: int) -> bool:
    if not 0 < user_id <= MAX_USER_ID:
        await query.answer("Некорректный ID.", show_alert=True)
        return False
    return True


async def _revoke_user(
    query: CallbackQuery,
    message: Message,
    state: FSMContext,
    callback_data: UserAction,
    database: Database,
    admin_id: int,
) -> None:
    user_id = callback_data.user_id
    if user_id == admin_id:
        await query.answer("У администратора всегда есть доступ.", show_alert=True)
        return
    if not await _validate_user_id(query, user_id):
        return
    await state.clear()
    removed = await database.remove_user(user_id)
    if removed:
        logger.info("Доступ пользователя %s отозван", user_id)
    await query.answer("Доступ отозван")
    await show_users(message, database, admin_id, callback_data.page, edit=True)


async def _view_user(
    query: CallbackQuery,
    message: Message,
    state: FSMContext,
    callback_data: UserAction,
    database: Database,
    admin_id: int,
) -> None:
    user_id = callback_data.user_id
    if not await _validate_user_id(query, user_id):
        return
    await state.clear()
    user = await database.get_user(user_id)
    active = callback_data.action == Action.VIEW
    if user is None or user.active != active:
        await query.answer("У пользователя уже нет доступа." if active else "Заявка уже обработана.")
        await show_users(message, database, admin_id, callback_data.page, active=active, edit=True)
        return

    name = escape(user.full_name or "Пользователь")
    if user_id == admin_id:
        name = f"👑 {name}"
    lines = [name]
    if user.username:
        lines.append(f"@{escape(user.username)}")
    lines.append(f"Telegram ID: <code>{user.telegram_id}</code>")
    summary = await database.get_stats(user_id=user_id)
    lines.extend(["", format_summary(summary)])
    if user.username:
        link = InlineKeyboardButton(text="Открыть чат", url=f"https://t.me/{user.username}")
    else:
        link = InlineKeyboardButton(text="Открыть профиль", url=f"tg://user?id={user.telegram_id}")
    rows = [[link]]
    if user_id != admin_id:
        rows.append(
            [
                button(
                    "Отозвать доступ" if active else "Активировать",
                    Action.REVOKE if active else Action.ACTIVATE,
                    user_id=user_id,
                    page=callback_data.page,
                )
            ]
        )
    rows.append([button("Назад к списку", Action.LIST if active else Action.REQUESTS, page=callback_data.page)])
    markup = InlineKeyboardMarkup(inline_keyboard=rows)
    await query.answer()
    text = "\n".join(lines)
    try:
        await edit_message(message, text, reply_markup=markup, parse_mode=ParseMode.HTML)
    except TelegramBadRequest:
        if user.username:
            raise
        # ID links can be rejected when Telegram cannot resolve the user or disallows the mention.
        markup = InlineKeyboardMarkup(inline_keyboard=rows[1:])
        await edit_message(message, text, reply_markup=markup, parse_mode=ParseMode.HTML)


async def _activate_user(
    query: CallbackQuery,
    message: Message,
    state: FSMContext,
    callback_data: UserAction,
    database: Database,
    admin_id: int,
) -> None:
    if not await _validate_user_id(query, callback_data.user_id):
        return
    await state.clear()
    activated = await database.activate_user(callback_data.user_id)
    if activated:
        logger.info("Доступ пользователя %s одобрен", callback_data.user_id)
    await query.answer("Доступ разрешён" if activated else "Заявка уже обработана")
    await show_users(message, database, admin_id, callback_data.page, active=False, edit=True)


def create_admin_router(admin_id: int) -> Router:
    router = Router(name="admin")
    router.message.filter(F.chat.type == ChatType.PRIVATE, F.from_user.id == admin_id)

    @router.message(Command("add"))
    async def begin_add(message: Message, state: FSMContext):
        await state.set_state(AddUser.waiting_for_id)
        await message.answer(
            "Пришли Telegram ID пользователя.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[button("Отмена", Action.CANCEL)]]),
        )

    @router.message(Command("users"))
    async def users(message: Message, state: FSMContext, database: Database):
        await state.clear()
        user = message.from_user
        if user is not None:
            await database.update_profile(user.id, user.username, user.full_name)
        await show_users(message, database, admin_id)

    @router.message(Command("requests"))
    async def requests(message: Message, state: FSMContext, database: Database):
        await state.clear()
        user = message.from_user
        if user is not None:
            await database.update_profile(user.id, user.username, user.full_name)
        await show_users(message, database, admin_id, active=False)

    @router.message(Command("cancel"))
    async def cancel(message: Message, state: FSMContext):
        await state.clear()
        await message.answer("Действие отменено.")

    @router.message(Command("stats"))
    async def statistics(message: Message, state: FSMContext, database: Database):
        await state.clear()
        user = message.from_user
        if user is not None:
            await database.update_profile(user.id, user.username, user.full_name)
        await show_stats(message, database)

    @router.message(AddUser.waiting_for_id)
    async def receive_id(message: Message, state: FSMContext, database: Database):
        text = (message.text or "").strip()
        if not (text.isascii() and text.isdecimal() and len(text) <= 19):
            await message.answer(INVALID_TELEGRAM_ID_MESSAGE)
            return
        user_id = int(text)
        if not 0 < user_id <= MAX_USER_ID:
            await message.answer(INVALID_TELEGRAM_ID_MESSAGE)
            return
        added = await database.add_user(user_id, active=True)
        user = message.from_user
        if user is not None and user_id == user.id:
            await database.update_profile(user.id, user.username, user.full_name)
        await state.clear()
        if added:
            logger.info("Пользователь %s добавлен", user_id)
            await message.answer(f"Пользователь {user_id} добавлен.")
        else:
            await message.answer(f"У пользователя {user_id} уже есть доступ.")

    @router.callback_query(UserAction.filter())
    async def handle_action(
        query: CallbackQuery,
        callback_data: UserAction,
        database: Database,
        state: FSMContext | None = None,
    ):
        message = query.message
        if query.from_user.id != admin_id or message is None or message.chat.type != ChatType.PRIVATE or state is None:
            return
        if not isinstance(message, Message):
            await query.answer("Сообщение устарело. Открой /users заново.", show_alert=True)
            return

        if callback_data.action in {
            Action.LIST,
            Action.VIEW,
            Action.REVOKE,
            Action.REQUESTS,
            Action.REQUEST,
            Action.ACTIVATE,
        }:
            user = query.from_user
            await database.update_profile(user.id, user.username, user.full_name)

        match callback_data.action:
            case Action.CANCEL:
                await _cancel(query, message, state)
            case Action.NOOP:
                await _noop(query)
            case Action.LIST | Action.REQUESTS:
                await _list_users(query, message, state, callback_data, database, admin_id)
            case Action.VIEW | Action.REQUEST:
                await _view_user(query, message, state, callback_data, database, admin_id)
            case Action.REVOKE:
                await _revoke_user(query, message, state, callback_data, database, admin_id)
            case Action.ACTIVATE:
                await _activate_user(query, message, state, callback_data, database, admin_id)

    @router.callback_query(StatsCallback.filter())
    async def handle_stats_action(
        query: CallbackQuery,
        callback_data: StatsCallback,
        database: Database,
        state: FSMContext | None = None,
    ):
        message = query.message
        if query.from_user.id != admin_id or message is None or message.chat.type != ChatType.PRIVATE or state is None:
            return
        if not isinstance(message, Message):
            await query.answer("Сообщение устарело. Открой /stats заново.", show_alert=True)
            return
        if callback_data.action == StatsAction.NOOP:
            await query.answer()
            return
        await state.clear()
        user = query.from_user
        await database.update_profile(user.id, user.username, user.full_name)
        await query.answer()
        match callback_data.action:
            case StatsAction.SUMMARY:
                await show_stats(message, database, edit=True)
            case StatsAction.USERS:
                await show_user_stats(message, database, callback_data.page, monthly=callback_data.monthly)

    return router
