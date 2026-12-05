"""Долгоживущие части процесса — одни на всех каналов: окно приложения и консоль.

Одна блокировка записи на процесс: её берут тулзы любого канала, сверка
индекса и отмена правки, поэтому они не мешают друг другу.
"""

import asyncio
import logging
from dataclasses import dataclass

from agent_rag.agent.core import Agent
from agent_rag.agent.sessions import SessionStore
from agent_rag.layout import Layout
from agent_rag.llm import LLMClient
from agent_rag.rag.engine import Engine
from agent_rag.settings import Settings
from agent_rag.tools.git import WorkspaceGit

log = logging.getLogger(__name__)


@dataclass
class Runtime:
    settings: Settings
    layout: Layout
    llm: LLMClient
    engine: Engine
    git: WorkspaceGit
    write_lock: asyncio.Lock
    agent: Agent
    sessions: SessionStore

    @classmethod
    async def open(cls, settings: Settings, layout: Layout) -> "Runtime":
        # Профиль запроса — параметры сэмплинга, потолок ответа, рассуждения (этап 3)
        llm = LLMClient(settings.llm, settings.api_key, profile=settings.profile)
        engine = Engine.open(layout.workspace, layout.rag_dir, llm, settings)
        git = WorkspaceGit(layout.workspace, layout.no_git_hooks, settings.tools.git_timeout_s)
        await git.ensure()
        write_lock = asyncio.Lock()
        # Индекс догоняет ручные правки, сделанные, пока процесс не работал:
        # иначе поиск видел бы старую версию файла. Пока работает — agent/maintenance.py.
        # Сбой (нет сети до эндпоинта эмбеддингов) не мешает запуску: на
        # десктопе приложение должно открыться и без сети, а индекс догонит
        # фоновая сверка. В agent-rag здесь падал весь запуск.
        async with write_lock:
            try:
                await engine.indexer.reconcile()
            except Exception:
                log.exception("сверка индекса при запуске не удалась — догонит фоновая сверка")
        agent = Agent(llm, engine.indexer, engine.searcher, git, write_lock, layout.workspace, settings)
        return cls(settings, layout, llm, engine, git, write_lock, agent, SessionStore(layout.chat_dir))

    async def close(self) -> None:
        self.engine.close()
        await self.llm.close()
