import os

import pytest

from agent_rag.tools.base import ToolError
from agent_rag.tools.sandbox import resolve


@pytest.fixture
def ws(tmp_path):
    (tmp_path / "ws" / "люди").mkdir(parents=True)
    return tmp_path / "ws"


@pytest.mark.parametrize(
    ("raw", "rel"),
    [
        ("люди/коля.md", "люди/коля.md"),
        ("./люди//коля.md", "люди/коля.md"),
        ("люди\\коля.md", "люди/коля.md"),  # обратный слэш от модели на Windows-привычках
        ("  люди/коля.md  ", "люди/коля.md"),
        ("", ""),                           # сама рабочая папка — для list_files
        ("новая/папка/файл.md", "новая/папка/файл.md"),  # ещё не существует — можно создать
    ],
)
def test_allowed_paths(ws, raw, rel):
    sp = resolve(ws, raw)
    assert sp.rel == rel
    assert sp.full == ws.resolve().joinpath(*rel.split("/")) if rel else ws.resolve()


@pytest.mark.parametrize(
    ("raw", "why"),
    [
        ("/etc/passwd", "абсолютные"),
        ("C:\\Windows\\win.ini", "абсолютные"),
        ("C:secret.md", "абсолютные"),                 # путь «от текущей папки диска C:»
        ("\\\\server\\share\\x.md", "абсолютные"),     # сетевой путь
        ("../secret.md", "«..»"),
        ("люди/../../secret.md", "«..»"),
        ("люди/../коля.md", "«..»"),                   # остаётся внутри, но «..» запрещено всегда
        (".git/config", "скрытые"),
        (".git/hooks/pre-commit", "скрытые"),
        ("люди/.obsidian/app.json", "скрытые"),
        (".env", "скрытые"),
        ("коля.md:поток", "недопустимые"),             # альтернативный поток NTFS
        ("а<б.md", "недопустимые"),
        ("коля.md.", "точкой или пробелом"),           # Windows молча отрезает точку
        ("люди /коля.md", "точкой или пробелом"),      # пробелы по краям всего пути срезаются, внутри — нет
        ("CON", "зарезервировано"),
        ("nul.md", "зарезервировано"),
        ("люди/com1.txt", "зарезервировано"),
        ("ко\x00ля.md", "нулевой"),
    ],
)
def test_refused_paths(ws, raw, why):
    with pytest.raises(ToolError, match=why):
        resolve(ws, raw)


def _symlink(target, link, is_dir=False):
    try:
        os.symlink(target, link, target_is_directory=is_dir)
    except OSError:
        pytest.skip("нет прав на создание ссылок (Windows без режима разработчика)")


def test_link_leading_outside_is_refused(ws, tmp_path):
    (tmp_path / "secret.md").write_text("чужое", encoding="utf-8")
    _symlink(tmp_path / "secret.md", ws / "ссылка.md")
    with pytest.raises(ToolError, match="за пределы"):
        resolve(ws, "ссылка.md")


def test_link_into_hidden_folder_is_refused(ws):
    (ws / ".git" / "hooks").mkdir(parents=True)
    _symlink(ws / ".git" / "hooks", ws / "люди" / "хуки", is_dir=True)
    with pytest.raises(ToolError, match="скрытую"):
        resolve(ws, "люди/хуки/pre-commit")
