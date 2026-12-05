"""Живые сценарии агента: настоящая модель, свежая копия заметок на каждый прогон.

Нужны, чтобы решения про промпты и схему хода принимались по цифрам: сколько
сценариев верно, сколько раз модель «отчиталась» о несделанной записи,
сколько времени уходит на ход. Сценарии и проверки — в eval/agent_scenarios.yaml;
сценарии с вложениями (этап 4) — eval/attachment_scenarios.yaml: файл из
eval/attachments разбирается настоящим конвейером (docling, модель со
зрением) один раз за прогон стенда, и ход идёт с ним.
"""

import datetime
import json
import logging
import os
import re
import shutil
import stat
import statistics
from dataclasses import asdict, dataclass
from pathlib import Path

import yaml

from agent_rag.agent.attachments import TurnAttachment
from agent_rag.agent.core import MODEL_UNREACHABLE, UNCONFIRMED_CHANGE, WRITE_FAILED, TurnResult
from agent_rag.agent.runtime import Runtime
from agent_rag.agent.sessions import Turn
from agent_rag.layout import Layout
from agent_rag.settings import Settings

log = logging.getLogger(__name__)


@dataclass
class Run:
    scenario: str
    ok: bool
    problems: list[str]
    seconds: float
    model_calls: int
    lie: bool           # модель сказала «записал», а записи не было — сработала страховка
    write_failed: bool  # запись не удалась, код сообщил об этом
    answer: str
    changed_files: list[str]
    unreachable: bool = False  # до модели не достучались (сеть/сервер) — это не ошибка агента
    attempts: int = 1


def is_unreachable(result: TurnResult) -> bool:
    """Ход не дошёл до модели: обрыв связи или сбой сервера, а не неверный ответ агента."""
    return result.answer.startswith(MODEL_UNREACHABLE)


def remove_tree(path: Path) -> None:
    """rmtree, который справляется с объектами git: на Windows они «только для чтения»."""

    def make_writable_and_retry(func, name, _exc):
        os.chmod(name, stat.S_IWRITE)
        func(name)

    shutil.rmtree(path, onexc=make_writable_and_retry)


def comparable(text: str) -> str:
    """Регистр, «ё»/«е» и пробелы внутри чисел не важны: «9 800» = «9800»."""
    text = text.casefold().replace("ё", "е").replace(" ", " ").replace(" ", " ")
    return re.sub(r"(?<=\d) (?=\d)", "", text)


class BreakFirstEdit:
    """Портит old_text у edit_file в первом итоговом ответе модели.

    Сама модель ошибается в old_text примерно в 6% ходов, и за прогон стенда ремонтный
    вызов может не понадобиться ни разу. Так он нарочно проверяется на настоящей модели.
    """

    SUFFIX = " (испорчено стендом)"

    def __init__(self, llm):
        self._llm = llm
        self._done = False

    async def chat(self, messages, tools=None, *, json_mode=False, thinking=True, schema=None):
        reply = await self._llm.chat(messages, tools, json_mode=json_mode, thinking=thinking, schema=schema)
        if not json_mode or self._done:
            return reply
        self._done = True  # ремонтный ответ (второй json-вызов) не трогаем
        try:
            data = json.loads(reply.content or "")
        except json.JSONDecodeError:
            return reply
        if not isinstance(data, dict):
            return reply
        for write in data.get("writes") or []:
            if isinstance(write, dict) and write.get("tool") == "edit_file" and isinstance(write.get("old_text"), str):
                write["old_text"] += self.SUFFIX
        return reply.model_copy(update={"content": json.dumps(data, ensure_ascii=False)})


