"""Что было при последней синхронизации: `.agent/sync/state.sqlite`.

Без этой памяти нельзя отличить «файл удалили в облаке» от «файл только что
создали здесь»: в обоих случаях он есть с одной стороны и нет с другой. Для
каждого файла храним, каким он был после прошлой сверки: sha256 содержимого
здесь и подпись (ETag) в облаке. Сравнение трёх состояний — «было», «здесь»,
«в облаке» — и называется трёхсторонней синхронизацией.

Размер и время изменения здесь — только чтобы не считать sha256 заново для
неизменившихся файлов (вложения бывают по десятку мегабайт).

Группа: у каждого участника своя такая база — это память его компьютера, а не общая.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Synced:
    local_sha: str
    remote_sig: str
    size: int
    mtime_ns: int


class SyncState:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, isolation_level=None)  # каждая запись — сразу на диск
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS files (
                path TEXT PRIMARY KEY, local_sha TEXT NOT NULL, remote_sig TEXT NOT NULL,
                size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS info (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            """
        )

    def close(self) -> None:
        self._db.close()

    def bind(self, target: str) -> bool:
        """Привязать память к облаку (адрес + папка + логин). Сменили облако — память стирается.

        Иначе после смены папки все прошлые файлы выглядели бы «удалёнными в облаке»,
        и синхронизация удалила бы их здесь. True — память была стёрта.
        """
        row = self._db.execute("SELECT value FROM info WHERE key = 'target'").fetchone()
        if row and row[0] == target:
            return False
        self._db.execute("DELETE FROM files")
        self._db.execute("INSERT OR REPLACE INTO info VALUES ('target', ?)", (target,))
        return row is not None

    def all(self) -> dict[str, Synced]:
        return {
            path: Synced(sha, sig, size, mtime)
            for path, sha, sig, size, mtime in self._db.execute("SELECT * FROM files")
        }

    def put(self, path: str, synced: Synced) -> None:
        self._db.execute(
            "INSERT OR REPLACE INTO files VALUES (?, ?, ?, ?, ?)",
            (path, synced.local_sha, synced.remote_sig, synced.size, synced.mtime_ns),
        )

    def drop(self, path: str) -> None:
        self._db.execute("DELETE FROM files WHERE path = ?", (path,))

    def __len__(self) -> int:
        return self._db.execute("SELECT COUNT(*) FROM files").fetchone()[0]
