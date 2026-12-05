"""API бэкенда для окна: защита, чат, отмена, работа без ключа.

Настоящее приложение FastAPI и хранилище сессий, агент — подделка (как
test_api в agent-rag). Проверяется канал — адреса, коды, защита, — а не
ответы модели.
"""

import asyncio
import csv
import datetime as dt
import io
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from agent_rag.agent.core import TurnResult, UndoError
from agent_rag.agent.sessions import SessionStore, Turn, UndoRecord
from agent_rag.desktop import server as server_mod
from agent_rag.desktop.journal import Journal, Task, TaskInput
from agent_rag.desktop.server import USER, KeyCheckOut, create_app
from agent_rag.layout import Layout
from agent_rag.settings import Settings

TOKEN = "t" * 43
ORIGIN = "app://renderer"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


class FakeAgent:
    """Сохраняет ход в сессию, как настоящий агент, — чтобы история в API была видна."""

    def __init__(self):
        self.messages = []
        self.undos = []
        self.error = None

    async def run_turn(self, session, message, attachments=None):
        self.messages.append((session.id, message))
        self.attachments = attachments or []
        await asyncio.sleep(0)
        if self.error:
            raise self.error
        n = len(session.turns()) + 1
        result = TurnResult(answer=f"ответ на «{message}»", sources=["люди/коля.md"],
                            changed_files=["люди/маша.md"], tools=[], model_calls=2, seconds=5.04,
                            commits=["abc1234"], n=n)
        session.append(Turn(n=n, at="2026-01-01T12:00:00", user=message, answer=result.answer,
                            sources=result.sources, changed_files=result.changed_files, commits=result.commits))
        return result

    async def undo_turn(self, session, n):
        self.undos.append(n)
        if n in session.undone():
            raise UndoError("этот ход уже отменён")
        record = UndoRecord(n=n, at="2026-09-28T12:01:00", commit="def5678", files=["люди/маша.md"])
        session.record_undo(record)
        return record


def make_settings(tmp_path, key: str | None = "test-key") -> Settings:
    return Settings(_env_file=None, agent_data_dir=tmp_path / "AgentRAG-data", llm_api_key=key)


@pytest.fixture
def world(tmp_path):
    settings = make_settings(tmp_path)
    runtime = SimpleNamespace(
        sessions=SessionStore(Layout(settings.agent_data_dir).chat_dir), agent=FakeAgent(), write_lock=asyncio.Lock(),
    )
    runtime.close = lambda: asyncio.sleep(0)
    shutdowns = []

    async def open_runtime(s, layout):
        return runtime

    app = create_app(settings, TOKEN, [ORIGIN], lambda: shutdowns.append(1),
                     open_runtime=open_runtime, maintenance=False)
    # base_url с 127.0.0.1: TestClient по умолчанию шлёт Host: testserver,
    # а его отвергает TrustedHostMiddleware. raise_server_exceptions=False —
    # необработанная ошибка приложения становится ответом 500, как у сервера.
    with TestClient(app, base_url="http://127.0.0.1", headers=AUTH, raise_server_exceptions=False) as client:
        yield SimpleNamespace(client=client, runtime=runtime, agent=runtime.agent,
                              settings=settings, shutdowns=shutdowns, tmp=tmp_path)


def new_chat(world) -> str:
    response = world.client.post("/api/sessions", json={})
    assert response.status_code == 200
    return response.json()["id"]


def test_journal_report_rejects_wrong_role_and_period(world):
    report = "/api/journal/report"
    assert world.client.post(report, json={"profile": "worker"}).status_code == 403
    assert world.client.post(report, json={"profile": "manager", "from_date": "2026-11-26",
                                           "to_date": "2026-11-25"}).status_code == 422
    assert world.client.post(report, json={"profile": "manager"}, headers={"Authorization": ""}).status_code == 401
    assert world.client.post(report, json={"profile": "manager"}).status_code == 503


