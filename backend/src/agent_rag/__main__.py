"""Точка входа: `python -m agent_rag <команда>`.

`desktop` — бэкенд для окна Electron (его запускает приложение само).
Остальные команды — для разработки и замеров, как в agent-rag; запускать из
корня репозитория (там eval/). Папка данных — AGENT_DATA_DIR, ключ модели —
LLM_API_KEY в окружении или в .env текущей папки.
"""

import argparse
import asyncio
import json
import logging
import math
import sys
import uuid
from pathlib import Path

from pydantic import ValidationError

from agent_rag.layout import Layout
from agent_rag.llm import LLMClient
from agent_rag.logs import session_scope, setup_logging
from agent_rag.rag.engine import Engine
from agent_rag.rag.evaluate import evaluate, format_report, load_questions
from agent_rag.settings import Settings
from agent_rag.agent.runtime import Runtime
from agent_rag.agent.scenarios import ScenarioRunner, save_report, summary
from agent_rag.channels.console import one_turn, repl
from agent_rag.tools import TOOLS, call_tool

log = logging.getLogger("agent_rag.cli")


def _eval_index(layout: Layout) -> Path:
    # Свой индекс рядом с рабочим, но не он: эталон не смешивается с заметками.
    # Между прогонами индекс не стирается — сверка сама поймёт, что поменялось.
    return layout.service_dir / "eval-index"


def cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    return dot / (math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b)))


async def check(llm: LLMClient, settings: Settings) -> None:
    """Проверить связь с моделями: чат и оба эмбеддинга."""
    reply = await llm.chat([{"role": "user", "content": "Ответь одним словом: ты на связи?"}])
    print(f"\nчат ({settings.llm.chat_model}): {(reply.content or '').strip()!r}")

    docs = [
        "Коля — мой однокурсник, живёт в Серпухове.",
        "Борщ варят на говяжьем бульоне со свёклой и капустой.",
    ]
    question = "В каком городе живёт Коля?"
    doc_vectors = await llm.embed_documents(docs)
    query_vector = await llm.embed_query(question)
    print(f"эмбеддинги: {len(doc_vectors)} документа по {len(doc_vectors[0])}, вопрос {len(query_vector)}")
    print(f"сходство с вопросом «{question}»:")
    for doc, vector in zip(docs, doc_vectors):
        print(f"  {cosine(query_vector, vector):.3f}  {doc}")


async def reindex(llm: LLMClient, settings: Settings, layout: Layout) -> None:
    """Привести индекс рабочей папки к её содержимому."""
    engine = Engine.open(layout.workspace, layout.rag_dir, llm, settings)
    try:
        report = await engine.indexer.reconcile()
    finally:
        engine.close()
    if report.rebuilt:
        print("параметры индекса изменились — индекс построен заново")
    print(
        f"новых {len(report.added)}, изменённых {len(report.updated)}, "
        f"удалённых {len(report.removed)}, без изменений {report.unchanged}"
    )


async def search(
    llm: LLMClient, settings: Settings, layout: Layout, query: str, corpus: Path | None
) -> None:
    """Показать ровно то, что получит модель от search_rag."""
    if corpus is None:
        engine = Engine.open(layout.workspace, layout.rag_dir, llm, settings)
    else:
        engine = Engine.open(corpus, _eval_index(layout), llm, settings)
    try:
        if corpus is not None:
            await engine.indexer.reconcile()
        fragments = await engine.searcher.search(query)
    finally:
        engine.close()
    if not fragments:
        print("ничего не нашлось — индекс пуст? сначала: python -m agent_rag reindex")
    for f in fragments:
        kind = "файл целиком" if f.whole_file else "кусок с соседями"
        print(f"\n=== {f.path}  сходство {f.score:.3f}, {kind}, {len(f.text)} симв.\n{f.text}")


async def run_eval(
    llm: LLMClient, settings: Settings, layout: Layout, corpus: Path, questions_file: Path
) -> None:
    """Прогнать эталонные вопросы на отдельном индексе из eval/corpus."""
    questions = load_questions(questions_file, corpus)
    engine = Engine.open(corpus, _eval_index(layout), llm, settings)
    try:
        await engine.indexer.reconcile()
        report = await evaluate(engine.searcher, questions)
    finally:
        engine.close()
    s = settings
    print(
        f"\nЭталон: {len(questions)} вопросов, корпус {corpus}\n"
        f"chunk_size={s.index.chunk_size} chunk_overlap={s.index.chunk_overlap} "
        f"candidates={s.search.candidates} rerank={s.search.rerank} max_files={s.search.max_files}\n"
    )
    print(format_report(report))


