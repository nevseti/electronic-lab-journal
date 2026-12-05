"""Клиент WebDAV — стандартный протокол, без особенностей Mail.ru.

Облако Mail.ru — первый сервер, на котором работаем (`https://webdav.cloud.mail.ru`,
логин — почта, пароль — «для внешнего приложения»). Писать под стандарт, а не под
Mail.ru, — решение с прицелом на групповую систему: там, скорее всего, будет
корпоративное хранилище (Nextcloud, VK WorkDisk), и программа должна работать и с ним.

Нужно от WebDAV немногое: PROPFIND (список папки, Depth: 1 — рекурсию делаем
сами: Depth: infinity многие серверы запрещают), GET, PUT, MKCOL, DELETE.
Подпись файла — ETag, если сервер его отдаёт, иначе «размер:время изменения»:
по подписи синхронизация понимает, менялся ли файл в облаке.
"""

from __future__ import annotations

import logging
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from urllib.parse import quote, unquote, urlsplit

import httpx

log = logging.getLogger(__name__)

_DAV = "{DAV:}"
_PROPFIND = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<d:propfind xmlns:d="DAV:"><d:prop>'
    "<d:resourcetype/><d:getcontentlength/><d:getlastmodified/><d:getetag/>"
    "</d:prop></d:propfind>"
).encode()


class WebDavError(Exception):
    """Облако не ответило как надо — текст для пользователя."""


class WebDavAuthError(WebDavError):
    pass


@dataclass(frozen=True)
class RemoteFile:
    path: str        # внутри папки синхронизации, через «/»
    size: int
    signature: str   # меняется при каждом изменении файла в облаке


def _etag(value: str) -> str:
    return value.strip().removeprefix("W/").strip('"')


def hidden(path: str) -> bool:
    """Скрытое (.git, .obsidian, .trash) не синхронизируется ни туда, ни обратно."""
    return any(part.startswith(".") for part in path.split("/"))