def test_journal_report_uses_bundled_java(tmp_path, monkeypatch):
    build = Path(__file__).resolve().parents[2] / "build"
    jar = build / "pack" / "journal-report.jar"
    runtime = build / "runtime"
    if not jar.is_file() or not (runtime / "java/bin/java.exe").is_file():
        pytest.skip("соберите встроенную Java и JAR: build/make_runtime.py java report")
    monkeypatch.setenv("AGENT_JOURNAL_REPORT_JAR", str(jar))
    settings = make_settings(tmp_path, key=None)
    layout = Layout(settings.agent_data_dir)
    journal = Journal(layout.workspace, layout.service_dir)
    issued = dt.datetime(2026, 11, 24, 22, tzinfo=dt.UTC)

    def make_task(title, date):
        task = journal.add_task(TaskInput(title=title, reference="П-1", profile="manager"))
        changed = Task(id=task.id, title=title, reference=task.reference, created=date)
        (journal.tasks_dir / f"{task.id}.json").write_text(changed.model_dump_json(), encoding="utf-8")
        return changed

    complete = make_task('Осмотр; "А"', issued)
    make_task("Сверка", issued + dt.timedelta(minutes=1))
    blank = make_task("Повтор", issued + dt.timedelta(hours=1))
    make_task("За границей", issued + dt.timedelta(days=1))
    invalid = journal.tasks_dir / "bad.json"
    invalid.write_text("{", encoding="utf-8")

    app = create_app(settings, TOKEN, [ORIGIN], lambda: None, runtime_dir=runtime, maintenance=False)
    with TestClient(app, base_url="http://127.0.0.1", headers=AUTH) as client:
        for task_id, result in [(complete.id, '=ячейка;"А"\nСтрока 2'), (blank.id, ""), (None, "Вне задания")]:
            response = client.post("/api/journal/entries", json={
                "profile": "worker", "title": "Учебная запись", "reference": "П-1", "date": "2026-11-26",
                "observation": "Осмотрено", "result": result, "task_id": task_id,
            })
            assert response.status_code == 200
        period = {"profile": "manager", "time_zone": "Europe/Moscow",
                  "from_date": "2026-11-25", "to_date": "2026-11-25"}
        response = client.post("/api/journal/report", json=period)
        assert response.status_code == 200, response.text
        report = response.json()
        assert [report[key] for key in ("total", "completed", "waiting", "without_result")] == [3, 2, 1, 1]
        assert report["unreadable"] == {"entries": 0, "tasks": 1}
        assert [row["title"] for row in report["rows"]] == ["Повтор", "Сверка", 'Осмотр; "А"']
        assert report["rows"][-1]["result"] == '=ячейка;"А"\nСтрока 2'
        csv_text = report["csv"]
        assert csv_text.startswith("\ufeff") and csv_text.endswith("\r\n")
        rows = list(csv.DictReader(io.StringIO(csv_text.removeprefix("\ufeff"), newline=""), delimiter=";"))
        assert len(rows) == 3 and rows[-1]["Итог"] == """'=ячейка;"А"\nСтрока 2"""
        assert rows[-1]["Дата выдачи"] == "2026-11-25"
        empty = client.post("/api/journal/report", json={**period, "from_date": None, "to_date": "2026-11-24"})
        assert empty.json()["total"] == 0
        assert client.post("/api/journal/report", json={**period, "time_zone": "Invalid/Zone"}).status_code == 422

        broken_jar = tmp_path / "broken.jar"
        broken_jar.write_bytes(b"broken")
        monkeypatch.setenv("AGENT_JOURNAL_REPORT_JAR", str(broken_jar))
        assert client.post("/api/journal/report", json=period).status_code == 502


# --- защита ---


def test_health_without_token(world):
    assert world.client.get("/api/health", headers={"Authorization": ""}).json() == {"ok": True}


@pytest.mark.parametrize("auth", ["", "Bearer wrong", TOKEN])
def test_api_requires_token(world, auth):
    assert world.client.get("/api/info", headers={"Authorization": auth}).status_code == 401
    assert world.client.get("/api/sessions", headers={"Authorization": auth}).status_code == 401


