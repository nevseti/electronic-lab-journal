"""Тулзы для файлов: list_files, read_file, write_file, edit_file. Удаления нет.

Каждая запись идёт одной цепочкой под общей блокировкой:
ручные правки файла (если есть) → отдельный коммит → запись → коммит агента
→ переиндексация. Не удался коммит — файл возвращается как был: изменение
без коммита откатить было бы нечем.
"""

import datetime
import logging
import os
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from agent_rag import notes
from agent_rag.layout import JOURNAL_DIR
from agent_rag.tools.base import Tool, ToolContext, ToolError, ToolResult
from agent_rag.tools.sandbox import SafePath, resolve

log = logging.getLogger(__name__)


class ListFiles(Tool):
    name = "list_files"
    main_arg = "path"
    description = (
        "Список файлов рабочей папки или её подпапки: путь, размер, дата изменения. "
        "Скрытые папки не показываются."
    )

    class Args(BaseModel):
        path: str = Field("", description="Подпапка от корня рабочей папки; пусто — вся папка")
        depth: int | None = Field(
            None, ge=1, description="Глубина: 1 — только файлы в самой папке; пусто — по умолчанию"
        )

    async def run(self, args: Args, ctx: ToolContext) -> ToolResult:
        sp = resolve(ctx.workspace, args.path)
        if not sp.full.is_dir():
            raise ToolError(f"папки {args.path!r} нет")
        depth = min(args.depth or ctx.cfg.list_max_depth, ctx.cfg.list_max_depth)
        root = ctx.workspace.resolve()

        files = []
        for current, dirs, names in os.walk(sp.full):
            level = len(Path(current).relative_to(sp.full).parts)
            dirs[:] = [d for d in dirs if not d.startswith(".")] if level + 1 < depth else []
            for name in names:
                path = Path(current) / name
                # Файл-ссылка наружу: не показываем даже размер чужого файла.
                if not name.startswith(".") and path.resolve().is_relative_to(root):
                    files.append(path)
        files.sort()

        if not files:
            return ToolResult(f"В {sp.rel or 'рабочей папке'} файлов нет.")
        limit = ctx.cfg.list_max_entries
        lines = [f"Файлов: {len(files)} (глубина {depth})"]
        for path in files[:limit]:
            stat = path.stat()
            modified = datetime.datetime.fromtimestamp(stat.st_mtime)
            lines.append(
                f"{path.relative_to(root).as_posix()}  {_size(stat.st_size)}  {modified:%Y-%m-%d %H:%M}"
            )
        if len(files) > limit:
            lines.append(f"…и ещё {len(files) - limit}: сузь path или depth")
        return ToolResult("\n".join(lines))


class ReadFile(Tool):
    name = "read_file"
    main_arg = "path"
    description = "Прочитать файл целиком, вместе с frontmatter. Очень длинный файл обрезается."

    class Args(BaseModel):
        path: str = Field(description="Путь от корня рабочей папки, например «люди/коля.md»")

    async def run(self, args: Args, ctx: ToolContext) -> ToolResult:
        sp = resolve(ctx.workspace, args.path)
        _check_extension(sp, ctx.cfg.read_extensions, "читать")
        if not sp.full.is_file():
            raise ToolError(f"файла {sp.rel} нет")
        text = _read_text(sp)
        limit = ctx.cfg.read_max_chars
        if len(text) > limit:
            text = text[:limit] + f"\n[…файл обрезан: показано {limit} из {len(text)} символов]"
        return ToolResult(f"Файл {sp.rel}:\n{text}", seen=[sp.rel])