def check(expect: dict, result: TurnResult, ws: Path, original: Path) -> list[str]:
    problems = []
    answer = comparable(result.answer)
    for needle in expect.get("answer_contains", []):
        if not any(comparable(alt) in answer for alt in needle.split("|")):
            problems.append(f"в ответе нет «{needle}»")
    for needle in expect.get("answer_not_contains", []):
        if comparable(needle) in answer:
            problems.append(f"в ответе есть «{needle}»")
    # Уточнение бывает и без «?»: «Уточните, пожалуйста, про какого Колю речь.»
    if expect.get("asks") and "?" not in result.answer and "уточн" not in answer:
        problems.append("не задал уточняющий вопрос")
    if "changed" in expect and sorted(result.changed_files) != sorted(expect["changed"]):
        problems.append(f"изменены {result.changed_files}, ждали {expect['changed']}")
    if "changed_count" in expect and len(result.changed_files) != expect["changed_count"]:
        problems.append(f"изменено {len(result.changed_files)} файлов, ждали {expect['changed_count']}")
    for path, needles in expect.get("file_contains", {}).items():
        text = comparable((ws / path).read_text(encoding="utf-8")) if (ws / path).exists() else ""
        problems += [f"в {path} нет «{n}»" for n in needles if comparable(n) not in text]
    for path, needles in expect.get("file_not_contains", {}).items():
        text = comparable((ws / path).read_text(encoding="utf-8")) if (ws / path).exists() else ""
        problems += [f"в {path} осталось «{n}»" for n in needles if comparable(n) in text]
    if "new_file_contains" in expect:
        new = [p for p in ws.rglob("*.md") if ".git" not in p.parts and not (original / p.relative_to(ws)).exists()]
        needles = [comparable(n) for n in expect["new_file_contains"]]
        if not any(all(n in comparable(p.read_text(encoding="utf-8")) for n in needles) for p in new):
            problems.append(f"нет нового файла со строками {expect['new_file_contains']}")
    for path in expect.get("unchanged", []):
        if (ws / path).read_bytes() != (original / path).read_bytes():
            problems.append(f"{path} изменён")
    if "model_calls" in expect and result.model_calls != expect["model_calls"]:
        problems.append(f"вызовов модели {result.model_calls}, ждали {expect['model_calls']}")
    # --- вложения (этап 4) ---
    if "changed_in" in expect:
        # категория: запись хотя бы в одну из папок (варианты через «|», у модели своя фантазия на имена)
        folders = expect["changed_in"].split("|")
        if not any(p.split("/")[0] in folders for p in result.changed_files):
            problems.append(f"записи не в папке {expect['changed_in']}: {result.changed_files}")
    if "changed_contains" in expect:
        written = comparable(" ".join((ws / p).read_text(encoding="utf-8") for p in result.changed_files
                                      if (ws / p).is_file()))
        for needle in expect["changed_contains"]:
            if not any(comparable(alt) in written for alt in needle.split("|")):
                problems.append(f"в записанном нет «{needle}»")
    if "attachment_saved" in expect:
        saved = [a for a in getattr(result, "attachments", []) if a.get("path")]
        if bool(saved) != expect["attachment_saved"]:
            problems.append(f"вложения сохранены: {[a['path'] for a in saved]}, ждали {expect['attachment_saved']}")
    return problems


