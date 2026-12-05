"""Агент: один ход разговора — не больше двух вызовов модели, без цикла.

    1. модель: система + история + сообщение + тулзы → сразу ответ (второго
       вызова нет) или поиск/чтение. Записи на этом шаге не выполняются —
       модель получает ответ «запись — во втором шаге».
    2. код выполняет поиск/чтение по порядку, не больше max_tool_calls.
    3. модель видит найденное → JSON {answer, sources, writes}.
    4. код выполняет записи; о неудачных дописывает к ответу сам: ответ модель
       писала до записи и об исходе знать не могла.
    5. если запись не выполнилась (чаще всего — неточный old_text в edit_file),
       один ремонтный вызов: модель видит ошибку и текущий текст файла и
       присылает исправленные writes. Код выполняет их и на этом останавливается —
       дальше не повторяет, даже если снова не вышло.

changed_files заполняет код по реальным записям, sources от модели фильтруются
по файлам, которые она действительно видела в этом ходе. Число раундов поиска
и чтения до итога — настройка max_tool_rounds: 1 — ровно два вызова, цикл —
просто большее число.

Схема выбрана замером против варианта с автопоиском до первого вызова
(CLAUDE.md, раздел «Агент»): не хуже по точности, быстрее на записях, модель
сама решает, что искать.
"""

import asyncio
import datetime
import json
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from agent_rag.agent import attachments as att
from agent_rag.agent.sessions import Session, ToolCallRecord, Turn, UndoRecord
from agent_rag.llm import LLMClient
from agent_rag.logs import session_scope
from agent_rag.rag.indexer import Indexer
from agent_rag.rag.search import Searcher
from agent_rag.settings import Settings
from agent_rag.tools import TOOLS, ToolContext, ToolResult, call_tool
from agent_rag.tools.git import GitError, WorkspaceGit

log = logging.getLogger(__name__)

_PROMPTS = Path(__file__).parent / "prompts"
# «Источники: a, b», в том числе жирным — «**Источники:** a, b»
_SOURCES_LINE = re.compile(r"^[ \t*_>-]*источники[ \t*_]*:[ \t*_]*(.*)$", re.IGNORECASE | re.MULTILINE)
_MAIN_ARG_CHARS = 80  # в историю — только начало длинного аргумента

# «Записал», «создала», «обновил»… — но не «ты записал», не «не записал» и не
# сослагательное «чтобы я записал» / «я бы записал» / «записал бы»: в живом
# прогоне уточняющий вопрос «…чтобы я записал номер» получил ложную тревогу.
_CHANGE_CLAIM = re.compile(
    r"(?<!ты )(?<!вы )(?<!он )(?<!не )(?<!она )(?<!бы )(?<!чтобы )(?<!чтобы я )"
    r"\b(записал|сохранил|создал|обновил|изменил|добавил|дописал|исправил|поправил|переписал)а?\b"
    r"(?!\s+бы\b)",
    re.IGNORECASE,
)
UNCONFIRMED_CHANGE = "\n\n⚠️ Проверка кода: в этом ходе ни один файл не изменён — запись не состоялась."
WRITE_FAILED = "⚠️ Проверка кода: не всё записано."
MODEL_UNREACHABLE = "Не получилось получить ответ модели"  # начало ответа при сбое вызова модели

# Строгие схемы итоговых ответов — для профиля со structured_output = json_schema:
# форму гарантирует грамматика сервера. Записи — любые объекты: список тулзов
# схемой не ограничиваем, иначе модель, которой нельзя написать delete_file,
# могла бы «удалить» перезаписью (см. agent-rag, «Решено: удали заметку»),
# а сейчас неизвестный тулз код просто не выполняет и говорит об этом.
FINAL_SCHEMA = {
    "title": "final_answer",
    "type": "object",
    "properties": {
        "answer": {"type": "string"},
        "sources": {"type": "array", "items": {"type": "string"}},
        "writes": {"type": "array", "items": {"type": "object"}},
    },
    "required": ["answer", "sources", "writes"],
    "additionalProperties": False,
}
REPAIR_SCHEMA = {
    "title": "repair_writes",
    "type": "object",
    "properties": {"writes": {"type": "array", "items": {"type": "object"}}},
    "required": ["writes"],
    "additionalProperties": False,
}