def test_foreign_host_rejected(world):
    """DNS rebinding: чужое имя в Host — 400, даже с токеном."""
    assert world.client.get("/api/sessions", headers={"Host": "evil.example"}).status_code == 400


@pytest.mark.parametrize("content_type", ["text/plain", "application/x-www-form-urlencoded", ""])
def test_changing_requests_need_json(world, content_type):
    chat = new_chat(world)
    headers = {"Content-Type": content_type} if content_type else {}
    r = world.client.post(f"/api/sessions/{chat}/messages", headers=headers,
                          content='{"text": "перепиши заметку про Машу"}')
    assert r.status_code == 415
    assert world.agent.messages == []
    assert world.client.post("/api/shutdown", headers=headers, content="{}").status_code == 415
    assert world.shutdowns == []


def test_cors_only_for_window_origin(world):
    def preflight(origin):
        return world.client.options("/api/sessions", headers={
            "Origin": origin, "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization,content-type"})

    assert preflight(ORIGIN).headers.get("access-control-allow-origin") == ORIGIN
    assert "access-control-allow-origin" not in preflight("https://evil.example").headers


def test_shutdown(world):
    assert world.client.post("/api/shutdown", json={}).status_code == 200
    assert world.shutdowns == [1]


# --- служебное ---


def test_first_start_creates_layout_and_reports_llm(world):
    layout = Layout(world.settings.agent_data_dir)
    assert layout.workspace.is_dir() and layout.chat_dir.is_dir() and layout.log_dir.is_dir()
    body = world.client.get("/api/info").json()
    assert body["data_dir"] == str(world.settings.agent_data_dir)
    assert body["llm"]["configured"] is True and body["llm"]["agent_ready"] is True
    assert body["docling_models"] is False  # runtime_dir не задан


def test_docling_check_without_models(world):
    assert world.client.post("/api/diagnostics/docling", json={}).status_code == 409


def test_check_key_endpoint_does_not_save_anything(world, monkeypatch):
    seen = []

    async def fake_check(base_url, chat_model, key):
        seen.append(key)
        return KeyCheckOut(ok=key == "good", detail="…")

    monkeypatch.setattr(server_mod, "check_api_key", fake_check)
    assert world.client.post("/api/setup/check-key", json={"key": "  good "}).json()["ok"] is True
    assert world.client.post("/api/setup/check-key", json={"key": "bad"}).json()["ok"] is False
    assert world.client.post("/api/setup/check-key", json={"key": "   "}).json() == {
        "ok": False, "detail": "ключ пустой", "models": [],
    }
    assert seen == ["good", "bad"]  # пробелы по краям срезаны, пустой до сервера моделей не дошёл


# --- без ключа ---


def test_without_key_backend_starts_but_chat_is_409(tmp_path):
    opened = []

    async def open_runtime(s, layout):
        opened.append(1)

    app = create_app(make_settings(tmp_path, key=None), TOKEN, [ORIGIN], lambda: None,
                     open_runtime=open_runtime, maintenance=False)
    with TestClient(app, base_url="http://127.0.0.1", headers=AUTH) as client:
        assert client.get("/api/info").json()["llm"]["configured"] is False
        r = client.get("/api/sessions")
        assert r.status_code == 409 and "ключ" in r.json()["detail"]
    assert opened == []  # без ключа агента и не пытались поднять


def test_agent_failing_to_start_is_503_not_a_crash(tmp_path):
    async def open_runtime(s, layout):
        raise RuntimeError("Chroma сломана")

    app = create_app(make_settings(tmp_path), TOKEN, [ORIGIN], lambda: None,
                     open_runtime=open_runtime, maintenance=False)
    with TestClient(app, base_url="http://127.0.0.1", headers=AUTH) as client:
        assert "Chroma сломана" in client.get("/api/info").json()["llm"]["error"]
        r = client.get("/api/sessions")
        assert r.status_code == 503 and "Chroma сломана" in r.json()["detail"]


# --- чат ---


