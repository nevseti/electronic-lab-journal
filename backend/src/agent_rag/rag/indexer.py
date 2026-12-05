"""Индексатор: файлы workspace → SQLite + векторы.

У двух хранилищ нет общей транзакции, поэтому порядок записи такой:
1. в SQLite помечаем файл «в работе» (sha256 = NULL);
2. в векторном хранилище удаляем старые векторы файла и пишем новые;
3. одной транзакцией SQLite пишем чанки, тело, frontmatter и sha256.
Упадём где угодно до шага 3 — sha256 в SQLite не совпадёт с файлом на
диске, и следующая сверка переиндексирует файл сама.
"""

import asyncio
import hashlib
import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from agent_rag import notes
from agent_rag.rag.chunker import chunk_text
from agent_rag.rag.db import ChunkRow, IndexDB
from agent_rag.rag.vectors import VectorStore
from agent_rag.settings import IndexSettings

log = logging.getLogger(__name__)

# Меняется при изменении формата текста для эмбеддинга — это вызовет
# полную переиндексацию, как и смена модели или параметров нарезки.
EMBED_FORMAT_VERSION = 1


class DocumentEmbedder(Protocol):
    async def embed_documents(self, texts: list[str]) -> list[list[float]]: ...


@dataclass
class ReconcileReport:
    added: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    unchanged: int = 0
    rebuilt: bool = False  # параметры индекса поменялись — строили с нуля


def embed_text(path: str, meta: dict, heading: str, text: str) -> str:
    """Текст для эмбеддинга: чанк + откуда он.

    Без шапки вектор куска «- живёт в Серпухове» не знает, про кого это.
    """
    lines = [f"Файл: {path}"]
    if heading:
        lines.append(f"Раздел: {heading}")
    if summary := meta.get("summary"):
        lines.append(f"Кратко: {summary}")
    if tags := notes.tags(meta):
        lines.append("Теги: " + ", ".join(tags))
    return "\n".join(lines) + "\n\n" + text


class Indexer:
    def __init__(
        self,
        workspace: Path,
        db: IndexDB,
        vectors: VectorStore,
        embedder: DocumentEmbedder,
        cfg: IndexSettings,
        embed_model: str,
    ):
        self._workspace = workspace.resolve()
        self._db = db
        self._vectors = vectors
        self._embedder = embedder
        self._cfg = cfg
        self._signature = json.dumps(
            {
                "embed_model": embed_model,
                "chunk_size": cfg.chunk_size,
                "chunk_overlap": cfg.chunk_overlap,
                "format": EMBED_FORMAT_VERSION,
            },
            sort_keys=True,
        )
        # Хранилища вызываются синхронно в потоке цикла: операции миллисекундные,
        # зато потоки не гоняются друг с другом. Блокировка держит шаги 1–3
        # записи файла вместе, даже если кто-то потом добавит внутрь await.
        self._lock = asyncio.Lock()

    def scan(self) -> dict[str, Path]:
        """Файлы для индекса: относительный путь → полный путь.

        Скрытые папки (.git, .obsidian) пропускаем, не заходя в них.
        Ссылки, ведущие за пределы workspace, — тоже: иначе чужой файл
        попал бы в выдачу поиска, а значит, и к модели.
        """
        extensions = {ext.lower() for ext in self._cfg.extensions}
        found = {}
        for root, dirs, files in os.walk(self._workspace):
            dirs[:] = sorted(d for d in dirs if not d.startswith("."))
            for name in sorted(files):
                full = Path(root) / name
                if name.startswith(".") or full.suffix.lower() not in extensions:
                    continue
                if not full.resolve().is_relative_to(self._workspace):
                    log.warning("пропускаю %s: ссылка ведёт за пределы workspace", full)
                    continue
                found[full.relative_to(self._workspace).as_posix()] = full
        return found

    async def reconcile(self) -> ReconcileReport:
        """Привести индекс к содержимому workspace."""
        report = ReconcileReport()
        if self._db.get_info("signature") != self._signature:
            async with self._lock:
                if self._db.get_info("signature") is not None:
                    log.warning("параметры индекса изменились — строю индекс заново")
                    report.rebuilt = True
                self._db.clear()
                self._vectors.clear()
                self._db.set_info("signature", self._signature)

        on_disk = self.scan()
        known = self._db.file_hashes()
        for path in sorted(known.keys() - on_disk.keys()):
            await self.remove_file(path)
            report.removed.append(path)
        for path, full in on_disk.items():
            if known.get(path) == _sha256(full.read_bytes()):
                report.unchanged += 1
                continue
            await self.index_file(path)
            (report.updated if path in known else report.added).append(path)
        # Фоновая сверка идёт раз в 10 минут: пустые круги — только в DEBUG, иначе лог из них и состоит.
        changed = report.added or report.updated or report.removed or report.rebuilt
        log.log(
            logging.INFO if changed else logging.DEBUG,
            "reconcile: +%d ~%d -%d =%d%s",
            len(report.added), len(report.updated), len(report.removed), report.unchanged,
            " (rebuilt)" if report.rebuilt else "",
        )
        return report

    async def index_file(self, path: str) -> int:
        """Проиндексировать один файл; вернуть число чанков."""
        raw = (self._workspace / path).read_bytes()
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            # Индексируем как пустой, но с настоящим sha256: иначе сверка
            # пыталась бы снова каждые 10 минут и сыпала бы предупреждениями.
            log.warning("%s: не UTF-8 — в индекс попадёт пустым", path)
            text = ""
        note = notes.parse(text)
        if note.meta_error:
            log.warning("%s: frontmatter не прочитался (%s) — индексирую без него", path, note.meta_error)

        chunks = chunk_text(note.body, self._cfg.chunk_size, self._cfg.chunk_overlap)
        rows = [
            ChunkRow(f"{path}#{n}", path, n, c.start, c.end, c.heading, note.body[c.start : c.end])
            for n, c in enumerate(chunks)
        ]
        # Эмбеддинги — до блокировки: это сеть и секунды, а не миллисекунды.
        vectors = await self._embedder.embed_documents(
            [embed_text(path, note.meta, row.heading, row.text) for row in rows]
        )

        async with self._lock:
            self._db.mark_dirty(path)                                          # шаг 1
            self._vectors.delete_path(path)                                    # шаг 2
            self._vectors.add([r.id for r in rows], vectors, [path] * len(rows))
            self._db.replace_file(path, _sha256(raw), note.meta, note.body, rows)  # шаг 3
        log.debug("indexed %s: %d chunks", path, len(rows))
        return len(rows)

    async def remove_file(self, path: str) -> None:
        async with self._lock:
            # Векторы первыми: упадём между шагами — строка в SQLite останется,
            # и сверка снова увидит «файла на диске нет» и удалит заново.
            self._vectors.delete_path(path)
            self._db.remove_file(path)
        log.debug("removed %s", path)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
