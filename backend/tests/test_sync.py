"""Синхронизация с облаком — на настоящем WebDAV-сервере (wsgidav) в этом же процессе.

«Облако» — папка на диске, которую раздаёт wsgidav с входом по логину и паролю;
«Obsidian» в тестах — прямая запись в эту папку. Здесь — настоящие git, индекс
(на подделках эмбеддингов из fakes.py) и блокировка записи, как у агента.

Mail.ru тестами не трогаем: у автора свой пароль, живую проверку делает он (README).
"""

import asyncio
import datetime
import json
import os
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from fakes import FakeEmbedder, MemoryStore

from agent_rag.desktop.journal import EntryInput, Journal, TaskInput
from agent_rag.rag.db import IndexDB
from agent_rag.rag.indexer import Indexer
from agent_rag.settings import IndexSettings, SyncSettings
from agent_rag.sync.engine import LocalFile, MassDeleteError, SyncEngine, decide
from agent_rag.sync.remote import RemoteFile, WebDav, WebDavAuthError, WebDavError
from agent_rag.sync.service import check_connection
from agent_rag.sync.state import Synced, SyncState
from agent_rag.tools.git import WorkspaceGit

wsgidav_app = pytest.importorskip("wsgidav.wsgidav_app")
cheroot_wsgi = pytest.importorskip("cheroot.wsgi")

USER, PASSWORD = "student@mail.ru", "app-password-123"
CFG = SyncSettings(
    enabled=True, base_url="http://127.0.0.1", folder="Заметки/AgentRAG", username=USER,
    interval_s=180, after_write_s=0.05, timeout_s=10,
    ignore=["_remotely-save-metadata*", "desktop.ini", "Thumbs.db", "~$*"],
    max_delete_share=0.5, trash_days=30,
)
NOW = datetime.datetime(2026, 9, 29, 14, 5)


@pytest.fixture(scope="module")
def dav_server(tmp_path_factory):
    """WebDAV-сервер на случайном порту; корень облака — временная папка."""
    root = tmp_path_factory.mktemp("cloud")
    app = wsgidav_app.WsgiDAVApp({
        "provider_mapping": {"/": str(root)},
        "simple_dc": {"user_mapping": {"*": {USER: {"password": PASSWORD}}}},
        "http_authenticator": {"accept_basic": True, "accept_digest": False, "default_to_digest": False},
        "verbose": 0,
        "logging": {"enable": False},
        "property_manager": True,
        "lock_storage": True,
    })
    server = cheroot_wsgi.Server(("127.0.0.1", 0), app)
    server.prepare()
    thread = threading.Thread(target=server.serve, daemon=True)
    thread.start()
    yield SimpleNamespace(root=root, url=f"http://127.0.0.1:{server.bind_addr[1]}")
    server.stop()


class Cloud:
    """Облако глазами Obsidian: файлы в папке синхронизации на сервере."""

    def __init__(self, folder: Path):
        self.folder = folder
        self._tick = time.time() + 10

    def write(self, rel: str, text: str) -> None:
        path = self.folder / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
        # ETag у wsgidav — из времени изменения с точностью до секунды: сдвигаем
        # время вперёд, иначе две правки в одну секунду с одним размером неразличимы.
        self._tick += 5
        os.utime(path, (self._tick, self._tick))

    def read(self, rel: str) -> str:
        return (self.folder / rel).read_text(encoding="utf-8")

    def exists(self, rel: str) -> bool:
        return (self.folder / rel).exists()

    def files(self) -> set[str]:
        return {p.relative_to(self.folder).as_posix() for p in self.folder.rglob("*") if p.is_file()}


