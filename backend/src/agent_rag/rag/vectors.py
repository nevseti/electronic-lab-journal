"""Векторное хранилище за интерфейсом.

Индексатор и поиск знают только VectorStore. ChromaDB — одна из реализаций
(требование руководителя), и её можно заменить, не трогая остальной код.
"""

from pathlib import Path
from typing import Protocol

import chromadb
from chromadb.config import Settings as ChromaSettings


class VectorStore(Protocol):
    def add(self, ids: list[str], vectors: list[list[float]], paths: list[str]) -> None: ...

    def delete_path(self, path: str) -> None: ...

    def query(self, vector: list[float], k: int) -> list[tuple[str, float]]:
        """(id, косинусное сходство) — лучшие первыми."""
        ...

    def clear(self) -> None: ...

    def close(self) -> None: ...


class ChromaStore:
    _COLLECTION = "chunks"

    def __init__(self, path: Path):
        # Телеметрия Chroma по умолчанию включена, а заметки — личные.
        self._client = chromadb.PersistentClient(
            path=path, settings=ChromaSettings(anonymized_telemetry=False)
        )
        self._collection = self._open()

    def _open(self):
        return self._client.get_or_create_collection(
            self._COLLECTION,
            # Без явного None Chroma подставит свою модель эмбеддингов и скачает её.
            embedding_function=None,
            # По умолчанию L2; нам нужен косинус, как у всех замеров сходства.
            configuration={"hnsw": {"space": "cosine"}},
        )

    def add(self, ids: list[str], vectors: list[list[float]], paths: list[str]) -> None:
        if ids:
            # path в метаданных — чтобы удалять все векторы файла одним запросом.
            self._collection.add(
                ids=ids, embeddings=vectors, metadatas=[{"path": p} for p in paths]
            )

    def delete_path(self, path: str) -> None:
        self._collection.delete(where={"path": path})

    def query(self, vector: list[float], k: int) -> list[tuple[str, float]]:
        k = min(k, self._collection.count())
        if k == 0:
            return []
        result = self._collection.query(
            query_embeddings=[vector], n_results=k, include=["distances"]
        )
        # Chroma отдаёт косинусное расстояние (1 − cos); нам удобнее сходство.
        return [(id_, 1.0 - dist) for id_, dist in zip(result["ids"][0], result["distances"][0])]

    def clear(self) -> None:
        self._client.delete_collection(self._COLLECTION)
        self._collection = self._open()

    def close(self) -> None:
        # Без этого Chroma держит свои файлы открытыми до конца процесса,
        # и на Windows папку индекса нельзя даже удалить.
        self._client.close()