def test_new_chat_message_and_history(world):
    chat = new_chat(world)

    answer = world.client.post(f"/api/sessions/{chat}/messages", json={"text": "  где коля  "})

    assert answer.status_code == 200
    assert answer.json() == {"n": 1, "answer": "ответ на «где коля»", "sources": ["люди/коля.md"],
                             "changed_files": ["люди/маша.md"], "can_undo": True, "model_calls": 2, "seconds": 5.0,
                             "attachments": []}
    detail = world.client.get(f"/api/sessions/{chat}").json()
    assert detail["id"] == chat
    [turn] = detail["turns"]
    assert (turn["user"], turn["can_undo"], turn["undone"]) == ("где коля", True, False)


def test_list_is_newest_first_and_shows_only_our_chats(world):
    world.runtime.sessions.new("console-local")  # чат консоли в окно не попадает
    first = new_chat(world)
    world.client.post(f"/api/sessions/{first}/messages", json={"text": "рецепт борща"})
    second = new_chat(world)

    listed = world.client.get("/api/sessions").json()

    assert [s["id"] for s in listed] == [second, first]
    assert (listed[1]["title"], listed[1]["turns"]) == ("рецепт борща", 1)


@pytest.mark.parametrize("session_id", ["00000000-0000-0000-0000-000000000000", "не-uuid", "..%2F..%2Fetc"])
def test_unknown_chat_is_404(world, session_id):
    assert world.client.get(f"/api/sessions/{session_id}").status_code == 404
    assert world.client.post(f"/api/sessions/{session_id}/messages", json={"text": "привет"}).status_code == 404
    assert world.client.post(f"/api/sessions/{session_id}/turns/1/undo", json={}).status_code == 404
    assert world.agent.messages == [] and world.agent.undos == []


@pytest.mark.parametrize("text", ["", "   ", "too_long"], ids=["empty", "spaces", "too_long"])
def test_empty_or_too_long_message_does_not_reach_the_agent(world, text):
    if text == "too_long":
        text = "я" * (world.settings.web.max_message_chars + 1)
    chat = new_chat(world)
    assert world.client.post(f"/api/sessions/{chat}/messages", json={"text": text}).status_code == 422
    assert world.agent.messages == []


def test_agent_crash_is_500_and_logged_under_the_chat_session(world, tmp_path):
    from agent_rag.logs import remove_handlers, setup_logging

    chat = new_chat(world)
    world.agent.error = RuntimeError("что-то сломалось")
    log_file = tmp_path / "app.log"
    setup_logging(log_file, [], file_level="DEBUG", console_level=None, retention_days=1)
    try:
        response = world.client.post(f"/api/sessions/{chat}/messages", json={"text": "привет"})
    finally:
        remove_handlers()
    assert response.status_code == 500
    assert "app.log" in response.json()["detail"]
    [line] = [x for x in log_file.read_text(encoding="utf-8").splitlines() if "ход в окне не удался" in x]
    assert f"[{chat}]" in line


# --- отмена ---


def test_undo_marks_turn_and_second_undo_is_409(world):
    chat = new_chat(world)
    world.client.post(f"/api/sessions/{chat}/messages", json={"text": "запиши про машу"})

    r = world.client.post(f"/api/sessions/{chat}/turns/1/undo", json={})

    assert r.status_code == 200
    assert r.json() == {"n": 1, "commit": "def5678", "files": ["люди/маша.md"]}
    [turn] = world.client.get(f"/api/sessions/{chat}").json()["turns"]
    assert (turn["undone"], turn["can_undo"]) == (True, False)
    again = world.client.post(f"/api/sessions/{chat}/turns/1/undo", json={})
    assert again.status_code == 409 and "уже отменён" in again.json()["detail"]


def test_user_folder_name_is_valid(tmp_path):
    SessionStore(tmp_path).new(USER)  # не ValueError: имя годится для папки


# --- страница «Модель» ---