@pytest.fixture
async def side(tmp_path, dav_server):
    """Здешняя сторона: workspace с git и индексом + движок синхронизации с облаком."""
    folder = f"Заметки/AgentRAG-{tmp_path.name}"  # у каждого теста своя папка в облаке
    cfg = CFG.model_copy(update={"base_url": dav_server.url, "folder": folder})
    ws = tmp_path / "ws"
    (ws / "люди").mkdir(parents=True)
    (ws / "люди" / "коля.md").write_text("## Коля\n\n- живёт в Серпухове\n", encoding="utf-8", newline="\n")
    git = WorkspaceGit(ws, tmp_path / "no-hooks", timeout_s=30)
    await git.ensure()
    await git.commit("люди/коля.md", "заметка")
    db = IndexDB(tmp_path / "index.sqlite")
    indexer = Indexer(ws, db, MemoryStore(), FakeEmbedder(),
                      IndexSettings(extensions=[".md", ".txt"], chunk_size=1000, chunk_overlap=150), "m")
    await indexer.reconcile()
    lock = asyncio.Lock()
    state = SyncState(tmp_path / "sync" / "state.sqlite")
    remote = WebDav(cfg.base_url, cfg.folder, USER, PASSWORD, timeout_s=10)
    engine = SyncEngine(ws, state, remote, cfg, write_lock=lock, git=git, indexer=indexer,
                        index_extensions=[".md", ".txt"], trash_dir=tmp_path / "sync" / "trash", now=lambda: NOW)
    target = f"{cfg.base_url}|{folder}|{USER}"

    async def sync(**kw):
        return await engine.run(target, **kw)

    yield SimpleNamespace(ws=ws, git=git, db=db, lock=lock, state=state, remote=remote, engine=engine,
                          cfg=cfg, sync=sync, target=target, trash=tmp_path / "sync" / "trash",
                          cloud=Cloud(dav_server.root / "Заметки" / f"AgentRAG-{tmp_path.name}"))
    await remote.close()
    state.close()
    db.close()


def read(side, rel):
    with open(side.ws / rel, encoding="utf-8", newline="") as f:  # как есть, без замены переносов
        return f.read()


def write(side, rel, text):
    path = side.ws / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def git_log(side) -> str:
    return subprocess.run(["git", "-C", str(side.ws), "log", "--format=%s"],
                          capture_output=True, text=True, encoding="utf-8").stdout


# --- решение по трём состояниям (чистая функция) ---

L1, L2 = LocalFile("sha1", 1, 1), LocalFile("sha2", 2, 2)
R1, R2 = RemoteFile("p", 1, "sig1"), RemoteFile("p", 2, "sig2")
K = Synced("sha1", "sig1", 1, 1)


@pytest.mark.parametrize(("local", "remote", "known", "action"), [
    (L1, None, None, "upload"),            # новый здесь
    (None, R1, None, "download"),          # новый в облаке
    (L1, R1, None, "merge"),               # есть с обеих сторон, сверки не было — сравнить
    (L1, R1, K, None),                     # ничего не менялось
    (L2, R1, K, "upload"),                 # правка здесь
    (L1, R2, K, "download"),               # правка в облаке
    (None, R1, K, "delete_remote"),        # удалили здесь
    (L1, None, K, "delete_local"),         # удалили в облаке
    (L2, R2, K, "merge"),                  # правки с обеих сторон
    (None, R2, K, "download"),             # здесь удалили, в облаке правили — правка важнее
    (L2, None, K, "upload"),               # в облаке удалили, здесь правили
    (None, None, K, "forget"),             # удалили с обеих сторон
])
def test_decide(local, remote, known, action):
    assert decide(local, remote, known) == action


# --- первый проход и повтор ---


async def test_first_sync_uploads_everything_and_second_does_nothing(side):
    write(side, "работа/проект «Альфа».md", "# Альфа\n")
    (side.ws / "вложения" / "2026-09").mkdir(parents=True)
    (side.ws / "вложения" / "2026-09" / "чек.jpg").write_bytes(b"\xff\xd8 jpeg")

    report = await side.sync()

    assert sorted(report.uploaded) == ["вложения/2026-09/чек.jpg", "люди/коля.md", "работа/проект «Альфа».md"]
    assert side.cloud.read("работа/проект «Альфа».md") == "# Альфа\n"          # кириллица, пробелы, кавычки
    assert (side.cloud.folder / "вложения/2026-09/чек.jpg").read_bytes() == b"\xff\xd8 jpeg"
    again = await side.sync()
    assert again.summary() == "в облако 0, из облака 0, удалено здесь 0, удалено в облаке 0"


