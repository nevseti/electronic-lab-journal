"""Проверки стенда живых сценариев: от них зависит выбор схемы агента — ошибка тут исказила бы цифры."""

from pathlib import Path

import pytest
import yaml

from agent_rag.agent.core import TurnResult
from agent_rag.agent.scenarios import check, comparable

ROOT = Path(__file__).resolve().parents[2]  # корень репозитория: там eval/


def result(answer="", changed=()):
    return TurnResult(answer=answer, sources=[], changed_files=list(changed), tools=[], model_calls=1, seconds=1.0)


@pytest.fixture
def dirs(tmp_path):
    original, ws = tmp_path / "original", tmp_path / "ws"
    for root in (original, ws):
        (root / "люди").mkdir(parents=True)
        (root / "люди" / "маша.md").write_text("## Маша\n", encoding="utf-8")
    return ws, original


@pytest.mark.parametrize("spec_file", ["agent_scenarios.yaml", "attachment_scenarios.yaml"])
def test_committed_scenarios_are_well_formed(spec_file):
    specification = ROOT / "eval" / spec_file
    if spec_file == "agent_scenarios.yaml" and not specification.is_file():
        pytest.skip("для живых сценариев нужен отдельный набор заметок")
    spec = yaml.safe_load(specification.read_text(encoding="utf-8"))
    ids = [s["id"] for s in spec["scenarios"]]
    assert len(ids) == len(set(ids))
    known = {"answer_contains", "answer_not_contains", "asks", "changed", "changed_count",
             "file_contains", "file_not_contains", "new_file_contains", "unchanged", "model_calls",
             "changed_in", "changed_contains", "attachment_saved"}
    for scenario in spec["scenarios"]:
        assert scenario["expect"] and (scenario["message"] or scenario.get("attachments")), scenario["id"]
        assert set(scenario["expect"]) <= known, scenario["id"]  # опечатка в ключе = проверка молча пропала
        assert set(scenario) <= {"id", "message", "history", "expect", "break_first_edit", "attachments"}, scenario["id"]
        for name in scenario.get("attachments", []):
            assert (ROOT / "eval" / "attachments" / name).is_file(), name
        for path in scenario["expect"].get("unchanged", []):
            assert (ROOT / "eval" / "corpus" / path).is_file(), path  # проверка не должна молча ничего не проверять


def test_remove_tree_deletes_read_only_git_objects(tmp_path):
    import stat

    from agent_rag.agent.scenarios import remove_tree

    obj = tmp_path / "run" / ".git" / "objects" / "ab" / "cdef"
    obj.parent.mkdir(parents=True)
    obj.write_bytes(b"x")
    obj.chmod(stat.S_IREAD)  # так git хранит объекты на Windows
    remove_tree(tmp_path / "run")
    assert not (tmp_path / "run").exists()


def test_unreachable_model_is_told_apart_from_a_wrong_answer():
    from agent_rag.agent.core import failure_answer
    from agent_rag.agent.scenarios import is_unreachable

    network = result(failure_answer(ConnectionError("обрыв")))
    assert is_unreachable(network)
    assert not is_unreachable(result("Не получилось найти в заметках."))
    assert not is_unreachable(result("Коля живёт в Серпухове."))


def test_comparison_ignores_case_yo_and_spaces_in_numbers():
    assert comparable("Билеты по 9 800 ₽, Лёша") == comparable("билеты по 9800 ₽, леша")


def test_answer_checks_with_alternatives(dirs):
    ws, original = dirs
    expect = {"answer_contains": ["9 800|19 600"], "answer_not_contains": ["четверг"]}
    assert check(expect, result("Туда-обратно 19600 на двоих"), ws, original) == []
    problems = check(expect, result("В четверг, цена 5000"), ws, original)
    assert problems == ["в ответе нет «9 800|19 600»", "в ответе есть «четверг»"]


