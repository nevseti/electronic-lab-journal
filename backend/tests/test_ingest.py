"""Вложения: тип по содержимому и разбор — без сети (модель со зрением подменена).

Файлы — настоящие, из эталона eval/attachments (их генерирует make_fixtures.py).
"""

from pathlib import Path

import pytest

from agent_rag.ingest.convert import convert
from agent_rag.ingest.detect import UnsupportedFile, detect_kind
from agent_rag.settings import Settings

ROOT = Path(__file__).resolve().parents[2]
FILES = ROOT / "eval" / "attachments"
MODELS = ROOT / "build" / "runtime" / "models"
needs_models = pytest.mark.skipif(not MODELS.is_dir(), reason="нет build/runtime/models")


@pytest.mark.parametrize(("name", "kind"), [
    ("отчёт-практика.pdf", "pdf"), ("скан-договор.pdf", "pdf"), ("фото-чек.jpg", "image"),
    ("фото-экрана.webp", "image"), ("фото-iphone.heic", "image"), ("рецепт-сырники.docx", "docx"),
    ("встреча-презентация.pptx", "pptx"), ("расходы-квартал.xlsx", "xlsx"), ("статья-obsidian.html", "html"),
    ("битый.pdf", "text"),  # расширение врёт — внутри текст
])
def test_kind_by_content(name, kind):
    assert detect_kind(FILES / name, name) == kind


def test_kind_ignores_misleading_extension(tmp_path):
    fake = tmp_path / "отчёт.txt"
    fake.write_bytes((FILES / "отчёт-практика.pdf").read_bytes())
    assert detect_kind(fake, "отчёт.txt") == "pdf"
    page = tmp_path / "страница"
    page.write_text("<!DOCTYPE html><html><body>привет</body></html>", encoding="utf-8")
    assert detect_kind(page, "страница") == "html"


@pytest.mark.parametrize(("data", "message"), [
    (b"PK\x03\x04" + b"\x00" * 100, "ZIP"),
    (bytes(range(256)) * 4, "двоичный"),
])
def test_unsupported_files_are_refused_with_reason(tmp_path, data, message):
    path = tmp_path / "x.bin"
    path.write_bytes(data)
    with pytest.raises(UnsupportedFile, match=message):
        detect_kind(path, "x.bin")


class FakeVision:
    """Вместо модели со зрением: помнит, что ей показали."""

    def __init__(self):
        self.calls = []

    def read(self, image, prompt_name):
        self.calls.append((prompt_name, image.size))
        return f"ТЕКСТ ОТ МОДЕЛИ ({prompt_name})"


@pytest.fixture
def settings(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AGENT_DATA_DIR", raising=False)
    return Settings(_env_file=None, llm_api_key="k")


@needs_models
def test_text_pdf_is_docling_only(settings, tmp_path):
    vision = FakeVision()
    result = convert(FILES / "отчёт-практика.pdf", "pdf", settings, MODELS, vision)
    assert result.method == "docling" and vision.calls == []
    assert "| С реранкером, 3 файла" in result.markdown


@needs_models
def test_scanned_page_goes_to_the_model(settings):
    vision = FakeVision()
    result = convert(FILES / "скан-договор.pdf", "pdf", settings, MODELS, vision)
    assert result.method == "docling+vlm" and result.vlm_pages == [1]
    assert vision.calls[0][0] == "page"
    assert "ТЕКСТ ОТ МОДЕЛИ (page)" in result.markdown


@needs_models
def test_scan_without_key_is_a_warning_not_a_crash(settings):
    result = convert(FILES / "скан-договор.pdf", "pdf", settings, MODELS, None)
    assert result.method == "docling" and "нужен ключ" in result.warnings[0]


def test_photo_goes_to_the_model_downscaled(settings):
    vision = FakeVision()
    result = convert(FILES / "фото-iphone.heic", "image", settings, MODELS, vision)  # HEIC — через pillow-heif
    assert result.method == "vlm" and result.markdown.startswith("ТЕКСТ ОТ МОДЕЛИ (photo)")
    assert vision.calls[0][0] == "photo"


def test_photo_without_key_is_a_clear_error(settings):
    with pytest.raises(UnsupportedFile, match="ключ"):
        convert(FILES / "фото-чек.jpg", "image", settings, MODELS, None)


def test_real_vision_downscales_and_sends_jpeg(settings, monkeypatch):
    """Настоящий Vision: картинка уменьшается до vlm_image_side и уходит JPEG'ом с промптом."""
    from PIL import Image

    from agent_rag.ingest import convert as convert_mod

    sent = {}

    class FakeCompletions:
        def create(self, **kw):
            sent.update(kw)
            from types import SimpleNamespace
            msg = SimpleNamespace(content="```markdown\nЧЕК\n```")
            return SimpleNamespace(choices=[SimpleNamespace(message=msg)])

    vision = convert_mod.Vision(settings)
    vision._client = type("C", (), {"chat": type("Ch", (), {"completions": FakeCompletions()})()})()
    text = vision.read(Image.new("RGB", (4000, 3000), "white"), "photo")
    assert text == "ЧЕК"  # обёртка ```markdown снята
    image_part, text_part = sent["messages"][0]["content"]
    assert image_part["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert "Перепиши весь текст" in text_part["text"]
    assert sent["extra_body"]["chat_template_kwargs"] == {"enable_thinking": False}
    assert sent["temperature"] == 0.2 and sent["max_tokens"] == settings.ingest.vlm_max_tokens
    import base64
    import io
    raw = base64.b64decode(image_part["image_url"]["url"].split(",", 1)[1])
    assert max(Image.open(io.BytesIO(raw)).size) == settings.ingest.vlm_image_side


def test_office_formats_through_docling(settings):
    docx = convert(FILES / "рецепт-сырники.docx", "docx", settings, None, None)
    assert docx.method == "docling" and "творог 5% — 500 г" in docx.markdown
    xlsx = convert(FILES / "расходы-квартал.xlsx", "xlsx", settings, None, None)
    assert "21400" in xlsx.markdown


def test_too_many_pages_refused(settings):
    small = settings.ingest.model_copy(update={"max_pages": 5})
    long_settings = settings.model_copy(update={"ingest": small})
    with pytest.raises(UnsupportedFile, match="страниц"):
        convert(FILES / "длинный-отчёт.pdf", "pdf", long_settings, MODELS, None)
