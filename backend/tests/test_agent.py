"""Агент на поддельной модели: заранее заданные ответы, каждый запрос запоминается.

Остальное настоящее: тулзы, git во временной папке, индекс на подделках из fakes.py.
Схема хода: вызов 1 — ответ или поиск/чтение; вызов 2 — JSON {answer, sources, writes};
записи выполняет код.
"""

import asyncio
import copy
import datetime
import json
import logging
import os
from types import SimpleNamespace

import pytest
from fakes import FakeEmbedder, MemoryStore
from openai.types.chat import ChatCompletionMessage, ChatCompletionMessageFunctionToolCall
from openai.types.chat.chat_completion_message_function_tool_call import Function

from agent_rag.agent.core import Agent
from agent_rag.agent.sessions import SessionStore, ToolCallRecord, Turn
from agent_rag.rag.db import IndexDB
from agent_rag.rag.indexer import Indexer
from agent_rag.rag.search import Searcher
from agent_rag.settings import AgentSettings, IndexSettings, IngestSettings, SearchSettings, ToolSettings
from agent_rag.tools.git import WorkspaceGit

AGENT_CFG = AgentSettings(
    history_turns=10, max_tool_calls=5, max_tool_rounds=1,
    thinking_tools=True, thinking_final=True, write_mode="rewrite",
)
TOOL_CFG = ToolSettings(
    list_max_depth=4, list_max_entries=200, read_max_chars=20000,
    read_extensions=[".md", ".txt"], write_extensions=[".md", ".txt"], create_extensions=[".md"],
    git_timeout_s=30,
)
INGEST_CFG = IngestSettings(
    max_file_mb=50, max_pages=200, max_vlm_pages=30, scan_page_min_chars=40, max_chars_to_model=30000,
    vlm_image_side=1600, vlm_timeout_s=60, vlm_max_tokens=4096, inbox_retention_days=7,
)
EDIT_KOLYA = {"tool": "edit_file", "path": "люди/коля.md", "old_text": "живёт в Серпухове", "new_text": "живёт в Подольске"}


def text(content):
    return ChatCompletionMessage(role="assistant", content=content)


def calls(*items):
    return ChatCompletionMessage(
        role="assistant",
        content=None,
        tool_calls=[
            ChatCompletionMessageFunctionToolCall(
                id=f"call_{i}", type="function",
                function=Function(name=name, arguments=json.dumps(args, ensure_ascii=False)),
            )
            for i, (name, args) in enumerate(items)
        ],
    )


def final(answer, sources=(), writes=()):
    return text(json.dumps({"answer": answer, "sources": list(sources), "writes": list(writes)}, ensure_ascii=False))


READ_KOLYA = calls(("read_file", {"path": "люди/коля.md"}))


class FakeLLM:
    def __init__(self, *replies, delay=0.0):
        self.replies = list(replies)
        self.requests = []
        self.delay = delay

    async def chat(self, messages, tools=None, *, json_mode=False, thinking=True, schema=None):
        self.requests.append(SimpleNamespace(
            messages=copy.deepcopy(messages), tools=tools, json_mode=json_mode, thinking=thinking, schema=schema,
        ))
        await asyncio.sleep(self.delay)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


@pytest.fixture
async def world(tmp_path):
    ws = tmp_path / "ws"
    (ws / "люди").mkdir(parents=True)
    (ws / "люди" / "коля.md").write_text("## Коля\n\n- живёт в Серпухове\n- любит чай\n", encoding="utf-8")
    db = IndexDB(tmp_path / "index.sqlite")
    store, embedder = MemoryStore(), FakeEmbedder()
    indexer = Indexer(ws, db, store, embedder, IndexSettings(extensions=[".md"], chunk_size=1000, chunk_overlap=150), "m")
    await indexer.reconcile()
    searcher = Searcher(db, store, embedder, SearchSettings(
        candidates=20, rerank=False, max_files=5, small_file_chars=4000, neighbors=1, max_chunks_per_file=2, max_result_chars=12000,
    ))
    git = WorkspaceGit(ws, tmp_path / "no-hooks", timeout_s=30)
    await git.ensure()
    sessions = SessionStore(tmp_path / "chat")

    def make_agent(llm, ingest=INGEST_CFG, **overrides):
        cfg = SimpleNamespace(agent=AGENT_CFG.model_copy(update=overrides), tools=TOOL_CFG, ingest=ingest)
        return Agent(llm, indexer, searcher, git, asyncio.Lock(), ws, cfg)

    yield SimpleNamespace(ws=ws, session=sessions.current("console-local"), make_agent=make_agent,
                          db=db, searcher=searcher)
    db.close()


