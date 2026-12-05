"""Фоновое обслуживание: сверка индекса с папкой и чистка старых результатов тулзов.

Сверка — на настоящем индексаторе и поиске с подделками из fakes.py (без сети):
проверяется то, ради чего она нужна, — ручная правка файла доходит до поиска.
"""

import asyncio
import datetime
import logging
import os
from types import SimpleNamespace

import pytest
from fakes import FakeEmbedder, MemoryStore

from agent_rag.agent.maintenance import background_maintenance, maintenance_tick
from agent_rag.agent.sessions import SessionStore
from agent_rag.rag.db import IndexDB
from agent_rag.rag.indexer import Indexer
from agent_rag.rag.search import Searcher
from agent_rag.settings import IndexSettings, MaintenanceSettings, SearchSettings

FAST = MaintenanceSettings(reconcile_interval_s=0.01, tool_log_retention_days=30)
SLOW = MaintenanceSettings(reconcile_interval_s=3600, tool_log_retention_days=30)


class RecordingIndexer:
    """Подделка индексатора: запоминает вызовы, умеет падать и видит, держит ли кто блокировку."""

    def __init__(self, lock: asyncio.Lock, fail_times: int = 0):
        self.lock = lock
        self.fail_times = fail_times
        self.calls: list[bool] = []  # держалась ли блокировка записи во время сверки

    async def reconcile(self):
        self.calls.append(self.lock.locked())
        if self.fail_times:
            self.fail_times -= 1
            raise ConnectionError("эндпоинт эмбеддингов недоступен")


def fake_runtime(tmp_path, fail_times=0):
    lock = asyncio.Lock()
    return SimpleNamespace(
        write_lock=lock,
        engine=SimpleNamespace(indexer=RecordingIndexer(lock, fail_times)),
        sessions=SessionStore(tmp_path / "chat"),
    )


# --- сверка на настоящем индексаторе ---


@pytest.fixture
async def real(tmp_path):
    ws = tmp_path / "ws"
    (ws / "люди").mkdir(parents=True)
    (ws / "люди" / "коля.md").write_text("## Коля\n\n- живёт в Серпухове\n", encoding="utf-8")
    (ws / "люди" / "маша.md").write_text("## Маша\n\n- живёт в Туле\n", encoding="utf-8")
    db = IndexDB(tmp_path / "index.sqlite")
    embedder, store = FakeEmbedder(), MemoryStore()
    indexer = Indexer(ws, db, store, embedder, IndexSettings(extensions=[".md"], chunk_size=1000, chunk_overlap=150), "m")
    await indexer.reconcile()  # как Runtime.open при старте
    searcher = Searcher(db, store, embedder, SearchSettings(
        candidates=20, rerank=False, max_files=5, small_file_chars=4000, neighbors=1, max_chunks_per_file=2, max_result_chars=12000,
    ))
    runtime = SimpleNamespace(write_lock=asyncio.Lock(), engine=SimpleNamespace(indexer=indexer),
                              sessions=SessionStore(tmp_path / "chat"))
    yield SimpleNamespace(ws=ws, db=db, searcher=searcher, runtime=runtime)
    db.close()


async def found(real, query: str) -> dict[str, str]:
    return {f.path: f.text for f in await real.searcher.search(query)}


async def test_manual_edits_reach_the_search_on_the_next_tick(real):
    # Правки руками, мимо агента: новый файл, изменённый и удалённый.
    (real.ws / "люди" / "лёша.md").write_text("## Лёша\n\n- сосед по общаге, физтех\n", encoding="utf-8")
    (real.ws / "люди" / "коля.md").write_text("## Коля\n\n- живёт в Подольске\n", encoding="utf-8")
    (real.ws / "люди" / "маша.md").unlink()
    assert "люди/лёша.md" not in await found(real, "лёша физтех")  # до сверки поиск правок не видит

    await maintenance_tick(real.runtime, SLOW)

    assert set(real.db.file_hashes()) == {"люди/коля.md", "люди/лёша.md"}
    assert "люди/лёша.md" in await found(real, "лёша физтех")
    assert "Подольске" in (await found(real, "где живёт коля"))["люди/коля.md"]
    assert "люди/маша.md" not in await found(real, "маша тула")


# --- блокировка, сбои, жизненный цикл ---


async def test_tick_holds_the_write_lock(tmp_path):
    runtime = fake_runtime(tmp_path)
    await maintenance_tick(runtime, SLOW)
    assert runtime.engine.indexer.calls == [True]


async def test_tick_waits_for_an_agent_write_in_progress(tmp_path):
    runtime = fake_runtime(tmp_path)
    async with runtime.write_lock:  # агент пишет файл
        tick = asyncio.create_task(maintenance_tick(runtime, SLOW))
        await asyncio.sleep(0.02)
        assert runtime.engine.indexer.calls == []  # сверка ждёт, а не лезет в тот же файл
    await tick
    assert runtime.engine.indexer.calls == [True]


async def test_failed_reconcile_is_logged_and_the_next_round_still_runs(tmp_path, caplog):
    runtime = fake_runtime(tmp_path, fail_times=1)
    with caplog.at_level(logging.ERROR, logger="agent_rag.agent.maintenance"):
        async with background_maintenance(runtime, FAST):
            await asyncio.sleep(0.1)
    assert len(runtime.engine.indexer.calls) >= 2  # первый круг упал, следующие шли по расписанию
    assert "фоновая сверка не удалась" in caplog.text
    assert not runtime.write_lock.locked()          # упавшая сверка не оставила блокировку занятой


async def test_maintenance_stops_with_its_block(tmp_path):
    runtime = fake_runtime(tmp_path)
    async with background_maintenance(runtime, FAST):
        await asyncio.sleep(0.05)
    calls = len(runtime.engine.indexer.calls)
    await asyncio.sleep(0.05)
    assert len(runtime.engine.indexer.calls) == calls


async def test_old_tool_logs_are_purged_right_at_start(tmp_path, caplog):
    runtime = fake_runtime(tmp_path)
    session = runtime.sessions.new("tg-123")
    session.save_tool_log(1, {"calls": []})
    old = (datetime.datetime.now() - datetime.timedelta(days=31)).timestamp()
    os.utime(session.dir / "tools" / "0001.json", (old, old))

    with caplog.at_level(logging.INFO, logger="agent_rag.agent.maintenance"):
        async with background_maintenance(runtime, SLOW):  # следующий круг — через час
            await asyncio.sleep(0.01)

    assert not (session.dir / "tools").exists()
    assert runtime.engine.indexer.calls == []  # сверку при старте уже сделал Runtime.open
    assert "старше 30 дн.: 1" in caplog.text
