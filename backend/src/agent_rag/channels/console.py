"""Консольный канал: гонять агента без Telegram.

Тонкая обёртка над Runtime — та же сессия, тот же агент, что будут у бота.
"""

import asyncio

from agent_rag.agent.core import TurnResult
from agent_rag.agent.runtime import Runtime

HELP = "/new — новый разговор, /exit — выход"


def format_result(result: TurnResult) -> str:
    lines = [f"\nагент> {result.answer}"]
    if result.sources:
        lines.append(f"  источники: {', '.join(result.sources)}")
    if result.changed_files:
        lines.append(f"  изменены: {', '.join(result.changed_files)}")
    tools = ", ".join(f"{t.name}({t.arg})" + ("" if t.ok else " ✗") for t in result.tools)
    lines.append(
        f"  [{result.model_calls} выз. модели, {result.seconds:.1f} с" + (f"; тулзы: {tools}" if tools else "") + "]"
    )
    return "\n".join(lines)


async def one_turn(runtime: Runtime, user_id: str, message: str, new: bool = False) -> TurnResult:
    session = runtime.sessions.new(user_id) if new else runtime.sessions.current(user_id)
    print(f"сессия {session.id}")
    result = await runtime.agent.run_turn(session, message)
    print(format_result(result))
    return result


async def repl(runtime: Runtime, user_id: str, new: bool = False) -> None:
    session = runtime.sessions.new(user_id) if new else runtime.sessions.current(user_id)
    print(f"Сессия {session.id} (ходов: {len(session.turns())}). {HELP}")
    while True:
        try:
            message = (await asyncio.to_thread(input, "\nты> ")).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        if not message:
            continue
        if message in ("/exit", "/quit"):
            return
        if message == "/new":
            session = runtime.sessions.new(user_id)
            print(f"Новая сессия {session.id}")
            continue
        result = await runtime.agent.run_turn(session, message)
        print(format_result(result))