def kolya(world):
    return (world.ws / "люди" / "коля.md").read_text(encoding="utf-8")


# --- ответ сразу, без тулзов ---


async def test_direct_answer_is_one_call_and_sources_can_come_from_history(world):
    world.session.append(Turn(n=1, at="t", user="где живёт коля", answer="В Серпухове.", sources=["люди/коля.md"]))
    llm = FakeLLM(text("Как я уже говорил — в Серпухове.\n\n**Источники:** люди/коля.md, выдуманный.md"))

    result = await world.make_agent(llm).run_turn(world.session, "напомни, где он живёт")

    assert result.answer == "Как я уже говорил — в Серпухове."
    assert result.sources == ["люди/коля.md"]  # из истории — можно; выдуманный — отброшен
    assert (result.model_calls, result.changed_files) == (1, [])


async def test_the_message_goes_to_the_model_as_is(world):
    llm = FakeLLM(text("Не знаю."))
    await world.make_agent(llm).run_turn(world.session, "где живёт коля")
    first = llm.requests[0]
    assert first.messages[-1] == {"role": "user", "content": "где живёт коля"}  # без подмешанного поиска
    assert first.tools and "Записывать на этом шаге нельзя" in first.messages[0]["content"]


async def test_empty_direct_answer_falls_through_to_the_final_json(world):
    # из живых прогонов: на «???» и «какая у меня группа крови?» модель без тулзов
    # возвращала одну строку «Источники:» — раньше ход кончался «модель не сформулировала ответ»
    llm = FakeLLM(text("Источники:"), final("Не понял — что нужно сделать?"))
    result = await world.make_agent(llm).run_turn(world.session, "???")
    assert result.answer == "Не понял — что нужно сделать?"
    assert result.model_calls == 2
    assert llm.requests[1].json_mode and llm.requests[1].tools is None


async def test_answer_as_json_without_tools_is_also_understood(world):
    llm = FakeLLM(final("Не знаю."))
    result = await world.make_agent(llm).run_turn(world.session, "где живёт коля")
    assert result.answer == "Не знаю."


# --- поиск/чтение, потом итог с записями ---


async def test_reads_first_then_writes_from_the_final_json(world):
    llm = FakeLLM(
        calls(("search_rag", {"query": "где живёт коля"})),
        final("Записал: Коля теперь в Подольске.", sources=["люди/коля.md", "чужой.md"], writes=[EDIT_KOLYA]),
    )

    result = await world.make_agent(llm).run_turn(world.session, "коля переехал в подольск")

    assert result.answer == "Записал: Коля теперь в Подольске."
    assert result.changed_files == ["люди/коля.md"]   # из фактов кода
    assert result.sources == ["люди/коля.md"]         # чужой.md модель не видела
    assert result.model_calls == 2
    assert [t.name for t in result.tools] == ["search_rag", "edit_file"]
    assert "живёт в Подольске" in kolya(world)
    second = llm.requests[1]
    assert second.tools is None and second.json_mode
    assert [m["role"] for m in second.messages][-3:] == ["assistant", "tool", "user"]
    assert '"writes"' in second.messages[-1]["content"]


async def test_writes_are_refused_before_the_final_step(world):
    llm = FakeLLM(calls(("edit_file", {k: v for k, v in EDIT_KOLYA.items() if k != "tool"})), final("Понял."))

    result = await world.make_agent(llm).run_turn(world.session, "коля переехал")

    assert "Серпухове" in kolya(world) and result.changed_files == [] and result.tools == []
    tool_message = next(m for m in llm.requests[1].messages if m["role"] == "tool")
    assert "только поиск и чтение" in tool_message["content"]