async def test_journal_syncs_record_and_source_but_tasks_stay_local(side):
    journal = Journal(side.ws, side.ws.parent / ".agent")
    task = journal.add_task(TaskInput(profile="manager", title="Осмотр упаковки", reference="DEMO-042"))
    source = side.ws.parent / "original.png"
    source.write_bytes(b"source bytes")
    entry = journal.save(EntryInput(
        profile="worker", task_id=task.id, title=task.title, reference=task.reference,
        date=NOW.date(), observation="Не читается маркировка",
    ), ("лист проверки.png", source))

    await side.sync()

    rel = journal.record_path(entry.id).relative_to(side.ws)
    assert (side.cloud.folder / rel).is_file()
    assert (side.cloud.folder / rel.parent / entry.source.filename).read_bytes() == source.read_bytes()
    assert not any(p.endswith(".json") for p in side.cloud.files())
    cloud_copy = Journal(side.cloud.folder, side.ws.parent / "other")
    assert cloud_copy.entries() == ([entry], 0)
    assert cloud_copy.tasks() == ([], 0)


async def test_hidden_and_service_files_stay_where_they_are(side):
    write(side, ".obsidian/workspace.json", "{}")
    side.cloud.write(".trash/старое.md", "x")
    side.cloud.write("_remotely-save-metadata-on-remote.json", "{}")
    side.cloud.write("Thumbs.db", "x")

    report = await side.sync()

    assert report.uploaded == ["люди/коля.md"] and report.downloaded == []
    assert not side.cloud.exists(".obsidian/workspace.json")
    assert not (side.ws / ".trash").exists() and not (side.ws / "Thumbs.db").exists()


# --- из облака сюда ---


async def test_note_from_cloud_is_committed_and_searchable(side):
    await side.sync()
    side.cloud.write("идеи/отпуск.md", "# Отпуск\n\nПоехать в Карелию в июле.\n")

    report = await side.sync()

    assert report.downloaded == ["идеи/отпуск.md"]
    assert "Карелию" in read(side, "идеи/отпуск.md")
    assert "Из облака: идеи/отпуск.md" in git_log(side)
    assert "идеи/отпуск.md" in side.db.file_hashes()


async def test_edit_in_cloud_replaces_local_and_can_be_reverted_by_git(side):
    await side.sync()
    side.cloud.write("люди/коля.md", "## Коля\n\n- живёт в Подольске\n")

    await side.sync()

    assert "Подольске" in read(side, "люди/коля.md")
    assert git_log(side).splitlines()[0] == "Из облака: люди/коля.md"


async def test_attachment_from_cloud_is_not_committed(side):
    await side.sync()
    (side.cloud.folder / "вложения").mkdir()
    (side.cloud.folder / "вложения" / "фото.png").write_bytes(b"\x89PNG")

    await side.sync()

    assert (side.ws / "вложения" / "фото.png").read_bytes() == b"\x89PNG"
    assert "вложения" not in git_log(side)


async def test_delete_in_cloud_moves_local_file_to_trash(side):
    write(side, "мусор.md", "старое\n")
    await side.git.commit("мусор.md", "мусор")
    await side.sync()
    (side.cloud.folder / "мусор.md").unlink()

    report = await side.sync()

    assert report.deleted_local == ["мусор.md"] and not (side.ws / "мусор.md").exists()
    assert (side.trash / "2026-09-29_14-05-00" / "мусор.md").read_text(encoding="utf-8") == "старое\n"
    assert "Из облака: удалено мусор.md" in git_log(side)
    assert "мусор.md" not in side.db.file_hashes()


async def test_empty_folder_left_after_cloud_delete_is_removed(side):
    write(side, "проекты/один.md", "x\n")
    await side.sync()
    (side.cloud.folder / "проекты" / "один.md").unlink()

    await side.sync()

    assert not (side.ws / "проекты").exists()  # иначе агент видел бы пустую категорию


