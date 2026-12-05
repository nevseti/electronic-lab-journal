"""Нарезка текста на чанки.

Чанк — это кусок тела файла, заданный смещениями [start, end). Текст чанка —
всегда точная подстрока тела. Поэтому соседние чанки можно склеить в один
фрагмент без повтора перекрытия (small-to-big), а смещения легко проверить.

1. Режем по заголовкам markdown. Раздел — от заголовка до следующего
   заголовка; у чанка запоминается путь заголовков: «Коля › Детство».
2. Раздел длиннее chunk_size режем окнами. Границу окна ищем по приоритету:
   пустая строка (конец абзаца) → перенос строки → конец предложения →
   пробел, и только если ничего нет — посреди слова. Так «нет заголовков —
   по абзацам, огромный абзац — по размеру» получается одним правилом.
   Соседние окна одного раздела перекрываются на chunk_overlap символов.
   Между разделами перекрытия нет: заголовок и так естественная граница.
"""

import re
from dataclasses import dataclass

_HEADING = re.compile(r"(#{1,6})[ \t]+(.+?)[ \t#]*")
_CODE_FENCES = ("```", "~~~")
# Группы разделителей от лучшего к худшему; внутри группы берём самый правый.
_BREAK_GROUPS = (("\n\n",), ("\n",), (". ", "! ", "? ", "… "), (" ",))
HEADING_SEPARATOR = " › "


@dataclass(frozen=True)
class Chunk:
    start: int
    end: int
    heading: str  # путь заголовков раздела; "" — текст до первого заголовка


def chunk_text(body: str, size: int, overlap: int) -> list[Chunk]:
    chunks = []
    for start, content_start, end, heading in _sections(body):
        if not body[content_start:end].strip():
            continue  # раздел из одного заголовка: он и так попадёт в путь вложенных
        for window_start, window_end in _windows(body, start, end, size, overlap):
            chunks.append(Chunk(window_start, window_end, heading))
    return chunks


def _sections(body: str) -> list[tuple[int, int, int, str]]:
    """(начало, начало текста после заголовка, конец, путь заголовков)."""
    headings = []  # (смещение строки, конец строки, уровень, название)
    in_code = False
    offset = 0
    for line in body.splitlines(keepends=True):
        text = line.rstrip("\n")
        if text.lstrip().startswith(_CODE_FENCES):
            in_code = not in_code  # «# комментарий» в блоке кода — не заголовок
        elif not in_code and (match := _HEADING.fullmatch(text)):
            headings.append((offset, offset + len(line), len(match.group(1)), match.group(2)))
        offset += len(line)

    first = headings[0][0] if headings else len(body)
    sections = [(0, 0, first, "")]
    path: list[tuple[int, str]] = []  # стек (уровень, название)
    for i, (start, line_end, level, title) in enumerate(headings):
        while path and path[-1][0] >= level:
            path.pop()
        path.append((level, title))
        end = headings[i + 1][0] if i + 1 < len(headings) else len(body)
        sections.append((start, line_end, end, HEADING_SEPARATOR.join(t for _, t in path)))
    return sections


def _windows(text: str, start: int, end: int, size: int, overlap: int) -> list[tuple[int, int]]:
    start, end = _trim(text, start, end)
    spans = []
    while end - start > size:
        cut = _find_break(text, start, start + size)
        spans.append(_trim(text, start, cut))
        # Следующее окно начинается на overlap раньше конца текущего — с начала
        # слова. max(..., start + 1) гарантирует, что мы всегда движемся вперёд.
        start = _word_start(text, max(cut - overlap, start + 1), cut)
        start, end = _trim(text, start, end)
    spans.append((start, end))
    return [(s, e) for s, e in spans if s < e]


def _find_break(text: str, start: int, limit: int) -> int:
    lowest = start + (limit - start) // 2  # раньше середины окна не режем
    for group in _BREAK_GROUPS:
        found = [
            pos + len(sep)
            for sep in group
            if (pos := text.rfind(sep, lowest, limit)) != -1
        ]
        if found:
            return max(found)
    return limit


def _word_start(text: str, pos: int, limit: int) -> int:
    while pos < limit and not text[pos - 1].isspace():
        pos += 1
    return pos


def _trim(text: str, start: int, end: int) -> tuple[int, int]:
    while start < end and text[start].isspace():
        start += 1
    while end > start and text[end - 1].isspace():
        end -= 1
    return start, end
