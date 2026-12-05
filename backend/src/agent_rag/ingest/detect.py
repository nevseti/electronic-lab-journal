"""Какой это файл — по содержимому, а не по расширению.

Расширение пользователь или почтовый клиент мог поменять («битый.pdf» с
текстом внутри), а docling, получив не тот формат, падает с малопонятной
ошибкой. Сигнатуры (первые байты) определяет `filetype` — он уже есть в
зависимостях docling. Текстовые форматы сигнатуры не имеют: для них — UTF-8
плюс расширение (HTML, Markdown) или просто текст.
"""

from __future__ import annotations

from pathlib import Path

import filetype

KINDS = ("pdf", "image", "docx", "pptx", "xlsx", "html", "markdown", "text")

_BY_MIME = {
    "application/pdf": "pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": "pptx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
}
_IMAGES = {"image/jpeg", "image/png", "image/webp", "image/bmp", "image/tiff", "image/gif", "image/heic", "image/heif", "image/avif"}
_TEXT_SNIFF = 64 * 1024


class UnsupportedFile(ValueError):
    """Файл не разобрать — текст для пользователя."""


def detect_kind(path: Path, name: str) -> str:
    guess = filetype.guess(str(path))
    if guess is not None:
        if guess.mime in _BY_MIME:
            return _BY_MIME[guess.mime]
        if guess.mime in _IMAGES:
            return "image"
        if guess.mime == "application/zip":
            raise UnsupportedFile("ZIP-архив — распакуйте и прикрепите файлы по отдельности")
        raise UnsupportedFile(f"формат {guess.mime} не поддерживается")
    head = path.read_bytes()[:_TEXT_SNIFF]
    try:
        text = head.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        # обрезали посреди многобайтной буквы — это не повод считать файл двоичным
        if error.start < len(head) - 4:
            raise UnsupportedFile("неизвестный двоичный формат") from None
        text = head[: error.start].decode("utf-8-sig", errors="ignore")
    if "\x00" in text:
        raise UnsupportedFile("неизвестный двоичный формат")
    suffix = Path(name).suffix.lower()
    lowered = text.lstrip().lower()
    if suffix in (".html", ".htm") or lowered.startswith(("<!doctype html", "<html")):
        return "html"
    if suffix in (".md", ".markdown"):
        return "markdown"
    return "text"
