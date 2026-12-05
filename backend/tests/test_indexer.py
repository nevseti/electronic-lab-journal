import json
import os
from types import SimpleNamespace

import pytest
from fakes import FakeEmbedder, MemoryStore

from agent_rag.rag.db import IndexDB
from agent_rag.rag.indexer import Indexer
from agent_rag.settings import IndexSettings

CFG = IndexSettings(extensions=[".md", ".txt"], chunk_size=200, chunk_overlap=40)


@pytest.fixture
def env(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    db = IndexDB(tmp_path / "index.sqlite")
    store = MemoryStore()
    embedder = FakeEmbedder()

    def make(model="model-1"):
        return Indexer(ws, db, store, embedder, CFG, model)

    yield SimpleNamespace(ws=ws, db=db, store=store, embedder=embedder, make=make)
    db.close()


def write(ws, rel, text):
    path = ws / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def assert_consistent(env):
    """В SQLite и в векторах — одни и те же файлы и одни и те же id чанков."""
    hashes = env.db.file_hashes()
    assert None not in hashes.values(), "остался недоиндексированный файл"
    sql_ids = {c.id for path in hashes for c in env.db.chunks_of(path)}
    assert sql_ids == set(env.store.items)


async def test_indexes_only_visible_text_files(env):
    write(env.ws, "a.md", "про Колю")
    write(env.ws, "notes/b.txt", "про борщ")
    write(env.ws, "c.pdf", "не текст")
    write(env.ws, ".obsidian/x.md", "настройки")
    write(env.ws, ".git/y.md", "служебное")
    write(env.ws, ".hidden.md", "скрытый файл")

    report = await env.make().reconcile()

    assert sorted(report.added) == ["a.md", "notes/b.txt"]
    assert env.store.paths() == {"a.md", "notes/b.txt"}
    assert_consistent(env)


async def test_changed_and_deleted_files_are_picked_up(env):
    write(env.ws, "a.md", "первая версия")
    write(env.ws, "b.md", "будет удалён")
    write(env.ws, "c.md", "не меняется")
    indexer = env.make()
    await indexer.reconcile()
    batches_before = env.embedder.document_batches

    write(env.ws, "a.md", "вторая версия")
    (env.ws / "b.md").unlink()
    report = await indexer.reconcile()

    assert (report.updated, report.removed, report.unchanged) == (["a.md"], ["b.md"], 1)
    assert env.embedder.document_batches == batches_before + 1  # c.md заново не кодировали
    assert "вторая" in env.db.body("a.md")
    assert_consistent(env)


async def test_crash_between_stores_heals_on_next_reconcile(env):
    write(env.ws, "a.md", "текст")
    indexer = env.make()
    await indexer.reconcile()

    # Файл на диске НЕ меняем: это худший случай. Без пометки sha256 = NULL
    # сверка сочла бы файл неизменным, и его векторы пропали бы навсегда.
    env.store.fail_next_add = True
    with pytest.raises(RuntimeError):
        await indexer.index_file("a.md")
    assert env.store.paths() == set()  # старые векторы удалены, новые не записаны

    report = await indexer.reconcile()
    assert report.updated == ["a.md"]
    assert_consistent(env)


async def test_new_embedding_model_rebuilds_index(env):
    write(env.ws, "a.md", "текст")
    await env.make("model-1").reconcile()

    report = await env.make("model-2").reconcile()

    assert report.rebuilt and report.added == ["a.md"]
    assert_consistent(env)


async def test_embedded_text_knows_where_chunk_is_from(env):
    write(
        env.ws,
        "люди/коля.md",
        "---\ncreated: 2026-09-18\nsummary: Однокурсник Коля\ntags: [друзья]\n---\n\n"
        "## Коля\n\n- живёт в Серпухове\n",
    )
    await env.make().reconcile()

    [embedded] = env.embedder.embedded_texts
    assert embedded.splitlines()[:4] == [
        "Файл: люди/коля.md",
        "Раздел: Коля",
        "Кратко: Однокурсник Коля",
        "Теги: друзья",
    ]
    # В SQLite — чистый текст чанка, без шапки и без frontmatter.
    [chunk] = env.db.chunks_of("люди/коля.md")
    assert chunk.text == "## Коля\n\n- живёт в Серпухове"
    assert env.db.meta("люди/коля.md")["created"] == "2026-09-18"


async def test_broken_frontmatter_still_indexes_body(env):
    write(env.ws, "a.md", "---\nsummary: [сломано\n---\nважный текст\n")
    await env.make().reconcile()
    assert env.db.chunks_of("a.md")[0].text == "важный текст"


async def test_non_utf8_file_is_indexed_empty_and_not_retried(env):
    (env.ws / "old.txt").write_bytes("старая заметка".encode("cp1251"))
    indexer = env.make()

    first = await indexer.reconcile()
    second = await indexer.reconcile()

    assert first.added == ["old.txt"] and env.db.chunks_of("old.txt") == []
    assert second.unchanged == 1 and not second.updated


async def test_symlink_outside_workspace_is_skipped(env, tmp_path):
    outside = tmp_path / "secret.md"
    outside.write_text("чужой секрет", encoding="utf-8")
    try:
        os.symlink(outside, env.ws / "link.md")
    except OSError:
        pytest.skip("нет прав на создание ссылок (Windows без режима разработчика)")

    report = await env.make().reconcile()
    assert report.added == []
