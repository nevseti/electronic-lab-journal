import pytest

from agent_rag.rag.chunker import chunk_text

SIZE, OVERLAP = 200, 40


def texts(body, chunks):
    return [body[c.start : c.end] for c in chunks]


def paragraph(word: str, n: int) -> str:
    return " ".join([word] * n) + "."


def test_chunk_is_exact_trimmed_substring():
    body = "\n\n  Первый абзац.  \n\nВторой абзац.\n\n"
    chunks = chunk_text(body, SIZE, OVERLAP)
    for text in texts(body, chunks):
        assert text == text.strip() and text


def test_headings_make_sections_with_path():
    body = "Вступление.\n\n## Коля\n\n### Детство\n\nРос в Туле.\n\n## Маша\n\nЖивёт в Москве.\n"
    chunks = chunk_text(body, SIZE, OVERLAP)

    assert [c.heading for c in chunks] == ["", "Коля › Детство", "Маша"]
    # «## Коля» без своего текста отдельным чанком не становится
    assert texts(body, chunks)[1] == "### Детство\n\nРос в Туле."


def test_hash_inside_code_block_is_not_a_heading():
    body = "## Скрипт\n\n```bash\n# установить зависимости\npip install x\n```\n"
    chunks = chunk_text(body, SIZE, OVERLAP)
    assert [c.heading for c in chunks] == ["Скрипт"]


def test_long_section_splits_on_paragraphs_with_overlap():
    paragraphs = [paragraph(f"слово{i}", 12) for i in range(6)]  # по ~90 символов
    body = "## Раздел\n\n" + "\n\n".join(paragraphs)
    chunks = chunk_text(body, SIZE, OVERLAP)

    assert len(chunks) > 1
    for chunk in chunks:
        assert chunk.end - chunk.start <= SIZE
        assert body[chunk.end - 1] == "."  # режем по концу абзаца, а не посреди
    for prev, nxt in zip(chunks, chunks[1:]):
        assert nxt.start < prev.end  # соседние окна раздела перекрываются


def test_no_overlap_between_sections():
    body = "## А\n\n" + paragraph("альфа", 30) + "\n\n## Б\n\n" + paragraph("бета", 30)
    chunks = chunk_text(body, SIZE, OVERLAP)
    first_b = next(c for c in chunks if c.heading == "Б")
    last_a = [c for c in chunks if c.heading == "А"][-1]
    assert last_a.end <= first_b.start


def test_huge_paragraph_splits_between_words():
    body = paragraph("длинноеслово", 80)  # один абзац без переносов, ~1000 символов
    chunks = chunk_text(body, SIZE, OVERLAP)

    assert len(chunks) > 1
    for chunk in chunks:
        assert chunk.end - chunk.start <= SIZE
        assert chunk.start == 0 or body[chunk.start - 1] == " "
        assert chunk.end == len(body) or body[chunk.end] == " "


@pytest.mark.parametrize("overlap", [0, 99, 150, 199])
def test_always_makes_progress(overlap):
    body = "x" * 1000  # ни одного разделителя: худший случай
    chunks = chunk_text(body, SIZE, overlap)
    assert chunks[-1].end == len(body)
    assert all(a.start < b.start for a, b in zip(chunks, chunks[1:]))


def test_every_word_is_covered():
    body = "Вступление без заголовка.\n\n## Раздел\n\n" + "\n\n".join(
        paragraph(f"w{i}", 15) for i in range(10)
    )
    chunks = chunk_text(body, SIZE, OVERLAP)
    covered = set()
    for chunk in chunks:
        covered.update(range(chunk.start, chunk.end))
    missing = "".join(ch for i, ch in enumerate(body) if i not in covered)
    assert missing.strip() == ""


def test_empty_body_gives_no_chunks():
    assert chunk_text("", SIZE, OVERLAP) == []
    assert chunk_text("  \n\n ", SIZE, OVERLAP) == []
