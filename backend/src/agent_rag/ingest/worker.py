"""Отдельный процесс: разобрать одно вложение.

    python -m agent_rag.ingest.worker <папка вложения>

В папке — `job.json` (имя, тип) и `source.<расширение>`. Результат —
`document.md` и `result.json` (готово или ошибка с понятной причиной).
Отдельный процесс, потому что docling с torch занимает гигабайт-два памяти и
держит процессор (Dev/ARCHITECTURE.md, «Процессы»): в процессе бэкенда он
заблокировал бы чат. Окружение (папка данных, ключ, модели) — от бэкенда.
Лог — в stderr: бэкенд пишет его строки в свой app.log (два процесса в один
файл с ротацией на Windows не пишут).
"""

from __future__ import annotations

import json
import logging
import os
import sys
import traceback
from dataclasses import asdict
from pathlib import Path


def run(job_dir: Path) -> dict:
    from agent_rag.ingest.convert import Vision, convert
    from agent_rag.ingest.detect import UnsupportedFile
    from agent_rag.settings import Settings

    job = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
    source = job_dir / job["source"]
    settings = Settings()
    runtime = os.environ.get("AGENT_RUNTIME_DIR")
    models = Path(runtime) / "models" if runtime else None
    vision = Vision(settings) if settings.llm_api_key is not None else None
    try:
        result = convert(source, job["kind"], settings, models, vision)
    except UnsupportedFile as error:
        return {"status": "error", "error": str(error)}
    except Exception as error:
        traceback.print_exc()
        return {"status": "error", "error": f"не удалось разобрать файл ({type(error).__name__}: {error})"}
    if not result.markdown.strip():
        return {"status": "error", "error": "в файле не нашлось текста"}
    (job_dir / "document.md").write_text(result.markdown, encoding="utf-8", newline="\n")
    info = asdict(result)
    del info["markdown"]
    return {"status": "ready", "chars": len(result.markdown), **info}


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    os.environ.setdefault("HF_HUB_OFFLINE", "1")  # модели docling — только из папки сборки
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr, format="%(levelname)s %(name)s: %(message)s")
    job_dir = Path(sys.argv[1])
    result = run(job_dir)
    tmp = job_dir / "result.json.tmp"
    tmp.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(job_dir / "result.json")


if __name__ == "__main__":
    main()