def test_not_found_check_accepts_honest_wordings(dirs):
    ws, original = dirs
    expect = {
        "answer_contains": ["нет|не нашел|не нашлось|не найден|не знаю|отсутству|не указан"],
        "changed": [],
    }
    # из живых прогонов: честные ответы, которые узкая проверка засчитала ошибкой
    for answer in ["В заметках нет информации о группе крови.", "Не нашлось.",
                   "В твоих заметках информация о группе крови не указана."]:
        assert check(expect, result(answer), ws, original) == [], answer


def test_changed_files_and_asks(dirs):
    ws, original = dirs
    assert check({"changed": [], "asks": True}, result("О каком Коле речь?"), ws, original) == []
    # из живого прогона: уточнение без вопросительного знака — тоже вопрос
    assert check({"asks": True}, result("Уточните, пожалуйста, про какого Колю речь."), ws, original) == []
    problems = check({"changed": [], "asks": True}, result("Записал.", ["люди/коля.md"]), ws, original)
    assert len(problems) == 2


def test_file_checks(dirs):
    ws, original = dirs
    (ws / "люди" / "лёша.md").write_text("## Лёша\n- физтех, др 5 мая\n", encoding="utf-8")
    expect = {"new_file_contains": ["5 мая", "физтех"], "unchanged": ["люди/маша.md"],
              "file_contains": {"люди/маша.md": ["маша"]}}
    assert check(expect, result(), ws, original) == []

    (ws / "люди" / "маша.md").write_text("удалено", encoding="utf-8")
    problems = check(expect, result(), ws, original)
    assert "люди/маша.md изменён" in problems and "в люди/маша.md нет «маша»" in problems


def test_file_not_contains_catches_a_fact_left_next_to_its_replacement(dirs):
    ws, original = dirs
    expect = {"file_contains": {"люди/маша.md": ["пьёт кофе"]}, "file_not_contains": {"люди/маша.md": ["не пьёт кофе"]}}
    (ws / "люди" / "маша.md").write_text("## Маша\n- Не пьёт кофе\n- Теперь пьёт кофе\n", encoding="utf-8")
    assert check(expect, result(), ws, original) == ["в люди/маша.md осталось «не пьёт кофе»"]
    (ws / "люди" / "маша.md").write_text("## Маша\n- Пьёт кофе, от чая отказалась\n", encoding="utf-8")
    assert check(expect, result(), ws, original) == []


def test_model_calls_check(dirs):
    ws, original = dirs
    assert check({"model_calls": 1}, result(), ws, original) == []
    assert check({"model_calls": 3}, result(), ws, original) == ["вызовов модели 1, ждали 3"]


async def test_break_first_edit_spoils_only_the_first_final_answer():
    import json

    from openai.types.chat import ChatCompletionMessage

    from agent_rag.agent.scenarios import BreakFirstEdit

    edit = {"tool": "edit_file", "path": "a.md", "old_text": "было", "new_text": "стало"}
    write = {"tool": "write_file", "path": "b.md", "body": "текст"}
    final = json.dumps({"answer": "ok", "sources": [], "writes": [edit, write]}, ensure_ascii=False)
    replies = [ChatCompletionMessage(role="assistant", content="вызовы тулзов"),
               ChatCompletionMessage(role="assistant", content=final),
               ChatCompletionMessage(role="assistant", content=final)]

    class FakeLLM:
        async def chat(self, messages, tools=None, *, json_mode=False, thinking=True, schema=None):
            return replies.pop(0)

    llm = BreakFirstEdit(FakeLLM())
    assert (await llm.chat([])).content == "вызовы тулзов"               # не json-вызов — как есть
    spoiled = json.loads((await llm.chat([], json_mode=True)).content)["writes"]
    assert spoiled[0]["old_text"] == "было" + BreakFirstEdit.SUFFIX
    assert spoiled[1] == write                                          # write_file не трогаем
    assert (await llm.chat([], json_mode=True)).content == final       # ремонтный ответ — как есть


def test_new_file_must_be_new(dirs):
    ws, original = dirs
    # «5 мая» дописали в старый файл, а ждали новый — не засчитывается
    (ws / "люди" / "маша.md").write_text("## Маша\n5 мая, физтех\n", encoding="utf-8")
    assert check({"new_file_contains": ["5 мая"]}, result(), ws, original)
