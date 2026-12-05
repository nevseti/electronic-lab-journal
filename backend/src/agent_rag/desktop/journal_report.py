"""Передача снимка журнала локальному модулю отчётов."""

import asyncio
import base64
import datetime as dt
import logging
import os
import re
import subprocess
from pathlib import Path
from xml.etree import ElementTree as xml

from fastapi import HTTPException
from pydantic import BaseModel, Field, model_validator

log = logging.getLogger(__name__)
INVALID_XML = re.compile(r"[^\u0009\u000a\u000d\u0020-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


class ReportPeriod(BaseModel):
    from_date: dt.date | None = None
    to_date: dt.date | None = None
    time_zone: str = Field(default="UTC", pattern=r"^[A-Za-z0-9._+:/-]{1,100}$")

    @model_validator(mode="after")
    def validate_order(self):
        if self.from_date and self.to_date and self.from_date > self.to_date:
            raise ValueError("начало периода должно быть не позже окончания")
        return self


def _text(value: str) -> str:
    return INVALID_XML.sub("\ufffd", value)


def _snapshot(period, tasks, entries) -> bytes:
    root = xml.Element("snapshot", version="1", zone=period.time_zone,
                       **{"from": str(period.from_date or ""), "to": str(period.to_date or "")})
    for task in tasks:
        xml.SubElement(root, "task", id=task.id, created=task.created.isoformat(),
                       reference=_text(task.reference), title=_text(task.title))
    for entry in entries:
        if entry.task_id:
            xml.SubElement(root, "entry", id=entry.id, task=entry.task_id, date=entry.date.isoformat(),
                           result=_text(entry.result), source=_text(entry.source.name if entry.source else ""))
    return xml.tostring(root, encoding="utf-8", xml_declaration=True)


async def generate(runtime_dir: Path | None, period: ReportPeriod, tasks, entries) -> dict:
    launcher = runtime_dir / "java" / "bin" / "java.exe" if runtime_dir else None
    jar_env = os.environ.get("AGENT_JOURNAL_REPORT_JAR")
    jar = Path(jar_env) if jar_env else None
    if not launcher or not launcher.is_file() or not jar or not jar.is_absolute() or not jar.is_file():
        raise HTTPException(503, "Модуль сводки недоступен. Проверьте сборку AgentRAG.")
    payload = _snapshot(period, tasks, entries)
    env = {key: os.environ[key] for key in ("SystemRoot", "WINDIR", "TEMP", "TMP") if key in os.environ}
    try:
        process = await asyncio.create_subprocess_exec(
            str(launcher), "-jar", str(jar), env=env,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError:
        log.exception("не удалось запустить модуль сводки")
        raise HTTPException(503, "Не удалось запустить модуль сводки.") from None

    try:
        output, errors = await asyncio.wait_for(process.communicate(payload), timeout=20)
    except TimeoutError:
        raise HTTPException(504, "Модуль сводки не ответил вовремя. Повторите запрос.") from None
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()
    if process.returncode:
        if b"java.time.zone.ZoneRulesException" in errors or b"java.time.DateTimeException" in errors:
            raise HTTPException(422, "Часовой пояс не распознан.")
        log.warning("модуль сводки завершился с кодом %s", process.returncode)
        raise HTTPException(502, "Модуль сводки не смог обработать данные журнала.")

    task_lookup = {task.id: task for task in tasks}
    entry_lookup = {entry.id: entry for entry in entries}
    try:
        root = xml.fromstring(output)
        if root.tag != "report" or root.get("version") != "1":
            raise ValueError("unexpected report version")
        rows = []
        for node in root.findall("row"):
            task = task_lookup[node.attrib["task"]]
            entry = entry_lookup[node.attrib["entry"]] if "entry" in node.attrib else None
            rows.append({
                "issued": node.attrib["issued"], "reference": _text(task.reference), "title": _text(task.title),
                "completed": entry is not None, "entry_date": entry.date if entry else None,
                "result": _text(entry.result) if entry else "", "source": _text(entry.source.name) if entry and entry.source else "",
            })
        completed = int(root.attrib["completed"])
        without_result = int(root.attrib["without_result"])
        if not 0 <= without_result <= completed <= len(rows):
            raise ValueError("invalid report counts")
        csv = base64.b64decode(root.findtext("csv", ""), validate=True).decode("utf-8")
        if not csv.startswith("\ufeff"):
            raise ValueError("missing CSV")
    except (xml.ParseError, KeyError, ValueError):
        log.warning("модуль сводки вернул некорректный отчёт")
        raise HTTPException(502, "Получена неполная сводка. Повторите запрос.") from None
    return {"rows": rows, "total": len(rows), "completed": completed, "waiting": len(rows) - completed,
            "without_result": without_result, "csv": csv}