# До итога — только это; записи — в итоговом JSON.
READ_TOOLS = frozenset({"search_rag", "read_file", "list_files"})
WRITE_TOOLS = frozenset({"write_file", "edit_file"})


class UndoError(Exception):
    """Отменить ход нельзя — текст для пользователя."""


@dataclass
class TurnResult:
    answer: str
    sources: list[str]
    changed_files: list[str]
    tools: list[ToolCallRecord]
    model_calls: int
    seconds: float
    commits: list[str] = field(default_factory=list)
    n: int = 0  # номер хода в сессии — по нему окно отменяет правку
    # вложения хода: {"name", "path"} — path, если оригинал сохранён в рабочую папку
    attachments: list[dict] = field(default_factory=list)


@dataclass
class _TurnState:
    """Что код узнал за ход — из этого, а не со слов модели, собираются sources и changed_files."""

    with_attachments: bool = False  # в ходе есть вложения
    seen: set[str] = field(default_factory=set)
    changed: list[str] = field(default_factory=list)
    commits: list[str] = field(default_factory=list)
    records: list[ToolCallRecord] = field(default_factory=list)
    calls_log: list[dict] = field(default_factory=list)
    write_failures: list[str] = field(default_factory=list)
    # Записи, дошедшие до тулза, но не выполнившиеся (в отличие от «непонятная
    # запись» или «сверх лимита») — только для них ремонт может помочь: модель
    # получит текущий текст затронутого файла.
    failed_writes: list[dict] = field(default_factory=list)
    model_calls: int = 0

    def record(self, name: str, raw_args: str, result: ToolResult) -> None:
        self.seen.update(result.seen)
        self.changed += [p for p in result.changed if p not in self.changed]
        self.commits += result.commits
        self.records.append(ToolCallRecord(name, main_arg(name, raw_args), result.ok))
        self.calls_log.append({"name": name, "arguments": raw_args, "ok": result.ok, "result": result.text})


