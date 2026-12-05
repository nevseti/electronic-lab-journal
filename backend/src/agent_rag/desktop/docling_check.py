"""Отдельный процесс: разобрать PDF docling'ом и вывести JSON в stdout.

    python -m agent_rag.desktop.docling_check файл.pdf папка_моделей

Отдельный процесс — потому что docling с torch занимает гигабайт-два памяти и
держит процессор; в процессе бэкенда он заблокировал бы чат (Dev/ARCHITECTURE.md,
«Процессы»). Этап 4 превратит это в воркер вложений.
"""

from __future__ import annotations

import json
import os
import sys
import time


def main(pdf: str, models: str) -> None:
    # Модели лежат в папке сборки; в интернет за ними не ходим никогда.
    os.environ["HF_HUB_OFFLINE"] = "1"
    started = time.perf_counter()
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import PdfPipelineOptions
    from docling.document_converter import DocumentConverter, PdfFormatOption

    imported = time.perf_counter()
    options = PdfPipelineOptions(
        artifacts_path=models,
        do_ocr=False,  # OCR или модель со зрением для сканов — решает этап 4
        do_table_structure=True,
    )
    converter = DocumentConverter(
        format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=options)}
    )
    result = converter.convert(pdf)
    done = time.perf_counter()
    json.dump(
        {
            "status": str(result.status.value),
            "import_s": round(imported - started, 2),
            "convert_s": round(done - imported, 2),
            "markdown": result.document.export_to_markdown(),
        },
        sys.stdout,
        ensure_ascii=False,
    )


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main(sys.argv[1], sys.argv[2])