# --- отсюда в облако ---


async def test_local_edit_and_delete_go_to_cloud(side):
    write(side, "мусор.md", "x\n")
    await side.sync()
    write(side, "люди/коля.md", "## Коля\n\n- живёт в Туле\n")
    (side.ws / "мусор.md").unlink()

    report = await side.sync()

    assert report.uploaded == ["люди/коля.md"] and report.deleted_remote == ["мусор.md"]
    assert "Туле" in side.cloud.read("люди/коля.md") and not side.cloud.exists("мусор.md")


# --- правки с двух сторон ---


async def test_conflict_keeps_both_versions_everywhere(side):
    await side.sync()
    write(side, "люди/коля.md", "## Коля\n\n- здесь: Тула\n")
    side.cloud.write("люди/коля.md", "## Коля\n\n- в облаке: Кашира\n")

    report = await side.sync()

    copy = "люди/коля (конфликт облако 2026-09-29 14-05).md"
    assert report.conflicts == [copy] and report.uploaded == [copy, "люди/коля.md"]
    assert "Тула" in read(side, "люди/коля.md") and "Кашира" in read(side, copy)
    assert "Тула" in side.cloud.read("люди/коля.md") and "Кашира" in side.cloud.read(copy)
    assert (await side.sync()).summary().startswith("в облако 0, из облака 0")


async def test_first_sync_with_equal_files_is_not_a_conflict(side):
    side.cloud.write("люди/коля.md", read(side, "люди/коля.md"))
    side.cloud.write("люди/петя.md", "## Петя\n")

    report = await side.sync()

    assert report.conflicts == [] and report.downloaded == ["люди/петя.md"]


async def test_local_delete_loses_to_cloud_edit(side):
    await side.sync()
    (side.ws / "люди" / "коля.md").unlink()
    side.cloud.write("люди/коля.md", "## Коля\n\n- правка из Obsidian\n")

    report = await side.sync()

    assert report.downloaded == ["люди/коля.md"] and "Obsidian" in read(side, "люди/коля.md")


async def test_file_changed_during_sync_waits_for_next_pass(side):
    """Агент записал файл, пока синхронизация качала облачную версию, — его правка не затирается."""
    await side.sync()
    side.cloud.write("люди/коля.md", "## Коля\n\n- из облака\n")
    download = side.remote.download

    async def download_while_agent_writes(path):
        data = await download(path)
        write(side, "люди/коля.md", "## Коля\n\n- агент записал только что\n")
        return data

    side.remote.download = download_while_agent_writes
    report = await side.sync()
    assert report.skipped == ["люди/коля.md"] and "агент" in read(side, "люди/коля.md")

    side.remote.download = download
    report = await side.sync()             # теперь поменялось с обеих сторон — конфликт, обе версии целы
    assert len(report.conflicts) == 1 and "агент" in read(side, "люди/коля.md")


async def test_sync_waits_for_agent_write_lock(side):
    await side.sync()
    side.cloud.write("люди/коля.md", "## Коля\n\n- из облака\n")
    async with side.lock:  # агент пишет
        task = asyncio.create_task(side.sync())
        await asyncio.sleep(0.5)
        assert not task.done() and "Серпухове" in read(side, "люди/коля.md")
    await task
    assert "из облака" in read(side, "люди/коля.md")


# --- страховки ---


async def test_mass_delete_needs_confirmation(side):
    for i in range(12):
        write(side, f"много/{i}.md", f"{i}\n")
    await side.sync()
    for path in (side.cloud.folder / "много").iterdir():
        path.unlink()

    with pytest.raises(MassDeleteError) as error:
        await side.sync()
    assert error.value.local == 12 and (side.ws / "много" / "0.md").exists()

    report = await side.sync(allow_mass_delete=True)
    assert len(report.deleted_local) == 12


