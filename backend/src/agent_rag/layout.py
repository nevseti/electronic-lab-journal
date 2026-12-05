"""Раскладка папки agent-data.

workspace/ — мир агента. .agent/ лежит рядом, а не внутри: тулзы заперты
в workspace, значит до индекса, переписки и логов агент не дотянется.
"""

from dataclasses import dataclass
from pathlib import Path

JOURNAL_DIR = "лабораторный-журнал"


@dataclass(frozen=True)
class Layout:
    root: Path

    @property
    def workspace(self) -> Path:
        return self.root / "workspace"

    @property
    def service_dir(self) -> Path:
        return self.root / ".agent"

    @property
    def rag_dir(self) -> Path:
        return self.service_dir / "rag"

    @property
    def chat_dir(self) -> Path:
        return self.service_dir / "chat"

    @property
    def sync_dir(self) -> Path:
        """Состояние синхронизации с облаком и корзина удалённого ею."""
        return self.service_dir / "sync"

    @property
    def log_dir(self) -> Path:
        return self.service_dir / "log"

    @property
    def log_file(self) -> Path:
        return self.log_dir / "app.log"

    @property
    def no_git_hooks(self) -> Path:
        """Папка, которой нет: сюда git смотрит за хуками и ничего не находит.

        Не создаётся никогда. Лежит вне workspace — агент не может положить туда хук.
        """
        return self.service_dir / "no-git-hooks"

    def ensure(self) -> None:
        for path in (self.workspace, self.rag_dir, self.chat_dir, self.log_dir, self.sync_dir):
            path.mkdir(parents=True, exist_ok=True)