class Agent:
    def __init__(
        self,
        llm: LLMClient,
        indexer: Indexer,
        searcher: Searcher,
        git: WorkspaceGit,
        write_lock: asyncio.Lock,
        workspace: Path,
        settings: Settings,
    ):
        self._llm = llm
        self._indexer = indexer
        self._searcher = searcher
        self._git = git
        self._write_lock = write_lock
        self._workspace = workspace
        self._settings = settings
        # Описания всех тулзов — и записей тоже: модель знает их аргументы
        # для итогового JSON, а история с прошлыми записями остаётся согласованной.
        self._tool_schemas = [tool.schema() for tool in TOOLS.values()]
        self._system_template = (_PROMPTS / "system.md").read_text(encoding="utf-8")
        self._write_rule = (_PROMPTS / f"write_{settings.agent.write_mode}.md").read_text(encoding="utf-8").strip()
        self._final_prompt = (_PROMPTS / "final.md").read_text(encoding="utf-8").strip()
        self._repair_template = (_PROMPTS / "repair.md").read_text(encoding="utf-8").strip()
        self._stale_template = (_PROMPTS / "stale.md").read_text(encoding="utf-8").strip()
        self._attachments_prompt = (_PROMPTS / "attachments.md").read_text(encoding="utf-8").strip()
        self._session_locks: dict[str, asyncio.Lock] = {}

    def tool_context(self, session_id: str, user_message: str | None) -> ToolContext:
        return ToolContext(
            workspace=self._workspace,
            session_id=session_id,
            user_message=user_message,
            today=datetime.date.today(),
            indexer=self._indexer,
            searcher=self._searcher,
            git=self._git,
            write_lock=self._write_lock,
            cfg=self._settings.tools,
        )

    async def run_turn(self, session: Session, message: str,
                       attachments: list[att.TurnAttachment] | None = None) -> TurnResult:
        # Два сообщения подряд в одну сессию — по очереди: иначе второе
        # не увидело бы в истории первое.
        lock = self._session_locks.setdefault(session.id, asyncio.Lock())
        async with lock:
            with session_scope(session.id):
                return await self._turn(session, message, attachments or [])

    async def undo_turn(self, session: Session, n: int) -> UndoRecord:
        """Кнопка «Отменить»: откатить все записи агента в ходе n одним коммитом.

        Модели об отмене отдельно не сообщаем: файлы изменились после разговора
        о них, и в следующем ходе stale_history_files предупредит её, что надо
        перечитать, а не отвечать из истории (тот же механизм, что для ручных правок).
        """
        lock = self._session_locks.setdefault(session.id, asyncio.Lock())
        async with lock:  # не посреди хода этой же сессии
            with session_scope(session.id):
                turn = next((t for t in session.turns() if t.n == n), None)
                if turn is None:
                    raise UndoError(f"нет хода {n}")
                if n in session.undone():
                    raise UndoError("этот ход уже отменён")
                if not turn.commits:
                    raise UndoError("в этом ходе агент ничего не записал — отменять нечего")
                files = list(turn.changed_files)
                async with self._write_lock:
                    for rel in files:
                        if await self._git.is_dirty(rel):
                            # Как перед правкой агента: ручные правки — своим коммитом,
                            # чтобы отмена их не задела.
                            await self._git.commit(rel, f"Ручные правки: {rel}\n\nЗакоммичено перед отменой, сессия {session.id}")
                    try:
                        sha = await self._git.revert(
                            turn.commits, f"Отмена хода {n}: {', '.join(files)}\n\nsession: {session.id}"
                        )
                    except GitError as error:
                        raise UndoError(f"не получилось отменить: {error}. Файлы не тронуты") from error
                    # Вложения, сохранённые этим ходом, — тоже убрать (их нет в git)
                    saved = [a["path"] for a in turn.attachments if a.get("path")]
                    try:
                        await att.remove(self._workspace, saved, self._indexer)
                    except Exception:
                        log.exception("вложения хода %d не убраны: %s", n, saved)
                    files += [p for p in saved if p not in files]
                    for rel in turn.changed_files:
                        # Отмена создания файла его удаляет — тогда и из индекса убрать.
                        try:
                            if (self._workspace / rel).is_file():
                                await self._indexer.index_file(rel)
                            else:
                                await self._indexer.remove_file(rel)
                        except Exception:
                            log.exception("переиндексация %s после отмены не удалась — догонит сверка", rel)
                record = UndoRecord(n=n, at=datetime.datetime.now().isoformat(timespec="seconds"),
                                    commit=sha, files=files)
                session.record_undo(record)
                log.info("ход %d отменён: коммит %s, файлы %s", n, sha, files)
                return record

    async def _turn(self, session: Session, message: str, attachments: list[att.TurnAttachment]) -> TurnResult:
        started = time.perf_counter()
        log.info("сообщение: %s%s", message, f" + вложения {[a.name for a in attachments]}" if attachments else "")
        turns = session.turns()
        today = datetime.date.today()
        # Вложения: куда лягут оригиналы решаем заранее — ссылки на них код
        # добавит в «Исходный текст» заметок, которые запишет этот ход.
        paths = att.plan_paths(self._workspace, attachments, today.strftime("%Y-%m")) if attachments else []
        ctx = self.tool_context(session.id, att.callout_message(message, paths) if attachments else message)
        state = _TurnState(with_attachments=bool(attachments))
        system = self._system_prompt(ctx.today)
        user_content = message
        if attachments:
            # Только в ходе с вложением: обычный ход не меняется ни на байт
            system += "\n\n" + self._attachments_prompt
            user_content = att.model_message(message, attachments, paths, att.categories(self._workspace),
                                             self._settings.ingest.max_chars_to_model)
        # Правки руками история не видит, и модель отвечала бы из неё устаревшим фактом.
        # Предупреждение — только когда такое есть: обычный ход не меняется ни на байт.
        if stale := stale_history_files(turns, self._settings.agent.history_turns, self._workspace):
            log.info("файлы из истории изменились после разговора о них: %s", stale)
            files = ", ".join(f"{path} ({how})" for path, how in stale)
            system += "\n\n" + self._stale_template.format(files=files)
        messages = [
            {"role": "system", "content": system},
            *history_messages(turns, self._settings.agent.history_turns),
            {"role": "user", "content": user_content},
        ]
        try:
            answer, model_sources = await self._converse(messages, ctx, state)
        except Exception as error:  # модель недоступна и т.п. — агент не падает
            log.exception("ход не удался")
            answer, model_sources = failure_answer(error), []
        if not answer.strip():
            # Пустой ответ при удачных записях — не «ничего не вышло»: говорим по фактам.
            answer = f"Готово. Изменены: {', '.join(state.changed)}." if state.changed else failure_answer(None)

        # Слова модели «записал» без реальной записи — ложь пользователю:
        # changed_files и так пустой, но текст ответа читают глазами.
        # (Если записи пытались сделать и они не удались, код уже сказал об этом.)
        if not state.changed and not state.write_failures and claims_a_change(answer):
            log.warning("модель говорит об изменении, которого не было: %r", answer)
            answer += UNCONFIRMED_CHANGE
        # Источником может быть и файл из прошлых ходов: прямой ответ без тулзов
        # опирается на историю, а её модель видит. Но не удалённый: ссылка на него
        # под ответом вела бы в никуда.
        from_history = {p for p in history_files(turns, self._settings.agent.history_turns)
                        if (self._workspace / p).is_file()}
        allowed = state.seen | set(state.changed) | from_history
        saved: list[str | None] = [None] * len(attachments)
        if attachments and state.changed:
            # Агент записал заметки — теперь сохранить оригиналы и их полный текст
            async with self._write_lock:
                try:
                    saved = list(await att.save(self._workspace, attachments, paths, self._indexer))
                except Exception:
                    log.exception("вложения не сохранились: %s", paths)
                    answer += "\n\n⚠️ Проверка кода: оригиналы вложений сохранить не удалось."
        result = TurnResult(
            answer=answer,
            sources=filter_sources(model_sources, allowed),
            changed_files=list(state.changed),
            tools=state.records,
            model_calls=state.model_calls,
            seconds=time.perf_counter() - started,
            commits=list(state.commits),
            n=len(turns) + 1,
            attachments=[{"name": a.name, "path": p} for a, p in zip(attachments, saved)],
        )
        self._save(session, result.n, message, result, state)
        log.info(
            "ход готов: %d вызов(а) модели, %.1f с, тулзы %s, изменены %s",
            result.model_calls, result.seconds, [t.name for t in result.tools], result.changed_files,
        )
        return result

    async def _converse(self, messages: list[dict], ctx: ToolContext, state: _TurnState) -> tuple[str, list[str]]:
        cfg = self._settings.agent
        for _ in range(cfg.max_tool_rounds):
            reply = await self._llm.chat(messages, self._tool_schemas, thinking=cfg.thinking_tools)
            state.model_calls += 1
            calls = [c for c in reply.tool_calls or [] if getattr(c, "function", None)]
            if not calls:
                answer, sources = parse_direct(reply.content)
                if answer and state.with_attachments and claims_a_change(answer):
                    # С вложением модель иногда отвечает сразу «записал в …», а записи
                    # возможны только в итоговом JSON — просим его, а не отдаём
                    # пользователю «запись не состоялась» (стенд этапа 4, «только-вложение»).
                    log.warning("прямой ответ с вложением утверждает запись — прошу итог JSON")
                    break
                if answer:
                    return answer, sources
                # Модель иногда вместо ответа пишет одну строку «Источники:» — итоговый
                # вызов в JSON-режиме требует answer, так ход не кончается пустотой.
                log.warning("пустой прямой ответ модели (%r) — прошу итог JSON", reply.content)
                break
            messages.append(_assistant_calls(reply.content, calls))
            messages += await self._run_reads(calls, ctx, state)

        messages.append({"role": "user", "content": self._final_prompt})
        reply = await self._llm.chat(messages, json_mode=True, thinking=cfg.thinking_final, schema=FINAL_SCHEMA)
        state.model_calls += 1
        answer, sources, writes = parse_final(reply.content)
        report = await self._run_writes(writes, ctx, state)
        if state.failed_writes:
            report = await self._repair_writes(messages, reply.content, ctx, state)
        return (answer + report if answer else report.strip()), sources

    async def _run_reads(self, calls: list, ctx: ToolContext, state: _TurnState) -> list[dict]:
        """Поиск и чтение по порядку. На каждый вызов модели — ответ, даже на невыполненный."""
        limit = self._settings.agent.max_tool_calls
        if len(calls) > limit:
            log.warning("модель запросила %d вызовов тулзов — выполняю первые %d", len(calls), limit)
        results = []
        for i, call in enumerate(calls):
            if i >= limit:
                # Модель узнает, что вызов не выполнен, — и не скажет, что сделала это.
                text = f"Не выполнено: за один ход — не больше {limit} вызовов тулзов."
            elif call.function.name not in READ_TOOLS:
                log.info("запись %s до итога не выполняется", call.function.name)
                text = "Не выполнено: на этом шаге только поиск и чтение. Запись добавь в writes итогового ответа."
            else:
                result = await call_tool(TOOLS, call.function.name, call.function.arguments, ctx)
                state.record(call.function.name, call.function.arguments, result)
                text = result.text
            results.append({"role": "tool", "tool_call_id": call.id, "content": text})
        return results

    async def _run_writes(self, writes: list, ctx: ToolContext, state: _TurnState) -> str:
        """Записи из итогового JSON. Вернуть дописку к ответу о неудачных (или пусто)."""
        limit = self._settings.agent.max_tool_calls
        for i, item in enumerate(writes):
            if i >= limit:
                state.write_failures.append(f"не выполнено: за ход — не больше {limit} записей")
                continue
            if not isinstance(item, dict) or item.get("tool") not in WRITE_TOOLS:
                state.write_failures.append(f"непонятная запись: {str(item)[:_MAIN_ARG_CHARS]}")
                continue
            args = {k: v for k, v in item.items() if k != "tool"}
            result = await call_tool(TOOLS, item["tool"], args, ctx)
            state.record(item["tool"], json.dumps(args, ensure_ascii=False), result)
            if not result.ok:
                state.write_failures.append(f"{args.get('path', '?')}: {result.text}")
                state.failed_writes.append(item)
        if not state.write_failures:
            return ""
        log.warning("не удались записи: %s", state.write_failures)
        return _failure_report(state.write_failures)

    async def _repair_writes(self, messages: list[dict], final_content: str | None,
                              ctx: ToolContext, state: _TurnState) -> str:
        """Одна попытка починить записи, дошедшие до тулза, но не выполнившиеся — чаще всего
        неточный old_text (пустой, опечатка, выдуманный якорь). Модель получает текст ошибки
        и текущее содержимое затронутых файлов и присылает исправленный writes; код выполняет
        его один раз и на этом останавливается — цикла здесь нет."""
        failures = list(state.write_failures)
        log.info("ремонтный вызов: не выполнились записи (%d)", len(state.failed_writes))
        paths = sorted({item["path"] for item in state.failed_writes if isinstance(item.get("path"), str)})
        files = []
        for path in paths:
            result = await call_tool(TOOLS, "read_file", {"path": path}, ctx)
            state.record("read_file", json.dumps({"path": path}, ensure_ascii=False), result)
            files.append(result.text)
        prompt = self._repair_template.format(
            failures="\n".join(f"- {f}" for f in failures),
            files="\n\n".join(files) if files else "(нет ни одного пути, который можно прочитать)",
        )
        messages.append({"role": "assistant", "content": final_content})
        messages.append({"role": "user", "content": prompt})
        try:
            reply = await self._llm.chat(messages, json_mode=True, thinking=self._settings.agent.thinking_final,
                                         schema=REPAIR_SCHEMA)
        except Exception:
            log.exception("ремонтный вызов не удался — оставляю исходные ошибки записи")
            return _failure_report(failures)
        state.model_calls += 1
        state.write_failures = []
        state.failed_writes = []
        report = await self._run_writes(parse_repair(reply.content), ctx, state)
        if not report:
            log.info("ремонтный вызов: ошибок записи нет, изменены за ход %s", state.changed)
        return report

    def _system_prompt(self, today: datetime.date) -> str:
        return self._system_template.format(
            today=today.isoformat(),
            max_calls=self._settings.agent.max_tool_calls,
            write_rule=self._write_rule,
        )

    def _save(self, session: Session, n: int, message: str, result: TurnResult, state: _TurnState) -> None:
        # Ответ уже готов — сбой записи на диск не должен его потерять.
        try:
            session.append(
                Turn(
                    n=n,
                    at=datetime.datetime.now().isoformat(timespec="seconds"),
                    user=message,
                    answer=result.answer,
                    sources=result.sources,
                    changed_files=result.changed_files,
                    tools=result.tools,
                    commits=result.commits,
                    attachments=result.attachments,
                )
            )
            session.save_tool_log(
                n,
                {"calls": state.calls_log, "model_calls": result.model_calls, "seconds": round(result.seconds, 2)},
            )
        except Exception:
            log.exception("не удалось сохранить ход %d сессии %s", n, session.id)


