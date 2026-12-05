"""Когда синхронизироваться: при запуске, раз в interval_s, после правки агента, по кнопке.

Один проход за раз (блокировка): кнопка, таймер и правка агента не запускают
три прохода параллельно. Правка агента будит службу не сразу, а через
after_write_s: ход агента может записать несколько файлов, и они уйдут одним
проходом.

Ошибка прохода (нет сети, неверный пароль) не останавливает службу: она
запоминается и видна в окне, следующий проход — по расписанию. Приложение
работает и без облака: главная копия заметок — здесь.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import logging
from dataclasses import dataclass

from agent_rag.layout import Layout
from agent_rag.settings import Settings
from agent_rag.sync.engine import MassDeleteError, SyncEngine, SyncReport
from agent_rag.sync.remote import WebDav, WebDavError
from agent_rag.sync.state import SyncState

log = logging.getLogger(__name__)


@dataclass
class _Last:
    at: str | None = None
    ok: bool | None = None
    summary: str = ""
    error: str = ""
    conflicts: list[str] | None = None
    mass_delete: dict | None = None   # {"local": N, "remote": M} — ждёт подтверждения


class SyncService:
    def __init__(self, runtime, settings: Settings, layout: Layout, *, transport=None):
        self._runtime = runtime
        self._cfg = settings.sync
        password = settings.webdav_password.get_secret_value() if settings.webdav_password else ""
        self.configured = bool(self._cfg.enabled and self._cfg.username and self._cfg.folder.strip("/") and password)
        self._target = f"{self._cfg.base_url.rstrip('/')}|{self._cfg.folder.strip('/')}|{self._cfg.username}"
        self._lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._last = _Last()
        self._last_ok_at: str | None = None
        self._remote = self._state = self._engine = None
        if not self.configured:
            return
        self._remote = WebDav(self._cfg.base_url, self._cfg.folder, self._cfg.username, password,
                              timeout_s=self._cfg.timeout_s, transport=transport)
        self._state = SyncState(layout.sync_dir / "state.sqlite")
        self._engine = SyncEngine(
            layout.workspace, self._state, self._remote, self._cfg,
            write_lock=runtime.write_lock, git=runtime.git, indexer=runtime.engine.indexer,
            index_extensions=settings.index.extensions, trash_dir=layout.sync_dir / "trash",
        )

    # --- для окна ---

    def status(self) -> dict:
        return {
            "configured": self.configured,
            "enabled": self._cfg.enabled,
            "folder": self._cfg.folder,
            "running": self._lock.locked(),
            "last_at": self._last.at,
            "last_ok_at": self._last_ok_at,
            "ok": self._last.ok,
            "summary": self._last.summary,
            "error": self._last.error,
            "conflicts": self._last.conflicts or [],
            "mass_delete": self._last.mass_delete,
        }

    async def run(self, *, allow_mass_delete: bool = False) -> SyncReport:
        """Один проход. Ошибки облака — WebDavError с текстом для пользователя."""
        if not self.configured:
            raise WebDavError("синхронизация не настроена")
        async with self._lock:
            now = datetime.datetime.now().isoformat(timespec="seconds")
            try:
                report = await self._engine.run(self._target, allow_mass_delete=allow_mass_delete)
            except MassDeleteError as error:
                self._last = _Last(at=now, ok=False, error=str(error),
                                   mass_delete={"local": error.local, "remote": error.remote})
                raise
            except WebDavError as error:
                self._last = _Last(at=now, ok=False, error=str(error))
                raise
            except Exception as error:
                log.exception("синхронизация упала")
                self._last = _Last(at=now, ok=False, error=f"внутренняя ошибка: {type(error).__name__}")
                raise WebDavError(self._last.error) from error
            self._last = _Last(at=now, ok=not report.errors, summary=report.summary(),
                               error="; ".join(report.errors[:3]), conflicts=report.conflicts)
            self._last_ok_at = now
            return report

    def poke(self) -> None:
        """Агент что-то записал — отправить в облако вскоре."""
        if self.configured:
            self._wake.set()

    # --- фон ---

    def start(self) -> None:
        if self.configured and self._task is None:
            self._task = asyncio.create_task(self._loop())

    async def _loop(self) -> None:
        while True:
            with contextlib.suppress(WebDavError):  # ошибка уже в статусе и в логе
                await self.run()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self._cfg.interval_s)
                await asyncio.sleep(self._cfg.after_write_s)  # записи одного хода — одним проходом
            except TimeoutError:
                pass
            self._wake.clear()

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        # Проход, начатый кнопкой, досчитывается: отмена посреди записи файла хуже, чем
        # ожидание. Но не дольше 15 с — выход приложения не должен висеть на медленном облаке.
        try:
            await asyncio.wait_for(self._lock.acquire(), timeout=15)
        except TimeoutError:
            log.warning("синхронизация не закончилась за 15 с — выхожу, не дождавшись")
        if self._remote:
            await self._remote.close()
        if self._state:
            self._state.close()


async def check_connection(base_url: str, folder: str, username: str, password: str, *, transport=None) -> dict:
    """«Проверить подключение» в окне: пускает ли облако и есть ли папка."""
    remote = WebDav(base_url, folder, username, password, timeout_s=30, transport=transport)
    try:
        exists = await remote.exists()
    finally:
        await remote.close()
    return {
        "ok": True,
        "folder_exists": exists,
        "message": "подключение есть, папка найдена" if exists
        else "подключение есть; папки ещё нет — создам при первой синхронизации",
    }