async def test_other_cloud_folder_starts_over_without_deleting(side):
    await side.sync()
    other = SyncEngine(side.ws, side.state, WebDav(side.cfg.base_url, side.cfg.folder + "-другая", USER, PASSWORD),
                       side.cfg, write_lock=side.lock, git=side.git, indexer=side.engine._indexer,
                       index_extensions=[".md"], trash_dir=side.trash)
    report = await other.run(side.target + "-другая")
    assert report.reset and report.uploaded == ["люди/коля.md"] and not report.deleted_local
    await other._remote.close()


async def test_wrong_password_is_a_clear_error(side, dav_server):
    remote = WebDav(dav_server.url, "Заметки", USER, "не тот")
    with pytest.raises(WebDavAuthError, match="логин или пароль"):
        await remote.list()
    await remote.close()


async def test_no_server_is_a_clear_error():
    remote = WebDav("http://127.0.0.1:9", "Заметки", USER, PASSWORD, timeout_s=1,
                    transport=httpx.AsyncHTTPTransport(retries=0))
    with pytest.raises(WebDavError, match="нет связи с облаком|не ответило вовремя"):
        await remote.list()
    await remote.close()


def test_cloud_root_is_refused():
    with pytest.raises(WebDavError, match="не задана папка"):
        WebDav("http://127.0.0.1", "/", USER, PASSWORD)


async def test_check_connection(side, dav_server):
    before = await check_connection(dav_server.url, side.cfg.folder, USER, PASSWORD)
    assert before["ok"] and not before["folder_exists"]
    await side.sync()   # создаёт папку со всеми родителями
    after = await check_connection(dav_server.url, side.cfg.folder, USER, PASSWORD)
    assert after["folder_exists"]


def test_folders_without_trailing_slash_like_mail_ru():
    """Mail.ru называет папки без «/» в конце — в том числе саму папку синхронизации (живая проверка 29.09)."""
    def entry(href, folder, size=0):
        kind = "<d:collection/>" if folder else ""
        return (f"<d:response><d:href>{href}</d:href><d:propstat><d:prop><d:resourcetype>{kind}</d:resourcetype>"
                f"<d:getcontentlength>{size}</d:getcontentlength><d:getlastmodified>Tue, 29 Sep 2026 10:00:00 GMT"
                f"</d:getlastmodified></d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>")

    listings = {
        "/AgentRAG_test/": [entry("/AgentRAG_test", True), entry("/AgentRAG_test/%D0%BB%D1%8E%D0%B4%D0%B8", True),
                            entry("/AgentRAG_test/a.md", False, 3)],
        "/AgentRAG_test/%D0%BB%D1%8E%D0%B4%D0%B8/": [entry("/AgentRAG_test/%D0%BB%D1%8E%D0%B4%D0%B8", True),
                                                     entry("/AgentRAG_test/%D0%BB%D1%8E%D0%B4%D0%B8/b.md", False, 5)],
    }

    def handler(request):
        items = listings.get(request.url.raw_path.decode())
        if items is None:
            return httpx.Response(404)
        return httpx.Response(207, content=('<d:multistatus xmlns:d="DAV:">' + "".join(items) + "</d:multistatus>").encode())

    async def run():
        remote = WebDav("https://webdav.example", "AgentRAG_test", USER, PASSWORD, transport=httpx.MockTransport(handler))
        try:
            return await remote.list()
        finally:
            await remote.close()

    assert sorted(asyncio.run(run())) == ["a.md", "люди/b.md"]


