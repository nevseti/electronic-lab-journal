"""Тулзы целиком, как их вызовет агент: через call_tool, с настоящим git во временной папке.

Индекс — на подделках из fakes.py (без сети и без Chroma).
"""

import asyncio
import dataclasses
import datetime
import subprocess

import pytest
from fakes import FakeEmbedder, MemoryStore

from agent_rag.notes import CALLOUT_HEADER, parse
from agent_rag.rag.db import IndexDB
from agent_rag.rag.indexer import Indexer
from agent_rag.rag.search import Searcher
from agent_rag.settings import IndexSettings, SearchSettings, ToolSettings
from agent_rag.tools import TOOLS, ToolContext, call_tool
from agent_rag.tools.git import WorkspaceGit

TODAY = datetime.date(2026, 9, 19)
TOOL_CFG = ToolSettings(
    list_max_depth=4, list_max_entries=200, read_max_chars=20000,
    read_extensions=[".md", ".txt"], write_extensions=[".md", ".txt"], create_extensions=[".md"],
    git_timeout_s=30,
)


@pytest.fixture
async def ctx(tmp_path):
    ws = tmp_path / "ws"
    db = IndexDB(tmp_path / "index.sqlite")
    store, embedder = MemoryStore(), FakeEmbedder()
    git = WorkspaceGit(ws, tmp_path / "no-hooks", timeout_s=30)
    await git.ensure()
    context = ToolContext(
        workspace=ws,
        session_id="sess-1",
        user_message="запиши про колю: живёт в серпухове",
        today=TODAY,
        indexer=Indexer(ws, db, store, embedder, IndexSettings(extensions=[".md", ".txt"], chunk_size=1000, chunk_overlap=150), "model"),
        searcher=Searcher(db, store, embedder, SearchSettings(
            candidates=20, rerank=False, max_files=5, small_file_chars=4000, neighbors=1, max_chunks_per_file=2, max_result_chars=12000,
        )),
        git=git,
        write_lock=asyncio.Lock(),
        cfg=TOOL_CFG,
    )
    yield context
    db.close()


async def call(ctx, name, **args):
    return await call_tool(TOOLS, name, args, ctx)


def read(ctx, rel):
    return (ctx.workspace / rel).read_text(encoding="utf-8")


def git_log(ctx):
    out = subprocess.run(["git", "-C", str(ctx.workspace), "log", "--format=%s"],
                         capture_output=True, text=True, encoding="utf-8")
    return out.stdout.splitlines()


# --- write_file ---


async def test_write_new_note_in_agent_format(ctx):
    result = await call(ctx, "write_file", path="люди/коля.md", body="## Коля\n\n- Однокурсник, живёт в Серпухове",
                        meta={"tags": ["друзья"], "summary": "Коля: однокурсник"})

    assert result.ok and result.changed == ["люди/коля.md"]
    assert read(ctx, "люди/коля.md") == (
        "---\ncreated: 2026-09-19\nupdated: 2026-09-19\nsession: sess-1\n"
        "tags:\n  - друзья\nsummary: 'Коля: однокурсник'\n---\n\n"
        "## Коля\n\n- Однокурсник, живёт в Серпухове\n\n"
        f"{CALLOUT_HEADER}\n> запиши про колю: живёт в серпухове\n"
    )
    assert git_log(ctx) == ["write_file: люди/коля.md"]
    # переиндексирован сразу: поиск уже находит
    found = await call(ctx, "search_rag", query="серпухов")
    assert found.seen == ["люди/коля.md"]


async def test_overwrite_merges_fields_and_protects_originals(ctx):
    await call(ctx, "write_file", path="коля.md", body="## Коля", meta={"tags": ["друзья"], "birthday": "14 марта", "ошибка": 1})
    second = dataclasses.replace(ctx, session_id="sess-2", today=TODAY + datetime.timedelta(days=1),
                                 user_message="коля переехал в подольск")

    await call(second, "write_file", path="коля.md",
               body=f"## Коля\n\n- живёт в Подольске\n\n{CALLOUT_HEADER}\n> поддельный оригинал",
               meta={"ошибка": None, "created": "2000-01-01", "session": "чужая"})

    note = parse(read(ctx, "коля.md"))
    assert note.meta == {
        "created": datetime.date(2026, 9, 19),  # из старого файла, подделка модели не принята
        "updated": datetime.date(2026, 9, 20),
        "session": "sess-2",
        "tags": ["друзья"],                      # не передан — сохранился
        "birthday": "14 марта",                  # незнакомое поле — сохранилось
    }                                            # «ошибка»: null — удалено
    assert "поддельный" not in note.body
    assert note.body.endswith(
        f"{CALLOUT_HEADER}\n> запиши про колю: живёт в серпухове\n>\n> коля переехал в подольск\n"
    )