# --- что уходит в модель ---


def history_messages(turns: list[Turn], limit: int) -> list[dict]:
    """Прошлые ходы: сообщение, вызовы тулзов (имя + главный аргумент), ответ.

    Вызовы — в родном формате tool_calls, а результат — заглушка: полные
    результаты в историю не идут (иначе промпт раздувается). Раньше здесь
    была текстовая пометка в конце ответа — модель начала копировать её
    в свои ответы и «отчитываться» о записи, которой не делала.
    """
    messages: list[dict] = []
    for turn in turns[-limit:] if limit > 0 else []:
        user = turn.user
        if turn.attachments:  # какие были вложения и где теперь их текст — чтобы найти по поиску
            user += "\n\n" + att.history_note([a["name"] for a in turn.attachments],
                                             [a.get("path") for a in turn.attachments])
        messages.append({"role": "user", "content": user})
        if turn.tools:
            ids = [f"h{turn.n}_{i}" for i in range(len(turn.tools))]
            messages.append({
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": call_id, "type": "function", "function": {
                        "name": t.name, "arguments": json.dumps(_main_arg_only(t), ensure_ascii=False)}}
                    for call_id, t in zip(ids, turn.tools)
                ],
            })
            messages += [
                {"role": "tool", "tool_call_id": call_id,
                 "content": "[выполнено; полный результат в истории не хранится]" if t.ok
                 else "[ошибка; полный текст в истории не хранится]"}
                for call_id, t in zip(ids, turn.tools)
            ]
        answer = turn.answer
        if turn.sources:  # тот же формат, что просим у модели для прямого ответа
            answer += f"\n\nИсточники: {', '.join(turn.sources)}"
        messages.append({"role": "assistant", "content": answer})
    return messages


