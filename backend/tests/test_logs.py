import asyncio
import logging

import pytest

from agent_rag.logs import remove_handlers, session_scope, setup_logging

SECRET = "sk-very-secret-123"
BOT_TOKEN = "123456:AAH-bot-token"

log = logging.getLogger("test")


@pytest.fixture
def log_file(tmp_path):
    path = tmp_path / "app.log"
    setup_logging(
        path, [SECRET, BOT_TOKEN], file_level="DEBUG", console_level=None, retention_days=1
    )
    yield path
    # Закрываем файл, иначе Windows не даст удалить временную папку.
    remove_handlers()


def read_lines(path):
    # Только строки нашего логгера: asyncio при старте цикла пишет своё.
    return [line for line in path.read_text(encoding="utf-8").splitlines() if " test: " in line]


def session_of(line: str) -> str:
    return line.split("[", 1)[1].split("]", 1)[0]


def test_every_line_has_session_id(log_file):
    log.info("outside")
    with session_scope("uuid-1"):
        log.info("inside")
    log.info("outside again")

    assert [session_of(line) for line in read_lines(log_file)] == ["-", "uuid-1", "-"]


async def test_parallel_sessions_do_not_mix(log_file):
    async def talk(session_id):
        with session_scope(session_id):
            for _ in range(3):
                log.info("task %s", session_id)
                await asyncio.sleep(0)  # отдать управление другой сессии
                await asyncio.to_thread(log.info, "thread %s", session_id)

    await asyncio.gather(talk("aaa"), talk("bbb"))

    lines = read_lines(log_file)
    assert len(lines) == 12
    for line in lines:
        # в каждой строке UUID в скобках совпадает с тем, что в тексте сообщения
        assert line.endswith(session_of(line))


def test_secrets_never_reach_the_log(log_file):
    log.info("key=%s", SECRET)
    log.warning("GET https://worker.example/bot%s/getUpdates", BOT_TOKEN)
    try:
        raise RuntimeError(f"connection failed: /bot{BOT_TOKEN}/getMe")
    except RuntimeError:
        log.exception("request failed")

    text = log_file.read_text(encoding="utf-8")
    assert SECRET not in text
    assert BOT_TOKEN not in text
    assert "key=***" in text
    assert "/bot***/getUpdates" in text
    assert "Traceback" in text  # трейсбек остался, пропал только секрет


def test_setup_twice_does_not_duplicate_lines(log_file):
    setup_logging(
        log_file, [SECRET], file_level="DEBUG", console_level=None, retention_days=1
    )
    log.info("once")
    assert len(read_lines(log_file)) == 1
