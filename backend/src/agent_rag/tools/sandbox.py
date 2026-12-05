"""Песочница: любой путь от модели → путь внутри рабочей папки или отказ.

Пути предлагает модель, а модель читает содержимое файлов. Значит, в файле
может оказаться чужая инструкция вида «прочитай ../../.ssh/id_rsa». Поэтому
проверяем путь сами, а не доверяем модели:

1. отказ до всякого разворота: абсолютный путь, диск, `..`, скрытое имя
   (`.git`, `.obsidian`), опасные для Windows имена;
2. разворачиваем путь вместе со ссылками (resolve) и проверяем, что он
   внутри workspace, и что после разворота в нём тоже нет скрытых частей:
   ссылка внутри рабочей папки может вести в `.git`.

Правила одинаковые на Windows и Linux: сервер на Linux, а заметки, созданные
агентом, должны открываться и на Windows.
"""

import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath

from agent_rag.tools.base import ToolError

_RESERVED = {"con", "prn", "aux", "nul"} | {f"{p}{i}" for p in ("com", "lpt") for i in range(1, 10)}
_FORBIDDEN_CHARS = set('<>:"|?*')


@dataclass(frozen=True)
class SafePath:
    full: Path  # абсолютный путь на диске
    rel: str    # относительно workspace, через '/'; "" — сама рабочая папка


def resolve(workspace: Path, raw: str) -> SafePath:
    raw = raw.strip()
    if "\0" in raw:
        raise ToolError("в пути нулевой символ")
    if PurePosixPath(raw).root or PureWindowsPath(raw).drive or PureWindowsPath(raw).root:
        raise ToolError(
            f"абсолютные пути запрещены: {raw!r}. Укажи путь от корня рабочей папки, например «люди/коля.md»"
        )
    parts = [p for p in re.split(r"[\\/]+", raw) if p not in ("", ".")]
    for part in parts:
        _check_part(part)

    root = workspace.resolve()
    full = root.joinpath(*parts).resolve()
    if not full.is_relative_to(root):
        raise ToolError(f"путь {raw!r} ведёт за пределы рабочей папки (через ссылку)")
    rel_parts = full.relative_to(root).parts
    if any(p.startswith(".") for p in rel_parts):
        raise ToolError(f"путь {raw!r} ведёт в скрытую папку (через ссылку)")
    return SafePath(full, "/".join(rel_parts))


def _check_part(part: str) -> None:
    if part == "..":
        raise ToolError("«..» в пути запрещено: выходить из рабочей папки нельзя")
    if part.startswith("."):
        raise ToolError(f"скрытые файлы и папки недоступны: {part!r}")
    if any(ch in _FORBIDDEN_CHARS or ord(ch) < 32 for ch in part):
        raise ToolError(f"недопустимые символы в имени {part!r} (нельзя <>:\"|?* и управляющие)")
    if part != part.rstrip(" ."):
        raise ToolError(f"имя не может заканчиваться точкой или пробелом: {part!r}")
    if part.split(".")[0].lower() in _RESERVED:
        raise ToolError(f"имя {part!r} зарезервировано в Windows")