def settings_body(world, **changes):
    current = world.client.get("/api/settings").json()
    body = {"llm": current["llm"], "profiles": current["profiles"]}
    for key, value in changes.items():
        body[key] = value
    return current, body


def test_settings_roundtrip_through_settings_json(world):
    current, body = settings_body(world)
    assert current["llm"]["profile"] == "agent" and set(current["builtin"]) == {"agent", "server_defaults"}
    body["profiles"]["mine"] = {**body["profiles"]["agent"], "name": "Мой", "temperature": None, "max_tokens": 4096}
    body["llm"] = {**body["llm"], "profile": "mine"}

    r = world.client.post("/api/settings", json=body)

    assert r.json() == {"saved": True, "restart_needed": True}
    saved = json.loads((world.settings.agent_data_dir / "settings.json").read_text(encoding="utf-8"))
    assert saved["llm"]["profile"] == "mine"
    # пустое поле — явный null: при чтении он перекроет значение из config.toml
    assert saved["profiles"]["mine"]["temperature"] is None and saved["profiles"]["mine"]["max_tokens"] == 4096
    # то же прочтут настройки при следующем запуске бэкенда
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("AGENT_DATA_DIR", str(world.settings.agent_data_dir))
        mp.delenv("LLM__PROFILE", raising=False)
        reread = Settings(_env_file=None)
    assert reread.llm.profile == "mine" and reread.profile.temperature is None
    assert reread.profiles["agent"].temperature == 0.2


def test_builtin_profile_cannot_be_deleted(world):
    _, body = settings_body(world)
    del body["profiles"]["server_defaults"]
    r = world.client.post("/api/settings", json=body)
    assert r.status_code == 422 and "встроенные" in r.json()["detail"]
    assert not (world.settings.agent_data_dir / "settings.json").exists()


@pytest.mark.parametrize(("patch", "message"), [
    ({"profile": "нет-такого"}, "не найден"),
    ({"base_url": "file:///etc/passwd"}, "https://"),
    ({"chat_model": "  "}, "модель"),
])
def test_bad_settings_are_refused(world, patch, message):
    _, body = settings_body(world)
    body["llm"] = {**body["llm"], **patch}
    r = world.client.post("/api/settings", json=body)
    assert r.status_code == 422 and message in r.json()["detail"]


def test_out_of_range_parameter_is_422(world):
    _, body = settings_body(world)
    body["profiles"]["agent"]["temperature"] = 5
    assert world.client.post("/api/settings", json=body).status_code == 422


def test_other_sections_of_settings_json_survive(world):
    path = world.settings.agent_data_dir / "settings.json"
    path.write_text('{"search": {"max_files": 4}}', encoding="utf-8")
    _, body = settings_body(world)
    world.client.post("/api/settings", json=body)
    assert json.loads(path.read_text(encoding="utf-8"))["search"] == {"max_files": 4}


def test_models_list_uses_saved_key(world, monkeypatch):
    calls = []

    async def fake_list(base_url, key):
        calls.append((base_url, key))
        return ["a", "qwen3.6:27b"]

    monkeypatch.setattr(server_mod, "list_models", fake_list)
    assert world.client.get("/api/llm/models").json() == {"models": ["a", "qwen3.6:27b"]}
    assert calls == [(world.settings.llm.base_url, "test-key")]


# --- каталог моделей: настоящая функция на поддельном эндпоинте ---


def _models_endpoint(status: int):
    import httpx2

    def handler(request):
        assert request.url.path.endswith("/models")
        if status != 200:
            return httpx2.Response(status, json={"error": {"message": "no"}})
        return httpx2.Response(200, json={"object": "list", "data": [
            {"id": "qwen3.6:27b", "object": "model", "created": 0, "owned_by": "x"},
            {"id": "giga-embeddings-query", "object": "model", "created": 0, "owned_by": "x"}]})

    return httpx2.AsyncClient(transport=httpx2.MockTransport(handler))


async def test_list_models_real_function():
    models = await server_mod.list_models("http://llm.test/v1", "k", http_client=_models_endpoint(200))
    assert models == ["giga-embeddings-query", "qwen3.6:27b"]


