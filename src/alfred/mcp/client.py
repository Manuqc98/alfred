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

from alfred.config import Settings, get_config_path
from alfred.llm.types import ToolSpec
from alfred.system.obsidian import is_obsidian_running

logger = logging.getLogger("alfred.mcp.client")

OBSIDIAN_SERVER = "mcp-obsidian"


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

    def _load_servers_config(self) -> Dict[str, Any]:
        if not self.config_path.exists():
            logger.warning("Archivo de configuración MCP '%s' no encontrado.", self.config_path)
            return {}
        with open(self.config_path, "r", encoding="utf-8") as f:
            return json.load(f).get("mcpServers", {})

    def _env_map(self) -> Dict[str, str]:
        """Diccionario para la resolución de variables ${VAR} en mcp_servers.json."""
        return {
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

    def _obsidian_running(self) -> bool:
        return is_obsidian_running(self.settings.obsidian_host, self.settings.obsidian_port)

    async def start(self) -> None:
        """Inicializa las conexiones a todos los servidores MCP configurados."""
        servers = self._load_servers_config()
        self._exit_stack = AsyncExitStack()

        for s_name, s_conf in servers.items():
            if s_conf.get("disabled", False):
                logger.info("Servidor MCP '%s' deshabilitado en configuración.", s_name)
                continue

            # Si es mcp-obsidian y Obsidian no está activo, omitir inicio silenciosamente
            if s_name == OBSIDIAN_SERVER and not self._obsidian_running():
                logger.info(
                    "Obsidian cerrado. Se omitirá '%s' en el arranque (vault_* directo disponible).",
                    s_name,
                )
                continue

            await self._connect(s_name, s_conf)

    async def connect_server(self, name: str) -> bool:
        """Conecta en caliente un servidor configurado (p. ej. mcp-obsidian tras abrir Obsidian)."""
        if name in self._sessions:
            return True
        conf = self._load_servers_config().get(name)
        if not conf or conf.get("disabled", False):
            return False
        if self._exit_stack is None:
            self._exit_stack = AsyncExitStack()
        return await self._connect(name, conf)

    async def _connect(self, s_name: str, s_conf: Dict[str, Any]) -> bool:
        assert self._exit_stack is not None
        env_map = self._env_map()
        raw_command = s_conf.get("command", "")
        raw_args = s_conf.get("args", [])
        custom_env = s_conf.get("env", {})

        # Preparar entorno del subproceso
        merged_env = os.environ.copy()
        for k, v in custom_env.items():
            merged_env[k] = _expand_env_vars(str(v), env_map)

        command = (
            _expand_env_vars(os.path.expanduser(str(raw_command)), env_map) if raw_command else ""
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
            return True
        except Exception as e:
            logger.error("Error al conectar con servidor MCP '%s': %s", s_name, e)
            return False

    def get_tools(self) -> List[ToolSpec]:
        """Devuelve la lista de herramientas descubiertas en todos los servidores activos."""
        return list(self._tools.values())

    async def _execute_session_tool(
        self, server_name: str, name: str, arguments: Dict[str, Any]
    ) -> str:
        """Ejecuta una herramienta en la sesión MCP correspondiente y concatena su salida textual."""
        session = self._sessions[server_name]
        result = await session.call_tool(name=name, arguments=arguments)
        output_parts: List[str] = []
        for part in result.content:
            if hasattr(part, "text"):
                output_parts.append(part.text)
            else:
                output_parts.append(str(part))
        return "\n".join(output_parts).strip()

    async def _smart_vault_search(self, arguments: Dict[str, Any]) -> str:
        """Ejecuta una búsqueda inteligente sobre el Vault tolerando operadores OR y términos múltiples."""
        query = str(arguments.get("query", "")).strip()
        tag = arguments.get("tag", "")
        folder = arguments.get("folder", "")

        # Si no tiene operadores booleanos ni comas, probar la búsqueda directa primero
        if not (" OR " in query.upper() or "," in query):
            res_str = await self._execute_session_tool("segundo-cerebro", "vault_search", arguments)
            try:
                data = json.loads(res_str)
                if data.get("count", 0) > 0 or not query:
                    return res_str
            except Exception:
                return res_str

        # Descomponer en subconsultas individuales
        sub_queries: List[str] = []
        if " OR " in query.upper() or "," in query:
            sub_queries = [
                t.strip() for t in re.split(r"\s+OR\s+|\s*,\s*", query, flags=re.I) if t.strip()
            ]
        else:
            stop_words = {
                "de",
                "la",
                "el",
                "en",
                "y",
                "a",
                "los",
                "las",
                "un",
                "una",
                "por",
                "con",
                "para",
                "mis",
                "sus",
                "or",
            }
            sub_queries = [
                w
                for w in re.findall(r"\b[a-zA-ZáéíóúÁÉÍÓÚñÑ]{3,}\b", query.lower())
                if w not in stop_words
            ]

        combined_results: List[Dict[str, Any]] = []
        seen_paths: set[str] = set()

        for sq in sub_queries[:8]:
            try:
                sub_res = await self._execute_session_tool(
                    "segundo-cerebro",
                    "vault_search",
                    {"query": sq, "tag": tag, "folder": folder},
                )
                data = json.loads(sub_res)
                for item in data.get("results", []):
                    p = item.get("path")
                    if p and p not in seen_paths:
                        seen_paths.add(p)
                        combined_results.append(item)
            except Exception as err:
                logger.debug("Error en subconsulta '%s': %s", sq, err)

        return json.dumps(
            {
                "count": len(combined_results),
                "results": combined_results[:25],
            },
            ensure_ascii=False,
            indent=2,
        )

    async def _handle_obsidian_fallback(
        self, name: str, arguments: Dict[str, Any]
    ) -> Optional[str]:
        """Si Obsidian GUI está cerrado o la API REST falla, redirige lecturas directamente a disco."""
        if "segundo-cerebro" not in self._sessions:
            return None

        if name in ("obsidian_list_files_in_vault", "obsidian_list_files_in_dir"):
            logger.info(
                "Fallback activo: ejecutando 'vault_status_and_index' directamente de disco."
            )
            return await self._execute_session_tool("segundo-cerebro", "vault_status_and_index", {})

        if name in ("obsidian_get_file_contents", "obsidian_batch_get_file_contents"):
            path = arguments.get("filepath") or arguments.get("file") or arguments.get("path")
            if not path and arguments.get("filepaths"):
                paths = arguments.get("filepaths", [])
                path = paths[0] if paths else None
            if path:
                logger.info(
                    "Fallback activo: leyendo nota '%s' con 'vault_read_note' directamente de disco.",
                    path,
                )
                return await self._execute_session_tool(
                    "segundo-cerebro", "vault_read_note", {"relative_path": path}
                )

        if name in ("obsidian_simple_search", "obsidian_complex_search", "obsidian_search_by_tag"):
            q = arguments.get("query") or arguments.get("tag", "")
            logger.info(
                "Fallback activo: buscando '%s' con 'vault_search' directamente de disco.", q
            )
            return await self._smart_vault_search({"query": q})

        if name == "obsidian_get_active_note":
            return (
                "Obsidian no está en ejecución gráfica. No hay notas activas abiertas en pantalla."
            )

        return None

    async def call_tool(self, name: str, arguments: Dict[str, Any]) -> str:
        """Invoca una herramienta en el servidor MCP correspondiente y retorna el texto resultante."""
        if self.permission_gate:
            level = self.permission_gate.get_level(name)
            if str(getattr(level, "value", level)).lower() == "deny":
                logger.critical("Intento de ejecución bloqueado: '%s' tiene nivel DENY.", name)
                raise PermissionError(f"Herramienta '{name}' denegada por política de seguridad.")

        # Optimización y resiliencia para vault_search
        if name == "vault_search" and "segundo-cerebro" in self._sessions:
            return await self._smart_vault_search(arguments)

        server_name = self._tool_to_server.get(name)
        if not server_name or server_name not in self._sessions:
            raise ValueError(f"Herramienta '{name}' no disponible o su servidor no está conectado.")

        logger.info("Ejecutando herramienta MCP '%s' en servidor '%s'...", name, server_name)
        try:
            combined = await self._execute_session_tool(server_name, name, arguments)
            # Detectar si mcp-obsidian emitió un mensaje de desconexión en texto
            if any(
                phrase in combined
                for phrase in (
                    "Connection aborted",
                    "RemoteDisconnected",
                    "closed connection",
                    "Connection refused",
                )
            ):
                fallback = await self._handle_obsidian_fallback(name, arguments)
                if fallback is not None:
                    return fallback
            logger.info(
                "Herramienta '%s' ejecutada exitosamente (retorno: %d caracteres).",
                name,
                len(combined),
            )
            return combined
        except Exception as e:
            err_str = str(e)
            if any(
                phrase in err_str
                for phrase in (
                    "Connection",
                    "RemoteDisconnected",
                    "closed connection",
                    "refused",
                )
            ):
                fallback = await self._handle_obsidian_fallback(name, arguments)
                if fallback is not None:
                    return fallback
            raise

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