def test_propfind_of_other_servers_is_understood():
    """Ответ в духе Mail.ru/Nextcloud: слабый ETag, адреса с доменом, закодированная кириллица."""
    body = """<?xml version="1.0"?><d:multistatus xmlns:d="DAV:">
    <d:response><d:href>https://webdav.example/%D0%97%D0%B0%D0%BC%D0%B5%D1%82%D0%BA%D0%B8/</d:href>
      <d:propstat><d:prop><d:resourcetype><d:collection/></d:resourcetype></d:prop>
      <d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>
    <d:response><d:href>/%D0%97%D0%B0%D0%BC%D0%B5%D1%82%D0%BA%D0%B8/%D0%BA%D0%BE%D0%BB%D1%8F.md</d:href>
      <d:propstat><d:prop><d:resourcetype/><d:getcontentlength>12</d:getcontentlength>
      <d:getetag>W/"abc"</d:getetag></d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat>
      <d:propstat><d:prop><d:getlastmodified/></d:prop><d:status>HTTP/1.1 404 Not Found</d:status></d:propstat>
    </d:response>
    <d:response><d:href>/%D0%97%D0%B0%D0%BC%D0%B5%D1%82%D0%BA%D0%B8/%D0%B1%D0%B5%D0%B7-etag.md</d:href>
      <d:propstat><d:prop><d:resourcetype/><d:getcontentlength>5</d:getcontentlength>
      <d:getlastmodified>Tue, 29 Sep 2026 10:00:00 GMT</d:getlastmodified></d:prop>
      <d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>
    </d:multistatus>""".encode()
    transport = httpx.MockTransport(lambda request: httpx.Response(207, content=body))

    async def run():
        remote = WebDav("https://webdav.example", "Заметки", USER, PASSWORD, transport=transport)
        try:
            return await remote.list()
        finally:
            await remote.close()

    files = asyncio.run(run())
    assert files["коля.md"] == RemoteFile("коля.md", 12, "abc")
    assert files["без-etag.md"].signature == "5:Tue, 29 Sep 2026 10:00:00 GMT"


# --- служба и API для окна ---


def test_sync_settings_roundtrip_and_validation(tmp_path):
    from test_server import AUTH, ORIGIN, TOKEN, make_settings

    from agent_rag.desktop.server import create_app
    from agent_rag.settings import Settings

    app = create_app(make_settings(tmp_path, key=None), TOKEN, [ORIGIN], lambda: None, maintenance=False)
    with TestClient(app, base_url="http://127.0.0.1", headers=AUTH) as client:
        status = client.get("/api/sync").json()
        assert status["configured"] is False and status["password_saved"] is False
        assert status["settings"]["base_url"] == "https://webdav.cloud.mail.ru"
        assert client.post("/api/sync/run", json={}).status_code == 409

        body = {"enabled": True, "base_url": "https://webdav.cloud.mail.ru", "folder": "/Заметки/AgentRAG/",
                "username": " student@mail.ru ", "interval_s": 300}
        assert client.post("/api/settings/sync", json=body).json() == {"saved": True, "restart_needed": True}
        for patch, message in [({"folder": "/"}, "папку"), ({"folder": ".obsidian"}, "точки"),
                               ({"username": ""}, "логин"), ({"base_url": "ftp://x"}, "https://"),
                               ({"interval_s": 5}, "интервал")]:
            r = client.post("/api/settings/sync", json={**body, **patch})
            assert r.status_code == 422 and message in r.json()["detail"], patch

    data_dir = tmp_path / "AgentRAG-data"
    saved = json.loads((data_dir / "settings.json").read_text(encoding="utf-8"))["sync"]
    assert saved["folder"] == "Заметки/AgentRAG" and saved["username"] == "student@mail.ru"
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("AGENT_DATA_DIR", str(data_dir))
        mp.setenv("WEBDAV_PASSWORD", "секрет")
        reread = Settings(_env_file=None)
    assert reread.sync.enabled and reread.sync.interval_s == 300 and reread.sync.after_write_s == 5
    assert "секрет" in reread.secret_values()  # пароль вырезается из логов, как ключ модели


def test_check_endpoint_uses_typed_or_saved_password(tmp_path, dav_server):
    from test_server import AUTH, ORIGIN, TOKEN, make_settings

    from agent_rag.desktop.server import create_app

    settings = make_settings(tmp_path, key=None).model_copy(update={"webdav_password": SecretStr(PASSWORD)})
    app = create_app(settings, TOKEN, [ORIGIN], lambda: None, maintenance=False)
    body = {"base_url": dav_server.url, "folder": "Заметки", "username": USER}
    with TestClient(app, base_url="http://127.0.0.1", headers=AUTH) as client:
        ok = client.post("/api/sync/check", json=body).json()          # пароль не ввели — сохранённый
        bad = client.post("/api/sync/check", json={**body, "password": "не тот"}).json()
        root = client.post("/api/sync/check", json={**body, "folder": ""}).json()
    assert ok["ok"] is True
    assert bad == {"ok": False, "message": "облако не приняло логин или пароль (нужен пароль для внешнего приложения)"}
    assert root["ok"] is False and "папку" in root["message"]