async def test_list_models_bad_key_is_readable_error():
    with pytest.raises(server_mod.ModelsError, match="не подошёл"):
        await server_mod.list_models("http://llm.test/v1", "k", http_client=_models_endpoint(401))


async def test_check_api_key_real_function(monkeypatch):
    real = server_mod.list_models

    async def via_fake(base_url, key):
        return await real(base_url, key, http_client=_models_endpoint(200))

    monkeypatch.setattr(server_mod, "list_models", via_fake)
    ok = await server_mod.check_api_key("http://llm.test/v1", "qwen3.6:27b", "k")
    assert ok.ok and "доступно моделей: 2" in ok.detail
    missing = await server_mod.check_api_key("http://llm.test/v1", "другая-модель", "k")
    assert not missing.ok and "другая-модель" in missing.detail
    assert missing.models == ["giga-embeddings-query", "qwen3.6:27b"]


# --- вложения: настоящее хранилище и настоящий воркер ---

FIXTURES = Path(__file__).resolve().parents[2] / "eval" / "attachments"
OCTET = {"Content-Type": "application/octet-stream"}


def upload(world, name, data, headers=OCTET):
    from urllib.parse import quote
    return world.client.post(f"/api/attachments?name={quote(name)}", content=data, headers=headers)


def wait_ready(world, att_id, timeout=120):
    import time
    deadline = time.time() + timeout
    while time.time() < deadline:
        info = world.client.get(f"/api/attachments/{att_id}").json()
        if info["status"] != "processing":
            return info
        time.sleep(0.5)
    raise AssertionError("вложение не разобралось")


@pytest.fixture
def worker_env(monkeypatch):
    # воркер — отдельный процесс: ему нужен путь к коду, как в приложении (PYTHONPATH от Electron)
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1] / "src"))
    monkeypatch.delenv("LLM_API_KEY", raising=False)


@pytest.mark.slow
def test_upload_docx_is_parsed_by_worker_and_goes_to_the_turn(world, worker_env):
    r = upload(world, "рецепт.docx", (FIXTURES / "рецепт-сырники.docx").read_bytes())
    assert r.status_code == 200 and r.json()["status"] == "processing" and r.json()["kind"] == "docx"
    info = wait_ready(world, r.json()["id"])
    assert (info["status"], info["method"]) == ("ready", "docling") and info["chars"] > 100
    assert "Сырники как у бабушки" in world.client.get(f"/api/attachments/{info['id']}/text").json()["markdown"]

    chat = new_chat(world)
    answer = world.client.post(f"/api/sessions/{chat}/messages", json={"text": "", "attachments": [info["id"]]})
    assert answer.status_code == 200  # пустой текст с вложением — можно
    [attachment] = world.agent.attachments
    assert attachment.name == "рецепт.docx" and "Сырники" in attachment.markdown


def test_upload_needs_octet_stream(world):
    r = upload(world, "a.txt", b"hello", headers={"Content-Type": "text/plain"})
    assert r.status_code == 415


@pytest.mark.parametrize(("data", "message"), [(b"", "пустой"), (b"PK\x03\x04" + b"\x00" * 50, "ZIP")])
def test_bad_uploads_are_refused(world, data, message):
    r = upload(world, "x.bin", data)
    assert r.status_code == 422 and message in r.json()["detail"]


def test_too_big_upload_is_413(tmp_path):
    settings = make_settings(tmp_path, key=None)  # без ключа: агент не нужен, вложения принимаются
    settings = settings.model_copy(update={"ingest": settings.ingest.model_copy(update={"max_file_mb": 0.001})})
    app = create_app(settings, TOKEN, [ORIGIN], lambda: None, maintenance=False)
    with TestClient(app, base_url="http://127.0.0.1", headers=AUTH) as client:
        r = client.post("/api/attachments?name=big.txt", content=b"x" * 5000, headers=OCTET)
        assert r.status_code == 413


