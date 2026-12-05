"""Реляционный снимок для сводки. Исходные карточки и задания читаются из журнала."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agent_rag.desktop.journal import Entry, Task

REPORT_DB = "report.sqlite3"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY NOT NULL,
    created TEXT NOT NULL,
    reference TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS entries (
    id TEXT PRIMARY KEY NOT NULL,
    task_id TEXT REFERENCES tasks(id),
    date TEXT NOT NULL,
    reference TEXT NOT NULL,
    title TEXT NOT NULL,
    observation TEXT NOT NULL,
    result TEXT NOT NULL,
    revision TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS entries_task_id ON entries(task_id);
CREATE TABLE IF NOT EXISTS attachments (
    entry_id TEXT PRIMARY KEY NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    filename TEXT NOT NULL
);
"""


def refresh_for_report(path: Path, tasks: list[Task], entries: list[Entry]) -> tuple[list[dict], list[dict]]:
    """Обновить снимок и прочитать данные для Java в одной транзакции."""
    path.parent.mkdir(parents=True, exist_ok=True)
    # Дублирующиеся копии одного JSON указывают на то же задание.
    by_id = {task.id: task for task in tasks}
    with closing(sqlite3.connect(path, timeout=3)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        db.executescript(_SCHEMA)
        with db:
            db.execute("DELETE FROM entries")
            db.execute("DELETE FROM tasks")
            db.executemany(
                """INSERT INTO tasks (id, created, reference, title, description)
                   VALUES (?, ?, ?, ?, ?)""",
                [(t.id, t.created.isoformat(), t.reference, t.title, t.description) for t in by_id.values()],
            )
            db.executemany(
                """INSERT INTO entries (id, task_id, date, reference, title, observation, result, revision)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                [
                    (e.id, e.task_id if e.task_id in by_id else None, e.date.isoformat(),
                     e.reference, e.title, e.observation, e.result, e.revision)
                    for e in entries
                ],
            )
            db.executemany(
                "INSERT INTO attachments (entry_id, name, filename) VALUES (?, ?, ?)",
                [(e.id, e.source.name, e.source.filename) for e in entries if e.source],
            )
            report_tasks = [dict(row) for row in db.execute("SELECT * FROM tasks")]
            report_entries = []
            for row in db.execute(
                """SELECT e.*, a.name, a.filename
                   FROM entries e
                   JOIN tasks t ON t.id = e.task_id
                   LEFT JOIN attachments a ON a.entry_id = e.id
                   ORDER BY e.date DESC, e.id DESC"""
            ):
                data = dict(row)
                name, filename = data.pop("name"), data.pop("filename")
                data["source"] = {"name": name, "filename": filename} if name is not None else None
                report_entries.append(data)
    return report_tasks, report_entries
