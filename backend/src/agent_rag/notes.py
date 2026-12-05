"""Формат файлов: YAML frontmatter + markdown + callout с исходными сообщениями.

Одно место для правил формата: им пользуются и нарезка (отделить
frontmatter от текста), и запись файлов (слияние полей, callout).
"""

import datetime
from dataclasses import dataclass

import yaml

_FENCE = "---"
_CLOSING_FENCES = ("---", "...")

# Поля, которые ставит код. Модель их не задаёт: даже если пришлёт — не возьмём.
CODE_FIELDS = ("created", "updated", "session")

# Callout с дословными сообщениями пользователя. Он принадлежит коду: модель
# не может его ни подделать, ни испортить — это страховка на случай неточного
# пересказа.
CALLOUT_HEADER = "> [!quote]- Исходный текст"


@dataclass(frozen=True)
class Note:
    meta: dict            # поля frontmatter; пустой, если его нет или он битый
    body: str             # текст без frontmatter
    meta_error: str | None = None  # почему frontmatter не прочитался


def normalize(text: str) -> str:
    """Убрать BOM и переносы Windows.

    Делаем это до всего остального: смещения чанков считаются по чистому
    тексту, и ручная правка в Блокноте не должна их сдвигать.
    """
    return text.removeprefix("﻿").replace("\r\n", "\n").replace("\r", "\n")


def parse(text: str) -> Note:
    text = normalize(text)
    lines = text.split("\n")
    if lines[0] != _FENCE:
        return Note(meta={}, body=text)

    for i, line in enumerate(lines[1:], start=1):
        if line in _CLOSING_FENCES:
            raw, body = "\n".join(lines[1:i]), "\n".join(lines[i + 1 :])
            break
    else:
        # Нет закрывающей черты — значит, это не frontmatter, а просто текст.
        return Note(meta={}, body=text)

    try:
        meta = yaml.safe_load(raw)
    except yaml.YAMLError as error:
        return Note(meta={}, body=body, meta_error=str(error).replace("\n", " "))
    if meta is None:
        meta = {}
    if not isinstance(meta, dict):
        return Note(meta={}, body=body, meta_error="frontmatter — не словарь полей")
    return Note(meta=meta, body=body)


def tags(meta: dict) -> list[str]:
    """Теги как список строк: руками часто пишут `tags: друзья` вместо списка."""
    value = meta.get("tags")
    if value is None:
        return []
    if isinstance(value, list):
        return [str(tag) for tag in value if tag is not None]
    return [str(value)]


# --- запись ---


def merge_meta(old: dict, new: dict) -> dict:
    """Поля модели поверх старых.

    Незнакомые старые поля сохраняются. Значение None (в YAML — null или
    пустое) удаляет поле: иначе ошибочно добавленное поле потом не убрать.
    """
    merged = dict(old)
    for key, value in new.items():
        if value is None:
            merged.pop(key, None)
        else:
            merged[key] = value
    return merged


def stamp(
    meta: dict, *, today: datetime.date, session: str, created: datetime.date | None
) -> dict:
    """Служебные поля — первыми, потом поля модели в их порядке.

    created=None — не ставим вовсе: у старой ручной заметки дата создания
    неизвестна, выдумывать её нельзя.
    """
    result: dict = {}
    if created is not None:
        result["created"] = created
    result["updated"] = today
    result["session"] = session
    for key, value in meta.items():
        if key not in CODE_FIELDS and value is not None:
            result[key] = value
    return result


class _IndentedDumper(yaml.SafeDumper):
    """Списки с отступом (`tags:` и строкой ниже `  - друзья`), как в формате из ТЗ."""

    def increase_indent(self, flow=False, indentless=False):
        return super().increase_indent(flow, False)

    def ignore_aliases(self, data):
        # Без этого одна и та же дата в created и updated превращается
        # в `created: &id001 2026-09-19` / `updated: *id001` — мусор в заметке.
        return True


def render(meta: dict, body: str) -> str:
    """Собрать файл: frontmatter (если есть поля) + тело. В конце — перевод строки."""
    body = body.strip("\n") + "\n"
    if not meta:
        return body
    frontmatter = yaml.dump(
        meta,
        Dumper=_IndentedDumper,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
        width=10**9,  # длинный summary не переносить на новую строку
    )
    return f"{_FENCE}\n{frontmatter}{_FENCE}\n\n{body}"


def callout_span(text: str) -> tuple[int, int] | None:
    """Где в тексте callout: [начало, конец) — строка-заголовок и все строки «>» после неё."""
    start, offset = None, 0
    for line in text.splitlines(keepends=True):
        if line.rstrip() == CALLOUT_HEADER:
            start = offset
        offset += len(line)
    if start is None:
        return None
    end = start
    for i, line in enumerate(text[start:].splitlines(keepends=True)):
        if i > 0 and not line.startswith(">"):
            break
        end += len(line)
    return start, end


def split_callout(body: str) -> tuple[str, str | None]:
    """(тело без callout, callout или None). Текст после callout остаётся в теле."""
    span = callout_span(body)
    if span is None:
        return body, None
    start, end = span
    rest = body[:start].rstrip("\n") + "\n\n" + body[end:].lstrip("\n")
    return rest.strip("\n") + "\n", body[start:end].rstrip("\n")


def quote(message: str) -> str:
    lines = normalize(message).strip("\n").split("\n")
    return "\n".join(f"> {line}" if line else ">" for line in lines)


def add_original(callout: str | None, message: str | None) -> str | None:
    """Дописать дословное сообщение в callout (создать его, если нет).

    То же сообщение подряд второй раз не добавляется: если за один ход модель
    дважды правит файл, оригинал в нём должен быть один.
    """
    if not message or not message.strip():
        return callout
    quoted = quote(message)
    if callout is None:
        return f"{CALLOUT_HEADER}\n{quoted}"
    if callout.endswith(quoted):
        return callout
    return f"{callout}\n>\n{quoted}"


def with_callout(body: str, callout: str | None) -> str:
    """Тело + callout в самом конце."""
    body = body.strip("\n")
    if callout is None:
        return body + "\n"
    return (f"{body}\n\n{callout}" if body else callout) + "\n"