class WebDav:
    def __init__(self, base_url: str, folder: str, username: str, password: str, *,
                 timeout_s: float = 60, transport: httpx.AsyncBaseTransport | None = None):
        self._base = base_url.rstrip("/")
        self._folder = [part for part in folder.strip("/").split("/") if part]
        if not self._folder:
            # Корень облака — это все файлы пользователя (фото, документы): их не синхронизируем.
            raise WebDavError("не задана папка в облаке")
        self._root = self._base + "/" + quote("/".join(self._folder)) + "/"
        self._root_path = unquote(urlsplit(self._root).path)
        self._client = httpx.AsyncClient(
            auth=(username, password), timeout=timeout_s, follow_redirects=True,
            transport=transport or httpx.AsyncHTTPTransport(retries=2),  # повтор при обрыве соединения
        )
        self._folders: set[str] = set()

    async def close(self) -> None:
        await self._client.aclose()

    def _url(self, path: str = "") -> str:
        return self._root + quote(path, safe="/")

    async def _request(self, method: str, path: str = "", **kw) -> httpx.Response:
        try:
            response = await self._client.request(method, self._url(path), **kw)
        except httpx.TimeoutException:
            raise WebDavError("облако не ответило вовремя") from None
        except httpx.HTTPError as error:
            raise WebDavError(f"нет связи с облаком ({type(error).__name__})") from None
        if response.status_code in (401, 403):
            raise WebDavAuthError("облако не приняло логин или пароль (нужен пароль для внешнего приложения)")
        return response

    # --- чтение ---

    async def exists(self) -> bool:
        """Есть ли папка синхронизации (и пускают ли в облако вообще)."""
        response = await self._request("PROPFIND", headers={"Depth": "0"}, content=_PROPFIND)
        if response.status_code == 404:
            return False
        if response.status_code != 207:
            raise WebDavError(f"облако ответило {response.status_code} на проверку папки")
        return True

    async def list(self) -> dict[str, RemoteFile]:
        """Все файлы папки синхронизации, рекурсивно; скрытое пропускается."""
        files: dict[str, RemoteFile] = {}
        pending = [""]
        while pending:
            folder = pending.pop()
            response = await self._request("PROPFIND", folder, headers={"Depth": "1"}, content=_PROPFIND)
            if response.status_code == 404 and folder == "":
                return {}  # папки ещё нет — создадим при первой загрузке
            if response.status_code != 207:
                raise WebDavError(f"облако ответило {response.status_code} на список папки {folder or '/'}")
            for rel, is_dir, entry in self._parse(response.content):
                if not rel or rel.rstrip("/") == folder.rstrip("/") or hidden(rel.rstrip("/")):
                    continue
                if is_dir:
                    pending.append(rel.rstrip("/") + "/")
                else:
                    files[rel] = entry
        return files

    async def stat(self, path: str) -> RemoteFile | None:
        response = await self._request("PROPFIND", path, headers={"Depth": "0"}, content=_PROPFIND)
        if response.status_code == 404:
            return None
        if response.status_code != 207:
            raise WebDavError(f"облако ответило {response.status_code} на {path}")
        for rel, is_dir, entry in self._parse(response.content):
            if not is_dir:
                return entry
        return None

    def _parse(self, body: bytes):
        try:
            root = ET.fromstring(body)
        except ET.ParseError:
            raise WebDavError("облако прислало непонятный ответ на список папки") from None
        for resp in root.iter(f"{_DAV}response"):
            # Папку сервер может назвать и со «/» в конце, и без: Mail.ru отдаёт саму
            # папку синхронизации как «/AgentRAG_test» — без этого она считалась своей
            # же подпапкой, и список падал на 404 (живая проверка 29.09).
            href = unquote(urlsplit(resp.findtext(f"{_DAV}href", "")).path).rstrip("/")
            root = self._root_path.rstrip("/")
            if href == root:
                rel = ""
            elif href.startswith(root + "/"):
                rel = href[len(root) + 1:]
            else:
                continue  # вне папки синхронизации — не наше
            props: dict[str, ET.Element] = {}
            for propstat in resp.iter(f"{_DAV}propstat"):
                prop = propstat.find(f"{_DAV}prop")
                if prop is not None and "200" in propstat.findtext(f"{_DAV}status", ""):
                    props.update({el.tag: el for el in prop})
            kind = props.get(f"{_DAV}resourcetype")
            is_dir = kind is not None and kind.find(f"{_DAV}collection") is not None

            def text(name: str) -> str:
                el = props.get(f"{_DAV}{name}")
                return (el.text or "").strip() if el is not None else ""

            size = int(text("getcontentlength") or 0)
            signature = _etag(text("getetag")) or f"{size}:{text('getlastmodified')}"
            path = rel if is_dir else rel.rstrip("/")
            yield path, is_dir, RemoteFile(path=path, size=size, signature=signature)

    async def download(self, path: str) -> bytes:
        response = await self._request("GET", path)
        if response.status_code != 200:
            raise WebDavError(f"облако ответило {response.status_code} на скачивание {path}")
        return response.content

    # --- запись ---

    async def upload(self, path: str, data: bytes) -> None:
        await self._ensure_folders(path)
        response = await self._request("PUT", path, content=data)
        if response.status_code not in (200, 201, 204):
            raise WebDavError(f"облако ответило {response.status_code} на загрузку {path}")

    async def delete(self, path: str) -> None:
        response = await self._request("DELETE", path)
        if response.status_code not in (200, 204, 404):  # уже нет — тоже хорошо
            raise WebDavError(f"облако ответило {response.status_code} на удаление {path}")

    async def _ensure_folders(self, path: str) -> None:
        """Папка синхронизации (со всеми родителями) и папки на пути к файлу.

        Созданные за сеанс запоминаем: у облака каждый запрос — сотни миллисекунд.
        """
        parts = path.split("/")[:-1]
        if "" not in self._folders:
            for i in range(1, len(self._folder) + 1):
                await self._mkcol(self._base + "/" + quote("/".join(self._folder[:i])) + "/")
            self._folders.add("")
        for i in range(1, len(parts) + 1):
            folder = "/".join(parts[:i])
            if folder not in self._folders:
                await self._mkcol(self._url(folder + "/"))
                self._folders.add(folder)

    async def _mkcol(self, url: str) -> None:
        """Создать папку; уже есть — не ошибка. Серверы по-разному отвечают на «уже есть»
        (405 по стандарту, бывает и 409/400), поэтому при отказе проверяем, есть ли она."""
        try:
            response = await self._client.request("MKCOL", url)
            if response.status_code in (200, 201, 405):
                return
            if response.status_code in (401, 403):
                raise WebDavAuthError("облако не приняло логин или пароль (нужен пароль для внешнего приложения)")
            check = await self._client.request("PROPFIND", url, headers={"Depth": "0"}, content=_PROPFIND)
        except httpx.HTTPError as error:
            raise WebDavError(f"нет связи с облаком ({type(error).__name__})") from None
        if check.status_code != 207:
            raise WebDavError(f"облако ответило {response.status_code} на создание папки {unquote(urlsplit(url).path)}")