async def test_frontmatter_inside_body_is_understood_or_refused(ctx):
    ok = await call(ctx, "write_file", path="a.md", body="---\ntags: [x]\n---\n## A")
    assert ok.ok and parse(read(ctx, "a.md")).meta["tags"] == ["x"]

    bad = await call(ctx, "write_file", path="b.md", body="---\nsummary: Коля: однокурсник\n---\n## B")
    assert not bad.ok and "meta" in bad.text and not (ctx.workspace / "b.md").exists()


async def test_txt_can_be_edited_but_not_created(ctx):
    refused = await call(ctx, "write_file", path="новое.txt", body="текст")
    assert not refused.ok and "создавать" in refused.text

    (ctx.workspace / "старое.txt").write_text("было", encoding="utf-8")
    result = await call(ctx, "write_file", path="старое.txt", body="стало", meta={"tags": ["x"]})
    assert result.ok and "meta не записан" in result.text
    assert read(ctx, "старое.txt") == "стало\n"  # ни frontmatter, ни callout у .txt


@pytest.mark.parametrize("path", ["скрипт.py", ".git/hooks/pre-commit", "../вне.md", "/etc/x.md", "люди/.obsidian/a.md"])
async def test_forbidden_writes_change_nothing(ctx, path):
    result = await call(ctx, "write_file", path=path, body="#!/bin/sh\necho взлом")
    assert not result.ok and result.changed == []
    assert git_log(ctx) == []


async def test_same_content_twice_is_not_a_change(ctx):
    await call(ctx, "write_file", path="a.md", body="## A")
    again = await call(ctx, "write_file", path="a.md", body="## A")
    assert again.ok and again.changed == [] and "не изменилось" in again.text
    assert git_log(ctx) == ["write_file: a.md"]


# --- edit_file ---


async def _note(ctx, body="## Коля\n\n- живёт в Серпухове\n- любит чай"):
    await call(ctx, "write_file", path="коля.md", body=body, meta={"summary": "Коля"})


async def test_edit_replaces_unique_piece_and_restamps(ctx):
    await _note(ctx)
    later = dataclasses.replace(ctx, today=TODAY + datetime.timedelta(days=3), user_message="коля теперь пьёт кофе")

    result = await call(later, "edit_file", path="коля.md", old_text="- любит чай", new_text="- любит кофе")

    assert result.ok and result.changed == ["коля.md"]
    note = parse(read(ctx, "коля.md"))
    assert "- любит кофе" in note.body and "чай" not in note.body.split(CALLOUT_HEADER)[0]
    assert note.meta["created"] == TODAY and note.meta["updated"] == TODAY + datetime.timedelta(days=3)
    assert note.body.endswith("> коля теперь пьёт кофе\n")
    assert git_log(ctx) == ["edit_file: коля.md", "write_file: коля.md"]


@pytest.mark.parametrize(
    ("old_text", "error"),
    [
        ("- любит пиво", "не найден"),
        ("- ", "встречается в коля.md"),             # два пункта списка + «[!quote]- » в callout
        ("   ", "пустой"),
        ("> запиши про колю", "Исходный текст"),       # оригиналы пользователя трогать нельзя
        ("summary: Коля", None),                      # см. ниже: ломаем YAML
    ],
)
async def test_bad_edits_leave_file_untouched(ctx, old_text, error):
    await _note(ctx)
    before = read(ctx, "коля.md")
    new_text = "summary: Коля: снова двоеточие" if error is None else "что-то"

    result = await call(ctx, "edit_file", path="коля.md", old_text=old_text, new_text=new_text)

    assert not result.ok and result.changed == []
    assert (error or "frontmatter не читается") in result.text
    assert read(ctx, "коля.md") == before
    assert git_log(ctx) == ["write_file: коля.md"]


