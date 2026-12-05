"""Синхронизация рабочей папки с облаком в обе стороны.

Главная копия — локальная папка: агент, поиск и git работают с ней, облако —
способ донести заметки до Obsidian и обратно. Один проход:

1. Список файлов в облаке и здесь (без блокировки — это только чтение).
2. Для каждого файла — решение по трём состояниям: «было при прошлой сверке»
   (SyncState), «здесь», «в облаке» (`decide`, чистая функция — её легко проверить).
3. Скачивание и загрузка — без блокировки записи (сеть бывает медленной, агент
   ждать не должен). Замена файла здесь — под той же блокировкой, что у агента,
   и только если файл за время сверки не поменялся; поменялся — файл ждёт
   следующего прохода.

Что считается чем:
- поменяли только с одной стороны — изменение переносится на другую;
- удалили с одной стороны, а с другой не трогали — удаляется и там;
- удалили с одной, а с другой правили — правка важнее, файл возвращается;
- правили с обеих сторон по-разному — конфликт: здешняя версия остаётся под
  своим именем, облачная ложится рядом, `имя (конфликт облако ДАТА).md`, и обе
  уходят в облако. Ничего не теряется, а какую оставить, решает человек.

Пришедшее из облака коммитится в git («Из облака: путь») — значит, и правку
из Obsidian можно откатить. Вложения (папка «вложения») синхронизируются, но в
git не попадают, как и на этапе 4. Удалённое синхронизацией не стирается, а
перекладывается в `.agent/sync/trash` на trash_days дней.

Страховка: если за проход пришлось бы удалить больше max_delete_share файлов
(не та папка в настройках, облако отдало пустой список) — проход
останавливается и ждёт подтверждения из окна.

Группа: здесь «правили с двух сторон» — редкость (один человек, два устройства).
В отделе это обычное дело, и конфликтные копии множились бы; там нужна
серверная часть с блокировкой заметки или слиянием правок, а не файловое облако.
"""

from __future__ import annotations

import asyncio
import datetime
import fnmatch
import hashlib
import logging
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Literal

from agent_rag.agent.attachments import ATTACH_DIR
from agent_rag.settings import SyncSettings
from agent_rag.sync.remote import RemoteFile, WebDav, WebDavError, hidden
from agent_rag.sync.state import Synced, SyncState

log = logging.getLogger(__name__)

Action = Literal["upload", "download", "delete_local", "delete_remote", "merge", "forget"]


class MassDeleteError(WebDavError):
    """Проход удалил бы слишком много — нужен явный «да» из окна."""

    def __init__(self, local: int, remote: int):
        self.local, self.remote = local, remote
        where = []
        if local:
            where.append(f"здесь — {local}")
        if remote:
            where.append(f"в облаке — {remote}")
        super().__init__(
            f"синхронизация удалила бы много файлов ({', '.join(where)}); "
            "проверьте папку в настройках и подтвердите, если так и задумано"
        )


@dataclass(frozen=True)
class LocalFile:
    sha: str
    size: int
    mtime_ns: int


@dataclass
class SyncReport:
    uploaded: list[str] = field(default_factory=list)
    downloaded: list[str] = field(default_factory=list)
    deleted_local: list[str] = field(default_factory=list)
    deleted_remote: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)   # имена конфликтных копий
    skipped: list[str] = field(default_factory=list)     # поменялись во время прохода — в следующий раз
    errors: list[str] = field(default_factory=list)      # файл не записался здесь (имя, права)
    reset: bool = False                                   # сменили облако — память сверки начата заново

    @property
    def changed_local(self) -> bool:
        return bool(self.downloaded or self.deleted_local or self.conflicts)

    def summary(self) -> str:
        parts = [
            f"в облако {len(self.uploaded)}", f"из облака {len(self.downloaded)}",
            f"удалено здесь {len(self.deleted_local)}", f"удалено в облаке {len(self.deleted_remote)}",
        ]
        if self.conflicts:
            parts.append(f"конфликтов {len(self.conflicts)}")
        if self.skipped:
            parts.append(f"отложено {len(self.skipped)}")
        if self.errors:
            parts.append(f"ошибок {len(self.errors)}")
        return ", ".join(parts)


