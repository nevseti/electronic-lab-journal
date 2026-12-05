"""Запуск настоящим процессом — так, как это делает Electron (main)."""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
from pathlib import Path

import httpx
import pytest

SRC = Path(__file__).resolve().parent.parent / "src"
RUNTIME = Path(__file__).resolve().parents[2] / "build" / "runtime"
TOKEN = "k" * 43
READY = "AGENT_BACKEND_READY"

pytestmark = pytest.mark.slow


@pytest.fixture
def parent():
    """Процесс-заглушка вместо Electron: его смерть должна остановить бэкенд."""
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
    yield proc
    proc.kill()


def _start(tmp_path: Path, parent_pid: int, **env_overrides: str):
    env = {
        **os.environ,
        "PYTHONPATH": str(SRC),
        "AGENT_DATA_DIR": str(tmp_path / "data"),
        "AGENT_DESKTOP_TOKEN": TOKEN,
        "AGENT_ALLOWED_ORIGINS": "app://renderer",
        "AGENT_PARENT_PID": str(parent_pid),
        **env_overrides,
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "agent_rag", "desktop"],
        env=env,
        stdin=subprocess.DEVNULL,  # как в Electron: stdin бэкенду не нужен
        stdout=subprocess.PIPE,
        stderr=(tmp_path / "stderr.log").open("wb"),
    )
    lines: queue.Queue[str] = queue.Queue()

    def pump() -> None:
        for raw in proc.stdout:
            lines.put(raw.decode("utf-8", "replace").rstrip())

    threading.Thread(target=pump, daemon=True).start()
    return proc, lines


def _wait_ready(lines: "queue.Queue[str]", timeout: float = 60) -> int:
    line = lines.get(timeout=timeout)
    assert line.startswith(READY), line
    return json.loads(line.removeprefix(READY))["port"]


def test_handshake_and_parent_exit(tmp_path, parent):
    """Порт приходит строкой в stdout; умер Electron — бэкенд вышел сам."""
    proc, lines = _start(tmp_path, parent.pid)
    try:
        port = _wait_ready(lines)
        assert httpx.get(f"http://127.0.0.1:{port}/api/health").json() == {"ok": True}
        parent.kill()
        assert proc.wait(timeout=20) == 0
        log = (tmp_path / "stderr.log").read_text("utf-8")
        assert "завершился — останавливаюсь" in log  # и кириллица в логе целая
    finally:
        proc.kill()


def test_shutdown_endpoint(tmp_path, parent):
    proc, lines = _start(tmp_path, parent.pid)
    try:
        port = _wait_ready(lines)
        r = httpx.post(
            f"http://127.0.0.1:{port}/api/shutdown",
            headers={"Authorization": f"Bearer {TOKEN}"},
            json={},
        )
        assert r.status_code == 200
        assert proc.wait(timeout=20) == 0
    finally:
        proc.kill()


@pytest.mark.parametrize(
    ("override", "message"),
    [({"AGENT_DESKTOP_TOKEN": "short"}, "AGENT_DESKTOP_TOKEN"), ({"AGENT_PARENT_PID": ""}, "AGENT_PARENT_PID")],
)
def test_refuses_bad_env(tmp_path, parent, override, message):
    proc, _ = _start(tmp_path, parent.pid, **override)
    assert proc.wait(timeout=30) != 0
    assert message in (tmp_path / "stderr.log").read_text("utf-8", "replace")


@pytest.mark.skipif(not (RUNTIME / "models").is_dir(), reason="нет build/runtime/models")
def test_docling_in_subprocess(tmp_path, parent):
    """Встроенный PDF разбирается без сети: таблица и заголовки на месте."""
    proc, lines = _start(tmp_path, parent.pid, AGENT_RUNTIME_DIR=str(RUNTIME))
    try:
        port = _wait_ready(lines)
        r = httpx.post(
            f"http://127.0.0.1:{port}/api/diagnostics/docling",
            headers={"Authorization": f"Bearer {TOKEN}"},
            json={},
            timeout=300,
        )
        assert r.status_code == 200, r.text
        md = r.json()["markdown"]
        assert "## 2. Результаты замеров" in md
        assert "| С реранкером, 3 файла  | 0,97" in md
    finally:
        proc.kill()