def history_files(turns: list[Turn], limit: int) -> set[str]:
    """Файлы, упомянутые в той части истории, что видит модель: источники, правки, пути тулзов."""
    files: set[str] = set()
    for turn in turns[-limit:] if limit > 0 else []:
        files.update(turn.sources)
        files.update(turn.changed_files)
        files.update(t.arg for t in turn.tools if t.name in TOOLS and TOOLS[t.name].main_arg == "path" and t.arg)
    return files


def stale_history_files(turns: list[Turn], limit: int, workspace: Path) -> list[tuple[str, str]]:
    """Файлы из видимой модели истории, изменённые или удалённые после последнего хода, где о них говорили.

    Время хода — `Turn.at` с точностью до секунды (обрезано), поэтому собственная
    правка агента в том же ходе может оказаться «на долю секунды позже»: изменённым
    считаем файл, только если он новее хода больше чем на секунду.
    """
    last_seen: dict[str, float] = {}
    for turn in turns[-limit:] if limit > 0 else []:
        try:
            at = datetime.datetime.fromisoformat(turn.at).timestamp()
        except ValueError:
            continue  # время хода неизвестно — сравнивать не с чем
        for path in [*turn.sources, *turn.changed_files]:
            last_seen[path] = max(at, last_seen.get(path, at))
    stale = []
    for path, at in last_seen.items():
        full = workspace / path
        if not full.is_file():
            stale.append((path, "удалён"))
        elif full.stat().st_mtime > at + 1:
            stale.append((path, "изменён"))
    return stale