@pytest.mark.parametrize("att_id", ["0" * 32, "..%2F..%2Fsecrets", "abc"])
def test_unknown_attachment_is_404(world, att_id):
    assert world.client.get(f"/api/attachments/{att_id}").status_code == 404


def test_message_with_failed_or_unknown_attachment_is_409(world):
    inbox = Layout(world.settings.agent_data_dir).service_dir / "inbox" / ("f" * 32)
    inbox.mkdir(parents=True)
    (inbox / "job.json").write_text(json.dumps({"name": "скан.pdf", "kind": "pdf", "source": "source.pdf", "size": 1}),
                                    encoding="utf-8")
    (inbox / "result.json").write_text(json.dumps({"status": "error", "error": "битый файл"}), encoding="utf-8")
    chat = new_chat(world)
    r = world.client.post(f"/api/sessions/{chat}/messages", json={"text": "сохрани", "attachments": ["f" * 32]})
    assert r.status_code == 409 and "не разобран: битый файл" in r.json()["detail"]
    r = world.client.post(f"/api/sessions/{chat}/messages", json={"text": "сохрани", "attachments": ["0" * 32]})
    assert r.status_code == 409
    assert world.agent.messages == []  # до агента не дошло


def test_local_journal_workflow_persists_result_and_original(tmp_path):
    settings = make_settings(tmp_path, key=None)
    attachment_id = "a" * 32
    inbox = Layout(settings.agent_data_dir).service_dir / "inbox" / attachment_id
    inbox.mkdir(parents=True)
    original = "Маркировка не читается".encode("utf-8")
    (inbox / "source.txt").write_bytes(original)
    (inbox / "job.json").write_text(json.dumps({"name": "лист.txt", "source": "source.txt"}), encoding="utf-8")

    def open_client():
        return TestClient(create_app(settings, TOKEN, [ORIGIN], lambda: None, maintenance=False),
                          base_url="http://127.0.0.1", headers=AUTH)

    with open_client() as client:
        task = {"title": "Осмотр упаковки", "reference": "DEMO-042", "description": "Проверить маркировку"}
        assert client.post("/api/journal/tasks", json={**task, "profile": "worker"}).status_code == 403
        task_response = client.post("/api/journal/tasks", json={**task, "profile": "manager"})
        assert task_response.status_code == 200
        task_id = task_response.json()["id"]

        draft = {
            "profile": "worker", "task_id": task_id, "attachment_id": attachment_id,
            "title": task["title"], "reference": task["reference"], "date": "2026-11-21",
            "observation": "Маркировка не читается", "result": "На повторную проверку",
        }
        response = client.post("/api/journal/entries", json=draft)
        assert response.status_code == 200, response.text
        entry = response.json()
        assert client.post("/api/journal/entries", json=draft).status_code == 409
        assert client.get("/api/journal", headers={"Authorization": ""}).status_code == 401

    with open_client() as client:
        rest = client.get("/api/journal").json()
        assert rest["tasks"][0]["entry_id"] == entry["id"]
        assert rest["entries"] == [entry]
        path = f"/api/journal/entries/{entry['id']}"
        download = client.get(f"{path}/source")
        assert download.status_code == 200
        assert download.content == original
        patch = {**draft, "attachment_id": None, "revision": entry["revision"], "result": "Уточнено"}
        saved = client.post(path, json=patch)
        assert saved.status_code == 200
        assert saved.json()["source"] == entry["source"]
        assert client.post(path, json=patch).status_code == 409


