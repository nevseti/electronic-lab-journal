"""Логирование: UUID сессии в каждой строке и ни одного секрета.

UUID лежит в contextvars. asyncio копирует контекст в каждую задачу и в
asyncio.to_thread, поэтому параллельные сессии Telegram и веба не перепутают
свои UUID, и передавать его в каждую функцию руками не нужно.
"""

import logging
import sys
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

NO_SESSION = "-"
_session_id: ContextVar[str] = ContextVar("session_id", default=NO_SESSION)

_FORMAT = "%(asctime)s %(levelname)-7s [%(session_id)s] %(name)s: %(message)s"
# По этому префиксу отличаем свои обработчики от чужих (например, pytest).
_HANDLER_PREFIX = "agent_rag."
# Библиотеки, которые на DEBUG шумят без пользы: запросы к модели мы пишем сами.
# httpcore2 — сетевой слой openai 3.x, httpcore — его предшественник у других библиотек.
_QUIET_LOGGERS = {
    "httpcore": logging.WARNING,
    "httpcore2": logging.WARNING,
    "openai": logging.INFO,
}


@contextmanager
def session_scope(session_id: str) -> Iterator[None]:
    """Всё, что залогировано внутри блока, помечается этим UUID."""
    token = _session_id.set(session_id)
    try:
        yield
    finally:
        _session_id.reset(token)


class _Formatter(logging.Formatter):
    """Подставляет UUID сессии и вырезает секреты из готовой строки.

    Вырезаем именно в готовой строке, а не в сообщении: так под замену
    попадают и аргументы, и трейсбеки, и строки от сторонних библиотек.
    """

    def __init__(self, secrets: Iterable[str]):
        super().__init__(_FORMAT)
        # Длинные первыми: если один секрет — часть другого, заменится целиком.
        self._secrets = sorted({s for s in secrets if s}, key=len, reverse=True)

    def format(self, record: logging.LogRecord) -> str:
        record.session_id = _session_id.get()
        text = super().format(record)
        for secret in self._secrets:
            text = text.replace(secret, "***")
        return text


def remove_handlers() -> None:
    """Снять и закрыть наши обработчики (чужие не трогаем)."""
    root = logging.getLogger()
    for handler in list(root.handlers):
        if (handler.get_name() or "").startswith(_HANDLER_PREFIX):
            root.removeHandler(handler)
            handler.close()


def setup_logging(
    log_file: Path,
    secrets: Iterable[str],
    *,
    file_level: str,
    console_level: str | None,
    retention_days: int,
) -> None:
    """Файл с ротацией раз в сутки + (если задан уровень) вывод в консоль.

    Повторный вызов заменяет наши обработчики, а не добавляет вторые.
    """
    remove_handlers()
    formatter = _Formatter(secrets)
    handlers: list[logging.Handler] = []

    file_handler = TimedRotatingFileHandler(
        log_file, when="midnight", backupCount=retention_days, encoding="utf-8"
    )
    file_handler.set_name(_HANDLER_PREFIX + "file")
    file_handler.setLevel(file_level)
    handlers.append(file_handler)

    if console_level is not None:
        console = logging.StreamHandler(sys.stderr)
        console.set_name(_HANDLER_PREFIX + "console")
        console.setLevel(console_level)
        handlers.append(console)

    root = logging.getLogger()
    for handler in handlers:
        handler.setFormatter(formatter)
        root.addHandler(handler)
    root.setLevel(min(handler.level for handler in handlers))

    for name, level in _QUIET_LOGGERS.items():
        logging.getLogger(name).setLevel(level)
