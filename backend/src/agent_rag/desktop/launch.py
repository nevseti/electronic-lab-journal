"""Запуск бэкенда из Electron: порт, рукопожатие, остановка.

Протокол с Electron (main):
1. main запускает `python -m agent_rag desktop` с окружением:
   AGENT_DATA_DIR, AGENT_DESKTOP_TOKEN, AGENT_ALLOWED_ORIGINS (через запятую),
   AGENT_PARENT_PID, необязательно AGENT_RUNTIME_DIR.
2. Бэкенд сам занимает свободный порт на 127.0.0.1 — порт 8000 на чужом ПК
   может быть занят, а выбирать порт в main и отдавать его бэкенду — гонка:
   между выбором и занятием его может занять кто-то ещё.
3. Когда сервер готов принимать запросы, в stdout уходит одна строка
   `AGENT_BACKEND_READY {"port": N}`. До неё main запросов не шлёт.
4. Остановка: POST /api/shutdown (мягко) или смерть процесса Electron.
   Бэкенд ждёт завершения процесса AGENT_PARENT_PID; если Electron упал или
   его убили, бэкенд выходит сам — не остаётся висеть процессом-сиротой,
   держащим файлы Chroma.

Почему не «закрылся stdin»: так было сначала, и на Windows это вешало запуск.
Пока один поток блокирующе читает трубу stdin, любая другая операция с тем же
дескриптором (библиотеки при импорте проверяют `sys.stdin.isatty()`) ждёт
окончания чтения — `import chromadb` висел ровно до закрытия трубы (60 с в
тесте). Ожидание процесса по его дескриптору stdin не трогает вовсе.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import sys
import threading
from pathlib import Path

import uvicorn
from pydantic import ValidationError

from agent_rag.desktop.server import create_app
from agent_rag.layout import Layout
from agent_rag.logs import setup_logging
from agent_rag.settings import Settings

log = logging.getLogger(__name__)

READY_PREFIX = "AGENT_BACKEND_READY"


def _wait_for_parent(pid: int, on_exit) -> None:
    """Ждать завершения процесса pid (в отдельном потоке), потом on_exit().

    Дескриптор процесса открывается сразу: если PID потом переиспользует
    другой процесс, мы всё равно ждём именно наш. Процесса уже нет — выходим.
    """
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    synchronize, infinite = 0x00100000, 0xFFFFFFFF
    handle = kernel32.OpenProcess(synchronize, False, pid)
    if handle:
        kernel32.WaitForSingleObject(handle, infinite)
        kernel32.CloseHandle(handle)
    log.warning("процесс Electron (pid %s) завершился — останавливаюсь", pid)
    on_exit()


async def serve(settings: Settings) -> None:
    token = os.environ.get("AGENT_DESKTOP_TOKEN", "")
    if len(token) < 32:
        raise SystemExit("AGENT_DESKTOP_TOKEN не задан или слишком короткий")
    origins = [o for o in os.environ.get("AGENT_ALLOWED_ORIGINS", "").split(",") if o]
    parent_pid = os.environ.get("AGENT_PARENT_PID", "")
    if not parent_pid.isdigit():
        raise SystemExit("AGENT_PARENT_PID не задан: бэкенд запускает Electron")
    runtime_dir = os.environ.get("AGENT_RUNTIME_DIR")

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]

    server: uvicorn.Server | None = None
    loop = asyncio.get_running_loop()

    def request_shutdown() -> None:
        if server is not None:
            server.should_exit = True

    app = create_app(settings, token, origins, request_shutdown,
                     runtime_dir=Path(runtime_dir).resolve() if runtime_dir else None)
    config = uvicorn.Config(app, log_config=None, access_log=False, lifespan="on")
    server = uvicorn.Server(config)
    # Сигналы ловим не мы: на Windows мягкого SIGTERM нет, а Ctrl+C в консоли
    # разработчика uvicorn обработает сам.
    threading.Thread(
        target=_wait_for_parent,
        args=(int(parent_pid), lambda: loop.call_soon_threadsafe(request_shutdown)),
        daemon=True,
    ).start()

    serve_task = asyncio.create_task(server.serve(sockets=[sock]))
    while not server.started:
        if serve_task.done():  # упал на старте (например, в lifespan)
            await serve_task
            raise SystemExit("бэкенд не запустился")
        await asyncio.sleep(0.02)
    print(f"{READY_PREFIX} {json.dumps({'port': port})}", flush=True)
    await serve_task


def main() -> None:
    # Electron читает трубы как UTF-8; без этого Python на Windows пишет в них
    # в cp1251, и кириллица в логе превращается в «������»
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    if not os.environ.get("AGENT_DATA_DIR"):
        raise SystemExit("AGENT_DATA_DIR не задан: бэкенд запускает Electron")
    try:
        settings = Settings()
    except ValidationError as error:
        # Только поле и причина: полный текст ошибки pydantic цитирует
        # входные данные, а среди них может оказаться ключ.
        problems = "; ".join(
            f"{'.'.join(map(str, p['loc']))}: {p['msg']}" for p in error.errors(include_input=False))
        raise SystemExit(f"настройки не прочитались ({problems}) — проверьте settings.json в папке данных")
    layout = Layout(settings.agent_data_dir)
    layout.ensure()
    # Подробно — в .agent/log/app.log (как в agent-rag, с маскировкой ключа);
    # в stderr, который Electron пишет в electron.log, — только WARNING и выше.
    # stdout — только для строки рукопожатия.
    setup_logging(
        layout.log_file,
        settings.secret_values(),
        file_level=settings.log.file_level,
        console_level="WARNING",
        retention_days=settings.log.retention_days,
    )
    try:
        asyncio.run(serve(settings))
    except SystemExit:
        raise
    except Exception:
        # Ловим сами: непойманное исключение Python напечатал бы мимо логгера —
        # без маскировки ключа.
        logging.getLogger(__name__).exception("бэкенд упал")
        raise SystemExit(1)