def _main_arg_only(record: ToolCallRecord) -> dict:
    tool = TOOLS.get(record.name)
    return {tool.main_arg: record.arg} if tool else {}


def _assistant_calls(content: str | None, calls: list) -> dict:
    """Сообщение модели с вызовами тулзов — чтобы следующий вызов видел, что она просила."""
    return {
        "role": "assistant",
        "content": content or None,
        "tool_calls": [
            {"id": c.id, "type": "function",
             "function": {"name": c.function.name, "arguments": c.function.arguments}}
            for c in calls
        ],
    }


def _failure_report(failures: list[str]) -> str:
    return f"\n\n{WRITE_FAILED}\n" + "\n".join(f"- {f}" for f in failures)


def main_arg(name: str, raw_args: str) -> str:
    tool = TOOLS.get(name)
    try:
        args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
    except json.JSONDecodeError:
        args = {}
    value = str(args.get(tool.main_arg, "")) if tool and isinstance(args, dict) else ""
    return value if len(value) <= _MAIN_ARG_CHARS else value[:_MAIN_ARG_CHARS] + "…"


# --- что пришло от модели ---


def parse_direct(content: str | None) -> tuple[str, list[str]]:
    """Ответ без тулзов: текст + строка «Источники: …» в конце (её вырезаем)."""
    text = (content or "").strip()
    data = _load_json(text)
    if data is not None:  # модель всё равно ответила JSON — тоже годится
        answer, line_sources = split_sources_line(data["answer"])
        return answer, _strings(data.get("sources")) + line_sources
    return split_sources_line(text)


