import datetime
import os

import pytest

from agent_rag.agent.sessions import SessionStore, ToolCallRecord, Turn


@pytest.fixture
def store(tmp_path):
    return SessionStore(tmp_path / "chat")


def test_current_is_created_once_and_new_replaces_it(store):
    first = store.current("tg-123")
    assert store.current("tg-123").id == first.id
    second = store.new("tg-123")
    assert second.id != first.id and store.current("tg-123").id == second.id


def test_users_and_channels_do_not_share_sessions(store):
    assert store.current("tg-123").id != store.current("web-local").id


def test_turns_round_trip_with_tools(store):
    session = store.current("console-local")
    turn = Turn(n=1, at="2026-09-19T12:00:00", user="где коля", answer="В Серпухове",
                sources=["люди/коля.md"], tools=[ToolCallRecord("search_rag", "коля", True)])
    session.append(turn)
    assert store.get("console-local", session.id).turns() == [turn]


def test_list_sessions_is_newest_first_with_title_from_the_first_message(store):
    old = store.new("web-local")
    old.append(Turn(n=1, at="2026-09-20T10:00:00", user="где коля", answer="В Серпухове"))
    old.append(Turn(n=2, at="2026-09-20T10:05:00", user="а маша?", answer="В Туле"))
    fresh = store.new("web-local")
    fresh.append(Turn(n=1, at="2026-09-23T09:00:00", user="рецепт борща", answer="…"))
    empty = store.new("web-local")  # новый чат без ходов

    listed = store.list_sessions("web-local")

    assert [s.id for s in listed] == [empty.id, fresh.id, old.id]  # у пустого — время создания, оно новее
    assert (listed[2].title, listed[2].turns, listed[2].updated_at) == ("где коля", 2, "2026-09-20T10:05:00")
    assert (listed[0].title, listed[0].turns) == ("", 0)


def test_list_sessions_sees_only_this_user(store):
    store.new("tg-123")
    assert store.list_sessions("web-local") == []  # папки ещё нет — не ошибка
    store.new("web-local")
    assert len(store.list_sessions("web-local")) == 1


def test_purge_removes_only_old_tool_logs_and_never_the_conversation(store):
    now = datetime.datetime(2026, 9, 23, 12, 0)
    old_day = (now - datetime.timedelta(days=40)).timestamp()
    old = store.new("tg-123")
    old.append(Turn(n=1, at="2026-08-14T12:00:00", user="где коля", answer="В Серпухове"))
    old.save_tool_log(1, {"calls": []})
    fresh = store.new("web-local")
    fresh.save_tool_log(1, {"calls": []})
    fresh.save_tool_log(2, {"calls": []})
    old_log = old.dir / "tools" / "0001.json"
    os.utime(old_log, (old_day, old_day))
    os.utime(old.dir / "turns.jsonl", (old_day, old_day))  # переписка такая же старая
    os.utime(fresh.dir / "tools" / "0001.json", (old_day, old_day))

    removed = store.purge_tool_logs(now - datetime.timedelta(days=30))

    assert removed == 2
    assert not (old.dir / "tools").exists()               # опустела — удалена
    assert old.turns()[0].user == "где коля"               # переписка бессрочно
    assert [p.name for p in (fresh.dir / "tools").iterdir()] == ["0002.json"]
    assert store.purge_tool_logs(now - datetime.timedelta(days=30)) == 0  # второй раз удалять нечего


@pytest.mark.parametrize("user_id", ["../evil", "a/b", "", "tg 123", "x" * 65])
def test_user_id_must_be_a_safe_folder_name(store, user_id):
    with pytest.raises(ValueError):
        store.current(user_id)


@pytest.mark.parametrize("session_id", ["../../etc", "не-uuid", "00000000-0000-0000-0000-000000000000"])
def test_get_accepts_only_existing_uuid(store, session_id):
    with pytest.raises(KeyError):
        store.get("web-local", session_id)
