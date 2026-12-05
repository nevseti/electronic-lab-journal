"""Поддельные части движка для тестов: без сети и без Chroma."""

import math
import re
import zlib


class FakeEmbedder:
    """«Эмбеддинг» — мешок слов, захешированный в 64 числа.

    Детерминированный и понятный: тексты с общими словами похожи,
    без общих слов — нет. Запоминает, что и сколько раз кодировал.
    """

    DIM = 64

    def __init__(self):
        self.document_batches = 0
        self.embedded_texts: list[str] = []

    async def embed_documents(self, texts):
        self.document_batches += 1
        self.embedded_texts.extend(texts)
        return [self._vector(t) for t in texts]

    async def embed_query(self, text):
        return self._vector(text)

    def _vector(self, text):
        vector = [0.0] * self.DIM
        for word in re.findall(r"\w+", text.lower()):
            vector[zlib.crc32(word.encode()) % self.DIM] += 1.0
        return vector


class MemoryStore:
    """VectorStore в памяти: полный перебор по косинусу."""

    def __init__(self):
        self.items: dict[str, tuple[list[float], str]] = {}
        self.fail_next_add = False  # сымитировать падение посреди индексации

    def add(self, ids, vectors, paths):
        if self.fail_next_add:
            self.fail_next_add = False
            raise RuntimeError("имитация сбоя векторного хранилища")
        for id_, vector, path in zip(ids, vectors, paths):
            self.items[id_] = (vector, path)

    def delete_path(self, path):
        self.items = {k: v for k, v in self.items.items() if v[1] != path}

    def query(self, vector, k):
        scored = [(id_, _cosine(vector, v)) for id_, (v, _) in self.items.items()]
        return sorted(scored, key=lambda item: item[1], reverse=True)[:k]

    def clear(self):
        self.items = {}

    def close(self):
        pass

    def paths(self) -> set[str]:
        return {path for _, path in self.items.values()}


def _cosine(a, b):
    norm = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return sum(x * y for x, y in zip(a, b)) / norm if norm else 0.0
