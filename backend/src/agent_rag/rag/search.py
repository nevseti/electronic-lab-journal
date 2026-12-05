"""Векторный поиск и сборка выдачи (small-to-big).

Ищем по маленьким чанкам — так точнее. А модели отдаём больше контекста:
короткий файл целиком, у длинного — найденные чанки с соседями.

Какие чанки длинного файла разворачивать. Все чанки файла из кандидатов
нельзя: у длинного файла среди кандидатов почти все его чанки (слабые
совпадения тоже), и он вернулся бы целиком. Только лучший — мало: на
составной вопрос («что ел и сколько потратил») ответ лежит в двух разделах,
и без цикла модель не сможет дочитать второй. Поэтому берём
max_chunks_per_file лучших чанков файла (2 — подобрано на эталоне по
метрике «ответ в выдаче»; порог по отрыву от лучшего чанка проверяли —
он либо отрезал нужное, либо ничего не менял, см. CLAUDE.md).

Реранкер (этап 8, [search].rerank): векторы грубо отбирают candidates чанков,
реранкер читает вопрос вместе с каждым и решает ПОРЯДОК ФАЙЛОВ (оценка файла —
лучший его чанк). А какие куски длинного файла развернуть, по-прежнему решают
векторы: реранкер оценивает, отвечает ли кусок на весь вопрос, и на составном
вопросе брал два куска про одну половину (отложенный набор: ответ в выдаче 0.85
вместо 1.00). Реранкер видит тот же текст, что эмбеддинги (путь, раздел,
описание, чанк): в вопросе про «моторное масло» слово «машина» есть только в
пути файла. Реранкер не ответил — поиск идёт по порядку векторов, а не падает.
"""

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from agent_rag.rag.db import ChunkRow, IndexDB
from agent_rag.rag.indexer import embed_text
from agent_rag.rag.vectors import VectorStore
from agent_rag.settings import SearchSettings

log = logging.getLogger(__name__)

GAP = "\n\n[…]\n\n"  # между несмежными кусками одного файла
CUT = "\n[…обрезано по лимиту выдачи]"


class QueryEmbedder(Protocol):
    async def embed_query(self, text: str) -> list[float]: ...


class Reranker(Protocol):
    async def rerank(self, query: str, documents: list[str]) -> list[float]: ...


@dataclass(frozen=True)
class FileHit:
    path: str
    score: float                            # сходство лучшего чанка файла
    chunks: tuple[tuple[int, float], ...]   # (номер, сходство) чанков-кандидатов, лучший первым


@dataclass(frozen=True)
class Fragment:
    path: str
    score: float
    text: str
    whole_file: bool


def select_runs(
    scored: Sequence[tuple[int, float]], total: int, max_chunks: int, neighbors: int
) -> list[tuple[int, int]]:
    """Какие куски файла развернуть: [(первый чанк, последний чанк)] по порядку в файле.

    scored — чанки-кандидаты файла, лучший первым. Берём max_chunks лучших,
    расширяем каждый соседями и склеиваем пересекающиеся и смежные диапазоны:
    смежные куски тела идут подряд, разрыв «[…]» между ними не нужен.
    """
    chosen = [n for n, _ in scored[:max_chunks]]
    ranges = sorted((max(n - neighbors, 0), min(n + neighbors, total - 1)) for n in chosen)
    runs: list[tuple[int, int]] = []
    for first, last in ranges:
        if runs and first <= runs[-1][1] + 1:
            runs[-1] = (runs[-1][0], max(runs[-1][1], last))
        else:
            runs.append((first, last))
    return runs


class Searcher:
    def __init__(
        self,
        db: IndexDB,
        vectors: VectorStore,
        embedder: QueryEmbedder,
        cfg: SearchSettings,
        reranker: Reranker | None = None,
    ):
        self._db = db
        self._vectors = vectors
        self._embedder = embedder
        self._cfg = cfg
        self._reranker = reranker

    async def rank_files(self, query: str) -> list[FileHit]:
        """Файлы по убыванию оценки лучшего чанка: сходства векторов или, если включён, реранкера."""
        vector = await self._embedder.embed_query(query)
        pairs = self._vectors.query(vector, self._cfg.candidates)
        rows = self._db.chunks_by_ids([id_ for id_, _ in pairs])
        found: list[tuple[ChunkRow, float]] = []
        for id_, score in pairs:  # pairs уже отсортированы: лучший первым
            row = rows.get(id_)
            if row is None:
                # Вектор есть, чанка нет — след недописанной индексации.
                # Сверка это починит, а пока просто пропускаем.
                log.warning("вектор %s без чанка в SQLite — пропускаю", id_)
                continue
            found.append((row, score))
        # Чанки файла — в порядке векторов: по ним small-to-big выбирает, что развернуть.
        by_file: dict[str, list[tuple[int, float]]] = {}
        for row, score in found:
            by_file.setdefault(row.path, []).append((row.n, score))
        hits = [FileHit(path, chunks[0][1], tuple(chunks)) for path, chunks in by_file.items()]
        if self._cfg.rerank and self._reranker is not None and found:
            hits = await self._rerank_files(query, found, hits)
        return hits

    async def _rerank_files(
        self, query: str, found: list[tuple[ChunkRow, float]], hits: list[FileHit]
    ) -> list[FileHit]:
        """Переставить файлы по лучшей оценке реранкера среди их чанков; чанки внутри файла не трогать."""
        metas: dict[str, dict] = {}
        texts = [
            embed_text(row.path, metas.setdefault(row.path, self._db.meta(row.path)), row.heading, row.text)
            for row, _ in found
        ]
        try:
            scores = await self._reranker.rerank(query, texts)
        except Exception:
            # Поиск важнее реранкера: без него хуже порядок, без поиска — нет ответа.
            log.warning("реранкер не ответил — порядок векторного поиска", exc_info=True)
            return hits
        best: dict[str, float] = {}
        for (row, _), score in zip(found, scores):
            best[row.path] = max(score, best.get(row.path, score))
        reranked = [FileHit(hit.path, best[hit.path], hit.chunks) for hit in hits]
        return sorted(reranked, key=lambda hit: hit.score, reverse=True)

    async def search(self, query: str) -> list[Fragment]:
        fragments = self.fragments(await self.rank_files(query))
        log.info("search %r: %s", query, [(f.path, round(f.score, 3)) for f in fragments])
        return fragments

    def fragments(self, ranking: list[FileHit]) -> list[Fragment]:
        """Что получит модель: первые max_files файлов в пределах общего лимита."""
        budget = self._cfg.max_result_chars
        fragments = []
        for hit in ranking[: self._cfg.max_files]:
            text, whole = self._expand(hit)
            if len(text) > budget:
                if fragments:
                    break
                text = text[:budget] + CUT  # хотя бы лучший результат, но обрезанный
            fragments.append(Fragment(hit.path, hit.score, text, whole))
            budget -= len(text)
        return fragments

    def _expand(self, hit: FileHit) -> tuple[str, bool]:
        body = self._db.body(hit.path)
        if len(body.strip()) < self._cfg.small_file_chars:
            return body.strip(), True
        chunks = self._db.chunks_of(hit.path)
        runs = select_runs(
            hit.chunks,
            len(chunks),
            self._cfg.max_chunks_per_file,
            self._cfg.neighbors,
        )
        # Каждый кусок — от начала первого чанка до конца последнего одним
        # срезом тела: перекрытие соседних чанков так не повторяется.
        return GAP.join(body[chunks[f].start : chunks[l].end] for f, l in runs), False