def split_sources_line(text: str) -> tuple[str, list[str]]:
    """Вырезать последнюю строку «Источники: a, b» из текста ответа и вернуть её файлы.

    Нужна и в итоговом JSON: модель копирует туда формат истории, где к прошлым
    ответам код дописывает такую строку, — иначе источники выходили бы дважды.
    """
    text = text.strip()
    matches = list(_SOURCES_LINE.finditer(text))
    if not matches:
        return text, []
    line = matches[-1]
    sources = [s for s in (part.strip(" .«»`\"'*_") for part in line.group(1).split(",")) if s]
    return (text[: line.start()] + text[line.end() :]).strip(), sources


def parse_final(content: str | None) -> tuple[str, list[str], list]:
    """Итог — {answer, sources, writes}. Битый JSON → текст как ответ и никаких записей."""
    text = (content or "").strip()
    data = _load_json(text)
    if data is None:
        log.warning("итоговый ответ модели — не JSON, отдаю текст как есть, записей нет")
        return text, [], []
    writes = data.get("writes")
    answer, line_sources = split_sources_line(data["answer"])
    return answer, _strings(data.get("sources")) + line_sources, writes if isinstance(writes, list) else []


def parse_repair(content: str | None) -> list:
    """Ответ на ремонтный вызов — только writes, без answer/sources. Битый JSON → ничего не чинить."""
    text = (content or "").strip()
    candidates = [_strip_fence(text)]
    if "{" in text:
        candidates.append(text[text.find("{") : text.rfind("}") + 1])
    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and isinstance(data.get("writes"), list):
            return data["writes"]
    log.warning("ответ ремонтного вызова — не JSON с writes, записи не повторяю")
    return []


def _load_json(text: str) -> dict | None:
    """JSON-объект с полем answer: как есть, в ```json```, или внутри текста."""
    candidates = [_strip_fence(text)]
    if "{" in text:
        candidates.append(text[text.find("{") : text.rfind("}") + 1])
    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and isinstance(data.get("answer"), str):
            return data
    return None


def _strip_fence(text: str) -> str:
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else ""
        text = text.rstrip()
        if text.endswith("```"):
            text = text[:-3]
    return text.strip()


def _strings(value: object) -> list[str]:
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def filter_sources(sources: list[str], allowed: set[str]) -> list[str]:
    """Оставить только файлы, которые модель правда видела или меняла в этом ходе."""
    kept, dropped = [], []
    for source in sources:
        path = source.strip().replace("\\", "/").removeprefix("./")
        if path in allowed:
            if path not in kept:
                kept.append(path)
        else:
            dropped.append(source)
    if dropped:
        log.info("источники от модели отброшены — в этом ходе их не было: %s", dropped)
    return kept


def claims_a_change(answer: str) -> bool:
    """Говорит ли ответ, что агент что-то записал (эвристика по глаголам)."""
    return bool(_CHANGE_CLAIM.search(answer))


def failure_answer(error: Exception | None) -> str:
    # Записи идут только после итогового ответа модели, поэтому при её
    # сбое ничего не записано — так и говорим.
    text = f"{MODEL_UNREACHABLE} ({type(error).__name__})." if error else "Модель не сформулировала ответ."
    return text + " Ничего не записано, попробуй ещё раз."