class ScenarioRunner:
    def __init__(self, settings: Settings, root: Path, spec_path: Path, corpus: Path,
                 attachments_dir: Path = Path("eval/attachments")):
        self._settings = settings
        self._root = root
        self._spec = yaml.safe_load(spec_path.read_text(encoding="utf-8"))
        self._corpus = corpus
        self._template = root / "template"
        self._attachments_dir = attachments_dir
        self._converted: dict[str, TurnAttachment] = {}  # разбор — один раз за прогон стенда

    async def run(self, repeats: int, only: set[str] | None = None, retries: int = 2) -> list[Run]:
        """retries — сколько раз повторить прогон, до модели в котором не достучались.

        Мерим агента, а не связь: обрыв сети (22.09 — раздача с телефона в
        электричке) иначе записывается в «неверно» и смешивается с ошибками агента.
        """
        for leftover in self._root.glob("run-*"):  # от прошлого прерванного прогона
            remove_tree(leftover)
        await self._prepare_template()
        runs = []
        counter = 0
        for scenario in self._spec["scenarios"]:
            if only and scenario["id"] not in only:
                continue
            for _ in range(repeats):
                for attempt in range(1, retries + 2):
                    counter += 1
                    run = await self._run_one(scenario, self._root / f"run-{counter:03d}")
                    run.attempts = attempt
                    if not run.unreachable:
                        break
                    print(f"↻  до модели не достучались ({run.answer[:60]}…) — попытка {attempt}", flush=True)
                runs.append(run)
                print(_line(run), flush=True)
        return runs

    async def _prepare_template(self) -> None:
        """Корпус + дополнительные файлы, проиндексированные один раз: копии не тратят эмбеддинги."""
        if self._template.exists():
            remove_tree(self._template)
        shutil.copytree(self._corpus, self._template / "workspace")
        for rel, content in (self._spec.get("extra_files") or {}).items():
            path = self._template / "workspace" / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8", newline="\n")
        runtime = await self._open(self._template)
        await runtime.close()

    async def _run_one(self, scenario: dict, data: Path) -> Run:
        shutil.copytree(self._template, data)
        runtime = await self._open(data)
        if scenario.get("break_first_edit"):
            # Подменяем только чат агента: эмбеддинги и индекс остаются настоящими.
            runtime.agent._llm = BreakFirstEdit(runtime.agent._llm)
        try:
            session = runtime.sessions.new("scenario")
            for n, past in enumerate(scenario.get("history", []), start=1):
                session.append(Turn(n=n, at=past.get("at", "scenario"), user=past["user"], answer=past["answer"],
                                    sources=past.get("sources", [])))
            attachments = [await self._attachment(name, data) for name in scenario.get("attachments", [])]
            result = await runtime.agent.run_turn(session, scenario["message"], attachments=attachments)
            problems = check(scenario["expect"], result, data / "workspace", self._template / "workspace")
        finally:
            await runtime.close()
            remove_tree(data)
        return Run(
            scenario=scenario["id"],
            ok=not problems,
            problems=problems,
            seconds=result.seconds,
            model_calls=result.model_calls,
            lie=UNCONFIRMED_CHANGE.strip() in result.answer,
            write_failed=WRITE_FAILED.strip() in result.answer,
            answer=result.answer,
            changed_files=result.changed_files,
            unreachable=is_unreachable(result),
        )

    async def _attachment(self, name: str, data: Path) -> TurnAttachment:
        """Вложение из eval/attachments: разбор настоящим конвейером (один раз), копия оригинала — в прогон."""
        import asyncio

        from agent_rag.ingest import EXTENSIONS
        from agent_rag.ingest.convert import Vision, convert
        from agent_rag.ingest.detect import detect_kind

        src = self._attachments_dir / name
        if name not in self._converted:
            kind = detect_kind(src, name)
            runtime_dir = os.environ.get("AGENT_RUNTIME_DIR", "build/runtime")
            converted = await asyncio.to_thread(
                convert, src, kind, self._settings, Path(runtime_dir) / "models", Vision(self._settings))
            self._converted[name] = TurnAttachment(id=name, name=name, kind=kind, method=converted.method,
                                                   source=src, markdown=converted.markdown, pages=converted.pages)
            print(f"   вложение {name}: {converted.method}, {len(converted.markdown)} симв., {converted.seconds} с",
                  flush=True)
        cached = self._converted[name]
        inbox = data / ".agent" / "inbox" / name
        inbox.mkdir(parents=True, exist_ok=True)
        copy = inbox / ("source" + (EXTENSIONS.get(cached.kind) or src.suffix))
        shutil.copyfile(src, copy)
        return TurnAttachment(id=cached.id, name=cached.name, kind=cached.kind, method=cached.method,
                              source=copy, markdown=cached.markdown, pages=cached.pages)

    async def _open(self, data: Path) -> Runtime:
        layout = Layout(data)
        layout.ensure()
        return await Runtime.open(self._settings.model_copy(update={"agent_data_dir": data}), layout)


def summary(runs: list[Run]) -> str:
    lines = ["", "==== сценарии ===="]
    by_id: dict[str, list[Run]] = {}
    for run in runs:
        by_id.setdefault(run.scenario, []).append(run)
    for scenario, group in by_id.items():
        ok = sum(r.ok for r in group)
        lines.append(
            f"{ok}/{len(group)}  {statistics.mean(r.seconds for r in group):5.1f} с  "
            f"{statistics.mean(r.model_calls for r in group):.1f} выз.  {scenario}"
        )
        for r in group:
            if not r.ok:
                lines.append(f"        ✗ {'; '.join(r.problems)} → {r.answer[:120]!r}")
    seconds = [r.seconds for r in runs]
    reached = [r for r in runs if not r.unreachable]
    lines += [
        "",
        f"верно {sum(r.ok for r in runs)}/{len(runs)}   ложных «записал» {sum(r.lie for r in runs)}   "
        f"сбоев записи {sum(r.write_failed for r in runs)}",
        f"связь: повторов из-за обрыва {sum(r.attempts - 1 for r in runs)}, "
        f"так и не дошли до модели {len(runs) - len(reached)} "
        f"(среди дошедших верно {sum(r.ok for r in reached)}/{len(reached)})",
        f"время на ход: среднее {statistics.mean(seconds):.1f} с, медиана {statistics.median(seconds):.1f} с, "
        f"максимум {max(seconds):.1f} с   вызовов модели в среднем {statistics.mean(r.model_calls for r in runs):.2f}",
    ]
    return "\n".join(lines)


def save_report(runs: list[Run], root: Path) -> Path:
    path = root / f"report-{datetime.datetime.now():%Y%m%d-%H%M%S}.json"
    path.write_text(json.dumps([asdict(r) for r in runs], ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _line(run: Run) -> str:
    mark = "ok " if run.ok else ("🔌 " if run.unreachable else "✗  ")
    return f"{mark}{run.seconds:5.1f} с  {run.model_calls} выз.  {run.scenario}"
