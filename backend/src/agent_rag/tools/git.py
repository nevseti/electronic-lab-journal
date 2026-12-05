"""Git рабочей папки: каждое изменение агента — отдельный коммит.

Любую ошибку агента можно откатить кнопкой «Отменить» под ответом (revert)
или руками: `git -C <данные>/workspace log`, потом `git revert <коммит>`.
В сообщении коммита — UUID сессии, по нему в app.log находится весь
разговор, который привёл к правке.

Каждая команда запускается с настройками, закрывающими способы выполнить
чужой код: хуки из .git/hooks, fsmonitor. Тулзы в .git и так не пускают,
но это второй рубеж.
"""

import asyncio
import logging
import os
import subprocess
from pathlib import Path

log = logging.getLogger(__name__)


class GitError(RuntimeError):
    pass


class WorkspaceGit:
    def __init__(self, workspace: Path, no_hooks_dir: Path, timeout_s: float):
        self._workspace = workspace
        # Папка, которой нет: git ищет хуки в ней и ничего не находит.
        # Лежит вне workspace — агент не может её создать и положить туда хук.
        self._no_hooks_dir = no_hooks_dir
        self._timeout_s = timeout_s

    async def ensure(self) -> None:
        """Сделать рабочую папку git-репозиторием, если ещё не."""
        self._workspace.mkdir(parents=True, exist_ok=True)
        if not (self._workspace / ".git").exists():
            await self._run("init", "--quiet")
            log.info("git init %s", self._workspace)
        # Агент пишет UTF-8 и LF, git не должен переделывать переносы
        # (у автора глобально core.autocrlf=true).
        await self._run("config", "core.autocrlf", "false")
        await self._run("config", "core.quotepath", "false")

    async def is_dirty(self, rel: str) -> bool:
        """Есть ли у файла незакоммиченные изменения (включая «ещё ни разу не коммитился»)."""
        out = await self._run("status", "--porcelain", "-z", "--", rel)
        return bool(out.stdout.strip("\0"))

    async def tracked(self, rel: str) -> bool:
        """Знает ли git этот файл (был ли он хоть раз закоммичен)."""
        return (await self._run("ls-files", "--error-unmatch", "--", rel, check=False)).returncode == 0

    async def commit(self, rel: str, message: str) -> str | None:
        """Закоммитить один файл. None — если коммитить нечего."""
        await self._run("add", "--", rel)
        if (await self._run("diff", "--cached", "--quiet", "--", rel, check=False)).returncode == 0:
            return None
        await self._run("commit", "--quiet", "-m", message, "--", rel)
        sha = (await self._run("rev-parse", "--short", "HEAD")).stdout.strip()
        log.info("git commit %s: %s", sha, message.splitlines()[0])
        return sha

    async def revert(self, shas: list[str], message: str) -> str | None:
        """Откатить коммиты агента одним коммитом. None — откатывать нечего.

        Конфликт (файл после этих коммитов меняли, и правки пересекаются) —
        GitError, а рабочая папка остаётся как была: откат наполовину хуже,
        чем никакого.
        """
        # Новые первыми: откатываем в обратном порядке, как снимают слои.
        result = await self._run("revert", "--no-commit", *reversed(shas), check=False)
        if result.returncode != 0:
            await self._run("revert", "--abort", check=False)
            await self._run("reset", "--merge", check=False)  # если revert не успел завести своё состояние
            raise GitError("файл после этой правки менялся, и изменения пересекаются")
        if (await self._run("diff", "--cached", "--quiet", check=False)).returncode == 0:
            return None
        # Коммитим только то, что подготовил revert (индекс), — ручные правки
        # других файлов, не добавленные в индекс, в этот коммит не попадут.
        await self._run("commit", "--quiet", "-m", message)
        sha = (await self._run("rev-parse", "--short", "HEAD")).stdout.strip()
        log.info("git revert %s → %s", " ".join(shas), sha)
        return sha

    async def log(self, rel: str | None = None, limit: int = 20) -> list[str]:
        """Последние коммиты: «sha тема» — для проверок и тестов."""
        args = ["log", f"-{limit}", "--format=%h %s"]
        if rel:
            args += ["--", rel]
        out = await self._run(*args, check=False)
        return [line for line in out.stdout.splitlines() if line]

    async def _run(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        cmd = [
            "git",
            "-C", str(self._workspace),
            "-c", f"core.hooksPath={self._no_hooks_dir.as_posix()}",  # хуки не выполняются
            "-c", "core.fsmonitor=false",       # fsmonitor тоже умеет запускать команду
            "-c", "commit.gpgsign=false",       # глобальная подпись не должна вешать агента
            "-c", "user.name=agent-rag",
            "-c", "user.email=agent-rag@localhost",
            *args,
        ]
        # GIT_DIR и подобные из окружения (например, если нас запустили из
        # git-хука другого репозитория) увели бы коммит не туда.
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env["GIT_TERMINAL_PROMPT"] = "0"  # никогда не ждать ввода с клавиатуры
        log.debug("git %s", " ".join(args))
        try:
            result = await asyncio.to_thread(
                subprocess.run,
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self._timeout_s,
                env=env,
            )
        except FileNotFoundError as error:
            raise GitError("git не установлен или не найден в PATH") from error
        except subprocess.TimeoutExpired as error:
            raise GitError(f"git {args[0]} не ответил за {self._timeout_s} с") from error
        if check and result.returncode != 0:
            raise GitError(f"git {' '.join(args[:2])}: {result.stderr.strip() or result.stdout.strip()}")
        return result