def decide(local: LocalFile | None, remote: RemoteFile | None, known: Synced | None) -> Action | None:
    """Что сделать с одним файлом. None — ничего."""
    if known is None:
        if local and remote:
            return "merge"            # есть с обеих сторон, а сверки ещё не было — сравнить содержимое
        return "upload" if local else "download" if remote else None
    local_changed = (local.sha if local else None) != known.local_sha
    remote_changed = (remote.signature if remote else None) != known.remote_sig
    if not local and not remote:
        return "forget"
    if not local_changed and not remote_changed:
        return None
    if local_changed and not remote_changed:
        return "upload" if local else "delete_remote"
    if remote_changed and not local_changed:
        return "download" if remote else "delete_local"
    # поменялось с обеих сторон
    if not local:
        return "download"             # здесь удалили, в облаке правили — правка важнее
    if not remote:
        return "upload"               # в облаке удалили, здесь правили
    return "merge"


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class SyncEngine:
    def __init__(self, workspace: Path, state: SyncState, remote: WebDav, cfg: SyncSettings, *,
                 write_lock: asyncio.Lock, git, indexer, index_extensions: list[str], trash_dir: Path,
                 now=datetime.datetime.now):
        self._ws = workspace
        self._state = state
        self._remote = remote
        self._cfg = cfg
        self._lock = write_lock
        self._git = git
        self._indexer = indexer
        self._index_ext = {e.lower() for e in index_extensions}
        self._trash = trash_dir
        self._now = now

    # --- что где лежит ---

    def _ignored(self, path: str) -> bool:
        name = PurePosixPath(path).name
        return hidden(path) or any(fnmatch.fnmatch(name, pat) for pat in self._cfg.ignore)

    def scan_local(self, known: dict[str, Synced]) -> dict[str, LocalFile]:
        """Файлы здесь. Идёт в отдельном потоке (чтение с диска), поэтому память сверки — параметром:
        SQLite нельзя трогать из чужого потока."""
        found: dict[str, LocalFile] = {}
        root = self._ws.resolve()
        for dirpath, dirs, files in os.walk(root):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for name in files:
                full = Path(dirpath) / name
                rel = full.relative_to(root).as_posix()
                if self._ignored(rel) or not full.resolve().is_relative_to(root):
                    continue
                st = full.stat()
                prev = known.get(rel)
                if prev and prev.size == st.st_size and prev.mtime_ns == st.st_mtime_ns:
                    sha = prev.local_sha   # не менялся с прошлой сверки — не читаем заново
                else:
                    sha = sha256(full.read_bytes())
                found[rel] = LocalFile(sha, st.st_size, st.st_mtime_ns)
        return found

    def _current(self, rel: str) -> str | None:
        full = self._ws / rel
        return sha256(full.read_bytes()) if full.is_file() else None

    def _synced(self, rel: str, remote_sig: str) -> Synced:
        full = self._ws / rel
        st = full.stat()
        return Synced(sha256(full.read_bytes()), remote_sig, st.st_size, st.st_mtime_ns)

    def _is_note(self, rel: str) -> bool:
        """Заметка — коммитится в git и попадает в поиск; вложения — нет (как на этапе 4)."""
        return PurePosixPath(rel).suffix.lower() in self._index_ext and not rel.startswith(ATTACH_DIR + "/")

    def _is_indexed(self, rel: str) -> bool:
        return PurePosixPath(rel).suffix.lower() in self._index_ext

    # --- проход ---

    async def run(self, target: str, *, allow_mass_delete: bool = False) -> SyncReport:
        report = SyncReport(reset=self._state.bind(target))
        self._purge_trash()
        remote = {p: f for p, f in (await self._remote.list()).items() if not self._ignored(p)}
        known = self._state.all()
        local = await asyncio.to_thread(self.scan_local, known)

        plan: list[tuple[str, Action]] = []
        for path in sorted(local.keys() | remote.keys() | known.keys()):
            action = decide(local.get(path), remote.get(path), known.get(path))
            if action:
                plan.append((path, action))

        deletes_local = sum(1 for _, a in plan if a == "delete_local")
        deletes_remote = sum(1 for _, a in plan if a == "delete_remote")
        limit = max(5, int(len(known) * self._cfg.max_delete_share))
        if not allow_mass_delete and (deletes_local > limit or deletes_remote > limit):
            raise MassDeleteError(deletes_local, deletes_remote)

        uploaded: list[tuple[str, int]] = []
        for path, action in plan:
            try:
                await self._apply(path, action, local.get(path), remote.get(path), report, uploaded)
            except OSError as error:   # имя, недопустимое в Windows, нет прав — остальные файлы идут дальше
                log.warning("синхронизация %s: %s", path, error)
                report.errors.append(f"{path}: {error.strerror or error}")
        await self._remember_uploads(uploaded)
        log.info("синхронизация: %s", report.summary())
        return report

    async def _apply(self, path: str, action: Action, local: LocalFile | None, remote: RemoteFile | None,
                     report: SyncReport, uploaded: list[tuple[str, int]]) -> None:
        if action == "forget":
            self._state.drop(path)
        elif action == "upload":
            await self._upload(path, uploaded)
            report.uploaded.append(path)
        elif action == "delete_remote":
            await self._remote.delete(path)
            self._state.drop(path)
            report.deleted_remote.append(path)
        elif action == "download":
            data = await self._remote.download(path)
            if await self._replace_local(path, data, local.sha if local else None, f"Из облака: {path}"):
                self._state.put(path, self._synced(path, remote.signature))
                report.downloaded.append(path)
            else:
                report.skipped.append(path)
        elif action == "delete_local":
            if await self._delete_local(path, local.sha):
                self._state.drop(path)
                report.deleted_local.append(path)
            else:
                report.skipped.append(path)
        elif action == "merge":
            await self._merge(path, local, remote, report, uploaded)

    async def _merge(self, path: str, local: LocalFile, remote: RemoteFile,
                     report: SyncReport, uploaded: list[tuple[str, int]]) -> None:
        data = await self._remote.download(path)
        if sha256(data) == local.sha:        # одинаковые — просто запомнить
            self._state.put(path, self._synced(path, remote.signature))
            return
        copy = self._conflict_name(path)
        # Облачная версия — рядом, новым файлом; здешняя остаётся под своим именем и уходит в облако.
        if not await self._replace_local(copy, data, None, f"Из облака (конфликт): {path} → {copy}"):
            report.skipped.append(path)
            return
        report.conflicts.append(copy)
        await self._upload(copy, uploaded)
        await self._upload(path, uploaded)
        report.uploaded += [copy, path]  # обе версии ушли в облако — в итоге их видно (живая проверка 29.09)
        log.warning("конфликт %s: облачная версия сохранена как %s", path, copy)

    async def _upload(self, path: str, uploaded: list[tuple[str, int]]) -> None:
        full = self._ws / path
        st = full.stat()
        data = full.read_bytes()
        await self._remote.upload(path, data)
        # Подпись облака узнаем после всех загрузок; пока запоминаем, что отправили.
        self._state.put(path, Synced(sha256(data), "", st.st_size, st.st_mtime_ns))
        uploaded.append((path, len(data)))

    async def _remember_uploads(self, uploaded: list[tuple[str, int]]) -> None:
        """Подпись файла в облаке после загрузки: без неё следующий проход счёл бы файл изменённым там.

        Немного файлов — спрашиваем каждый, много — один список папки.
        Размер не совпал — файл успели поменять в облаке после нас: подпись не
        запоминаем, и следующий проход скачает ту версию.
        """
        if not uploaded:
            return
        if len(uploaded) > 10:
            listing = await self._remote.list()
            found = {p: listing.get(p) for p, _ in uploaded}
        else:
            found = {p: await self._remote.stat(p) for p, _ in uploaded}
        known = self._state.all()
        for path, size in uploaded:
            entry, prev = found.get(path), known.get(path)
            if entry and prev and entry.size == size:
                self._state.put(path, Synced(prev.local_sha, entry.signature, prev.size, prev.mtime_ns))

    # --- изменения здесь: под блокировкой записи, как у агента ---

    async def _replace_local(self, path: str, data: bytes, expected_sha: str | None, message: str) -> bool:
        """Записать файл из облака, если здесь он всё ещё такой, каким был при списке. False — поменялся."""
        full = self._ws / path
        async with self._lock:
            if self._current(path) != expected_sha:
                return False
            if self._is_note(path) and await self._git.tracked(path) and await self._git.is_dirty(path):
                await self._git.commit(path, f"Правки вне агента: {path}\n\nЗакоммичено перед заменой версией из облака")
            full.parent.mkdir(parents=True, exist_ok=True)
            tmp = full.with_name(f".{full.name}.sync-tmp")   # скрытое имя: сверка и индекс его не видят
            tmp.write_bytes(data)
            tmp.replace(full)
            if self._is_note(path):
                await self._git.commit(path, message)
            await self._reindex(path)
        return True

    async def _delete_local(self, path: str, expected_sha: str) -> bool:
        full = self._ws / path
        async with self._lock:
            if self._current(path) != expected_sha:
                return False
            target = self._trash / self._now().strftime("%Y-%m-%d_%H-%M-%S") / path
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(full, target)
            self._remove_empty_parents(full.parent)
            if self._is_note(path) and await self._git.tracked(path):
                await self._git.commit(path, f"Из облака: удалено {path}")
            if self._is_indexed(path):
                try:
                    await self._indexer.remove_file(path)
                except Exception:
                    log.exception("не удалось убрать %s из индекса — уберёт фоновая сверка", path)
        return True

    async def _reindex(self, path: str) -> None:
        if not self._is_indexed(path):
            return
        try:
            await self._indexer.index_file(path)
        except Exception:
            # Нет связи с эндпоинтом эмбеддингов — файл уже записан, индекс догонит фоновая сверка.
            log.exception("не удалось проиндексировать %s — догонит фоновая сверка", path)

    def _remove_empty_parents(self, folder: Path) -> None:
        root = self._ws.resolve()
        while folder.resolve() != root and folder.is_dir() and not any(folder.iterdir()):
            folder.rmdir()
            folder = folder.parent

    def _conflict_name(self, path: str) -> str:
        p = PurePosixPath(path)
        stamp = self._now().strftime("%Y-%m-%d %H-%M")
        for n in range(1, 100):
            suffix = f" ({n})" if n > 1 else ""
            candidate = str(p.with_name(f"{p.stem} (конфликт облако {stamp}){suffix}{p.suffix}"))
            if not (self._ws / candidate).exists():
                return candidate
        raise OSError(f"не нашлось свободного имени для конфликтной копии {path}")

    def _purge_trash(self) -> None:
        if not self._trash.is_dir():
            return
        cutoff = (self._now() - datetime.timedelta(days=self._cfg.trash_days)).strftime("%Y-%m-%d_%H-%M-%S")
        for folder in self._trash.iterdir():
            if folder.is_dir() and folder.name < cutoff:
                shutil.rmtree(folder, ignore_errors=True)
