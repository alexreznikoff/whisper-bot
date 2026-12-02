import asyncio

from aiogram import BaseMiddleware, Dispatcher
from aiogram.enums import ChatType
from aiogram.types import CallbackQuery, Message

from app.admin import create_admin_router


class AdminDialogMiddleware(BaseMiddleware):
    def __init__(self, admin_id: int):
        self.admin_id = admin_id
        self.lock = asyncio.Lock()

    async def __call__(self, handler, event: Message | CallbackQuery, data):
        message = event if isinstance(event, Message) else event.message
        user = event.from_user
        if (
            user is None
            or user.id != self.admin_id
            or message is None
            or message.chat.type != ChatType.PRIVATE
            or isinstance(event, Message)
            and (event.voice or event.video_note or event.audio)
        ):
            return await handler(event, data)

        async with self.lock:
            # The FSM middleware loaded raw_state before this lock; refresh it
            # before handler filters so waiting updates see completed transitions.
            state = data.get("state")
            if state is not None:
                data["raw_state"] = await state.get_state()
            return await handler(event, data)


def create_dispatcher(admin_id: int) -> Dispatcher:
    dispatcher = Dispatcher()
    dialog = AdminDialogMiddleware(admin_id)
    dispatcher.message.outer_middleware(dialog)
    dispatcher.callback_query.outer_middleware(dialog)
    dispatcher.include_router(create_admin_router(admin_id))
    return dispatcher
