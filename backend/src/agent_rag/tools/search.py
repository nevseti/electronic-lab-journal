"""Тулз search_rag: поиск по смыслу, отдаёт модели текст фрагментов.

За два вызова модели «найти, потом прочитать» не успеть, поэтому поиск
сразу возвращает текст: короткий файл целиком, у длинного — найденные куски.
"""

from pydantic import BaseModel, Field

from agent_rag.rag.search import Fragment
from agent_rag.tools.base import Tool, ToolContext, ToolResult


class SearchRag(Tool):
    name = "search_rag"
    main_arg = "query"
    description = (
        "Поиск по смыслу во всех заметках. Возвращает фрагменты с путями и оценкой сходства: "
        "короткий файл целиком, у длинного — найденные куски. "
        "Если вопрос из нескольких частей, лучше сделать несколько поисков — по одному на часть."
    )

    class Args(BaseModel):
        query: str = Field(description="Что искать — своими словами, как вопрос или описание")

    async def run(self, args: Args, ctx: ToolContext) -> ToolResult:
        fragments = await ctx.searcher.search(args.query)
        if not fragments:
            return ToolResult("Ничего не нашлось.")
        return ToolResult(format_fragments(fragments), seen=[f.path for f in fragments])


def format_fragments(fragments: list[Fragment]) -> str:
    """Как модель видит найденное: путь, сходство, файл целиком или фрагмент, текст."""
    return "\n\n".join(
        f"### {f.path} (сходство {f.score:.2f}, {'файл целиком' if f.whole_file else 'фрагмент'})\n{f.text}"
        for f in fragments
    )
