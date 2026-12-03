import asyncio

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import URL, BigInteger, Boolean, CheckConstraint, DateTime, Integer, Text, false, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.config import MAX_USER_ID

DB_PATH = Path(__file__).resolve().parents[1] / "data" / "whisperbot.db"


class Base(DeclarativeBase):
    pass


class BotUser(Base):
    __tablename__ = "users"
    __table_args__ = (CheckConstraint("telegram_id > 0", name="positive_telegram_id"),)

    telegram_id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer(), "sqlite"), primary_key=True, autoincrement=False
    )
    username: Mapped[str | None] = mapped_column(Text)
    full_name: Mapped[str | None] = mapped_column(Text)
    active: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    added_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.current_timestamp())


def database_url(path: Path) -> URL:
    return URL.create("sqlite+aiosqlite", database=str(path.resolve()))


@dataclass(frozen=True)
class UserPage:
    users: list[BotUser]
    total: int
    page: int
    pages: int


class Database:
    def __init__(self, path: Path = DB_PATH):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.engine = create_async_engine(database_url(path), connect_args={"autocommit": False, "timeout": 5})
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self._write_lock = asyncio.Lock()

    @asynccontextmanager
    async def _write_session(self) -> AsyncGenerator[AsyncSession]:
        async with self._write_lock, self.sessions.begin() as session:
            yield session

    async def migrate(self) -> None:
        cfg = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))

        def upgrade(connection):
            cfg.attributes["connection"] = connection
            command.upgrade(cfg, "head")

        async with self.engine.begin() as connection:
            await connection.run_sync(upgrade)

    async def close(self) -> None:
        await self.engine.dispose()

    async def has_access(self, user_id: int, admin_id: int) -> bool:
        if user_id == admin_id:
            return True
        user = await self.get_user(user_id)
        return user is not None and user.active

    async def get_user(self, user_id: int) -> BotUser | None:
        async with self.sessions() as session:
            return await session.get(BotUser, user_id)

    async def add_user(self, user_id: int, *, active: bool = False) -> bool:
        if not 0 < user_id <= MAX_USER_ID:
            raise ValueError("Некорректный Telegram ID")
        async with self._write_session() as session:
            user = await session.get(BotUser, user_id)
            if user is not None:
                if active and not user.active:
                    user.active = True
                    return True
                return False
            session.add(BotUser(telegram_id=user_id, active=active))
            return True

    async def activate_user(self, user_id: int) -> bool:
        async with self._write_session() as session:
            user = await session.get(BotUser, user_id)
            if user is None or user.active:
                return False
            user.active = True
            return True

    async def remove_user(self, user_id: int) -> bool:
        async with self._write_session() as session:
            user = await session.get(BotUser, user_id)
            if user is None:
                return False
            await session.delete(user)
            return True

    async def update_profile(self, user_id: int, username: str | None, full_name: str) -> None:
        async with self._write_session() as session:
            user = await session.get(BotUser, user_id)
            if user is not None:
                user.username = username
                user.full_name = full_name

    async def list_users(self, page: int, *, active: bool = True, page_size: int = 8) -> UserPage:
        async with self.sessions() as session:
            status = BotUser.active.is_(active)
            total = (await session.execute(select(func.count()).select_from(BotUser).where(status))).scalar_one()
            pages = max(1, (total + page_size - 1) // page_size)
            page = max(0, min(page, pages - 1))
            query = (
                select(BotUser).where(status).order_by(BotUser.telegram_id).offset(page * page_size).limit(page_size)
            )
            users = list(await session.scalars(query))
            return UserPage(users, total, page, pages)