async def test_failed_write_is_reported_by_code_once(world, caplog):
    bad = EDIT_KOLYA | {"old_text": "живёт в Твери"}
    # Ремонтный вызов тоже промахивается — второй раз тем же old_text.
    llm = FakeLLM(READ_KOLYA, final("Записал.", writes=[bad]), text(json.dumps({"writes": [bad]})))

    with caplog.at_level(logging.WARNING, logger="agent_rag.agent.core"):
        result = await world.make_agent(llm).run_turn(world.session, "коля переехал")

    assert result.changed_files == []
    assert "⚠️ Проверка кода: не всё записано" in result.answer and "люди/коля.md: Ошибка" in result.answer
    assert "запись не состоялась" not in result.answer  # второе предупреждение не нужно
    assert "не удались записи" in caplog.text
    assert result.model_calls == 3  # поиск, итог, ремонт


# --- ремонтный вызов при неточном old_text ---


async def test_repair_call_fixes_an_inexact_old_text(world):
    bad = EDIT_KOLYA | {"old_text": "живёт в Твери"}  # такого текста в файле нет
    llm = FakeLLM(READ_KOLYA, final("Записал: Коля в Подольске.", writes=[bad]),
                  text(json.dumps({"writes": [EDIT_KOLYA]})))

    result = await world.make_agent(llm).run_turn(world.session, "коля переехал в подольск")

    assert result.answer == "Записал: Коля в Подольске."  # ответ не поменялся
    assert result.changed_files == ["люди/коля.md"]
    assert "живёт в Подольске" in kolya(world)
    assert "⚠️" not in result.answer
    assert result.model_calls == 3
    repair_request = llm.requests[2]
    assert repair_request.tools is None and repair_request.json_mode
    assert "кусок не найден" in repair_request.messages[-1]["content"]  # текст ошибки
    assert "живёт в Серпухове" in repair_request.messages[-1]["content"]  # текущий файл


async def test_repair_call_is_not_made_for_unknown_tool(world):
    llm = FakeLLM(READ_KOLYA, final("Готово.", writes=[{"tool": "delete_file", "path": "люди/коля.md"}]))
    result = await world.make_agent(llm).run_turn(world.session, "поправь")
    assert "не всё записано" in result.answer
    assert result.model_calls == 2  # непонятную запись чинить нечем — ремонта не было


async def test_repair_call_giving_up_is_caught_by_the_unconfirmed_change_check(world):
    bad = EDIT_KOLYA | {"old_text": "живёт в Твери"}
    llm = FakeLLM(READ_KOLYA, final("Записал.", writes=[bad]), text(json.dumps({"writes": []})))
    result = await world.make_agent(llm).run_turn(world.session, "коля переехал")
    assert result.changed_files == []
    assert "запись не состоялась" in result.answer  # ремонт сдался — записи правда не было


async def test_repair_call_failure_falls_back_to_the_original_report(world, caplog):
    bad = EDIT_KOLYA | {"old_text": "живёт в Твери"}
    llm = FakeLLM(READ_KOLYA, final("Записал.", writes=[bad]), RuntimeError("503"))

    with caplog.at_level(logging.WARNING, logger="agent_rag.agent.core"):
        result = await world.make_agent(llm).run_turn(world.session, "коля переехал")

    assert result.changed_files == []
    assert "люди/коля.md: Ошибка" in result.answer
    assert "ремонтный вызов не удался" in caplog.text


@pytest.mark.parametrize("writes", [
    [{"tool": "delete_file", "path": "люди/коля.md"}],  # удаления не существует
    ["просто строка"],
    [EDIT_KOLYA] * 6,                                     # больше лимита в 5
])
async def test_strange_or_too_many_writes(world, writes):
    result = await world.make_agent(FakeLLM(READ_KOLYA, final("Готово.", writes=writes))).run_turn(world.session, "поправь")
    assert "не всё записано" in result.answer
    assert (world.ws / "люди" / "коля.md").exists()


async def test_broken_final_json_writes_nothing(world):
    llm = FakeLLM(READ_KOLYA, text("Записал, всё хорошо"))
    result = await world.make_agent(llm).run_turn(world.session, "коля переехал")
    assert result.changed_files == [] and "Серпухове" in kolya(world)
    assert result.answer.endswith("запись не состоялась.")


