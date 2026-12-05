"""Разбор вложения в Markdown. Выполняется в отдельном процессе (worker.py).

Кто что разбирает — по замеру этапа 4 (Dev/MEASUREMENTS.md):

- PDF — docling (текстовый слой, разметка страницы, таблицы; локальные модели,
  без сети). Страница, на которой текста почти нет (скан), рендерится
  pypdfium2 — той же библиотекой, что у docling, — и уходит модели со
  зрением сжатым JPEG. Постранично: в смешанном PDF сканы читает модель, а
  остальное — docling.
- DOCX, PPTX, XLSX, HTML — docling (структура файла, без моделей).
- Фото — модель напрямую, JPEG. Через docling (VlmPipeline) то же выходило
  в 3–4 раза дольше: он всегда шлёт картинку PNG без сжатия (в 5,6 раза
  тяжелее), а по сети это и есть время.
- Markdown и текст — как есть.
"""

from __future__ import annotations

import base64
import io
import time
from dataclasses import dataclass, field
from pathlib import Path

from agent_rag.ingest.detect import UnsupportedFile
from agent_rag.settings import IngestSettings, RequestProfile, Settings

PROMPTS = Path(__file__).parent / "prompts"


@dataclass
class Converted:
    markdown: str
    method: str                 # docling | docling+vlm | vlm | text
    pages: int = 0
    vlm_pages: list[int] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    seconds: float = 0.0


class Vision:
    """Модель со зрением — та же чат-модель, с параметрами активного профиля."""

    def __init__(self, settings: Settings):
        from openai import OpenAI

        cfg: IngestSettings = settings.ingest
        profile: RequestProfile = settings.profile
        self._client = OpenAI(base_url=settings.llm.base_url, api_key=settings.api_key,
                              timeout=cfg.vlm_timeout_s, max_retries=settings.llm.max_retries)
        self._model = settings.llm.chat_model
        self._side = cfg.vlm_image_side
        self._params: dict = {"max_tokens": cfg.vlm_max_tokens}
        for name in ("temperature", "top_p", "presence_penalty"):
            if (value := getattr(profile, name)) is not None:
                self._params[name] = value
        extra: dict = {"chat_template_kwargs": {"enable_thinking": False}}
        if profile.top_k:
            extra["top_k"] = profile.top_k
        if profile.repetition_penalty is not None:
            extra["repetition_penalty"] = profile.repetition_penalty
        self._params["extra_body"] = extra

    def read(self, image, prompt_name: str) -> str:
        """Картинку (PIL) — модели: уменьшить, сжать в JPEG, получить Markdown."""
        img = image.convert("RGB")
        img.thumbnail((self._side, self._side))
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=85)
        url = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()
        prompt = (PROMPTS / f"{prompt_name}.md").read_text(encoding="utf-8").strip()
        reply = self._client.chat.completions.create(
            model=self._model,
            messages=[{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": url}},
                {"type": "text", "text": prompt},
            ]}],
            **self._params,
        )
        text = (reply.choices[0].message.content or "").strip()
        # модель иногда заворачивает ответ в ```markdown … ```
        if text.startswith("```"):
            text = text.split("\n", 1)[1] if "\n" in text else ""
            text = text.rsplit("```", 1)[0].strip()
        return text


def convert(path: Path, kind: str, settings: Settings, models_dir: Path | None, vision: Vision | None) -> Converted:
    started = time.perf_counter()
    if kind == "pdf":
        result = _pdf(path, settings.ingest, models_dir, vision)
    elif kind == "image":
        result = _image(path, vision)
    elif kind in ("docx", "pptx", "xlsx", "html"):
        result = _docling_simple(path, kind)
    elif kind in ("markdown", "text"):
        result = Converted(path.read_bytes().decode("utf-8-sig", errors="replace").replace("\r\n", "\n"), "text")
    else:
        raise UnsupportedFile(f"не знаю, как разобрать {kind}")
    result.markdown = result.markdown.strip() + "\n"
    result.seconds = round(time.perf_counter() - started, 2)
    return result


def _image(path: Path, vision: Vision | None) -> Converted:
    if vision is None:
        raise UnsupportedFile("фото читает модель, а ключа модели нет — введите его в настройках")
    from PIL import Image, ImageOps
    import pillow_heif

    pillow_heif.register_heif_opener()  # фото с iPhone — HEIC
    with Image.open(path) as img:
        img = ImageOps.exif_transpose(img)  # телефон пишет поворот в EXIF, а не в пиксели
        text = vision.read(img, "photo")
    return Converted(text, "vlm", pages=1, vlm_pages=[1])


def _pdf(path: Path, cfg: IngestSettings, models_dir: Path | None, vision: Vision | None) -> Converted:
    import pypdfium2 as pdfium

    pdf = pdfium.PdfDocument(str(path))
    try:
        pages = len(pdf)
        if pages > cfg.max_pages:
            raise UnsupportedFile(f"в PDF {pages} страниц, больше {cfg.max_pages} — разбор занял бы слишком долго")
        doc = _docling_pdf(path, models_dir)
        texts = [doc.export_to_markdown(page_no=n) for n in range(1, pages + 1)]
        scans = [n for n, text in enumerate(texts, 1) if len(text.strip()) < cfg.scan_page_min_chars]
        warnings: list[str] = []
        read: list[int] = []
        if scans and vision is None:
            warnings.append(f"страницы-сканы {_ranges(scans)} не прочитаны: нужен ключ модели")
        elif scans:
            if len(scans) > cfg.max_vlm_pages:
                warnings.append(f"сканов {len(scans)} — модель прочитала первые {cfg.max_vlm_pages}")
            for n in scans[: cfg.max_vlm_pages]:
                page = pdf[n - 1]
                # ~150 dpi по длинной стороне A4 — достаточно для текста, дальше уменьшит Vision
                image = page.render(scale=150 / 72).to_pil()
                texts[n - 1] = vision.read(image, "page")
                read.append(n)
    finally:
        pdf.close()
    if len(texts) == 1:
        markdown = texts[0]
    else:
        markdown = "\n\n".join(f"<!-- страница {n} -->\n{text.strip()}" for n, text in enumerate(texts, 1) if text.strip())
    method = "docling+vlm" if read else "docling"
    return Converted(markdown, method, pages=pages, vlm_pages=read, warnings=warnings)


def _docling_pdf(path: Path, models_dir: Path | None):
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import PdfPipelineOptions
    from docling.document_converter import DocumentConverter, PdfFormatOption

    options = PdfPipelineOptions(
        artifacts_path=str(models_dir) if models_dir else None,
        do_ocr=False,  # сканы читает модель со зрением — лучше OCR на русском (замер этапа 4)
        do_table_structure=True,
    )
    converter = DocumentConverter(format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=options)})
    return converter.convert(path).document


def _docling_simple(path: Path, kind: str) -> Converted:
    from docling.document_converter import DocumentConverter

    # docling узнаёт формат по расширению — во входящих файл лежит с расширением
    # своего настоящего типа (store.py), а не того, что было в имени
    return Converted(DocumentConverter().convert(path).document.export_to_markdown(), "docling")


def _ranges(pages: list[int]) -> str:
    return ", ".join(str(p) for p in pages[:10]) + ("…" if len(pages) > 10 else "")
