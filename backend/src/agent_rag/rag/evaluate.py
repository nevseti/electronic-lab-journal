"""Замер качества поиска на эталоне.

Для каждого вопроса известны правильный файл и строки ответа. Считаем две
группы метрик.

Ранжирование — на каком месте правильный файл:
- hit@k — доля вопросов, где правильный файл в первых k;
- MRR — среднее 1/место (0, если файл не нашёлся вовсе). Чувствует сдвиг
  с третьего места на первое, которого hit@5 не заметит, — это нужно,
  чтобы увидеть эффект реранкера;
- отрыв — сходство правильного файла минус сходство лучшего неправильного
  (минус — неправильный выше). В отличие от hit@1, не упирается в потолок:
  видно, приблизилась правка к ошибке или отдалилась. Сравнивать отрыв
  можно только при одной и той же шкале оценок — у реранкера она своя.

Выдача — что реально получит модель после small-to-big и лимита символов:
- ответ в выдаче — доля вопросов, где все строки ответа есть в тексте.
  Правильный файл на первом месте ещё не значит, что в выдаче оказался
  нужный раздел длинного файла;
- символов в выдаче — сколько текста уходит в промпт. Цена за контекст.
"""

import re
import statistics
import time
from dataclasses import dataclass
from pathlib import Path

import yaml

from agent_rag.notes import normalize
from agent_rag.rag.search import FileHit, Fragment, Searcher


@dataclass(frozen=True)
class Question:
    text: str
    file: str
    answers: tuple[str, ...]  # все должны найтись в выдаче
    trap: str = ""


@dataclass(frozen=True)
class Outcome:
    question: Question
    rank: int | None  # место правильного файла, с 1; None — не нашёлся
    ranking: list[FileHit]
    fragments: list[Fragment]
    seconds: float = 0.0  # время поиска: реранкер — это ещё один сетевой вызов на каждый поиск

    @property
    def margin(self) -> float | None:
        right = next((h.score for h in self.ranking if h.path == self.question.file), None)
        wrong = next((h.score for h in self.ranking if h.path != self.question.file), None)
        if right is None or wrong is None:
            return None
        return right - wrong

    @property
    def missing_answers(self) -> list[str]:
        text = comparable("\n".join(f.text for f in self.fragments))
        return [a for a in self.question.answers if comparable(a) not in text]

    @property
    def chars(self) -> int:
        return sum(len(f.text) for f in self.fragments)


@dataclass(frozen=True)
class Report:
    outcomes: list[Outcome]

    def hit_at(self, k: int) -> float:
        return sum(1 for o in self.outcomes if o.rank and o.rank <= k) / len(self.outcomes)

    def mrr(self) -> float:
        return sum(1 / o.rank for o in self.outcomes if o.rank) / len(self.outcomes)

    def margins(self) -> list[float]:
        return [o.margin for o in self.outcomes if o.margin is not None]

    def answer_rate(self) -> float:
        return sum(1 for o in self.outcomes if not o.missing_answers) / len(self.outcomes)

    def mean_chars(self) -> float:
        return sum(o.chars for o in self.outcomes) / len(self.outcomes)

    def seconds(self) -> list[float]:
        return sorted(o.seconds for o in self.outcomes)


def comparable(text: str) -> str:
    """Для сравнения строк ответа: без регистра, неразрывных пробелов и лишних пробелов."""
    text = normalize(text).replace("\u00a0", " ").replace("\u202f", " ")
    return re.sub(r"\s+", " ", text).strip().casefold()


def load_questions(path: Path, corpus: Path) -> list[Question]:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    questions = []
    for item in raw:
        answers = item["answer"]
        answers = (answers,) if isinstance(answers, str) else tuple(answers)
        questions.append(Question(item["q"], item["file"], answers, item.get("trap", "")))

    # Опечатка в пути или в строке ответа дала бы молчаливый «промах»
    # и испортила бы цифру — проверяем эталон до замера.
    problems = []
    for q in questions:
        file = corpus / q.file
        if not file.is_file():
            problems.append(f"нет файла {q.file}")
            continue
        text = comparable(file.read_text(encoding="utf-8"))
        problems += [f"в {q.file} нет строки ответа {a!r}" for a in q.answers if comparable(a) not in text]
    if problems:
        raise ValueError(f"эталон {path} с ошибками:\n  " + "\n  ".join(problems))
    return questions


async def evaluate(searcher: Searcher, questions: list[Question]) -> Report:
    outcomes = []
    for question in questions:
        started = time.perf_counter()
        ranking = await searcher.rank_files(question.text)
        seconds = time.perf_counter() - started
        paths = [hit.path for hit in ranking]
        rank = paths.index(question.file) + 1 if question.file in paths else None
        outcomes.append(Outcome(question, rank, ranking, searcher.fragments(ranking), seconds))
    return Report(outcomes)


def format_report(report: Report) -> str:
    lines = ["место  отрыв  ответ  вопрос"]
    for o in report.outcomes:
        place = f"{o.rank:>2}" if o.rank else " —"
        mark = "  " if o.rank == 1 else "✗ "
        margin = f"{o.margin:+.3f}" if o.margin is not None else "   —  "
        answer = "  да " if not o.missing_answers else "  НЕТ"
        lines.append(f" {place} {mark}{margin} {answer}  {o.question.text}")
        if o.rank != 1:
            top = ", ".join(f"{h.path} ({h.score:.2f})" for h in o.ranking[:3])
            lines.append(f"                     нужен {o.question.file}; первые: {top}")
        if o.missing_answers:
            lines.append(f"                     в выдаче нет: {', '.join(o.missing_answers)}")
    margins = report.margins()
    lines.append("")
    lines.append(
        f"hit@1 = {report.hit_at(1):.2f}   hit@3 = {report.hit_at(3):.2f}   "
        f"hit@5 = {report.hit_at(5):.2f}   MRR = {report.mrr():.3f}"
    )
    if margins:
        lines.append(
            f"отрыв: средний {sum(margins) / len(margins):+.3f}, минимальный {min(margins):+.3f}"
        )
    lines.append(
        f"ответ в выдаче = {report.answer_rate():.2f}   "
        f"символов в выдаче в среднем {report.mean_chars():.0f}"
    )
    seconds = report.seconds()
    # Медиана, а не среднее: один холодный старт модели на эндпоинте съел бы всю цифру.
    lines.append(f"время поиска: медиана {statistics.median(seconds):.2f} с, максимум {seconds[-1]:.2f} с")
    return "\n".join(lines)
