import datetime

from agent_rag.notes import parse, tags


def test_frontmatter_is_separated_from_body():
    note = parse("---\nsummary: Коля\ntags:\n  - друзья\n---\n\n## Коля\n")
    assert note.meta == {"summary": "Коля", "tags": ["друзья"]}
    assert note.body == "\n## Коля\n"
    assert note.meta_error is None


def test_no_frontmatter_means_whole_text_is_body():
    note = parse("## Просто заметка\n")
    assert note.meta == {} and note.body == "## Просто заметка\n"


def test_bom_and_windows_newlines_are_normalized():
    note = parse("﻿---\r\nsummary: x\r\n---\r\nтекст\r\n")
    assert note.meta == {"summary": "x"}
    assert note.body == "текст\n"


def test_unclosed_fence_is_not_frontmatter():
    text = "---\nэто просто черта в начале\nи текст дальше\n"
    assert parse(text).body == text


def test_broken_yaml_gives_error_and_keeps_body():
    note = parse("---\nsummary: [незакрытая скобка\n---\nтекст\n")
    assert note.meta == {}
    assert note.meta_error
    assert note.body == "текст\n"


def test_yaml_that_is_not_a_mapping_is_an_error():
    note = parse("---\n- просто список\n---\nтекст\n")
    assert note.meta == {} and note.meta_error


def test_dates_are_parsed_as_dates():
    assert parse("---\ncreated: 2026-09-18\n---\n").meta["created"] == datetime.date(2026, 9, 18)


def test_tags_accept_list_or_single_string():
    assert tags({"tags": ["a", "b"]}) == ["a", "b"]
    assert tags({"tags": "друзья"}) == ["друзья"]
    assert tags({}) == []


# --- запись ---

from agent_rag.notes import (  # noqa: E402
    CALLOUT_HEADER,
    add_original,
    callout_span,
    merge_meta,
    render,
    split_callout,
    stamp,
    with_callout,
)

TODAY = datetime.date(2026, 9, 19)


def test_merge_keeps_unknown_fields_and_null_deletes():
    old = {"birthday": "14 марта", "tags": ["a"], "ошибка": "x"}
    merged = merge_meta(old, {"tags": ["друзья"], "ошибка": None})
    assert merged == {"birthday": "14 марта", "tags": ["друзья"]}


def test_stamp_puts_code_fields_first_and_ignores_model_versions():
    meta = stamp({"summary": "s", "updated": "подделка", "session": "чужая"},
                 today=TODAY, session="S", created=datetime.date(2026, 9, 2))
    assert list(meta) == ["created", "updated", "session", "summary"]
    assert meta["updated"] == TODAY and meta["session"] == "S"


def test_stamp_does_not_invent_created():
    assert "created" not in stamp({}, today=TODAY, session="S", created=None)


def test_render_quotes_colon_and_indents_lists():
    text = render({"tags": ["друзья"], "summary": "Коля: однокурсник"}, "## Коля\n")
    assert "tags:\n  - друзья\n" in text
    assert parse(text).meta["summary"] == "Коля: однокурсник"  # двоеточие не сломало YAML
    assert text.endswith("---\n\n## Коля\n")


def test_render_never_writes_yaml_anchors():
    # created и updated нового файла — один и тот же объект даты
    text = render(stamp({}, today=TODAY, session="S", created=TODAY), "текст")
    assert "&id" not in text and "*id" not in text
    assert "created: 2026-09-19\nupdated: 2026-09-19\n" in text


def test_originals_accumulate_in_one_callout_without_duplicates():
    callout = add_original(None, "первое\nв две строки")
    callout = add_original(callout, "второе")
    callout = add_original(callout, "второе")  # та же реплика второй раз за ход
    assert callout == f"{CALLOUT_HEADER}\n> первое\n> в две строки\n>\n> второе"


def test_callout_moves_to_the_end_and_text_after_it_survives():
    body = f"## А\n\n{CALLOUT_HEADER}\n> старое\n\n## Б — дописано руками после блока\n"
    rest, callout = split_callout(body)
    assert "## Б" in rest and callout.endswith("> старое")
    assert with_callout(rest, add_original(callout, "новое")).endswith("> старое\n>\n> новое\n")


def test_callout_span_covers_header_and_quoted_lines_only():
    text = f"текст\n{CALLOUT_HEADER}\n> раз\n>\n> два\nпосле\n"
    start, end = callout_span(text)
    assert text[start:end] == f"{CALLOUT_HEADER}\n> раз\n>\n> два\n"
