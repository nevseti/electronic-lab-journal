from pathlib import Path

import pytest

from agent_rag.rag.evaluate import Outcome, Question, Report, comparable, load_questions
from agent_rag.rag.search import FileHit, Fragment

ROOT = Path(__file__).resolve().parents[2]  # корень репозитория: там eval/


def test_committed_eval_set_is_consistent():
    # Каждый путь существует, каждая строка ответа есть в правильном файле.
    specification = ROOT / "eval/questions.yaml"
    if not specification.is_file():
        pytest.skip("нужен отдельный набор вопросов и заметок")
    questions = load_questions(specification, ROOT / "eval/corpus")
    assert len(questions) >= 20
    assert any(len(q.answers) > 1 for q in questions)  # есть составные вопросы


def test_answer_matching_ignores_case_and_odd_spaces():
    assert comparable("Вышло\u00a07 400\n") == "вышло 7 400"
    assert comparable("Ключи   весь\nдень") == "ключи весь день"


def write_eval(tmp_path, yaml_text, files):
    corpus = tmp_path / "corpus"
    for rel, text in files.items():
        (corpus / rel).parent.mkdir(parents=True, exist_ok=True)
        (corpus / rel).write_text(text, encoding="utf-8")
    questions = tmp_path / "q.yaml"
    questions.write_text(yaml_text, encoding="utf-8")
    return questions, corpus


def test_single_answer_and_list_both_load(tmp_path):
    questions, corpus = write_eval(
        tmp_path,
        "- {q: где, file: a.md, answer: Серпухов}\n- {q: что, file: a.md, answer: [Серпухов, мёд]}\n",
        {"a.md": "живёт в Серпухове, держит мёд"},
    )
    loaded = load_questions(questions, corpus)
    assert [q.answers for q in loaded] == [("Серпухов",), ("Серпухов", "мёд")]


@pytest.mark.parametrize(
    ("yaml_text", "problem"),
    [
        ("- {q: где, file: нет.md, answer: x}\n", "нет файла нет.md"),
        ("- {q: где, file: a.md, answer: Подольск}\n", "нет строки ответа 'Подольск'"),
    ],
)
def test_broken_eval_set_is_rejected_before_measuring(tmp_path, yaml_text, problem):
    questions, corpus = write_eval(tmp_path, yaml_text, {"a.md": "живёт в Серпухове"})
    with pytest.raises(ValueError, match=problem):
        load_questions(questions, corpus)


def outcome(answers, fragment_texts, ranking):
    question = Question("вопрос", "right.md", tuple(answers))
    fragments = [Fragment(path, 0.5, text, False) for path, text in fragment_texts]
    hits = [FileHit(path, score, ((0, score),)) for path, score in ranking]
    rank = next((i + 1 for i, h in enumerate(hits) if h.path == "right.md"), None)
    return Outcome(question, rank, hits, fragments)


def test_answer_counts_only_if_every_part_is_in_output():
    full = outcome(["эчпочмак", "18 000"], [("right.md", "эчпочмак … 18 000")], [("right.md", 0.5)])
    half = outcome(["эчпочмак", "18 000"], [("right.md", "эчпочмак")], [("right.md", 0.5)])

    assert full.missing_answers == [] and half.missing_answers == ["18 000"]
    report = Report([full, half])
    assert report.answer_rate() == 0.5
    assert report.mean_chars() == (len("эчпочмак … 18 000") + len("эчпочмак")) / 2


def test_right_file_first_but_answer_missing_is_still_a_miss():
    # Файл на первом месте, но в выдаче не тот раздел: hit@1 этого не видит.
    o = outcome(["7 400"], [("right.md", "## Гарнитур\n145 000")], [("right.md", 0.49), ("x.md", 0.40)])
    report = Report([o])
    assert report.hit_at(1) == 1.0 and report.answer_rate() == 0.0


def test_margin_is_negative_when_wrong_file_wins():
    o = outcome(["x"], [], [("wrong.md", 0.50), ("right.md", 0.45)])
    assert o.rank == 2 and o.margin == pytest.approx(-0.05)
