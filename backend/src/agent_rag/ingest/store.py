"""Входящие вложения: .agent/inbox/<id>/ — пока файл не попал в заметки.

    job.json       имя у пользователя, тип (по содержимому), размер, время
    source.<ext>   сам файл — расширение по настоящему типу, а не по имени
    document.md    текст после разбора (пишет воркер)
    result.json    готово / ошибка, чем разобран, страницы, время (пишет воркер)

Разбор — отдельным процессом (worker.py), по одному за раз: docling тяжёлый,
а два разбора параллельно только делили бы процессор. Входящие, так и не
попавшие в заметки, удаляются через `inbox_retention_days`.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import re
import shutil
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from agent_rag.agent.attachments import TurnAttachment
from agent_rag.ingest import EXTENSIONS
from agent_rag.ingest.detect import UnsupportedFile, detect_kind
from agent_rag.settings import IngestSettings

log = logging.getLogger(__name__)

_ID = re.compile(r"[0-9a-f]{32}")
CONVERT_TIMEOUT_S = 20 * 60


class AttachmentError(ValueError):
    """Вложение не принять / не использовать — текст для пользователя."""


@dataclass
class AttachmentInfo:
    id: str
    name: str
    kind: str
    size: int
    status: str                  # processing | ready | error
    error: str | None = None
    method: str | None = None
    pages: int = 0
    chars: int = 0
    seconds: float = 0.0
    warnings: list[str] = field(default_factory=list)


class AttachmentStore:
    def __init__(self, inbox: Path, cfg: IngestSettings, python: str = sys.executable):
        self._inbox = inbox
        self._cfg = cfg
        self._python = python
        self._sem = asyncio.Semaphore(1)
        self._tasks: dict[str, asyncio.Task] = {}

    # --- приём ---

    async def add(self, name: str, data: bytes) -> AttachmentInfo:
        name = (name or "").strip() or "файл"
        if not data:
            raise AttachmentError("файл пустой")
        limit = self._cfg.max_file_mb * 1024 * 1024
        if len(data) > limit:
            raise AttachmentError(f"файл больше {self._cfg.max_file_mb:g} МБ")
        att_id = uuid.uuid4().hex
        folder = self._inbox / att_id
        folder.mkdir(parents=True)
        upload = folder / "upload.bin"
        upload.write_bytes(data)
        try:
            kind = detect_kind(upload, name)
        except UnsupportedFile as error:
            shutil.rmtree(folder, ignore_errors=True)
            raise AttachmentError(str(error)) from None
        source = "source" + (EXTENSIONS.get(kind) or _image_suffix(name))
        upload.rename(folder / source)
        job = {"name": name, "kind": kind, "source": source, "size": len(data),
               "created": datetime.datetime.now().isoformat(timespec="seconds")}
        (folder / "job.json").write_text(json.dumps(job, ensure_ascii=False), encoding="utf-8")
        log.info("вложение %s: «%s», %s, %d байт", att_id, name, kind, len(data))
        self._start(att_id)
        return self.info(att_id)

    # --- состояние ---

    def info(self, att_id: str) -> AttachmentInfo:
        folder = self._folder(att_id)
        job = json.loads((folder / "job.json").read_text(encoding="utf-8"))
        base = {"id": att_id, "name": job["name"], "kind": job["kind"], "size": job["size"]}
        result_file = folder / "result.json"
        if result_file.is_file():
            r = json.loads(result_file.read_text(encoding="utf-8"))
            return AttachmentInfo(**base, status=r["status"], error=r.get("error"), method=r.get("method"),
                                  pages=r.get("pages", 0), chars=r.get("chars", 0),
                                  seconds=r.get("seconds", 0.0), warnings=r.get("warnings", []))
        if att_id not in self._tasks:
            # бэкенд перезапустился посреди разбора — разбираем заново
            self._start(att_id)
        return AttachmentInfo(**base, status="processing")

    def for_turn(self, ids: list[str]) -> list[TurnAttachment]:
        """Вложения для хода агента: все должны быть разобраны."""
        result = []
        for att_id in ids:
            info = self.info(att_id)
            if info.status == "processing":
                raise AttachmentError(f"«{info.name}» ещё разбирается — подождите")
            if info.status == "error":
                raise AttachmentError(f"«{info.name}» не разобран: {info.error}")
            folder = self._folder(att_id)
            job = json.loads((folder / "job.json").read_text(encoding="utf-8"))
            result.append(TurnAttachment(
                id=att_id, name=info.name, kind=info.kind, method=info.method or "",
                source=folder / job["source"],
                markdown=(folder / "document.md").read_text(encoding="utf-8"), pages=info.pages,
            ))
        return result

    def text(self, att_id: str) -> str:
        path = self._folder(att_id) / "document.md"
        return path.read_text(encoding="utf-8") if path.is_file() else ""

    def original(self, att_id: str) -> tuple[str, Path]:
        """Оригинал можно сохранить в журнал даже при ошибке распознавания."""
        folder = self._folder(att_id)
        job = json.loads((folder / "job.json").read_text(encoding="utf-8"))
        return job["name"], folder / job["source"]

    # --- разбор ---

    def _start(self, att_id: str) -> None:
        self._tasks[att_id] = asyncio.create_task(self._convert(att_id))

    async def _convert(self, att_id: str) -> None:
        folder = self._folder(att_id)
        async with self._sem:
            started = time.perf_counter()
            proc = await asyncio.create_subprocess_exec(
                self._python, "-m", "agent_rag.ingest.worker", str(folder),
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
            )
            try:
                _, err = await asyncio.wait_for(proc.communicate(), CONVERT_TIMEOUT_S)
            except TimeoutError:
                proc.kill()
                await proc.wait()
                self._write_error(folder, f"разбор не уложился в {CONVERT_TIMEOUT_S // 60} минут")
                return
            except asyncio.CancelledError:
                proc.kill()  # бэкенд останавливается — воркер не оставляем сиротой
                raise
            for line in err.decode("utf-8", "replace").splitlines():
                if line.strip():
                    log.info("воркер %s: %s", att_id, line)
            if not (folder / "result.json").is_file():
                self._write_error(folder, f"разбор упал (код {proc.returncode}), подробности в app.log")
            log.info("вложение %s разобрано за %.1f с: %s", att_id, time.perf_counter() - started,
                     json.loads((folder / "result.json").read_text(encoding="utf-8")).get("status"))

    @staticmethod
    def _write_error(folder: Path, message: str) -> None:
        (folder / "result.json").write_text(json.dumps({"status": "error", "error": message}, ensure_ascii=False),
                                            encoding="utf-8")

    # --- обслуживание ---

    def purge(self, older_than_days: float | None = None) -> int:
        """Удалить входящие старше срока (вложения, так и не попавшие в заметки)."""
        days = self._cfg.inbox_retention_days if older_than_days is None else older_than_days
        cutoff = time.time() - days * 86400
        removed = 0
        for folder in self._inbox.iterdir() if self._inbox.is_dir() else []:
            if folder.is_dir() and folder.stat().st_mtime < cutoff and folder.name not in self._tasks:
                shutil.rmtree(folder, ignore_errors=True)
                removed += 1
        return removed

    async def close(self) -> None:
        for task in self._tasks.values():
            task.cancel()
        for task in self._tasks.values():
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    def _folder(self, att_id: str) -> Path:
        # id — часть пути: только наш формат (защита от ../ в адресе запроса)
        if not _ID.fullmatch(att_id) or not (self._inbox / att_id / "job.json").is_file():
            raise AttachmentError("нет такого вложения")
        return self._inbox / att_id


def _image_suffix(name: str) -> str:
    suffix = Path(name).suffix.lower()
    return suffix if re.fullmatch(r"\.[a-z0-9]{2,5}", suffix) else ".img"
