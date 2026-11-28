"""Cliente unificado para servidores MCP locales vía stdio."""

import asyncio
import json
import logging
import os
import re
from contextlib import AsyncExitStack, suppress
from pathlib import Path
from typing import Any, Dict, List, Optional

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from alfred.config import Settings, get_config_path
from alfred.llm.types import ToolSpec
from alfred.system.obsidian import is_obsidian_running

logger = logging.getLogger("alfred.mcp.client")

OBSIDIAN_SERVER = "mcp-obsidian"
MCP_INIT_TIMEOUT_SECONDS = 30.0
MCP_CALL_TIMEOUT_SECONDS = 60.0
_CONNECTION_ERROR_PHRASES = (
    "Connection aborted",
    "RemoteDisconnected",
    "closed connection",
    "Connection refused",
    "Connection",
    "refused",
)


class MCPToolError(RuntimeError):
    """Error devuelto explícitamente por una herramienta MCP (`CallToolResult.isError=True`)."""

    def __init__(self, tool_name: str, content: str) -> None:
        self.tool_name = tool_name
        self.content = content
        super().__init__(content or f"Error devuelto por la herramienta MCP '{tool_name}'.")


def parse_mcp_json(name: str, raw: str) -> Dict[str, Any]:
    """Parsea la respuesta JSON de una herramienta MCP o lanza `MCPToolError` si falla o indica error."""
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        detail = (raw or "sin respuesta").strip()[:300]
        raise MCPToolError(name, detail) from None
    if not isinstance(data, dict):
        raise MCPToolError(name, f"La herramienta '{name}' no devolvió un objeto JSON.")
    error = data.get("error")
    if error:
        raise MCPToolError(name, str(error).strip()[:300])
    status = str(data.get("status", "")).strip().lower()
    if status in ("error", "failed", "failure"):
        detail = str(data.get("message") or data.get("detail") or data.get("status")).strip()[:300]
        raise MCPToolError(name, detail)
    return data


def _expand_env_vars(val: str, env_source: Dict[str, str]) -> str:
    """Sustituye variables de entorno con formato ${VAR} o $VAR."""
    pattern = re.compile(r"\$\{?([A-Za-z0-9_]+)\}?")

    def replacer(match):
        var_name = match.group(1)
        return env_source.get(var_name, os.getenv(var_name, ""))

    return pattern.sub(replacer, val)


def _looks_like_obsidian_connection_error(text: str) -> bool:
    """Detecta respuestas textuales de error de conexión de versiones antiguas de mcp-obsidian."""
    stripped = text.strip()
    if not stripped or len(stripped) > 600:
        return False
    lowered = stripped.lower()
    if not lowered.startswith(("error", "failed", "could not connect")):
        return False
    return any(phrase.lower() in lowered for phrase in _CONNECTION_ERROR_PHRASES[:4])


