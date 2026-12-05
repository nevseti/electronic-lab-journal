import logging
from types import SimpleNamespace

import pytest
from fakes import FakeEmbedder, MemoryStore

from agent_rag.rag.db import IndexDB
from agent_rag.rag.indexer import Indexer
from agent_rag.rag.search import CUT, GAP, Searcher, select_runs
from agent_rag.settings import IndexSettings, SearchSettings

INDEX = IndexSettings(extensions=[".md"], chunk_size=200, chunk_overlap=40)
SEARCH = SearchSettings(
    candidates=20, rerank=False, max_files=5, small_file_chars=300, neighbors=1,
    max_chunks_per_file=2, max_result_chars=5000,
)


@pytest.fixture
async def env(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    db = IndexDB(tmp_path / "index.sqlite")
    store, embedder = MemoryStore(), FakeEmbedder()
    indexer = Indexer(ws, db, store, embedder, INDEX, "model")

    async def index(files: dict[str, str], search_cfg=SEARCH, reranker=None):
        for rel, text in files.items():
            (ws / rel).write_text(text, encoding="utf-8")
        await indexer.reconcile()
        return Searcher(db, store, embedder, search_cfg, reranker=reranker)

    yield SimpleNamespace(db=db, store=store, index=index)
    db.close()


def big_file(sections: int = 6) -> str:
    """Большой файл: у каждого раздела своё уникальное слово, по чанку на раздел."""
    return "\n\n".join(
        f"## Раздел {i}\n\n" + " ".join([f"тема{i}"] * 20) for i in range(sections)
    )


async def test_small_file_is_returned_whole(env):
    searcher = await env.index({"коля.md": "## Коля\n\nживёт в Серпухове\n"})
    [fragment] = await searcher.search("где живёт коля")
    assert fragment.whole_file and fragment.text == "## Коля\n\nживёт в Серпухове"


ONLY_BEST = SEARCH.model_copy(update={"max_chunks_per_file": 1})


async def test_big_file_gives_best_chunk_with_neighbours_without_repeats(env):
    body = big_file()
    searcher = await env.index({"big.md": body}, ONLY_BEST)
    chunks = env.db.chunks_of("big.md")

    [fragment] = await searcher.search("тема3")

    assert not fragment.whole_file
    # ровно кусок тела от начала чанка 2 до конца чанка 4 — ничего не повторено
    assert fragment.text == body[chunks[2].start : chunks[4].end]
    assert "тема0" not in fragment.text and "тема5" not in fragment.text


async def test_neighbours_are_clipped_at_file_edges(env):
    body = big_file()
    searcher = await env.index({"big.md": body}, ONLY_BEST)
    chunks = env.db.chunks_of("big.md")

    [fragment] = await searcher.search("тема0")
    assert fragment.text == body[chunks[0].start : chunks[1].end]


async def test_one_fragment_per_file_best_first(env):
    searcher = await env.index({
        "big.md": big_file(),
        "other.md": "тема3 упоминается и тут, но один раз",
    })
    fragments = await searcher.search("тема3")
    assert [f.path for f in fragments] == ["big.md", "other.md"]


async def test_result_budget_cuts_the_rest(env):
    tight = SEARCH.model_copy(update={"max_result_chars": 100})
    searcher = await env.index({"big.md": big_file(), "other.md": "тема3 тоже"}, tight)

    [fragment] = await searcher.search("тема3")

    assert fragment.path == "big.md"
    assert fragment.text.endswith(CUT) and len(fragment.text) == 100 + len(CUT)


async def test_vector_without_sqlite_row_is_skipped(env):
    searcher = await env.index({"коля.md": "коля живёт в серпухове"})
    env.store.add(["ghost#0"], [FakeEmbedder()._vector("коля серпухов")], ["ghost.md"])

    fragments = await searcher.search("коля серпухов")
    assert [f.path for f in fragments] == ["коля.md"]


# --- какие чанки длинного файла разворачивать ---


@pytest.mark.parametrize(
    ("scored", "max_chunks", "neighbors", "expected"),
    [
        # два лучших чанка далеко друг от друга — два куска, по порядку в файле
        ([(7, 0.556), (3, 0.544), (5, 0.40)], 2, 1, [(2, 4), (6, 8)]),
        # пересекающиеся диапазоны склеиваются в один
        ([(3, 0.50), (5, 0.49)], 2, 1, [(2, 6)]),
        # смежные (4 и 5) — тоже один кусок: разрыв «[…]» между ними не нужен
        ([(3, 0.50), (6, 0.49)], 2, 1, [(2, 7)]),
        # у файла один чанк-кандидат — один кусок
        ([(5, 0.50)], 2, 1, [(4, 6)]),
        # max_chunks = 1 — только лучший
        ([(3, 0.556), (7, 0.544)], 1, 1, [(2, 4)]),
        # без соседей
        ([(0, 0.5), (4, 0.5), (8, 0.5)], 2, 0, [(0, 0), (4, 4)]),
        # края файла обрезаются
        ([(0, 0.5), (9, 0.5)], 2, 1, [(0, 1), (8, 9)]),
    ],
)
def test_select_runs(scored, max_chunks, neighbors, expected):
    assert select_runs(scored, 10, max_chunks, neighbors) == expected


async def test_two_close_sections_come_as_two_pieces_with_gap(env):
    body = big_file(sections=8)
    searcher = await env.index({"big.md": body})
    chunks = env.db.chunks_of("big.md")

    [fragment] = await searcher.search("тема1 тема6")

    assert fragment.text == (
        body[chunks[0].start : chunks[2].end] + GAP + body[chunks[5].start : chunks[7].end]
    )
    assert "тема3" not in fragment.text and "тема4" not in fragment.text


async def test_one_chunk_per_file_setting_keeps_only_best(env):
    body = big_file(sections=8)
    searcher = await env.index({"big.md": body}, ONLY_BEST)

    [fragment] = await searcher.search("тема1 тема6")

    assert GAP not in fragment.text
    assert ("тема1" in fragment.text) != ("тема6" in fragment.text)  # ровно один из двух


async def test_second_chunk_is_taken_even_if_weak(env):
    # Осознанно: без порога по отрыву. Лишний слабый кусок стоит нескольких
    # сотен символов, а порог на эталоне отрезал нужную половину ответа.
    body = big_file(sections=8)
    searcher = await env.index({"big.md": body})
    [two] = await searcher.search("тема3")
    [one] = await Searcher(env.db, env.store, FakeEmbedder(), ONLY_BEST).search("тема3")

    assert one.text in two.text and len(two.text) > len(one.text)


# --- реранкер (этап 8) ---

RERANK = SEARCH.model_copy(update={"rerank": True})
FILES = {
    "коля.md": "## Коля\n\nКоля живёт в Серпухове, коля коля коля\n",
    "машина.md": "## Машина\n\nМасло 5W-40 советует Коля\n",
}


class FakeReranker:
    """Высокая оценка кускам со словом-фаворитом; запоминает тексты, которые читал."""

    def __init__(self, favorite: str, fail: bool = False):
        self.favorite = favorite
        self.fail = fail
        self.seen: list[list[str]] = []

    async def rerank(self, query, documents):
        self.seen.append(documents)
        if self.fail:
            raise ConnectionError("реранкер недоступен")
        return [0.9 if self.favorite in doc else 0.1 for doc in documents]


async def test_reranker_reorders_files_and_its_scores_replace_similarity(env):
    reranker = FakeReranker("5W-40")
    searcher = await env.index(FILES, RERANK, reranker)

    ranking = await searcher.rank_files("коля")

    assert [h.path for h in ranking] == ["машина.md", "коля.md"]  # по векторам «коля» тянет к карточке
    assert (ranking[0].score, ranking[1].score) == (0.9, 0.1)
    # реранкер видит то же, что эмбеддинги: путь файла и раздел, а не голый кусок
    assert any(doc.startswith("Файл: машина.md") and "Раздел: Машина" in doc for doc in reranker.seen[0])


async def test_without_rerank_the_vector_order_stays_and_reranker_is_not_called(env):
    reranker = FakeReranker("5W-40")
    searcher = await env.index(FILES, SEARCH, reranker)
    assert [h.path for h in await searcher.rank_files("коля")][0] == "коля.md"
    assert reranker.seen == []


async def test_failed_reranker_falls_back_to_the_vector_order(env, caplog):
    reranker = FakeReranker("5W-40", fail=True)
    searcher = await env.index(FILES, RERANK, reranker)

    with caplog.at_level(logging.WARNING, logger="agent_rag.rag.search"):
        ranking = await searcher.rank_files("коля")

    assert [h.path for h in ranking][0] == "коля.md"  # поиск не упал, порядок — векторный
    assert "реранкер не ответил" in caplog.text


async def test_reranker_orders_files_but_chunks_inside_a_file_stay_by_vectors(env):
    # Составной вопрос: векторы выбирают разделы 1 и 6 — обе половины ответа. Реранкер
    # «любит» раздел 3; если бы куски выбирал он, одна половина ответа потерялась бы.
    body = big_file(sections=8)
    searcher = await env.index({"big.md": body}, RERANK, FakeReranker("тема3"))
    chunks = env.db.chunks_of("big.md")

    [fragment] = await searcher.search("тема1 тема6")

    assert fragment.text == (
        body[chunks[0].start : chunks[2].end] + GAP + body[chunks[5].start : chunks[7].end]
    )
    assert fragment.score == 0.9  # оценка файла — реранкера