async def test_empty_answer_after_successful_write_says_what_changed(world):
    llm = FakeLLM(READ_KOLYA, final("", writes=[EDIT_KOLYA]))
    result = await world.make_agent(llm).run_turn(world.session, "коля переехал")
    assert result.answer == "Готово. Изменены: люди/коля.md."


async def test_reads_over_the_limit_are_answered_but_not_executed(world, caplog):
    llm = FakeLLM(calls(*[("read_file", {"path": "люди/коля.md"})] * 7), final("Прочитал."))

    with caplog.at_level(logging.WARNING, logger="agent_rag.agent.core"):
        result = await world.make_agent(llm).run_turn(world.session, "прочитай")

    assert len(result.tools) == 5
    tool_messages = [m for m in llm.requests[1].messages if m["role"] == "tool"]
    assert len(tool_messages) == 7  # на каждый вызов модели — ответ
    assert all("Не выполнено" in m["content"] for m in tool_messages[5:])
    assert "выполняю первые 5" in caplog.text


async def test_read_error_goes_to_model_and_to_history_stub(world):
    agent = world.make_agent(FakeLLM(
        calls(("read_file", {"path": "люди/нет-такого.md"})),
        final("Такого файла нет."),
        text("Понял."),
    ))

    result = await agent.run_turn(world.session, "прочитай")
    await agent.run_turn(world.session, "ладно")

    assert result.tools == [ToolCallRecord("read_file", "люди/нет-такого.md", False)]
    tool_message = next(m for m in agent._llm.requests[1].messages if m["role"] == "tool")
    assert tool_message["content"].startswith("Ошибка")
    stub = next(m for m in agent._llm.requests[2].messages if m["role"] == "tool")
    assert stub["content"].startswith("[ошибка")


async def test_sources_line_inside_the_final_answer_is_cut_out(world):
    # из живого прогона: модель копирует формат истории («…\n\nИсточники: …») в answer,
    # и в Telegram источники выходили дважды
    llm = FakeLLM(READ_KOLYA, final("Коля живёт в Серпухове.\n\nИсточники: люди/коля.md", sources=[]))
    result = await world.make_agent(llm).run_turn(world.session, "где живёт коля")
    assert result.answer == "Коля живёт в Серпухове."
    assert result.sources == ["люди/коля.md"]  # не потерялись: файл модель правда читала


@pytest.mark.parametrize(("content", "answer"), [
    ("просто текст, а не JSON", "просто текст, а не JSON"),
    ('```json\n{"answer": "из блока кода", "sources": []}\n```', "из блока кода"),
    ('Вот ответ: {"answer": "внутри текста", "sources": []}', "внутри текста"),
])
async def test_final_answer_is_parsed_leniently(world, content, answer):
    result = await world.make_agent(FakeLLM(calls(("list_files", {})), text(content))).run_turn(world.session, "что есть")
    assert result.answer == answer


# --- история ---


async def test_history_is_last_turns_with_native_tool_calls_but_no_results(world):
    for n in range(1, 13):
        tools = [ToolCallRecord("search_rag", "где живёт коля", True)] if n == 12 else []
        world.session.append(Turn(n=n, at="t", user=f"вопрос {n}", answer=f"ответ {n}",
                                  sources=["люди/коля.md"] if n == 12 else [], tools=tools))
    llm = FakeLLM(text("ok"))

    await world.make_agent(llm).run_turn(world.session, "новый вопрос")

    messages = llm.requests[0].messages
    assert messages[1]["content"] == "вопрос 3"  # последние 10 ходов: с 3-го по 12-й
    call, stub, answer = messages[-4], messages[-3], messages[-2]
    assert call["tool_calls"][0]["function"] == {"name": "search_rag", "arguments": '{"query": "где живёт коля"}'}
    assert stub == {"role": "tool", "tool_call_id": call["tool_calls"][0]["id"],
                    "content": "[выполнено; полный результат в истории не хранится]"}
    assert answer == {"role": "assistant", "content": "ответ 12\n\nИсточники: люди/коля.md"}
    assert len(messages) == 1 + 20 + 2 + 1  # system + 10 ходов + вызов и заглушка + новое
    assert not any("пометка" in (m.get("content") or "") for m in messages)  # копировать нечего