class NoIndex:
    """TestClient крутит приложение в своём потоке, а SQLite индекса из side привязан к потоку теста."""

    async def index_file(self, path):
        return 0

    async def remove_file(self, path):
        pass


@pytest.fixture
def configured_app(side, tmp_path):
    """Приложение с включённой синхронизацией; агент — подделка, остальное (git, индекс) — из side."""
    from test_server import AUTH, ORIGIN, TOKEN, FakeAgent

    from agent_rag.agent.sessions import SessionStore
    from agent_rag.desktop.server import create_app
    from agent_rag.settings import Settings

    data_dir = tmp_path / "AgentRAG-data"
    settings = Settings(_env_file=None, agent_data_dir=data_dir, llm_api_key="k",
                        webdav_password=PASSWORD, sync=side.cfg.model_dump())
    agent = FakeAgent()
    runtime = SimpleNamespace(sessions=SessionStore(data_dir / ".agent" / "chat"), agent=agent,
                              write_lock=side.lock, git=side.git,
                              engine=SimpleNamespace(indexer=NoIndex()))
    runtime.close = lambda: asyncio.sleep(0)

    async def open_runtime(s, layout):
        return runtime

    app = create_app(settings, TOKEN, [ORIGIN], lambda: None, open_runtime=open_runtime, maintenance=False)
    return SimpleNamespace(app=app, auth=AUTH)


def test_run_endpoint_syncs_and_reports(configured_app, side):
    ws = side.ws
    with TestClient(configured_app.app, base_url="http://127.0.0.1", headers=configured_app.auth) as client:
        configured_app.app.state.agent.sync._engine._ws = ws  # рабочая папка — подготовленная в side
        (ws / "заметка.md").write_text("привет\n", encoding="utf-8", newline="\n")
        side.cloud.write("из облака.md", "из Obsidian\n")
        r = client.post("/api/sync/run", json={})
        status = client.get("/api/sync").json()
    assert r.status_code == 200, r.text
    assert r.json()["uploaded"] == ["заметка.md", "люди/коля.md"] and r.json()["downloaded"] == ["из облака.md"]
    assert (ws / "из облака.md").read_text(encoding="utf-8") == "из Obsidian\n"
    assert side.cloud.read("заметка.md") == "привет\n"
    assert status["configured"] and status["ok"] and status["summary"].startswith("в облако 2, из облака 1")


async def test_service_syncs_at_start_and_soon_after_agent_write(side, tmp_path):
    from agent_rag.layout import Layout
    from agent_rag.settings import Settings
    from agent_rag.sync.service import SyncService

    settings = Settings(_env_file=None, agent_data_dir=tmp_path / "data", llm_api_key="k",
                        webdav_password=PASSWORD, sync=side.cfg.model_dump())
    layout = Layout(tmp_path / "data")
    layout.ensure()
    runtime = SimpleNamespace(write_lock=side.lock, git=side.git, engine=SimpleNamespace(indexer=side.engine._indexer))
    service = SyncService(runtime, settings, layout)
    service._engine._ws = side.ws  # рабочая папка — подготовленная в side
    service.start()
    try:
        await wait_for(lambda: side.cloud.exists("люди/коля.md"))     # проход при запуске
        write(side, "новое.md", "агент записал\n")
        service.poke()
        await wait_for(lambda: side.cloud.exists("новое.md"))         # через after_write_s, не через interval_s
        assert service.status()["ok"] is True
    finally:
        await service.close()


async def wait_for(condition, timeout=10):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "не дождались"
        await asyncio.sleep(0.05)
