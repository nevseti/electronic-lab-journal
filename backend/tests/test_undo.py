"""«Отменить» под ответом: откат записей хода на настоящем git.

Агент на поддельной модели, остальное настоящее — как в test_agent.py.
"""

import os
import subprocess
import time

import pytest
from test_agent import EDIT_KOLYA, READ_KOLYA, FakeLLM, final, kolya, text, world  # noqa: F401 — world: фикстура

from agent_rag.agent.core import UndoError

NEW_MASHA = {"tool": "write_file", "path": "люди/маша.md", "body": "## Маша\n\n- любит скалолазание"}


def git_log(ws) -> list[str]:
    out = subprocess.run(["git", "-C", str(ws), "log", "--format=%s"], capture_output=True, text=True, encoding="utf-8")
    return out.stdout.splitlines()


async def edit_turn(world, agent=None):
    agent = agent or world.make_agent(FakeLLM(READ_KOLYA, final("Записал: Коля в Подольске.", writes=[EDIT_KOLYA])))
    result = await agent.run_turn(world.session, "коля переехал в подольск")
    assert result.changed_files == ["люди/коля.md"] and result.commits
    return result


async def test_undo_restores_the_file_and_is_recorded(world):
    before = kolya(world)
    result = await edit_turn(world)
    assert "Подольске" in kolya(world)

    record = await world.make_agent(FakeLLM()).undo_turn(world.session, result.n)

    assert kolya(world) == before
    assert record.files == ["люди/коля.md"] and record.commit
    assert git_log(world.ws)[0] == "Отмена хода 1: люди/коля.md"
    assert list(world.session.undone()) == [1]


async def test_undo_of_created_file_removes_it(world):
    agent = world.make_agent(FakeLLM(READ_KOLYA, final("Создал заметку про Машу.", writes=[NEW_MASHA])))
    result = await agent.run_turn(world.session, "запиши, что маша любит скалолазание")
    assert (world.ws / "люди" / "маша.md").is_file()

    await agent.undo_turn(world.session, result.n)

    assert not (world.ws / "люди" / "маша.md").exists()


async def test_second_undo_and_turn_without_writes_are_refused(world):
    result = await edit_turn(world)
    agent = world.make_agent(FakeLLM(text("Коля живёт в Серпухове.\n\nИсточники: люди/коля.md")))
    await agent.undo_turn(world.session, result.n)
    with pytest.raises(UndoError, match="уже отменён"):
        await agent.undo_turn(world.session, result.n)

    question = await agent.run_turn(world.session, "где живёт коля?")
    with pytest.raises(UndoError, match="ничего не записал"):
        await agent.undo_turn(world.session, question.n)
    with pytest.raises(UndoError, match="нет хода"):
        await agent.undo_turn(world.session, 99)


LONG_KOLYA = """## Коля

- живёт в Серпухове
- любит чай

## Работа

- стажировка в банке
- по вторникам — в офисе
- наставник — Ирина

## Разное

- собака Бублик
"""


async def test_manual_edit_elsewhere_survives_undo(world):
    path = world.ws / "люди" / "коля.md"
    path.write_text(LONG_KOLYA, encoding="utf-8", newline="\n")
    await edit_turn(world)
    # Пользователь руками поправил середину заметки — после правки агента.
    # Правка агента трогает строку «живёт…», frontmatter сверху и «Исходный
    # текст» в конце; ручная правка рядом с ними с откатом бы пересеклась.
    path.write_text(path.read_text(encoding="utf-8").replace("- стажировка в банке", "- стажировка в банке, отдел ИИ"),
                    encoding="utf-8", newline="\n")

    await world.make_agent(FakeLLM()).undo_turn(world.session, 1)

    after = kolya(world)
    assert after.startswith("## Коля")          # правка агента откатилась целиком: и frontmatter,
    assert "живёт в Серпухове" in after          # и строка, и «Исходный текст»
    assert "Исходный текст" not in after
    assert "отдел ИИ" in after                   # а ручная — осталась
    assert git_log(world.ws)[:2] == ["Отмена хода 1: люди/коля.md", "Ручные правки: люди/коля.md"]


async def test_conflicting_manual_edit_refuses_and_leaves_files_untouched(world):
    await edit_turn(world)
    path = world.ws / "люди" / "коля.md"
    # Ручная правка той же строки, что правил агент: откатить нельзя без потери слов пользователя
    path.write_text(path.read_text(encoding="utf-8").replace("живёт в Подольске", "живёт в Туле"),
                    encoding="utf-8", newline="\n")
    edited = kolya(world)

    with pytest.raises(UndoError, match="пересекаются"):
        await world.make_agent(FakeLLM()).undo_turn(world.session, 1)

    assert kolya(world) == edited
    assert world.session.undone() == {}
    status = subprocess.run(["git", "-C", str(world.ws), "status", "--porcelain"], capture_output=True, text=True)
    assert status.stdout.strip() == ""  # ни полуотката, ни застрявшего revert


async def test_after_undo_the_model_is_told_to_reread(world):
    """Отмену модели отдельно не объясняем: сработает предупреждение «файл изменился после разговора»."""
    result = await edit_turn(world)
    llm = FakeLLM(READ_KOLYA, final("Коля живёт в Серпухове.", sources=["люди/коля.md"]))
    agent = world.make_agent(llm)
    await agent.undo_turn(world.session, result.n)
    # время хода в истории — с точностью до секунды: «новее» считается разница больше секунды
    path = world.ws / "люди" / "коля.md"
    later = time.time() + 5
    os.utime(path, (later, later))

    await agent.run_turn(world.session, "так где живёт коля?")

    assert "люди/коля.md (изменён)" in llm.requests[0].messages[0]["content"]