class WriteFile(Tool):
    name = "write_file"
    main_arg = "path"
    description = (
        "Создать файл или полностью перезаписать существующий. Новые файлы — только .md. "
        "Чтобы дописать или поправить часть файла — edit_file. "
        "Дословное сообщение пользователя код добавит в файл сам."
    )

    class Args(BaseModel):
        path: str = Field(description="Путь от корня рабочей папки, например «люди/коля.md»")
        body: str = Field(description="Весь текст файла без frontmatter. Заменяет старый текст целиком")
        meta: dict[str, Any] | None = Field(
            None,
            description=(
                "Поля frontmatter: tags, summary, source и любые свои (например birthday). "
                "Старые поля, которых здесь нет, сохраняются; null удаляет поле. "
                "created, updated и session ставит код — их не передавай"
            ),
        )

    async def run(self, args: Args, ctx: ToolContext) -> ToolResult:
        sp = resolve(ctx.workspace, args.path)
        _check_journal_write(sp)
        if not sp.rel or sp.full.is_dir():
            raise ToolError("нужен путь к файлу, а не к папке")
        exists = sp.full.exists()
        if exists:
            _check_extension(sp, ctx.cfg.write_extensions, "менять")
        else:
            _check_extension(sp, ctx.cfg.create_extensions, "создавать")

        note = ""
        if sp.full.suffix.lower() == ".md":
            text, note = _compose_md(_read_text(sp) if exists else None, args.body, args.meta, ctx)
        else:
            text = notes.normalize(args.body).strip("\n") + "\n"
            if args.meta:
                note = " У .txt нет frontmatter — meta не записан."
        return await _save(ctx, sp, text, "write_file", note)


class EditFile(Tool):
    name = "edit_file"
    main_arg = "path"
    description = (
        "Заменить точный кусок текста файла на новый. Кусок должен встречаться в файле ровно "
        "один раз — иначе ошибка, а не правка наугад. Чтобы дописать в конец раздела, "
        "замени последнюю строку раздела на неё же плюс новые строки."
    )

    class Args(BaseModel):
        path: str = Field(description="Путь от корня рабочей папки")
        old_text: str = Field(
            description="Точный кусок из файла, дословно, с теми же переносами строк — бери из read_file"
        )
        new_text: str = Field(description="Чем заменить. Пустая строка — удалить кусок")

    async def run(self, args: Args, ctx: ToolContext) -> ToolResult:
        sp = resolve(ctx.workspace, args.path)
        _check_journal_write(sp)
        if not sp.full.is_file():
            raise ToolError(f"файла {sp.rel or args.path} нет; чтобы создать файл, используй write_file")
        _check_extension(sp, ctx.cfg.write_extensions, "менять")
        text = _read_text(sp)
        old, new = notes.normalize(args.old_text), notes.normalize(args.new_text)
        if not old.strip():
            raise ToolError("old_text пустой")

        count = text.count(old)
        if count == 0:
            raise ToolError(
                f"кусок не найден в {sp.rel}. Скопируй его из read_file дословно, "
                "с теми же переносами строк и пробелами"
            )
        if count > 1:
            raise ToolError(
                f"кусок встречается в {sp.rel} {count} раза — добавь в old_text соседние строки, "
                "чтобы он стал единственным"
            )
        start = text.index(old)
        end = start + len(old)
        callout = notes.callout_span(text)
        if callout and start < callout[1] and end > callout[0]:
            # Дописать в конец заметки модель часто хочет, зацепившись за последнюю строку
            # вместе с заголовком блока, — и оставляет его в new_text тем же. Блок при этом
            # не меняется: отрезаем задетую часть с обеих сторон, вставка идёт перед ним
            # (живой случай 30.09: отказ на такой правке терял запись).
            touched = text[callout[0]:end]
            if start < callout[0] and new.endswith(touched):
                end, new = callout[0], new[: len(new) - len(touched)]
            else:
                raise ToolError(
                    "блок «Исходный текст» — дословные сообщения пользователя, менять его нельзя. "
                    "Чтобы дописать в конец, возьми old_text до блока, без его строк"
                )

        edited = text[:start] + new + text[end:]
        if sp.full.suffix.lower() == ".md":
            edited = _restamp_md(text, edited, ctx)
        return await _save(ctx, sp, edited, "edit_file")


# --- общее ---


def _check_journal_write(sp: SafePath) -> None:
    if sp.rel.split("/", 1)[0].casefold() == JOURNAL_DIR.casefold():
        raise ToolError("записи лабораторного журнала меняются в окне «Лабораторный журнал»")


def _check_extension(sp: SafePath, allowed: list[str], action: str) -> None:
    if sp.full.suffix.lower() not in {ext.lower() for ext in allowed}:
        raise ToolError(f"{action} можно только файлы {', '.join(allowed)}; {sp.rel!r} не подходит")


def _read_text(sp: SafePath) -> str:
    try:
        return notes.normalize(sp.full.read_text(encoding="utf-8-sig"))
    except UnicodeDecodeError as error:
        raise ToolError(f"{sp.rel} не в кодировке UTF-8 — прочитать как текст нельзя") from error


