"""settings.json в папке данных: то, что пользователь меняет на страницах «Модель» и «Облако».

Пишем только свои разделы (llm.base_url / chat_model / profile, profiles, sync),
остальное в файле не трогаем. Профили пишутся целиком, со всеми полями:
пустое поле — явный null («не передавать»), и он перекрывает значение из
config.toml, а не сливается с ним.

Встроенные профили (из config.toml) можно менять, но не удалять: config.toml
всё равно вернул бы их при следующем чтении настроек. «Сбросить» — взять
значения из config.toml заново (packaged_profiles).
"""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

from pydantic import BaseModel

from agent_rag.settings import DEFAULT_CONFIG, RequestProfile

PROFILE_ID = re.compile(r"[a-z0-9_-]{1,40}")


class LlmChoice(BaseModel):
    base_url: str
    chat_model: str
    profile: str


class SettingsIn(BaseModel):
    llm: LlmChoice
    profiles: dict[str, RequestProfile]


class SyncIn(BaseModel):
    """Раздел «Облако»: без пароля — его хранит Electron, зашифрованно."""

    enabled: bool
    base_url: str
    folder: str
    username: str
    interval_s: float = 180


class SettingsError(ValueError):
    """Настройки не годятся — текст для пользователя."""


def packaged_profiles() -> dict[str, RequestProfile]:
    """Профили из config.toml — как они едут в exe, без правок пользователя."""
    data = tomllib.loads(DEFAULT_CONFIG.read_text(encoding="utf-8"))
    return {pid: RequestProfile(**raw) for pid, raw in data["profiles"].items()}


def validate(new: SettingsIn) -> None:
    builtin = set(packaged_profiles())
    if missing := builtin - set(new.profiles):
        raise SettingsError(f"встроенные профили удалять нельзя: {', '.join(sorted(missing))}")
    if bad := [pid for pid in new.profiles if not PROFILE_ID.fullmatch(pid)]:
        raise SettingsError(f"недопустимое имя профиля: {', '.join(bad)}")
    if new.llm.profile not in new.profiles:
        raise SettingsError(f"активный профиль {new.llm.profile!r} не найден")
    if not new.llm.base_url.startswith(("https://", "http://")):
        raise SettingsError("адрес сервера моделей должен начинаться с https:// или http://")
    if not new.llm.chat_model.strip():
        raise SettingsError("не выбрана модель")


def save(path: Path, new: SettingsIn) -> None:
    validate(new)
    data = _read(path)
    data.setdefault("llm", {}).update(new.llm.model_dump())
    data["profiles"] = {pid: p.model_dump() for pid, p in new.profiles.items()}
    _write(path, data)


def _read(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except json.JSONDecodeError:
        return {}  # битый файл заменяем целиком: иначе бэкенд и так не запустился бы


def _write(path: Path, data: dict) -> None:
    # Сначала во временный файл, потом замена: оборвись запись — старый файл цел.
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
    tmp.replace(path)

def validate_sync(new: SyncIn) -> None:
    if not new.base_url.startswith(("https://", "http://")):
        raise SettingsError("адрес WebDAV должен начинаться с https://")
    parts = [p for p in new.folder.strip().strip("/").split("/") if p]
    if not parts:
        # корень облака — это все файлы пользователя: синхронизировать его целиком нельзя
        raise SettingsError("укажите папку в облаке, например AgentRAG")
    if any(p in (".", "..") or p.startswith(".") for p in parts):
        raise SettingsError("имя папки не может начинаться с точки")
    if new.enabled and not new.username.strip():
        raise SettingsError("не указан логин (у Mail.ru — адрес почты)")
    if not 30 <= new.interval_s <= 86400:
        raise SettingsError("интервал — от 30 секунд до суток")


def save_sync(path: Path, new: SyncIn) -> None:
    validate_sync(new)
    data = _read(path)
    data["sync"] = {**data.get("sync", {}), **new.model_dump(),
                    "folder": new.folder.strip().strip("/"), "username": new.username.strip()}
    _write(path, data)
