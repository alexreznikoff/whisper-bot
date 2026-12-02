import logging
import sys

from aiogram.types import User


class UserFormatter(logging.Formatter):
    @staticmethod
    def _format_arg(arg):
        if isinstance(arg, User):
            name = f"@{arg.username}" if arg.username else arg.full_name
            return f"User({arg.id}, {name})"
        return arg

    def format(self, record: logging.LogRecord) -> str:
        if record.args:
            if isinstance(record.args, tuple):
                record.args = tuple(self._format_arg(a) for a in record.args)
            elif isinstance(record.args, dict):
                record.args = {k: self._format_arg(v) for k, v in record.args.items()}
        return super().format(record)


def configure_logging(level: str) -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        UserFormatter(
            fmt="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )
    logging.basicConfig(level=level.upper(), handlers=[handler])
