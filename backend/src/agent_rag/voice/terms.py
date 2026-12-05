"""Словарь замен для распознанного текста.

Латиницу и англоязычные термины GigaAM коверкает («Эппендорф» → «Pendorf»,
«вортекс» → «Wortex»), а смысл фразы понимает верно. Самое дешёвое лечение —
список замен, который пользователь (позже — отдел) пополняет сам: файл в папке
данных, правится Блокнотом, подхватывается без перезапуска.
"""

from __future__ import annotations

import difflib
import logging
import re
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

FILE_NAME = "voice_terms.txt"

DEFAULT = """\
# Словарь замен для голосового ввода: как распознаётся неверно -> как правильно.
# Одна замена на строку, регистр не важен, заменяется только целое слово.
# Строки с # — комментарии. Файл подхватывается без перезапуска программы.
Pendorf -> Eppendorf
Wortex -> вортекс
E-kolly -> E. coli
"""

_ARROWS = ("->", "→", "=>")


def parse(text: str) -> list[tuple[str, str]]:
    rules = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        for arrow in _ARROWS:
            if arrow in line:
                wrong, _, right = line.partition(arrow)
                if wrong.strip():
                    rules.append((wrong.strip(), right.strip()))
                break
        else:
            log.warning("словарь замен: строка без стрелки пропущена: %r", line)
    return rules


class Terms:
    """Правила из файла; файл перечитывается, когда меняется."""

    def __init__(self, path: Path):
        self.path = path
        self._mtime: float | None = None
        self._rules: list[tuple[re.Pattern, str]] = []
        self._known: set[str] = set()  # левые части замен, в нижнем регистре

    def ensure_file(self) -> None:
        """Первый запуск — положить файл с примерами, чтобы было что открыть и дополнить."""
        if not self.path.exists():
            self.path.write_text(DEFAULT, encoding="utf-8", newline="\n")

    def _reload(self) -> None:
        try:
            mtime = self.path.stat().st_mtime
        except FileNotFoundError:
            self._mtime, self._rules, self._known = None, [], set()
            return
        if mtime == self._mtime:
            return
        rules = parse(self.path.read_text(encoding="utf-8-sig"))
        # длинные — первыми: «E-kolly K12» не должно съесть правило покороче раньше
        rules.sort(key=lambda r: len(r[0]), reverse=True)
        self._rules = [(re.compile(rf"(?<!\w){re.escape(w)}(?!\w)", re.IGNORECASE), r) for w, r in rules]
        self._known = {w.lower() for w, _ in rules}
        self._mtime = mtime

    def apply(self, text: str) -> str:
        self._reload()
        for pattern, right in self._rules:
            text = pattern.sub(lambda _m, r=right: r, text)
        return text

    def known(self, wrong: str) -> bool:
        self._reload()
        return wrong.strip().lower() in self._known

    def add(self, wrong: str, right: str) -> bool:
        """Дописать замену в конец файла. False — такая уже есть."""
        wrong, right = wrong.strip(), right.strip()
        if not wrong or any(a in wrong or a in right for a in _ARROWS) or "\n" in wrong + right:
            raise ValueError("замена — одна строка, без стрелок внутри")
        if self.known(wrong):
            return False
        self.ensure_file()
        text = self.path.read_text(encoding="utf-8-sig")
        sep = "" if text.endswith("\n") or not text else "\n"
        with open(self.path, "a", encoding="utf-8", newline="\n") as file:
            file.write(f"{sep}{wrong} -> {right}\n")
        log.info("словарь замен: + %s -> %s", wrong, right)
        return True


# --- предложения из правок пользователя ---

MAX_WORDS = 4      # длиннее — это уже переписанная фраза, а не термин
MIN_CHARS = 3      # «мл → моль/л» и подобное короткое — не учим: единицы опасно менять везде
_EDGE = re.compile(r"^\W+|\W+$")


@dataclass
class Proposal:
    wrong: str
    right: str


def _word(token: str) -> str:
    return _EDGE.sub("", token)


def propose(recognized: str, sent: str, terms: Terms | None = None) -> list[Proposal]:
    """Что пользователь исправил в распознанном перед отправкой — кандидаты в словарь.

    Сравнение по словам (difflib): берём только замены «эти слова → те слова», не
    дописанное и не удалённое. Отсеиваем то, что учить опасно или бессмысленно:
    числа (ошибка в числе — не термин: «0,2 → 2» нельзя менять везде), слишком
    короткое (единицы «мл»), длинные переписанные куски, правки только регистра.
    Решает человек — окно спрашивает «Запомнить?» по каждому.
    """
    # сравниваем слова без знаков по краям, а в словарь берём как написано:
    # точка в «E. coli» — часть термина, точка в конце предложения — нет
    a = [t for t in recognized.split() if _word(t)]
    b = [t for t in sent.split() if _word(t)]
    matcher = difflib.SequenceMatcher(a=[_word(t).lower() for t in a], b=[_word(t).lower() for t in b],
                                      autojunk=False)
    proposals: list[Proposal] = []
    for op, i1, i2, j1, j2 in matcher.get_opcodes():
        if op != "replace":
            continue
        wrong, right = _word(" ".join(a[i1:i2])), _word(" ".join(b[j1:j2]))
        if not (0 < i2 - i1 <= MAX_WORDS and 0 < j2 - j1 <= MAX_WORDS):
            continue
        if any(ch.isdigit() for ch in wrong + right) or len(wrong) < MIN_CHARS:
            continue
        if wrong.lower() == right.lower():
            continue
        if terms is not None and terms.known(wrong):
            continue
        if all(p.wrong.lower() != wrong.lower() for p in proposals):
            proposals.append(Proposal(wrong, right))
    return proposals