# --- история устарела: файл поменяли руками после разговора о нём ---

STALE_MARK = "Заметки изменились после разговора"


def set_mtime(path, iso: str, shift_s: float = 0.0):
    ts = datetime.datetime.fromisoformat(iso).timestamp() + shift_s
    os.utime(path, (ts, ts))


async def test_note_edited_after_the_talk_is_flagged_in_the_system_prompt(world):
    # из живой проверки этапа 7: «Гоша по вторникам» в истории, в файле уже пятница
    world.session.append(Turn(n=1, at="2026-01-10T12:00:00", user="где коля", answer="В Туле.",
                              sources=["люди/коля.md"]))
    set_mtime(world.ws / "люди" / "коля.md", "2026-01-10T12:00:00", shift_s=3600)
    llm = FakeLLM(text("ok"))

    await world.make_agent(llm).run_turn(world.session, "напомни, где он живёт")

    system = llm.requests[0].messages[0]["content"]
    assert STALE_MARK in system and "люди/коля.md (изменён)" in system


async def test_no_flag_when_the_note_is_older_than_the_talk(world):
    world.session.append(Turn(n=1, at="2026-01-10T12:00:00", user="где коля", answer="В Серпухове.",
                              sources=["люди/коля.md"]))
    set_mtime(world.ws / "люди" / "коля.md", "2026-01-10T12:00:00", shift_s=-3600)
    llm = FakeLLM(text("ok"))
    await world.make_agent(llm).run_turn(world.session, "напомни")
    assert STALE_MARK not in llm.requests[0].messages[0]["content"]


async def test_agents_own_write_in_that_turn_is_not_flagged(world):
    # Turn.at обрезан до секунды: правка агента в том же ходе «новее» на доли секунды
    world.session.append(Turn(n=1, at="2026-01-10T12:00:05", user="коля переехал", answer="Записал.",
                              changed_files=["люди/коля.md"]))
    set_mtime(world.ws / "люди" / "коля.md", "2026-01-10T12:00:05", shift_s=0.8)
    llm = FakeLLM(text("ok"))
    await world.make_agent(llm).run_turn(world.session, "спасибо")
    assert STALE_MARK not in llm.requests[0].messages[0]["content"]


async def test_a_later_talk_about_the_edited_note_makes_it_fresh_again(world):
    for n, at in ((1, "2026-01-10T12:00:00"), (2, "2026-01-12T12:00:00")):
        world.session.append(Turn(n=n, at=at, user="где коля", answer="…", sources=["люди/коля.md"]))
    set_mtime(world.ws / "люди" / "коля.md", "2026-01-11T12:00:00")  # между двумя разговорами
    llm = FakeLLM(text("ok"))
    await world.make_agent(llm).run_turn(world.session, "напомни")
    assert STALE_MARK not in llm.requests[0].messages[0]["content"]


async def test_deleted_note_is_flagged_and_dropped_from_sources(world):
    world.session.append(Turn(n=1, at="2026-01-10T12:00:00", user="кто играет в шахматы", answer="Гоша.",
                              sources=["люди/гоша.md"]))  # файла уже нет — удалили руками
    llm = FakeLLM(text("Гоша, по пятницам.\n\nИсточники: люди/гоша.md"))

    result = await world.make_agent(llm).run_turn(world.session, "кто играет в шахматы?")

    assert "люди/гоша.md (удалён)" in llm.requests[0].messages[0]["content"]
    assert result.sources == []  # ссылка под ответом вела бы на несуществующий файл


async def test_turn_and_full_tool_log_are_saved(world):
    llm = FakeLLM(READ_KOLYA, final("Прочитал.", sources=["люди/коля.md"]))
    await world.make_agent(llm).run_turn(world.session, "прочитай колю")

    [turn] = world.session.turns()
    assert (turn.answer, turn.sources) == ("Прочитал.", ["люди/коля.md"])
    log = json.loads((world.session.dir / "tools" / "0001.json").read_text(encoding="utf-8"))
    assert "любит чай" in log["calls"][0]["result"]  # полный результат — на диске, не в истории


