import subprocess

import pytest

from agent_rag.tools.git import WorkspaceGit


@pytest.fixture
async def repo(tmp_path):
    git = WorkspaceGit(tmp_path / "ws", tmp_path / "no-hooks", timeout_s=30)
    await git.ensure()
    return git, tmp_path / "ws"


async def test_ensure_creates_repo_without_crlf_conversion(repo):
    _, ws = repo
    assert (ws / ".git").is_dir()
    config = subprocess.run(
        ["git", "-C", str(ws), "config", "--local", "core.autocrlf"], capture_output=True, text=True
    )
    assert config.stdout.strip() == "false"


async def test_commit_one_file_and_nothing_to_commit(repo):
    git, ws = repo
    (ws / "a.md").write_text("раз", encoding="utf-8")
    (ws / "b.md").write_text("чужой файл", encoding="utf-8")

    sha = await git.commit("a.md", "write_file: a.md\n\nsession: S-1")

    assert sha and await git.log() == [f"{sha} write_file: a.md"]
    assert await git.is_dirty("b.md")        # b.md не попал в коммит
    assert await git.commit("a.md", "ещё раз") is None  # без изменений — без коммита


async def test_session_uuid_is_in_commit_message(repo):
    git, ws = repo
    (ws / "a.md").write_text("раз", encoding="utf-8")
    await git.commit("a.md", "write_file: a.md\n\nsession: 3f1c9a2e")
    body = subprocess.run(
        ["git", "-C", str(ws), "log", "-1", "--format=%B"], capture_output=True, text=True, encoding="utf-8"
    ).stdout
    assert "session: 3f1c9a2e" in body


async def test_is_dirty_sees_new_and_modified_files(repo):
    git, ws = repo
    (ws / "a.md").write_text("раз", encoding="utf-8")
    assert await git.is_dirty("a.md")          # ни разу не коммитился
    await git.commit("a.md", "первый")
    assert not await git.is_dirty("a.md")
    (ws / "a.md").write_text("два", encoding="utf-8")
    assert await git.is_dirty("a.md")          # правка руками
    assert not await git.is_dirty("нет-такого.md")


async def test_hooks_never_run(repo, tmp_path):
    git, ws = repo
    marker = tmp_path / "hook-ran"
    hook = ws / ".git" / "hooks" / "pre-commit"
    hook.write_text(f"#!/bin/sh\necho ran > '{marker.as_posix()}'\n", encoding="utf-8", newline="\n")
    hook.chmod(0o755)

    # Контроль: обычный git этот хук выполняет — значит, ловушка рабочая.
    (ws / "a.md").write_text("раз", encoding="utf-8")
    plain = ["git", "-C", str(ws), "-c", f"core.hooksPath={(ws / '.git' / 'hooks').as_posix()}",
             "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*plain, "add", "a.md"], check=True)
    subprocess.run([*plain, "commit", "-qm", "обычный git"], check=True)
    assert marker.exists(), "контрольный хук не сработал — тест ничего не доказывает"
    marker.unlink()

    # Наш git — не выполняет.
    (ws / "a.md").write_text("два", encoding="utf-8")
    assert await git.commit("a.md", "агент")
    assert not marker.exists()
