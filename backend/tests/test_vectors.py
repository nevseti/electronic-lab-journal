"""Настоящая ChromaDB во временной папке: проверяем то, что выяснили про её API."""

import pytest

from agent_rag.rag.vectors import ChromaStore

DIM = 8


def vec(*head):
    return list(head) + [0.0] * (DIM - len(head))


@pytest.fixture
def store(tmp_path):
    store = ChromaStore(tmp_path / "chroma")
    yield store
    store.close()


def test_close_releases_files_so_the_index_folder_can_be_deleted(tmp_path):
    import shutil

    store = ChromaStore(tmp_path / "chroma")
    store.add(["a#0"], [vec(1)], ["a.md"])
    store.close()
    shutil.rmtree(tmp_path / "chroma")  # на Windows падает, если файлы ещё открыты
    assert not (tmp_path / "chroma").exists()


def test_query_returns_cosine_similarity_best_first(store):
    store.add(["a#0", "b#0"], [vec(1, 1), vec(0, 1)], ["a.md", "b.md"])

    [(first, s1), (second, s2)] = store.query(vec(1, 0), k=5)

    assert (first, second) == ("a#0", "b#0")
    assert s1 == pytest.approx(0.7071, abs=1e-3)  # cos 45°: косинус, а не L2
    assert s2 == pytest.approx(0.0, abs=1e-3)


def test_delete_path_removes_all_vectors_of_file(store):
    store.add(["a#0", "a#1", "b#0"], [vec(1), vec(1, 1), vec(0, 1)], ["a.md", "a.md", "b.md"])
    store.delete_path("a.md")
    assert [id_ for id_, _ in store.query(vec(1), k=5)] == ["b#0"]


def test_empty_store_and_clear(store):
    assert store.query(vec(1), k=5) == []
    store.add(["a#0"], [vec(1)], ["a.md"])
    store.clear()
    assert store.query(vec(1), k=5) == []