async def run_tool(
    settings: Settings, layout: Layout, session_id: str, name: str, raw_args: str, message: str | None
) -> None:
    """Вызвать тулз на настоящей рабочей папке — с git, песочницей и переиндексацией."""
    runtime = await Runtime.open(settings, layout)
    try:
        result = await call_tool(TOOLS, name, raw_args, runtime.agent.tool_context(session_id, message))
    finally:
        await runtime.close()
    print(f"\n{result.text}\n")
    print(f"ok={result.ok}  изменены={result.changed}  прочитаны={result.seen}")


async def chat(settings: Settings, layout: Layout, user: str, message: str | None, new: bool) -> None:
    runtime = await Runtime.open(settings, layout)
    try:
        if message:
            await one_turn(runtime, user, message, new)
        else:
            await repl(runtime, user, new)
    finally:
        await runtime.close()


async def run_scenarios(
    settings: Settings, layout: Layout, repeats: int, only: str | None, retries: int, spec: Path
) -> None:
    import os

    os.environ.setdefault("HF_HUB_OFFLINE", "1")  # модели docling (вложения) — только из папки
    root = layout.service_dir / "scenarios"
    runner = ScenarioRunner(settings, root, spec, Path("eval/corpus"))
    print(f"прогонов на сценарий: {repeats}, повторов при обрыве связи: до {retries}")
    runs = await runner.run(repeats, set(only.split(",")) if only else None, retries)
    print(summary(runs))
    print(f"\nотчёт: {save_report(runs, root)}")


def run_ingest_eval(settings: Settings, only: str | None) -> None:
    """Разобрать эталонные вложения и проверить факты (eval/attachments.yaml)."""
    import os

    from agent_rag.ingest.convert import Vision
    from agent_rag.ingest.evaluate import format_case, format_summary, load_cases, run_case

    os.environ.setdefault("HF_HUB_OFFLINE", "1")  # модели docling — только из папки
    models = Path(os.environ.get("AGENT_RUNTIME_DIR", "build/runtime")) / "models"
    cases = load_cases(Path("eval/attachments.yaml"))
    if only:
        cases = [c for c in cases if c.file in only.split(",")]
    vision = Vision(settings)
    outcomes = []
    for case in cases:
        outcome = run_case(case, Path("eval/attachments"), settings, models, vision)
        print(format_case(outcome), flush=True)  # по файлу сразу: разбор фото идёт секунды
        outcomes.append(outcome)
    print("\n" + format_summary(outcomes))


