"""SQLite-часть индекса: файлы (frontmatter, тело, sha256) и чанки.

Тело файла храним целиком: small-to-big склеивает соседние чанки по
смещениям прямо из тела, без повтора перекрытия и без чтения диска
(файл на диске мог измениться после индексации).
"""

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    path       TEXT PRIMARY KEY,  -- относительно workspace, через '/'
    sha256     TEXT,              -- NULL: индексация файла начата, но не закончена
    meta       TEXT NOT NULL,     -- frontmatter как JSON, для фильтров
    body       TEXT NOT NULL,     -- текст без frontmatter
    indexed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chunks (
    id        TEXT PRIMARY KEY,   -- тот же id, что у вектора
    path      TEXT NOT NULL REFERENCES files(path) ON DELETE CASCADE,
    n         INTEGER NOT NULL,   -- номер чанка в файле, с 0
    start_pos INTEGER NOT NULL,   -- text = body[start_pos:end_pos]
    end_pos   INTEGER NOT NULL,
    heading   TEXT NOT NULL,
    text      TEXT NOT NULL,
    UNIQUE (path, n)
);
CREATE TABLE IF NOT EXISTS info (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


@dataclass(frozen=True)
class ChunkRow:
    id: str
    path: str
    n: int
    start: int
    end: int
    heading: str
    text: str


class IndexDB:
    def __init__(self, path: Path):
        self._conn = sqlite3.connect(path)
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.executescript(_SCHEMA)

    def close(self) -> None:
        self._conn.close()

    # --- состояние индекса ---

    def file_hashes(self) -> dict[str, str | None]:
        return dict(self._conn.execute("SELECT path, sha256 FROM files"))

    def get_info(self, key: str) -> str | None:
        row = self._conn.execute("SELECT value FROM info WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def set_info(self, key: str, value: str) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO info (key, value) VALUES (?, ?) "
                "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    # --- запись ---

    def mark_dirty(self, path: str) -> None:
        with self._conn:
            self._conn.execute("UPDATE files SET sha256 = NULL WHERE path = ?", (path,))

    def replace_file(
        self, path: str, sha256: str, meta: dict, body: str, chunks: list[ChunkRow]
    ) -> None:
        """Всё про файл одной транзакцией: либо целиком новое, либо старое."""
        with self._conn:
            self._conn.execute("DELETE FROM chunks WHERE path = ?", (path,))
            self._conn.execute(
                "INSERT INTO files (path, sha256, meta, body, indexed_at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT (path) DO UPDATE SET sha256 = excluded.sha256, "
                "meta = excluded.meta, body = excluded.body, indexed_at = excluded.indexed_at",
                (
                    path,
                    sha256,
                    # default=str: YAML превращает даты в date, а JSON их не знает
                    json.dumps(meta, ensure_ascii=False, default=str),
                    body,
                    datetime.now().isoformat(timespec="seconds"),
                ),
            )
            self._conn.executemany(
                "INSERT INTO chunks (id, path, n, start_pos, end_pos, heading, text) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                [(c.id, c.path, c.n, c.start, c.end, c.heading, c.text) for c in chunks],
            )

    def remove_file(self, path: str) -> None:
        with self._conn:
            self._conn.execute("DELETE FROM files WHERE path = ?", (path,))  # чанки — каскадом

    def clear(self) -> None:
        with self._conn:
            self._conn.execute("DELETE FROM files")
            self._conn.execute("DELETE FROM info")

    # --- чтение ---

    def chunks_by_ids(self, ids: list[str]) -> dict[str, ChunkRow]:
        if not ids:
            return {}
        marks = ",".join("?" * len(ids))
        rows = self._conn.execute(
            f"SELECT id, path, n, start_pos, end_pos, heading, text FROM chunks WHERE id IN ({marks})",
            ids,
        )
        return {row[0]: ChunkRow(*row) for row in rows}

    def chunks_of(self, path: str) -> list[ChunkRow]:
        rows = self._conn.execute(
            "SELECT id, path, n, start_pos, end_pos, heading, text FROM chunks "
            "WHERE path = ? ORDER BY n",
            (path,),
        )
        return [ChunkRow(*row) for row in rows]

    def body(self, path: str) -> str:
        row = self._conn.execute("SELECT body FROM files WHERE path = ?", (path,)).fetchone()
        return row[0] if row else ""

    def meta(self, path: str) -> dict:
        row = self._conn.execute("SELECT meta FROM files WHERE path = ?", (path,)).fetchone()
        return json.loads(row[0]) if row else {}