def test_journal_reads_healthy_records_alongside_unreadable_files(tmp_path):
    settings = make_settings(tmp_path, key=None)
    layout = Layout(settings.agent_data_dir)
    with TestClient(create_app(settings, TOKEN, [ORIGIN], lambda: None, maintenance=False),
                    base_url="http://127.0.0.1", headers=AUTH) as client:
        fields = {"title": "Учёт расходников", "reference": "Л-7"}
        entry = client.post("/api/journal/entries", json={
            **fields, "profile": "worker", "date": "2026-11-21", "observation": "Учтено 12 упаковок",
        }).json()
        task = client.post("/api/journal/tasks", json={**fields, "profile": "manager"}).json()
        task_file = layout.service_dir / "journal" / "tasks" / ("0" * 32 + ".json")
        task_file.write_bytes(b"{")
        bad_record = layout.workspace / "лабораторный-журнал" / ("1" * 32) / "запись.md"
        bad_record.parent.mkdir()
        bad_record.write_bytes(b"unfinished")
        response = client.get("/api/journal")
        assert response.status_code == 200
        assert response.json()["entries"] == [entry]
        assert response.json()["tasks"] == [task]
        assert response.json()["unreadable"] == {"entries": 1, "tasks": 1}
        assert task_file.read_bytes() == b"{"
        assert bad_record.read_bytes() == b"unfinished"


def test_journal_rejects_invalid_entries_without_partial_files(tmp_path):
    settings = make_settings(tmp_path, key=None)
    with TestClient(create_app(settings, TOKEN, [ORIGIN], lambda: None, maintenance=False),
                    base_url="http://127.0.0.1", headers=AUTH) as client:
        fields = {"profile": "worker", "title": "Осмотр", "reference": "Л-7",
                  "date": "2026-11-21", "observation": "Готово"}
        for changes, expected in [
            ({"title": "  "}, 422), ({"date": "2026-02-30"}, 422), ({"observation": " "}, 422),
            ({"result": "я" * 8001}, 422), ({"profile": "manager"}, 403),
            ({"attachment_id": "0" * 32}, 404), ({"task_id": "0" * 32}, 404),
        ]:
            assert client.post("/api/journal/entries", json=fields | changes).status_code == expected
        assert client.get("/api/journal").json()["entries"] == []
        assert not (Layout(settings.agent_data_dir).workspace / "лабораторный-журнал").exists()


def test_journal_concurrent_submissions_complete_task_once(tmp_path):
    settings = make_settings(tmp_path, key=None)
    with TestClient(create_app(settings, TOKEN, [ORIGIN], lambda: None, maintenance=False),
                    base_url="http://127.0.0.1", headers=AUTH) as client:
        fields = {"title": "Осмотр рабочего места", "reference": "МЕСТО-02"}
        task = client.post("/api/journal/tasks", json=fields | {"profile": "manager"}).json()

        def submit(observation):
            return client.post("/api/journal/entries", json=fields | {
                "task_id": task["id"], "profile": "worker", "date": "2026-11-21", "observation": observation,
            })

        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(submit, ["Первая копия формы", "Вторая копия формы"]))
        assert sorted(response.status_code for response in responses) == [200, 409]
        winner = next(response.json() for response in responses if response.status_code == 200)
        journal = client.get("/api/journal").json()
        assert journal["entries"] == [winner]
        assert journal["tasks"][0]["entry_id"] == winner["id"]


@pytest.mark.parametrize("answer, expected", [('{"observation":"Есть отметка"}', 200), ('{"date":"вчера"}', 502)])
def test_journal_model_draft_requires_manual_save(world, answer, expected):
    attachment_id = "b" * 32
    inbox = Layout(world.settings.agent_data_dir).service_dir / "inbox" / attachment_id
    inbox.mkdir(parents=True)
    (inbox / "job.json").write_text(json.dumps({"name": "лист.txt", "source": "source.txt",
                                               "size": 25, "kind": "text"}), encoding="utf-8")
    (inbox / "result.json").write_text('{"status":"ready"}', encoding="utf-8")
    (inbox / "document.md").write_text("Есть отметка", encoding="utf-8")
    world.runtime.llm = SimpleNamespace(chat=AsyncMock(return_value=SimpleNamespace(content=answer)))
    response = world.client.post("/api/journal/draft", json={"profile": "worker", "attachment_id": attachment_id})
    assert response.status_code == expected
    if expected == 200:
        assert response.json()["observation"] == "Есть отметка"
        assert response.json()["date"] is None
    assert world.client.get("/api/journal").json()["entries"] == []