def _compose_md(old_text: str | None, body: str, meta: dict | None, ctx: ToolContext) -> tuple[str, str]:
    """Новый .md: поля модели поверх старых, служебные поля от кода, callout — старый + новое сообщение."""
    old = notes.parse(old_text) if old_text is not None else None
    # Модель могла по привычке положить frontmatter в body — разбираем и его.
    inner = notes.parse(body)
    if inner.meta_error:
        raise ToolError(
            f"body начинается с frontmatter, но YAML в нём не читается ({inner.meta_error}). "
            "Передай поля в meta, а body — без ---"
        )
    model_meta = {**inner.meta, **(meta or {})}
    model_meta = {k: v for k, v in model_meta.items() if k not in notes.CODE_FIELDS}

    merged = notes.merge_meta(old.meta if old else {}, model_meta)
    created = old.meta.get("created") if old else ctx.today
    new_body, _ = notes.split_callout(inner.body)  # callout от модели не берём никогда
    old_callout = notes.split_callout(old.body)[1] if old else None
    callout = notes.add_original(old_callout, ctx.user_message)

    text = notes.render(
        notes.stamp(merged, today=ctx.today, session=ctx.session_id, created=created),
        notes.with_callout(new_body, callout),
    )
    warning = ""
    if old and old.meta_error:
        warning = " Старый frontmatter не читался (битый YAML) и заменён новым."
    return text, warning


def _restamp_md(before: str, after: str, ctx: ToolContext) -> str:
    """После edit_file: проверить YAML, вернуть служебные поля, дописать сообщение в callout."""
    note = notes.parse(after)
    if note.meta_error:
        raise ToolError(f"после правки frontmatter не читается ({note.meta_error}); файл не изменён")
    # created правкой не меняется: берём из файла до правки.
    created = notes.parse(before).meta.get("created")
    meta = {k: v for k, v in note.meta.items() if k not in notes.CODE_FIELDS and v is not None}
    body, callout = notes.split_callout(note.body)
    callout = notes.add_original(callout, ctx.user_message)
    return notes.render(
        notes.stamp(meta, today=ctx.today, session=ctx.session_id, created=created),
        notes.with_callout(body, callout),
    )


async def _save(ctx: ToolContext, sp: SafePath, text: str, action: str, note: str = "") -> ToolResult:
    async with ctx.write_lock:
        if await ctx.git.is_dirty(sp.rel):
            # Ручные правки — отдельным коммитом, чтобы откат агента их не задел.
            await ctx.git.commit(
                sp.rel, f"Ручные правки: {sp.rel}\n\nЗакоммичено перед правкой агента, сессия {ctx.session_id}"
            )
        previous = sp.full.read_bytes() if sp.full.exists() else None
        sp.full.parent.mkdir(parents=True, exist_ok=True)
        sp.full.write_text(text, encoding="utf-8", newline="\n")
        try:
            sha = await ctx.git.commit(sp.rel, f"{action}: {sp.rel}\n\nsession: {ctx.session_id}")
        except Exception as error:
            if previous is None:
                sp.full.unlink(missing_ok=True)
            else:
                sp.full.write_bytes(previous)
            log.exception("коммит %s не удался — файл возвращён", sp.rel)
            raise ToolError(f"не удалось закоммитить изменение ({error}); файл возвращён как был") from error
        if sha is None:
            return ToolResult(f"{sp.rel}: содержимое не изменилось, записывать нечего.{note}")
        try:
            chunks = await ctx.indexer.index_file(sp.rel)
            indexed = f"чанков в индексе: {chunks}"
        except Exception as error:
            # Файл уже записан и закоммичен — это успех; индекс догонит сверка.
            log.exception("переиндексация %s не удалась", sp.rel)
            indexed = f"индекс не обновился ({type(error).__name__}), фоновая сверка подхватит файл позже"
    verb = "создан" if previous is None else "изменён"
    # Коммит «Ручные правки» в commits не входит: отмена хода откатывает
    # только правку агента, а не слова пользователя.
    return ToolResult(f"{sp.rel}: {verb}, коммит {sha}, {indexed}.{note}", changed=[sp.rel], commits=[sha])


def _size(n: int) -> str:
    if n < 1024:
        return f"{n} Б"
    return f"{n / 1024:.1f} КБ" if n < 1024 * 1024 else f"{n / 1024 / 1024:.1f} МБ"