class MCPManager:
    """Gestiona conexiones stdio a servidores MCP, descubrimiento y llamada a herramientas."""

    def __init__(
        self,
        settings: Settings,
        config_path: Optional[Path] = None,
        permission_gate: Optional[Any] = None,
        *,
        init_timeout_seconds: float = MCP_INIT_TIMEOUT_SECONDS,
        call_timeout_seconds: float = MCP_CALL_TIMEOUT_SECONDS,
    ) -> None:
        self.settings = settings
        self.config_path = config_path or get_config_path("mcp_servers.json")
        self.permission_gate = permission_gate
        self.init_timeout_seconds = init_timeout_seconds
        self.call_timeout_seconds = call_timeout_seconds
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
            "WIZ_TERMO_API_URL": (
                self.settings.wiz_termo_api_url or os.getenv("WIZ_TERMO_API_URL", "")
            ),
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

        server_stack = AsyncExitStack()
        try:
            logger.info("Conectando con servidor MCP '%s'...", s_name)
            read_stream, write_stream = await server_stack.enter_async_context(
                stdio_client(server_params)
            )
            session = await server_stack.enter_async_context(
                ClientSession(read_stream, write_stream)
            )
            await asyncio.wait_for(session.initialize(), timeout=self.init_timeout_seconds)
            tools_res = await asyncio.wait_for(
                session.list_tools(), timeout=self.init_timeout_seconds
            )
            self._exit_stack.push_async_exit(server_stack.pop_all())
            self._sessions[s_name] = session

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
            with suppress(Exception):
                await server_stack.aclose()
            logger.error("Error al conectar con servidor MCP '%s': %s", s_name, e)
            return False

    def get_tools(self) -> List[ToolSpec]:
        """Devuelve la lista de herramientas descubiertas en todos los servidores activos."""
        return list(self._tools.values())

    def has_tool(self, name: str) -> bool:
        """Indica si una herramienta MCP concreta está registrada actualmente."""
        return name in self._tools

    async def call_json(
        self, name: str, arguments: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Invoca una herramienta MCP y devuelve su objeto JSON, o lanza `MCPToolError`."""
        raw = await self.call_tool(name, dict(arguments or {}))
        return parse_mcp_json(name, raw)

    async def _execute_session_tool(
        self, server_name: str, name: str, arguments: Dict[str, Any]
    ) -> str:
        """Ejecuta una herramienta en la sesión MCP correspondiente y devuelve su salida textual.

        Lanza `MCPToolError` si el servidor marca `result.isError=True` y `TimeoutError` si supera
        `call_timeout_seconds`.
        """
        session = self._sessions[server_name]
        result = await asyncio.wait_for(
            session.call_tool(name=name, arguments=arguments),
            timeout=self.call_timeout_seconds,
        )
        output_parts: List[str] = []
        for part in result.content:
            if hasattr(part, "text"):
                output_parts.append(part.text)
            else:
                output_parts.append(str(part))
        text = "\n".join(output_parts).strip()
        if getattr(result, "isError", False):
            raise MCPToolError(name, text)
        return text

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

        if name == "obsidian_get_file_contents":
            path = arguments.get("filepath") or arguments.get("file") or arguments.get("path")
            if isinstance(path, str) and path.strip():
                logger.info(
                    "Fallback activo: leyendo nota '%s' con 'vault_read_note' directamente de disco.",
                    path,
                )
                return await self._execute_session_tool(
                    "segundo-cerebro", "vault_read_note", {"relative_path": path}
                )

        if name == "obsidian_batch_get_file_contents":
            paths = [
                p for p in (arguments.get("filepaths") or []) if isinstance(p, str) and p.strip()
            ]
            if not paths:
                single = arguments.get("filepath") or arguments.get("file") or arguments.get("path")
                if isinstance(single, str) and single.strip():
                    paths = [single]
            if paths:
                logger.info(
                    "Fallback activo: leyendo %d nota(s) con 'vault_read_note' directamente de disco.",
                    len(paths),
                )
                chunks: List[str] = []
                for path in paths:
                    content = await self._execute_session_tool(
                        "segundo-cerebro", "vault_read_note", {"relative_path": path}
                    )
                    chunks.append(f"# {path}\n{content}" if len(paths) > 1 else content)
                return "\n\n".join(chunks)

        if name in ("obsidian_simple_search", "obsidian_complex_search", "obsidian_search_by_tag"):
            q = arguments.get("query") or arguments.get("tag", "")
            if isinstance(q, str) and q.strip():
                logger.info("Fallback activo: buscando con 'vault_search' directamente de disco.")
                return await self._execute_session_tool(
                    "segundo-cerebro", "vault_search", {"query": q}
                )
            return None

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

        server_name = self._tool_to_server.get(name)
        if not server_name or server_name not in self._sessions:
            raise ValueError(f"Herramienta '{name}' no disponible o su servidor no está conectado.")

        logger.info("Ejecutando herramienta MCP '%s' en servidor '%s'...", name, server_name)
        try:
            combined = await self._execute_session_tool(server_name, name, arguments)
            # Solo en mcp-obsidian y solo si el propio servidor devolvió un error textual de conexión
            if server_name == OBSIDIAN_SERVER and _looks_like_obsidian_connection_error(combined):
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
            if server_name == OBSIDIAN_SERVER and (
                isinstance(e, TimeoutError)
                or any(phrase in err_str for phrase in _CONNECTION_ERROR_PHRASES)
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
