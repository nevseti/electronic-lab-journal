"""Фоновое обслуживание долгоживущего процесса (serve, bot): то, о чём никто не просит.

- Сверка индекса с папкой раз в [maintenance].reconcile_interval_s. Правки агента
  переиндексируются сразу, а ручные (Obsidian, редактор) без неё поиск не увидел
  бы до перезапуска. Под той же блокировкой записи, что у агента: иначе сверка и
  запись агента трогали бы один файл одновременно.
- Удаление полных результатов тулзов старше [maintenance].tool_log_retention_days.
  Переписка хранится бессрочно.

Сбой не останавливает задачу: ошибка — в лог, следующий круг — по расписанию.
Сверка прерывается на первом упавшем файле, а не идёт дальше: при лежащем
эндпоинте эмбеддингов каждый файл ждал бы своего таймаута, и блокировка записи
висела бы десятки минут. Круг через 10 минут начнёт заново.
"""

import asyncio
import contextlib
import datetime
import logging
from collections.abc import AsyncIterator

from agent_rag.agent.runtime import Runtime
from agent_rag.settings import MaintenanceSettings

log = logging.getLogger(__name__)


async def maintenance_tick(runtime: Runtime, cfg: MaintenanceSettings) -> None:
    try:
        async with runtime.write_lock:
            await runtime.engine.indexer.reconcile()
    except Exception:
        log.exception("фоновая сверка не удалась — повторю через %.0f с", cfg.reconcile_interval_s)
    purge_old_tool_logs(runtime, cfg)


def purge_old_tool_logs(runtime: Runtime, cfg: MaintenanceSettings) -> None:
    cutoff = datetime.datetime.now() - datetime.timedelta(days=cfg.tool_log_retention_days)
    try:
        removed = runtime.sessions.purge_tool_logs(cutoff)
    except Exception:
        log.exception("не удалось удалить старые результаты тулзов")
        return
    if removed:
        log.info("удалено полных результатов тулзов старше %d дн.: %d", cfg.tool_log_retention_days, removed)


async def run_maintenance(runtime: Runtime, cfg: MaintenanceSettings) -> None:
    # Сверка при старте уже прошла в Runtime.open; чистка — сразу: процесс мог не работать неделями.
    purge_old_tool_logs(runtime, cfg)
    while True:
        await asyncio.sleep(cfg.reconcile_interval_s)
        await maintenance_tick(runtime, cfg)


@contextlib.asynccontextmanager
async def background_maintenance(runtime: Runtime, cfg: MaintenanceSettings) -> AsyncIterator[None]:
    """Обслуживание живёт, пока открыт блок: `async with background_maintenance(...): await server.serve()`."""
    task = asyncio.create_task(run_maintenance(runtime, cfg))
    try:
        yield
    finally:
        # Отмена посреди сверки безопасна: блокировка отпускается, а недописанный файл
        # индексатор помечает так, что следующая сверка его переделает.
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
