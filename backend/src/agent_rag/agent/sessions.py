"""Сессии разговора на диске.

    chat/<user_id>/                 user_id включает канал: tg-123456, web-local, console-local
        current                     UUID текущей сессии (Telegram и консоль продолжают её)
        <uuid>/session.json         {"id", "user_id", "created_at"}
        <uuid>/turns.jsonl          ход = строка JSON; хранится бессрочно
        <uuid>/undo.jsonl           отменённые ходы: номер, время, коммит отмены
        <uuid>/tools/0001.json      полные вызовы тулзов хода — для отладки; удаляются через 30 дней

Отмена пишется отдельным файлом, а не правкой turns.jsonl: переписку только
дописываем, не переписываем — оборвись запись посередине, потеряется одна
строка, а не вся история.

Полные результаты тулзов лежат отдельно от переписки: в историю для модели
они не идут (иначе промпт раздувается), а для разбора «почему агент так
ответил» нужны целиком.
"""

import datetime
import json
import re
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path

_USER_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


@dataclass(frozen=True)
class ToolCallRecord:
    name: str
    arg: str  # главный аргумент: путь или запрос
    ok: bool


@dataclass(frozen=True)
class Turn:
    n: int
    at: str
    user: str
    answer: str
    sources: list[str] = field(default_factory=list)
    changed_files: list[str] = field(default_factory=list)
    tools: list[ToolCallRecord] = field(default_factory=list)
    commits: list[str] = field(default_factory=list)  # коммиты агента за ход — для «Отменить»
    # вложения хода: {"name": имя у пользователя, "path": куда сохранён оригинал или None}
    attachments: list[dict] = field(default_factory=list)

    @classmethod
    def from_json(cls, data: dict) -> "Turn":
        tools = [ToolCallRecord(**t) for t in data.get("tools", [])]
        return cls(**{**data, "tools": tools})


@dataclass(frozen=True)
class UndoRecord:
    n: int          # номер отменённого хода
    at: str
    commit: str | None  # коммит отмены; None — откатывать было нечего
    files: list[str]


@dataclass(frozen=True)
class SessionInfo:
    """Строка списка чатов: для веба, где пользователь сам выбирает разговор."""

    id: str
    created_at: str
    updated_at: str  # время последнего хода, у пустого чата — время создания
    title: str       # первое сообщение пользователя; у пустого чата — пусто
    turns: int


class Session:
    def __init__(self, directory: Path, user_id: str):
        self.dir = directory
        self.id = directory.name
        self.user_id = user_id

    def info(self) -> SessionInfo:
        created_at = json.loads((self.dir / "session.json").read_text(encoding="utf-8"))["created_at"]
        turns = self.turns()
        return SessionInfo(
            id=self.id,
            created_at=created_at,
            updated_at=turns[-1].at if turns else created_at,
            title=turns[0].user if turns else "",
            turns=len(turns),
        )

    def turns(self) -> list[Turn]:
        path = self.dir / "turns.jsonl"
        if not path.exists():
            return []
        lines = path.read_text(encoding="utf-8").splitlines()
        return [Turn.from_json(json.loads(line)) for line in lines if line.strip()]

    def append(self, turn: Turn) -> None:
        with (self.dir / "turns.jsonl").open("a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(asdict(turn), ensure_ascii=False) + "\n")

    def undone(self) -> dict[int, UndoRecord]:
        """Отменённые ходы по номеру."""
        path = self.dir / "undo.jsonl"
        if not path.exists():
            return {}
        records = [UndoRecord(**json.loads(line)) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        return {r.n: r for r in records}

    def record_undo(self, record: UndoRecord) -> None:
        with (self.dir / "undo.jsonl").open("a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(asdict(record), ensure_ascii=False) + "\n")

    def save_tool_log(self, n: int, data: dict) -> None:
        directory = self.dir / "tools"
        directory.mkdir(exist_ok=True)
        (directory / f"{n:04d}.json").write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n"
        )


class SessionStore:
    def __init__(self, chat_dir: Path):
        self._chat_dir = chat_dir

    def current(self, user_id: str) -> Session:
        """Текущая сессия пользователя; первой нет — создаётся."""
        pointer = self._user_dir(user_id) / "current"
        if pointer.exists():
            session_id = pointer.read_text(encoding="utf-8").strip()
            if (self._user_dir(user_id) / session_id).is_dir():
                return Session(self._user_dir(user_id) / session_id, user_id)
        return self.new(user_id)

    def new(self, user_id: str) -> Session:
        """Новая сессия с новым UUID — контекст модели с нуля (/new, «новый чат»)."""
        session_id = str(uuid.uuid4())
        directory = self._user_dir(user_id) / session_id
        directory.mkdir(parents=True)
        (directory / "session.json").write_text(
            json.dumps(
                {
                    "id": session_id,
                    "user_id": user_id,
                    "created_at": datetime.datetime.now().isoformat(timespec="seconds"),
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
            newline="\n",
        )
        (self._user_dir(user_id) / "current").write_text(session_id, encoding="utf-8")
        return Session(directory, user_id)

    def list_sessions(self, user_id: str) -> list[SessionInfo]:
        """Все сессии пользователя, свежие сверху."""
        user_dir = self._user_dir(user_id)
        if not user_dir.is_dir():
            return []
        # Файл current и прочее без session.json — не сессии.
        infos = [Session(d, user_id).info() for d in user_dir.iterdir() if (d / "session.json").is_file()]
        # Время в ISO-формате, поэтому строки сортируются как даты.
        return sorted(infos, key=lambda info: info.updated_at, reverse=True)

    def purge_tool_logs(self, older_than: datetime.datetime) -> int:
        """Удалить полные результаты тулзов, записанные раньше older_than; вернуть их число.

        Только chat/<user>/<сессия>/tools/*.json: переписка (turns.jsonl) хранится бессрочно.
        Опустевшая папка tools/ тоже удаляется.
        """
        cutoff = older_than.timestamp()
        removed = 0
        for tools_dir in self._chat_dir.glob("*/*/tools"):
            for path in tools_dir.glob("*.json"):
                if path.stat().st_mtime < cutoff:
                    path.unlink()
                    removed += 1
            if not any(tools_dir.iterdir()):
                tools_dir.rmdir()
        return removed

    def get(self, user_id: str, session_id: str) -> Session:
        """Сессия по UUID — для веба, где клиент сам выбирает чат."""
        try:
            session_id = str(uuid.UUID(session_id))
        except ValueError as error:
            raise KeyError(f"не UUID: {session_id!r}") from error
        directory = self._user_dir(user_id) / session_id
        if not directory.is_dir():
            raise KeyError(f"нет сессии {session_id}")
        return Session(directory, user_id)

    def _user_dir(self, user_id: str) -> Path:
        # user_id — часть пути, поэтому только безопасные символы.
        if not _USER_ID.fullmatch(user_id):
            raise ValueError(f"недопустимый user_id: {user_id!r}")
        return self._chat_dir / user_id
