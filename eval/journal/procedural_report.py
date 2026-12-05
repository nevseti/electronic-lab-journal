"""Проверочная процедурная реализация расчёта на XML-снимке журнала."""

import datetime as dt
import json
import sys
from xml.etree import ElementTree as xml
from zoneinfo import ZoneInfo


# Пробельные символы String.isBlank() в Java, допустимые в XML 1.0.
BLANK_CHARS = "\t\n\r \u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2008\u2009\u200a\u2028\u2029\u205f\u3000"


def calculate_summary(snapshot: bytes) -> dict:
    root = xml.fromstring(snapshot)
    if root.tag != "snapshot" or root.get("version") != "1":
        raise ValueError("Неподдерживаемая версия снимка")
    start = dt.date.fromisoformat(root.attrib["from"]) if root.attrib["from"] else None
    end = dt.date.fromisoformat(root.attrib["to"]) if root.attrib["to"] else None
    if start is not None and end is not None and start > end:
        raise ValueError("Начало периода позже окончания")
    zone = ZoneInfo(root.attrib["zone"])

    by_task = {}
    for entry in root.iter("entry"):
        by_task[entry.attrib["task"]] = entry.attrib

    rows = []
    completed = 0
    without_result = 0
    for task in root.iter("task"):
        created = dt.datetime.fromisoformat(task.attrib["created"])
        issued = created.astimezone(zone).date()
        if (start is not None and issued < start) or (end is not None and issued > end):
            continue
        task_id = task.attrib["id"]
        row = {"task": task_id, "issued": issued.isoformat()}
        entry = by_task.get(task_id)
        if entry is not None:
            row["entry"] = entry["id"]
            completed += 1
            if not entry["result"].strip(BLANK_CHARS):
                without_result += 1
        rows.append((created, row))

    # Сначала разрешаем совпадение времени по ID, затем стабильной сортировкой
    # ставим новые поручения выше старых.
    rows.sort(key=lambda item: item[1]["task"])
    rows.sort(key=lambda item: item[0], reverse=True)
    return {
        "rows": [row for _, row in rows],
        "completed": completed,
        "waiting": len(rows) - completed,
        "without_result": without_result,
    }


if __name__ == "__main__":
    print(json.dumps(calculate_summary(sys.stdin.buffer.read()), ensure_ascii=True, indent=2))
