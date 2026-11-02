"""Cliente unificado para servidores MCP locales vía stdio."""

import json
import logging
import os
import re
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any, Dict, List, Optional

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from norberto.config import Settings, get_config_path
from norberto.llm.types import ToolSpec
from norberto.system.obsidian import is_obsidian_running

logger = logging.getLogger("norberto.mcp.client")


def _expand_env_vars(val: str, env_source: Dict[str, str]) -> str:
    """Sustituye variables de entorno con formato ${VAR} o $VAR."""
    pattern = re.compile(r"\$\{?([A-Za-z0-9_]+)\}?")

    def replacer(match):
        var_name = match.group(1)
        return env_source.get(var_name, os.getenv(var_name, ""))

    return pattern.sub(replacer, val)


class MCPManager:
    """Gestiona conexiones stdio a servidores MCP, descubrimiento y llamada a herramientas."""

    def __init__(
        self,
        settings: Settings,
        config_path: Optional[Path] = None,
        permission_gate: Optional[Any] = None,
    ) -> None:
        self.settings = settings
        self.config_path = config_path or get_config_path("mcp_servers.json")
        self.permission_gate = permission_gate
        self._exit_stack: Optional[AsyncExitStack] = None
        self._sessions: Dict[str, ClientSession] = {}
        self._tools: Dict[str, ToolSpec] = {}
        self._tool_to_server: Dict[str, str] = {}

    async def start(self) -> None:
        """Inicializa las conexiones a todos los servidores MCP configurados."""
        if not self.config_path.exists():
            logger.warning("Archivo de configuración MCP '%s' no encontrado.", self.config_path)
            return

        with open(self.config_path, "r", encoding="utf-8") as f:
            config_data = json.load(f)

        servers = config_data.get("mcpServers", {})
        self._exit_stack = AsyncExitStack()

        # Diccionario para resolución de variables de entorno
        env_map = {
            "HOME": str(Path.home()),
            "VAULT_PATH": str(self.settings.vault_path),
            "OBSIDIAN_API_KEY": (
                self.settings.obsidian_api_key.get_secret_value()
                if self.settings.obsidian_api_key
                else ""
            ),
            "OBSIDIAN_HOST": self.settings.obsidian_host,
            "OBSIDIAN_PORT": str(self.settings.obsidian_port),
            "OBSIDIAN_PROTOCOL": self.settings.obsidian_protocol,
        }

        for s_name, s_conf in servers.items():
            if s_conf.get("disabled", False):
                logger.info("Servidor MCP '%s' deshabilitado en configuración.", s_name)
                continue

            # Si es mcp-obsidian y Obsidian no está activo, omitir inicio silenciosamente
            if s_name == "mcp-obsidian" and not is_obsidian_running():
                logger.info(
                    "Obsidian cerrado. Se omitirá '%s' en el arranque (vault_* directo disponible).",
                    s_name,
                )
                continue

            raw_command = s_conf.get("command", "")
            raw_args = s_conf.get("args", [])
            custom_env = s_conf.get("env", {})

            # Preparar entorno del subproceso
            merged_env = os.environ.copy()
            for k, v in custom_env.items():
                merged_env[k] = _expand_env_vars(str(v), env_map)

            command = (
                _expand_env_vars(os.path.expanduser(str(raw_command)), env_map)
                if raw_command
                else ""
            )
            args = [_expand_env_vars(os.path.expanduser(str(arg)), env_map) for arg in raw_args]

            server_params = StdioServerParameters(
                command=command,
                args=args,
                env=merged_env,
            )

            try:
                logger.info("Conectando con servidor MCP '%s'...", s_name)
                read_stream, write_stream = await self._exit_stack.enter_async_context(
                    stdio_client(server_params)
                )
                session = await self._exit_stack.enter_async_context(
                    ClientSession(read_stream, write_stream)
                )
                await session.initialize()
                self._sessions[s_name] = session

                # Descubrir herramientas
                tools_res = await session.list_tools()
                for tool in tools_res.tools:
                    schema = getattr(tool, "input_schema", getattr(tool, "inputSchema", {})) or {}
                    spec = ToolSpec(
                        name=tool.name,
                        description=tool.description or "",
                        parameters=schema,
                    )
                    self._tools[tool.name] = spec
                    self._tool_to_server[tool.name] = s_name

                logger.info(
                    "Servidor MCP '%s' conectado con éxito (%d herramientas registradas).",
                    s_name,
                    len(tools_res.tools),
                )
            except Exception as e:
                logger.error("Error al conectar con servidor MCP '%s': %s", s_name, e)

    def get_tools(self) -> List[ToolSpec]:
        """Devuelve la lista de herramientas descubiertas en todos los servidores activos."""
        return list(self._tools.values())

    async def call_tool(self, name: str, arguments: Dict[str, Any]) -> str:
        """Invoca una herramienta en el servidor MCP correspondiente y retorna el texto resultante."""
        if self.permission_gate:
            level = self.permission_gate.get_level(name)
            if str(getattr(level, "value", level)).lower() == "deny":
                logger.critical("Intento de ejecución bloqueado: '%s' tiene nivel DENY.", name)
                raise PermissionError(f"Herramienta '{name}' denegada por política de seguridad.")

        server_name = self._tool_to_server.get(name)
        if not server_name or server_name not in self._sessions:
            raise ValueError(f"Herramienta '{name}' no disponible o su servidor no está conectado.")

        session = self._sessions[server_name]
        logger.info("Ejecutando herramienta MCP '%s' en servidor '%s'...", name, server_name)
        result = await session.call_tool(name=name, arguments=arguments)

        # Extraer bloques de texto
        output_parts: List[str] = []
        for part in result.content:
            if hasattr(part, "text"):
                output_parts.append(part.text)
            else:
                output_parts.append(str(part))

        combined = "\n".join(output_parts).strip()
        logger.info(
            "Herramienta '%s' ejecutada exitosamente (retorno: %d caracteres).",
            name,
            len(combined),
        )
        return combined

    async def close(self) -> None:
        """Cierra todas las sesiones MCP de forma limpia."""
        if self._exit_stack:
            try:
                await self._exit_stack.aclose()
            except Exception as e:
                logger.debug("Aviso al cerrar AsyncExitStack de MCP: %s", e)
            finally:
                self._sessions.clear()
                self._tools.clear()
                self._tool_to_server.clear()
                logger.info("Sesiones MCP cerradas limpiamente.")
