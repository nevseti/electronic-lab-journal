import datetime as dt
import sqlite3
from contextlib import closing

import pytest

from agent_rag.desktop.journal import Entry, Source, Task
from agent_rag.desktop.journal_db import refresh_for_report


def test_journal_snapshot_preserves_relationships_and_refreshes_atomically(tmp_path):
    path = tmp_path / "journal" / "report.sqlite3"
    task = Task(id="1" * 32, created=dt.datetime(2026, 11, 27, tzinfo=dt.UTC),
                title="Осмотр", reference="П-1")
    linked = Entry(id="2" * 32, task_id=task.id, revision="a" * 32, title=task.title, reference=task.reference,
                   date=dt.date(2026, 11, 27), observation="Осмотрено", result="Готово",
                   source=Source(name="Учебный лист.txt", filename="лист.txt"))
    unlinked = linked.model_copy(update={"id": "3" * 32, "task_id": "4" * 32, "source": None})

    tasks, entries = refresh_for_report(path, [task], [linked, unlinked])
    assert [row["id"] for row in tasks] == [task.id]
    assert [(row["id"], row["source"]["name"]) for row in entries] == [(linked.id, "Учебный лист.txt")]
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("SELECT task_id FROM entries WHERE id = ?", (unlinked.id,)).fetchone() == (None,)

    # Ошибка записи откатывает замену предыдущего снимка.
    with pytest.raises(sqlite3.IntegrityError):
        refresh_for_report(path, [task], [linked, linked])
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT count(*) FROM entries").fetchone() == (2,)
        assert db.execute("SELECT count(*) FROM attachments").fetchone() == (1,)

    changed = linked.model_copy(update={"result": "На повторную проверку", "source": None})
    _, entries = refresh_for_report(path, [task], [changed])
    assert [(row["result"], row["source"]) for row in entries] == [("На повторную проверку", None)]
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT count(*) FROM entries").fetchone() == (1,)
        assert db.execute("SELECT count(*) FROM attachments").fetchone() == (0,)
