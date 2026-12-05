"""Локальный WebDAV-сервер для сквозной проверки синхронизации (smoke.mjs --scenario sync).

    backend/.venv/Scripts/python app/scripts/dav_server.py <папка> <логин> <пароль>

Печатает `DAV_READY <порт>` и работает, пока его не остановят. Нужен wsgidav
(backend/requirements-dev.txt) — в exe не едет.
"""

import sys

from cheroot import wsgi
from wsgidav.wsgidav_app import WsgiDAVApp


def main() -> None:
    root, user, password = sys.argv[1:4]
    app = WsgiDAVApp({
        "provider_mapping": {"/": root},
        "simple_dc": {"user_mapping": {"*": {user: {"password": password}}}},
        "http_authenticator": {"accept_basic": True, "accept_digest": False, "default_to_digest": False},
        "verbose": 0,
        "logging": {"enable": False},
    })
    server = wsgi.Server(("127.0.0.1", 0), app)
    server.prepare()
    print(f"DAV_READY {server.bind_addr[1]}", flush=True)
    server.serve()


if __name__ == "__main__":
    main()
