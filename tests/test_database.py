import asyncio
import tempfile

from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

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
            assert tables == ["alembic_version", "transcriptions", "users"]
            assert await connection.scalar(text("SELECT version_num FROM alembic_version")) == "0003"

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
        for user_id in range(200, 206):
            await self.db.add_user(user_id, active=True)
        page = await self.db.list_users(1)
        assert (page.total, page.pages, page.page) == (6, 2, 1)
        assert [u.telegram_id for u in page.users] == [205]
        await self.db.remove_user(205)
        page = await self.db.list_users(1)
        assert (page.total, page.pages, page.page) == (5, 1, 0)
        assert [u.telegram_id for u in page.users] == list(range(200, 205))

    @pytest.mark.parametrize("active", [True, False])
    async def test_default_pages_contain_five_users(self, active):
        for user_id in range(200, 211):
            await self.db.add_user(user_id, active=active)
        first = await self.db.list_users(0, active=active)
        last = await self.db.list_users(2, active=active)
        assert (first.total, first.pages, len(first.users)) == (11, 3, 5)
        assert [u.telegram_id for u in last.users] == [210]

    async def test_stats_use_moscow_month_and_keep_history_after_revoke_and_restart(self):
        await self.db.add_user(222, active=True)
        for message_id, (created_at, success) in enumerate(
            [
                (datetime(2026, 11, 30, 20, 59, 59, tzinfo=UTC), True),
                (datetime(2026, 11, 30, 21, tzinfo=UTC), False),
                (datetime(2026, 12, 31, 20, 59, 59, tzinfo=UTC), True),
                (datetime(2026, 12, 31, 21, tzinfo=UTC), True),
            ],
            start=1,
        ):
            await self.db.record_transcription(222, 222, message_id, created_at=created_at, success=success)
        await self.db.record_transcription(333, 333, 1, created_at=datetime(2026, 12, 4, tzinfo=UTC), success=False)
        await self.db.remove_user(222)
        await self.db.close()
        self.db = Database(self.path)
        await self.db.migrate()
        summary = await self.db.get_stats(user_id=222, now=datetime(2026, 12, 4, tzinfo=UTC))
        assert (summary.all_time.total, summary.all_time.successful, summary.all_time.failed) == (4, 3, 1)
        assert (summary.month.total, summary.month.successful, summary.month.failed) == (2, 1, 1)
        assert summary.month_label == "Декабрь 2026"
        january = await self.db.get_stats(user_id=222, now=datetime(2027, 1, 1, tzinfo=UTC))
        assert (january.month.total, january.month.successful, january.month.failed) == (1, 1, 0)
        assert january.month_label == "Январь 2027"
        global_stats = await self.db.get_stats(now=datetime(2026, 12, 4, tzinfo=UTC))
        assert (global_stats.all_time.total, global_stats.all_time.failed) == (5, 2)
        assert (global_stats.month.total, global_stats.month.failed) == (3, 2)

    async def test_completed_message_is_counted_once_and_chats_are_distinct(self):
        created_at = datetime(2026, 12, 4, tzinfo=UTC)
        await asyncio.gather(
            *(self.db.record_transcription(222, 222, 10, created_at=created_at, success=True) for _ in range(4))
        )
        await self.db.record_transcription(222, 222, 10, created_at=created_at, success=False)
        await self.db.record_transcription(222, -100, 10, created_at=created_at, success=False)
        stats = await self.db.get_stats(user_id=222, now=created_at)
        assert (stats.all_time.total, stats.all_time.successful, stats.all_time.failed) == (2, 1, 1)

    async def test_report_sorts_and_paginates_in_database_including_deleted_users(self):
        now = datetime(2026, 12, 4, tzinfo=UTC)
        for index, user_id in enumerate(range(200, 211), start=1):
            await self.db.add_user(user_id, active=True)
            await self.db.update_profile(user_id, f"user{user_id}", f"User {user_id}")
            for message_id in range(index):
                await self.db.record_transcription(user_id, user_id, message_id, created_at=now, success=True)
        await self.db.remove_user(210)
        first = await self.db.list_user_stats(0, now=now)
        assert (first.total, first.pages, first.page) == (11, 3, 0)
        assert [u.user_id for u in first.users] == [210, 209, 208, 207, 206]
        assert first.users[0].username is None
        assert first.users[0].counts.total == 11
        last = await self.db.list_user_stats(99, now=now)
        assert (last.page, last.pages) == (2, 3)
        assert [u.user_id for u in last.users] == [200]
        assert last.users[0].username == "user200"
        empty = await self.db.list_user_stats(10, now=datetime(2027, 1, 2, tzinfo=UTC))
        assert (empty.users, empty.total, empty.page, empty.pages) == ([], 0, 0, 1)
        all_time = await self.db.list_user_stats(0, monthly=False, now=datetime(2027, 1, 2, tzinfo=UTC))
        assert all_time.total == 11

    async def test_stats_sort_ties_by_id_and_missing_user_has_zero_counts(self):
        now = datetime(2026, 12, 4, tzinfo=UTC)
        for user_id in [333, 222]:
            await self.db.record_transcription(user_id, user_id, 1, created_at=now, success=False)
        result = await self.db.list_user_stats(0, now=now)
        assert [u.user_id for u in result.users] == [222, 333]
        assert [(u.counts.total, u.counts.successful, u.counts.failed) for u in result.users] == [(1, 0, 1), (1, 0, 1)]
        missing = await self.db.get_stats(user_id=999, now=now)
        assert (missing.all_time.total, missing.month.total) == (0, 0)

    @pytest.mark.parametrize(
        ("timezone", "expected"),
        [("Europe/Moscow", (3, 1, 2)), ("UTC", (2, 1, 1)), ("America/New_York", (2, 2, 0))],
    )
    async def test_configured_timezone_controls_summary_and_report_including_dst(self, timezone, expected):
        await self.db.close()
        self.db = Database(self.path, timezone=ZoneInfo(timezone))
        events = [
            (datetime(2026, 2, 28, 22, tzinfo=UTC), False),
            (datetime(2026, 3, 1, 4, 59, tzinfo=UTC), False),
            (datetime(2026, 3, 1, 5, tzinfo=UTC), True),
            (datetime(2026, 4, 1, 3, 59, tzinfo=UTC), True),
            (datetime(2026, 4, 1, 4, tzinfo=UTC), False),
        ]
        for message_id, (created_at, success) in enumerate(events):
            await self.db.record_transcription(222, 222, message_id, created_at=created_at, success=success)
        now = datetime(2026, 3, 15, tzinfo=UTC)
        summary = await self.db.get_stats(now=now)
        assert (summary.month.total, summary.month.successful, summary.month.failed) == expected
        assert (summary.all_time.total, summary.all_time.successful, summary.all_time.failed) == (5, 2, 3)
        assert summary.month_label == "Март 2026"
        report = await self.db.list_user_stats(0, now=now)
        counts = report.users[0].counts
        assert (counts.total, counts.successful, counts.failed) == expected
        assert report.period_label == "Март 2026"

    async def test_month_label_uses_configured_timezone_at_month_boundary(self):
        await self.db.close()
        self.db = Database(self.path, timezone=ZoneInfo("America/New_York"))
        now = datetime(2026, 3, 1, 2, tzinfo=UTC)
        assert (await self.db.get_stats(now=now)).month_label == "Февраль 2026"
        assert (await self.db.list_user_stats(0, now=now)).period_label == "Февраль 2026"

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
