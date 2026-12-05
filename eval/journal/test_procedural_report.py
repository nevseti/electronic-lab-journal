import subprocess
from pathlib import Path
from xml.etree import ElementTree as xml

import pytest

from procedural_report import calculate_summary


REPO = Path(__file__).resolve().parents[2]
JAVA = REPO / "build/runtime/java/bin/java.exe"
JAR = REPO / "build/pack/journal-report.jar"


def example_snapshot(start, end):
    root = xml.Element("snapshot", version="1", zone="Europe/Moscow", **{"from": start, "to": end})
    for task_id, issued in (
        ("pending", "2026-11-25T18:00:00+00:00"),
        ("checked", "2026-11-25T20:00:00+02:00"),
        ("blank", "2026-11-24T21:00:00+00:00"),
        ("nonbreaking", "2026-11-25T19:00:00+00:00"),
        ("outside", "2026-11-25T21:00:00+00:00"),
    ):
        xml.SubElement(root, "task", id=task_id, created=issued, reference="П-1", title="Осмотр")
    for entry_id, task_id, result in (
        ("earlier", "checked", ""),
        ("latest", "checked", '=ячейка;"А"\nСтрока 2'),
        ("empty", "blank", "\t\u2003"),
        ("nonbreaking-entry", "nonbreaking", "\u00a0"),
    ):
        xml.SubElement(root, "entry", id=entry_id, task=task_id, date="2026-11-26", result=result, source="лист.txt")
    return xml.tostring(root, encoding="utf-8")


@pytest.mark.parametrize(("start", "end", "order", "counts"), [
    ("2026-11-25", "2026-11-25", ["nonbreaking", "checked", "pending", "blank"], (3, 1, 1)),
    ("", "", ["outside", "nonbreaking", "checked", "pending", "blank"], (3, 2, 1)),
    ("", "2026-11-24", [], (0, 0, 0)),
    ("2026-11-26", "", ["outside"], (0, 1, 0)),
])
def test_python_and_java_summary(start, end, order, counts):
    snapshot = example_snapshot(start, end)
    expected = calculate_summary(snapshot)
    assert [row["task"] for row in expected["rows"]] == order
    assert tuple(expected[key] for key in ("completed", "waiting", "without_result")) == counts
    if "checked" in order:
        assert expected["rows"][order.index("checked")]["entry"] == "latest"

    if not JAVA.is_file() or not JAR.is_file():
        pytest.skip("соберите встроенную Java и JAR: build/make_runtime.py java report")
    output = subprocess.run([str(JAVA), "-jar", str(JAR)], input=snapshot,
                            capture_output=True, check=True, timeout=20)
    report = xml.fromstring(output.stdout)
    rows = [item.attrib for item in report.findall("row")]
    completed = int(report.attrib["completed"])
    assert expected == {
        "rows": rows,
        "completed": completed,
        "waiting": len(rows) - completed,
        "without_result": int(report.attrib["without_result"]),
    }
