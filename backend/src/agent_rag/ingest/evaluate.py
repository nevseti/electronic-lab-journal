"""Замер разбора вложений на эталоне eval/attachments.yaml.

    python -m agent_rag ingest-eval [--only файл,файл]

Для каждого файла: тип по содержимому, чем разобран, сколько времени, какие
факты нашлись в Markdown. Факт — строка из эталона; сравнение без учёта
регистра, пробелы схлопываются, «ё» = «е», тире = дефис, неразрывные
пробелы — обычные (модель пишет «1 247,50» то с обычным, то с неразрывным).
"""

from __future__ import annotations

import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

import yaml

from agent_rag.ingest import EXTENSIONS
from agent_rag.ingest.convert import Converted, Vision, convert
from agent_rag.ingest.detect import UnsupportedFile, detect_kind
from agent_rag.settings import Settings


def normalize(text: str) -> str:
    text = text.lower().replace("ё", "е").replace(" ", " ").replace(" ", " ")
    # docling заменяет «—» и «–» дефисом (замечено на этапе 1) — для факта это одно и то же
    text = text.replace("—", "-").replace("–", "-")
    text = re.sub(r"[*_`]", "", text)  # **жирный** и `код` не должны мешать искать факт
    return re.sub(r"\s+", " ", text)


@dataclass
class Case:
    file: str
    kind: str
    method: str
    facts: list[str]


@dataclass
class Outcome:
    case: Case
    kind: str | None
    result: Converted | None
    error: str | None
    missing: list[str]

    @property
    def ok(self) -> bool:
        return self.error is None and not self.missing and self.kind == self.case.kind \
            and self.result is not None and self.result.method == self.case.method


def load_cases(path: Path) -> list[Case]:
    return [Case(**item) for item in yaml.safe_load(path.read_text(encoding="utf-8"))]


def run_case(case: Case, folder: Path, settings: Settings, models_dir: Path | None, vision: Vision | None) -> Outcome:
    src = folder / case.file
    with tempfile.TemporaryDirectory() as tmp:
        try:
            kind = detect_kind(src, case.file)
        except UnsupportedFile as error:
            return Outcome(case, None, None, str(error), case.facts)
        # как во входящих: расширение — по настоящему типу
        copy = Path(tmp) / ("source" + (EXTENSIONS.get(kind) or src.suffix.lower()))
        shutil.copyfile(src, copy)
        try:
            result = convert(copy, kind, settings, models_dir, vision)
        except Exception as error:  # в замере любой сбой — строка отчёта, а не конец замера
            return Outcome(case, kind, None, f"{type(error).__name__}: {error}", case.facts)
    text = normalize(result.markdown)
    missing = [f for f in case.facts if normalize(f) not in text]
    return Outcome(case, kind, result, None, missing)


def format_case(o: Outcome) -> str:
    """Строки отчёта по одному файлу."""
    mark = "✓" if o.ok else "✗"
    lines = []
    if o.result:
        r = o.result
        extra = f", сканов {len(r.vlm_pages)}" if r.method == "docling+vlm" else ""
        lines.append(f"{mark} {o.case.file:28} {o.kind:8} {r.method:12} {r.seconds:6.1f} с  "
                     f"{len(r.markdown):6} симв.  фактов {len(o.case.facts) - len(o.missing)}/{len(o.case.facts)}{extra}")
    else:
        lines.append(f"{mark} {o.case.file:28} ОШИБКА: {o.error}")
    if o.kind and o.kind != o.case.kind:
        lines.append(f"    тип {o.kind}, ожидался {o.case.kind}")
    if o.result and o.result.method != o.case.method:
        lines.append(f"    разобран {o.result.method}, ожидалось {o.case.method}")
    for fact in o.missing:
        lines.append(f"    нет факта: «{fact}»")
    for warning in (o.result.warnings if o.result else []):
        lines.append(f"    предупреждение: {warning}")
    return "\n".join(lines)


def format_summary(outcomes: list[Outcome]) -> str:
    facts_total = sum(len(o.case.facts) for o in outcomes)
    facts_found = sum(len(o.case.facts) - len(o.missing) for o in outcomes)
    ok = sum(o.ok for o in outcomes)
    lines = [f"файлов верно {ok}/{len(outcomes)}   фактов найдено {facts_found}/{facts_total}"]
    by_method: dict[str, list[float]] = {}
    for o in outcomes:
        if o.result:
            by_method.setdefault(o.result.method, []).append(o.result.seconds)
    lines.append("время: " + ", ".join(
        f"{m} — медиана {sorted(v)[len(v) // 2]:.1f} с, макс {max(v):.1f} с" for m, v in sorted(by_method.items())))
    return "\n".join(lines)
