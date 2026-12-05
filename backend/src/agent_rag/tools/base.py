"""Единый интерфейс тулзов: аргументы (pydantic-модель) + контекст → результат.

Тулз ничего не знает про агента и каналы. Из класса аргументов берётся
JSON-схема — та же пойдёт в OpenAI `tools` сейчас и в MCP `inputSchema` потом.
"""

import asyncio
import datetime
import json
import logging
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar

from pydantic import BaseModel, ValidationError

from agent_rag.settings import ToolSettings

if TYPE_CHECKING:
    from agent_rag.rag.indexer import Indexer
    from agent_rag.rag.search import Searcher
    from agent_rag.tools.git import WorkspaceGit

log = logging.getLogger(__name__)

_LOG_ARG_CHARS = 200  # в INFO-строку лога — только начало аргументов, целиком — в DEBUG


class ToolError(Exception):
    """Ошибка, которую увидит модель: что не так и как исправить."""


@dataclass
class ToolResult:
    text: str                                        # что увидит модель
    ok: bool = True
    changed: list[str] = field(default_factory=list)  # файлы, реально изменённые вызовом
    seen: list[str] = field(default_factory=list)     # файлы, чьё содержимое увидела модель
    commits: list[str] = field(default_factory=list)  # коммиты агента — по ним отменяется ход


@dataclass
class ToolContext:
    """Всё, что нужно тулзам на один ход разговора."""

    workspace: Path
    session_id: str
    user_message: str | None  # дословное сообщение пользователя — для callout
    today: datetime.date
    indexer: "Indexer"
    searcher: "Searcher"
    git: "WorkspaceGit"
    write_lock: asyncio.Lock  # общий с фоновой сверкой
    cfg: ToolSettings


class Tool(ABC):
    name: ClassVar[str]
    description: ClassVar[str]
    Args: ClassVar[type[BaseModel]]
    main_arg: ClassVar[str]  # что показать в истории: «write_file люди/коля.md»

    @abstractmethod
    async def run(self, args: BaseModel, ctx: ToolContext) -> ToolResult: ...

    def schema(self) -> dict:
        """Описание в формате OpenAI `tools`."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.Args.model_json_schema(),
            },
        }


async def call_tool(
    tools: dict[str, Tool], name: str, raw_args: str | dict, ctx: ToolContext
) -> ToolResult:
    """Выполнить вызов тулза. Никогда не бросает: любая беда → текст ошибки для модели."""
    started = time.perf_counter()
    result = await _call(tools, name, raw_args, ctx)
    log.info(
        "tool %s(%s) → %s за %.2f с",
        name,
        _short(raw_args),
        "ok" if result.ok else f"ошибка: {result.text}",
        time.perf_counter() - started,
    )
    return result


async def _call(tools: dict[str, Tool], name: str, raw_args: str | dict, ctx: ToolContext) -> ToolResult:
    tool = tools.get(name)
    if tool is None:
        return ToolResult(f"Ошибка: нет тулза {name!r}. Есть: {', '.join(tools)}", ok=False)
    log.debug("tool %s args=%s", name, raw_args if isinstance(raw_args, str) else json.dumps(raw_args, ensure_ascii=False))
    try:
        data = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
        args = tool.Args.model_validate(data or {})
    except json.JSONDecodeError as error:
        return ToolResult(f"Ошибка: аргументы — не JSON ({error})", ok=False)
    except ValidationError as error:
        # include_input=False: не цитировать модели её же длинный текст
        problems = "; ".join(
            f"{'.'.join(map(str, e['loc'])) or 'аргументы'}: {e['msg']}"
            for e in error.errors(include_input=False)
        )
        return ToolResult(f"Ошибка в аргументах: {problems}", ok=False)
    try:
        return await tool.run(args, ctx)
    except ToolError as error:
        return ToolResult(f"Ошибка: {error}", ok=False)
    except Exception as error:  # тулз упал — агент не падает, модель узнаёт об этом
        log.exception("tool %s упал", name)
        return ToolResult(f"Ошибка: внутренняя ошибка тулза ({type(error).__name__}: {error})", ok=False)


def _short(raw_args: str | dict) -> str:
    text = raw_args if isinstance(raw_args, str) else json.dumps(raw_args, ensure_ascii=False)
    return text if len(text) <= _LOG_ARG_CHARS else text[:_LOG_ARG_CHARS] + "…"