async def test_turns_of_one_session_run_one_after_another(world):
    llm = FakeLLM(text("первый"), text("второй"), delay=0.05)
    agent = world.make_agent(llm)

    await asyncio.gather(agent.run_turn(world.session, "раз"), agent.run_turn(world.session, "два"))

    assert any(m["content"] == "раз" for m in llm.requests[1].messages[1:-1])  # второй видит первый


# --- «записал», а записи не было ---


async def test_claimed_write_without_writes_gets_a_warning(world):
    # Случай из живого прогона: модель не записала, но ответила, что создала файл.
    llm = FakeLLM(text("Создал файл `люди/лёша-сосед.md` с записью про Лёшу."))
    result = await world.make_agent(llm).run_turn(world.session, "запиши про лёшу")
    assert result.changed_files == []
    assert result.answer.endswith("ни один файл не изменён — запись не состоялась.")


async def test_final_json_claiming_a_write_without_writes_gets_a_warning(world):
    result = await world.make_agent(FakeLLM(READ_KOLYA, final("Обновил заметку."))).run_turn(world.session, "обнови")
    assert "запись не состоялась" in result.answer


@pytest.mark.parametrize("answer", [
    "Ты записал, что Коля живёт в Серпухове.",   # про действие пользователя
    "Не записал: такого файла нет.",             # честный отказ
    "Коля живёт в Серпухове.",
    # из живого прогона: уточнение, а не отчёт о записи
    "Уточните, про какого Колю речь, чтобы я записал номер в правильное место.",
    "Скажи, какой номер, — чтобы записать его.",
    "Я бы записал, но не знаю, о ком речь.",
    "Записал бы, если бы знал, в какой файл.",
])
async def test_no_warning_when_nothing_is_claimed(world, answer):
    result = await world.make_agent(FakeLLM(text(answer))).run_turn(world.session, "что про колю")
    assert result.answer == answer


async def test_no_warning_when_the_write_really_happened(world):
    llm = FakeLLM(calls(("search_rag", {"query": "лёша"})),
                  final("Записал про Лёшу.", writes=[{"tool": "write_file", "path": "люди/лёша.md", "body": "## Лёша"}]))
    result = await world.make_agent(llm).run_turn(world.session, "запиши про лёшу")
    assert result.answer == "Записал про Лёшу." and result.changed_files == ["люди/лёша.md"]


# --- настройки ---


async def test_thinking_flags_follow_settings(world):
    llm = FakeLLM(calls(("list_files", {})), final("ok"))
    await world.make_agent(llm, thinking_tools=False, thinking_final=True).run_turn(world.session, "что есть")
    assert [r.thinking for r in llm.requests] == [False, True]
    assert [r.json_mode for r in llm.requests] == [False, True]


async def test_more_rounds_turn_it_into_a_loop(world):
    llm = FakeLLM(
        calls(("search_rag", {"query": "коля"})),
        READ_KOLYA,
        final("Готово.", writes=[EDIT_KOLYA | {"old_text": "любит чай", "new_text": "любит кофе"}]),
    )
    result = await world.make_agent(llm, max_tool_rounds=2).run_turn(world.session, "коля теперь пьёт кофе")
    assert result.model_calls == 3 and result.changed_files == ["люди/коля.md"]
    assert llm.requests[1].tools  # во втором раунде тулзы снова доступны


# --- сбои модели ---


async def test_model_failure_at_the_final_step_writes_nothing(world):
    result = await world.make_agent(FakeLLM(READ_KOLYA, RuntimeError("503"))).run_turn(world.session, "коля переехал")
    assert result.answer.startswith("Не получилось получить ответ модели (RuntimeError)")
    assert "Ничего не записано" in result.answer
    assert result.changed_files == [] and "Серпухове" in kolya(world)


async def test_model_unreachable_is_an_answer_not_a_crash(world):
    result = await world.make_agent(FakeLLM(ConnectionError("нет сети"))).run_turn(world.session, "привет")
    assert result.answer.startswith("Не получилось получить ответ модели (ConnectionError)")
    assert result.model_calls == 0
