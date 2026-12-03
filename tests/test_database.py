import asyncio
import tempfile

from collections.abc import AsyncGenerator
from pathlib import Path

import pytest

from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

from app.database import Database


async def test_first_start_creates_database_and_restart_preserves_users(tmp_path):
    path = tmp_path / "data" / "whisperbot.db"
    assert not path.parent.exists()
    database = Database(path)
    try:
        await database.migrate()
        assert path.is_file()
        assert await database.add_user(222, active=True)
    finally:
        await database.close()

    database = Database(path)
    try:
        await database.migrate()
        assert await database.get_user(222) is not None
    finally:
        await database.close()


class TestDatabase:
    @pytest.fixture(autouse=True)
    async def setup(self) -> AsyncGenerator[None]:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "nested" / "whisperbot.db"
        self.db = Database(self.path)
        await self.db.migrate()
        yield
        await self.db.close()
        self.tmp.cleanup()

    async def test_new_users_are_inactive_by_default_and_activation_preserves_profile(self):
        assert await self.db.add_user(222)
        await self.db.update_profile(222, "anna", "Анна")
        user = await self.db.get_user(222)
        assert user.active is False
        assert not await self.db.has_access(222, 111)
        assert await self.db.has_access(111, 111)
        assert (await self.db.list_users(0)).total == 0
        assert (await self.db.list_users(0, active=False)).total == 1
        assert await self.db.activate_user(222)
        assert not await self.db.activate_user(222)
        assert not await self.db.activate_user(333)
        assert await self.db.get_user(333) is None
        assert not await self.db.add_user(222)
        user = await self.db.get_user(222)
        assert user.active is True
        assert (user.username, user.full_name) == ("anna", "Анна")
        assert await self.db.has_access(222, 111)
        assert (await self.db.list_users(0)).total == 1
        assert (await self.db.list_users(0, active=False)).total == 0

    async def test_concurrent_registration_and_approval_keep_access(self):
        await asyncio.gather(self.db.add_user(222), self.db.add_user(222, active=True))
        assert await self.db.has_access(222, 111)
        assert (await self.db.list_users(0)).total == 1
        assert (await self.db.list_users(0, active=False)).total == 0

    async def test_active_filter_applies_to_count_and_pagination(self):
        for user_id in range(200, 210):
            await self.db.add_user(user_id, active=user_id % 2 == 0)
        for active, expected in [(True, [200, 202, 204, 206, 208]), (False, [201, 203, 205, 207, 209])]:
            page = await self.db.list_users(2, active=active, page_size=2)
            assert (page.total, page.pages, page.page) == (5, 3, 2)
            assert [u.telegram_id for u in page.users] == expected[-1:]

    async def test_upgrade_preserves_existing_access_and_sets_inactive_sql_default(self):
        cfg = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
        async with self.db.engine.begin() as connection:

            def downgrade(c):
                cfg.attributes["connection"] = c
                command.downgrade(cfg, "0001")

            await connection.run_sync(downgrade)
            await connection.execute(text("INSERT INTO users (telegram_id, username) VALUES (222, 'anna')"))
        await self.db.migrate()
        assert await self.db.has_access(222, 111)
        assert (await self.db.get_user(222)).username == "anna"
        async with self.db.engine.begin() as connection:
            await connection.execute(text("INSERT INTO users (telegram_id) VALUES (333)"))
        assert (await self.db.get_user(333)).active is False
        assert not await self.db.has_access(333, 111)
        await self.db.migrate()
        assert not await self.db.has_access(333, 111)

    async def test_migrations_are_repeatable_and_match_models(self):
        await self.db.add_user(222, active=True)
        await self.db.migrate()
        cfg = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
        async with self.db.engine.begin() as connection:
            tables = await connection.run_sync(lambda c: inspect(c).get_table_names())
            assert tables == ["alembic_version", "users"]
            assert await connection.scalar(text("SELECT version_num FROM alembic_version")) == "0002"

            def check(c):
                cfg.attributes["connection"] = c
                command.check(cfg)

            await connection.run_sync(check)
        assert await self.db.has_access(222, 111)

    async def test_default_database_stays_in_project_data_directory(self, tmp_path, monkeypatch):
        project_root = Path(__file__).resolve().parents[1]
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "another.db"))
        monkeypatch.setenv("DATABASE_DIR", str(tmp_path / "other"))
        database = Database()
        try:
            assert database.engine.url.database == str(project_root / "data" / "whisperbot.db")
        finally:
            await database.close()

    async def test_grant_revoke_and_profile_persist_after_reopening(self):
        assert not await self.db.has_access(222, 111)
        assert await self.db.has_access(111, 111)
        assert await self.db.add_user(222, active=True)
        assert not await self.db.add_user(222, active=True)
        await self.db.update_profile(222, "anna", "Анна")
        await self.db.close()
        self.db = Database(self.path)
        user = await self.db.get_user(222)
        assert (user.username, user.full_name) == ("anna", "Анна")
        assert user.added_at is not None
        assert await self.db.remove_user(222)
        assert not await self.db.remove_user(222)
        assert not await self.db.has_access(222, 111)

    async def test_profile_update_does_not_grant_access(self):
        await self.db.update_profile(222, "anna", "Анна")
        assert await self.db.get_user(222) is None

    async def test_concurrent_add_and_remove_are_idempotent(self):
        added = await asyncio.gather(*(self.db.add_user(222, active=True) for _ in range(10)))
        assert added.count(True) == 1
        assert added.count(False) == 9
        assert (await self.db.list_users(0)).total == 1
        removed = await asyncio.gather(*(self.db.remove_user(222) for _ in range(10)))
        assert removed.count(True) == 1
        assert removed.count(False) == 9
        assert await self.db.get_user(222) is None

    async def test_concurrent_profile_updates_are_saved(self):
        for user_id in range(200, 210):
            await self.db.add_user(user_id, active=True)
        await asyncio.gather(
            *(self.db.update_profile(user_id, f"user{user_id}", f"User {user_id}") for user_id in range(200, 210))
        )
        for user_id in range(200, 210):
            user = await self.db.get_user(user_id)
            assert (user.username, user.full_name) == (f"user{user_id}", f"User {user_id}")

    async def test_pagination_clamps_deleted_last_page(self):
        for user_id in range(200, 209):
            await self.db.add_user(user_id, active=True)
        page = await self.db.list_users(1)
        assert (page.total, page.pages, page.page) == (9, 2, 1)
        assert [u.telegram_id for u in page.users] == [208]
        await self.db.remove_user(208)
        page = await self.db.list_users(1)
        assert (page.total, page.pages, page.page) == (8, 1, 0)
        assert [u.telegram_id for u in page.users] == list(range(200, 208))

    async def test_invalid_ids_are_rejected_and_schema_enforces_positive_id(self):
        for user_id in [0, -1, 2**63]:
            with pytest.raises(ValueError):
                await self.db.add_user(user_id)
        async with self.db.engine.begin() as connection:
            with pytest.raises(IntegrityError):
                await connection.execute(text("INSERT INTO users (telegram_id) VALUES (0)"))

    async def test_unknown_revision_stops_upgrade(self):
        async with self.db.engine.begin() as connection:
            await connection.execute(text("UPDATE alembic_version SET version_num='future_revision'"))
        with pytest.raises(Exception, match="future_revision"):
            await self.db.migrate()

    async def test_downgrade_and_reupgrade(self):
        cfg = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
        async with self.db.engine.begin() as connection:

            def downgrade(c):
                cfg.attributes["connection"] = c
                command.downgrade(cfg, "base")

            await connection.run_sync(downgrade)
            tables = await connection.run_sync(lambda c: inspect(c).get_table_names())
            assert tables == ["alembic_version"]
        await self.db.migrate()
        assert await self.db.add_user(222, active=True)
