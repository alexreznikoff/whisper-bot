from dataclasses import dataclass
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

PAGE_SIZE = 5
MONTH_NAMES = (
    "Январь",
    "Февраль",
    "Март",
    "Апрель",
    "Май",
    "Июнь",
    "Июль",
    "Август",
    "Сентябрь",
    "Октябрь",
    "Ноябрь",
    "Декабрь",
)


@dataclass(frozen=True)
class Counts:
    total: int = 0
    successful: int = 0

    @property
    def failed(self) -> int:
        return self.total - self.successful


@dataclass(frozen=True)
class UsageSummary:
    all_time: Counts
    month: Counts
    month_label: str


@dataclass(frozen=True)
class UserStats:
    user_id: int
    username: str | None
    full_name: str | None
    counts: Counts


@dataclass(frozen=True)
class UserStatsPage:
    users: list[UserStats]
    total: int
    page: int
    pages: int
    period_label: str


def month_period(now: datetime | None = None, *, timezone: ZoneInfo) -> tuple[datetime, datetime, str]:
    local = (now or datetime.now(UTC)).astimezone(timezone)
    start = local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = start.replace(year=start.year + 1, month=1) if start.month == 12 else start.replace(month=start.month + 1)
    # SQLite DateTime values are stored as naive UTC throughout the journal.
    return (
        start.astimezone(UTC).replace(tzinfo=None),
        end.astimezone(UTC).replace(tzinfo=None),
        f"{MONTH_NAMES[start.month - 1]} {start.year}",
    )


def format_counts(counts: Counts) -> str:
    return f"Всего: {counts.total} · ✅ {counts.successful} · ❌ {counts.failed}"


def format_summary(summary: UsageSummary) -> str:
    return (
        f"<b>За всё время</b>\n{format_counts(summary.all_time)}\n\n"
        f"<b>{summary.month_label}</b>\n{format_counts(summary.month)}"
    )