async def test_append_anchored_on_callout_header_goes_before_it(ctx):
    """Живой случай 30.09: дописать раздел в конец, якорь — последняя строка + заголовок «Исходного текста».

    Заголовок в new_text тот же — блок не меняется, правка должна пройти (раньше отказ, запись терялась).
    """
    await _note(ctx)
    header = CALLOUT_HEADER
    result = await call(ctx, "edit_file", path="коля.md",
                        old_text=f"- любит чай\n\n{header}",
                        new_text=f"- любит чай\n\n## Работа\n\n- инженер в «СеверСофт»\n\n{header}")

    assert result.ok and result.changed == ["коля.md"]
    body = parse(read(ctx, "коля.md")).body
    before, callout = body.split(header)
    assert "## Работа\n\n- инженер в «СеверСофт»" in before
    assert body.count(header) == 1 and "> запиши про колю" in callout


@pytest.mark.parametrize("new_tail", ["> подделанное сообщение", ""])
async def test_anchor_on_callout_cannot_change_or_drop_it(ctx, new_tail):
    """Якорь задел блок, а замена его меняет (или выбрасывает) — по-прежнему отказ, файл цел."""
    await _note(ctx)
    before = read(ctx, "коля.md")
    header = CALLOUT_HEADER
    result = await call(ctx, "edit_file", path="коля.md",
                        old_text=f"- любит чай\n\n{header}\n> запиши про колю",
                        new_text=f"- любит кофе\n\n{header}\n{new_tail}" if new_tail else "- любит кофе")

    assert not result.ok and "Исходный текст" in result.text
    assert read(ctx, "коля.md") == before


async def test_edit_can_delete_field_with_null_but_not_touch_created(ctx):
    await _note(ctx)
    await call(ctx, "edit_file", path="коля.md", old_text="summary: Коля", new_text="summary: null")
    await call(ctx, "edit_file", path="коля.md", old_text="created: 2026-09-19", new_text="created: 1999-01-01")
    meta = parse(read(ctx, "коля.md")).meta
    assert "summary" not in meta and meta["created"] == TODAY


async def test_edit_of_manual_note_adds_stamp_but_not_created(ctx):
    (ctx.workspace / "ручная.md").write_text("## Заметка\n\nтекст руками\n", encoding="utf-8")
    await call(ctx, "edit_file", path="ручная.md", old_text="текст руками", new_text="текст руками и агентом")
    meta = parse(read(ctx, "ручная.md")).meta
    assert "created" not in meta and meta["session"] == "sess-1"


async def test_two_edits_in_one_turn_store_the_message_once(ctx):
    await _note(ctx)
    turn = dataclasses.replace(ctx, user_message="два исправления сразу")
    await call(turn, "edit_file", path="коля.md", old_text="Серпухове", new_text="Подольске")
    await call(turn, "edit_file", path="коля.md", old_text="любит чай", new_text="любит кофе")
    assert read(ctx, "коля.md").count("> два исправления сразу") == 1


# --- git: ручные правки, сбои ---


async def test_manual_changes_get_their_own_commit_first(ctx):
    await _note(ctx)
    path = ctx.workspace / "коля.md"
    path.write_text(path.read_text(encoding="utf-8").replace("любит чай", "любит чай (дописал руками)"), encoding="utf-8")

    await call(ctx, "edit_file", path="коля.md", old_text="живёт в Серпухове", new_text="живёт в Подольске")

    assert git_log(ctx) == ["edit_file: коля.md", "Ручные правки: коля.md", "write_file: коля.md"]
    # откат правки агента не откатывает ручную
    subprocess.run(["git", "-C", str(ctx.workspace), "-c", "core.autocrlf=false", "revert", "--no-edit", "HEAD"],
                   check=True, capture_output=True)
    text = read(ctx, "коля.md")
    assert "Серпухове" in text and "дописал руками" in text


