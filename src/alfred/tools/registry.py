"""Registro de herramientas internas expuestas al LLM junto a las herramientas MCP."""

from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, Iterable, List

from alfred.llm.types import ToolSpec

ToolHandler = Callable[[Dict[str, Any]], Awaitable[str]]


@dataclass
class LocalTool:
    """Herramienta implementada dentro del propio proceso de Alfred."""

    spec: ToolSpec
    handler: ToolHandler


class LocalToolRegistry:
    """Catálogo mutable de herramientas internas, despachadas antes que las MCP."""

    def __init__(self) -> None:
        self._tools: Dict[str, LocalTool] = {}

    def register(self, tool: LocalTool) -> None:
        self._tools[tool.spec.name] = tool

    def register_many(self, tools: Iterable[LocalTool]) -> None:
        for tool in tools:
            self.register(tool)

    def has(self, name: str) -> bool:
        return name in self._tools

    def get_tools(self) -> List[ToolSpec]:
        return [t.spec for t in self._tools.values()]

    async def call(self, name: str, arguments: Dict[str, Any]) -> str:
        tool = self._tools.get(name)
        if not tool:
            raise ValueError(f"Herramienta interna '{name}' no registrada.")
        return await tool.handler(arguments)