def main() -> int:
    if sys.argv[1:2] == ["desktop"]:
        # Бэкенд окна: свои настройки запуска, свой лог — см. desktop/launch.py
        from agent_rag.desktop.launch import main as desktop_main

        desktop_main()
        return 0
    # Git Bash отдаёт Python не консоль, а трубу, и без этого Python пишет
    # в неё в cp1251 — кириллица превращается в кракозябры.
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(prog="python -m agent_rag")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("desktop", help="бэкенд для окна Electron (запускает само приложение)")
    commands.add_parser("check", help="проверить связь с моделями: чат и оба эмбеддинга")
    commands.add_parser("reindex", help="сверить индекс с рабочей папкой")
    search_cmd = commands.add_parser("search", help="поиск: то, что получит модель")
    search_cmd.add_argument("query")
    search_cmd.add_argument(
        "--eval", action="store_true", help="искать по эталонному корпусу eval/corpus"
    )
    eval_cmd = commands.add_parser("eval", help="замер качества поиска на эталоне")
    eval_cmd.add_argument("--corpus", type=Path, default=Path("eval/corpus"))
    eval_cmd.add_argument("--questions", type=Path, default=Path("eval/questions.yaml"))
    commands.add_parser("tools", help="показать описания тулзов — ровно то, что увидит модель")
    tool_cmd = commands.add_parser("tool", help="вызвать тулз руками, как это сделает агент")
    tool_cmd.add_argument("name", choices=sorted(TOOLS))
    tool_cmd.add_argument("args", nargs="?", default="{}", help="аргументы JSON-строкой")
    tool_cmd.add_argument("--args-file", type=Path, help="аргументы из JSON-файла (удобно в PowerShell)")
    tool_cmd.add_argument("--message", help="сообщение пользователя — попадёт в callout «Исходный текст»")
    chat_cmd = commands.add_parser("chat", help="разговор с агентом в консоли")
    chat_cmd.add_argument("--user", default="console-local", help="чья сессия: папка в chat/")
    chat_cmd.add_argument("--message", help="один ход с этим сообщением и выход (без интерактива)")
    chat_cmd.add_argument("--new", action="store_true", help="начать новую сессию")
    ingest_cmd = commands.add_parser("ingest-eval", help="замер разбора вложений: eval/attachments.yaml")
    ingest_cmd.add_argument("--only", help="только эти файлы, через запятую")
    scen_cmd = commands.add_parser("scenarios", help="живые сценарии агента на копии eval/corpus")
    scen_cmd.add_argument("--repeats", type=int, default=2, help="прогонов на сценарий")
    scen_cmd.add_argument("--only", help="только эти сценарии, через запятую")
    scen_cmd.add_argument(
        "--retries", type=int, default=2, help="повторить прогон, если до модели не достучались (сеть/сервер)"
    )
    scen_cmd.add_argument("--spec", type=Path, default=Path("eval/agent_scenarios.yaml"),
                          help="файл сценариев; с вложениями — eval/attachment_scenarios.yaml")
    args = parser.parse_args()

    try:
        settings = Settings()
    except ValidationError as error:
        # Только поле и причина: полный текст ошибки pydantic цитирует
        # входные данные, а среди них может оказаться ключ.
        print("Настройки не прочитались:", file=sys.stderr)
        for problem in error.errors(include_input=False):
            field = ".".join(str(part) for part in problem["loc"])
            print(f"  {field}: {problem['msg']}", file=sys.stderr)
        print("Проверь settings.json в папке данных и переменные окружения.", file=sys.stderr)
        return 2
    if args.command != "tools" and settings.llm_api_key is None:
        print("Нет ключа модели: задай LLM_API_KEY в окружении или в .env текущей папки.", file=sys.stderr)
        return 2

    layout = Layout(settings.agent_data_dir)
    layout.ensure()
    setup_logging(
        layout.log_file,
        settings.secret_values(),
        file_level=settings.log.file_level,
        # В чате консоль — для разговора: туда только WARNING и выше, в app.log — всё.
        console_level="WARNING" if args.command in ("chat", "scenarios") else settings.log.console_level,
        retention_days=settings.log.retention_days,
    )

    async def run() -> None:
        llm = LLMClient(settings.llm, settings.llm_api_key.get_secret_value() if settings.llm_api_key else "")
        try:
            if args.command == "check":
                await check(llm, settings)
            elif args.command == "reindex":
                await reindex(llm, settings, layout)
            elif args.command == "search":
                corpus = Path("eval/corpus") if args.eval else None
                await search(llm, settings, layout, args.query, corpus)
            elif args.command == "eval":
                await run_eval(llm, settings, layout, args.corpus, args.questions)
            elif args.command == "tools":
                print(json.dumps([t.schema() for t in TOOLS.values()], ensure_ascii=False, indent=2))
            elif args.command == "tool":
                raw = args.args_file.read_text(encoding="utf-8-sig") if args.args_file else args.args
                await run_tool(settings, layout, session_id, args.name, raw, args.message)
            elif args.command == "chat":
                await chat(settings, layout, args.user, args.message, args.new)
            elif args.command == "ingest-eval":
                await asyncio.to_thread(run_ingest_eval, settings, args.only)
            elif args.command == "scenarios":
                await run_scenarios(settings, layout, args.repeats, args.only, args.retries, args.spec)
        finally:
            await llm.close()

    session_id = str(uuid.uuid4())
    with session_scope(session_id):
        log.info("command=%s data_dir=%s", args.command, layout.root)
        if args.command != "chat":  # у чата свой UUID сессии — его печатает сам чат
            print(f"UUID сессии: {session_id}")
        print(f"лог: {layout.log_file}")
        try:
            asyncio.run(run())
        except KeyboardInterrupt:  # bot и chat работают, пока их не остановят Ctrl+C
            log.info("command %s остановлена пользователем", args.command)
            return 0
        except Exception:
            # Ловим сами: непойманное исключение Python печатает мимо логгера —
            # без UUID сессии и без маскировки секретов.
            log.exception("command %s failed", args.command)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