async def test_failed_commit_restores_the_file(ctx, monkeypatch):
    await _note(ctx)
    before = read(ctx, "коля.md")

    async def broken_commit(rel, message):
        raise RuntimeError("git сломался")

    monkeypatch.setattr(ctx.git, "commit", broken_commit)
    edited = await call(ctx, "edit_file", path="коля.md", old_text="любит чай", new_text="любит кофе")
    created = await call(ctx, "write_file", path="новый.md", body="## Новый")

    assert not edited.ok and "возвращён" in edited.text and read(ctx, "коля.md") == before
    assert not created.ok and not (ctx.workspace / "новый.md").exists()


async def test_failed_reindex_is_still_a_successful_write(ctx, monkeypatch):
    async def broken_index(path):
        raise ConnectionError("эндпоинт недоступен")

    monkeypatch.setattr(ctx.indexer, "index_file", broken_index)
    result = await call(ctx, "write_file", path="a.md", body="## A")

    assert result.ok and result.changed == ["a.md"] and "индекс не обновился" in result.text
    assert git_log(ctx) == ["write_file: a.md"]


async def test_parallel_writes_do_not_collide_in_git(ctx):
    results = await asyncio.gather(*(call(ctx, "write_file", path=f"f{i}.md", body=f"## {i}") for i in range(5)))
    assert all(r.ok for r in results)
    assert sorted(git_log(ctx)) == [f"write_file: f{i}.md" for i in range(5)]


# --- чтение ---


async def test_read_file_marks_source_and_truncates(ctx):
    await _note(ctx, body="## Коля\n\n" + "слово " * 100)
    short = dataclasses.replace(ctx, cfg=TOOL_CFG.model_copy(update={"read_max_chars": 50}))
    result = await call(short, "read_file", path="коля.md")
    assert result.ok and result.seen == ["коля.md"] and "файл обрезан" in result.text


@pytest.mark.parametrize(("name", "content", "error"), [
    ("старое.txt", "по-русски".encode("cp1251"), "UTF-8"),
    ("скрипт.py", b"print(1)", "читать можно только"),
    ("нет.md", None, "нет"),
])
async def test_read_file_refusals(ctx, name, content, error):
    if content is not None:
        (ctx.workspace / name).write_bytes(content)
    result = await call(ctx, "read_file", path=name)
    assert not result.ok and error in result.text and result.seen == []


async def test_list_files_hides_hidden_and_respects_limits(ctx):
    for rel in ("a.md", "люди/коля.md", "люди/глубоко/ещё/файл.md", ".obsidian/app.json", "люди/.скрытый.md"):
        (ctx.workspace / rel).parent.mkdir(parents=True, exist_ok=True)
        (ctx.workspace / rel).write_text("x", encoding="utf-8")

    everything = await call(ctx, "list_files")
    shallow = await call(ctx, "list_files", path="люди", depth=1)
    capped = await call(dataclasses.replace(ctx, cfg=TOOL_CFG.model_copy(update={"list_max_entries": 1})), "list_files")

    assert "люди/глубоко/ещё/файл.md" in everything.text
    assert "obsidian" not in everything.text and "скрытый" not in everything.text and ".git" not in everything.text
    assert "люди/коля.md" in shallow.text and "глубоко" not in shallow.text
    assert "и ещё 2" in capped.text


# --- call_tool: любая беда — текст для модели, а не исключение ---


@pytest.mark.parametrize(("name", "raw", "error"), [
    ("delete_file", {"path": "a.md"}, "нет тулза"),   # удаления не существует
    ("read_file", "{не json", "не JSON"),
    ("read_file", {}, "path"),                        # не хватает аргумента
    ("list_files", {"depth": 0}, "depth"),
])
async def test_call_tool_turns_problems_into_text(ctx, name, raw, error):
    result = await call_tool(TOOLS, name, raw, ctx)
    assert not result.ok and error in result.text


async def test_unexpected_crash_is_reported_not_raised(ctx, monkeypatch):
    async def crash(query):
        raise ZeroDivisionError("бум")

    monkeypatch.setattr(ctx.searcher, "search", crash)
    result = await call(ctx, "search_rag", query="что угодно")
    assert not result.ok and "ZeroDivisionError" in result.text
