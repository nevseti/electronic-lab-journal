"""Тулзы агента. Удаления нет — такого тулза просто не существует."""

from agent_rag.tools.base import Tool, ToolContext, ToolError, ToolResult, call_tool
from agent_rag.tools.files import EditFile, ListFiles, ReadFile, WriteFile
from agent_rag.tools.search import SearchRag

TOOLS: dict[str, Tool] = {
    tool.name: tool for tool in (ListFiles(), ReadFile(), WriteFile(), EditFile(), SearchRag())
}

__all__ = ["TOOLS", "Tool", "ToolContext", "ToolError", "ToolResult", "call_tool"]
