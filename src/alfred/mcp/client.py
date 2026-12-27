"""Cliente unificado para servidores MCP locales vía stdio o Streamable HTTP."""

import asyncio
import json
import logging
import os
import re
import stat
import time
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import httpx2
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client

from alfred.config import Settings, get_config_path
from alfred.llm.types import ToolSpec
from alfred.system.obsidian import is_obsidian_running

logger = logging.getLogger("alfred.mcp.client")

OBSIDIAN_SERVER = "mcp-obsidian"
MCP_INIT_TIMEOUT_SECONDS = 30.0
MCP_CALL_TIMEOUT_SECONDS = 60.0
DRIVE_UPLOAD_TOOL = "drive_upload"
DRIVE_UPLOAD_TIMEOUT_SECONDS = 300.0  # Hasta 20 MB por una conexión doméstica lenta
# Mismos plazos que el cliente por defecto del SDK: el servidor puede mantener abierto el flujo SSE
MCP_HTTP_TIMEOUT = httpx2.Timeout(30.0, read=300.0)
MAX_TOKEN_FILE_BYTES = 4096
# Como mucho un intento de reconexión cada 5 minutos por servidor (salvo el botón de /status)
RECONNECT_COOLDOWN_SECONDS = 300.0
CLOSE_STACK_TIMEOUT_SECONDS = 5.0
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_ENV_VAR_PATTERN = re.compile(r"\$\{?([A-Za-z0-9_]+)\}?")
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

    def replacer(match):
        var_name = match.group(1)
        return env_source.get(var_name, os.getenv(var_name, ""))

    return _ENV_VAR_PATTERN.sub(replacer, val)


def _missing_env_vars(val: str, env_source: Dict[str, str]) -> List[str]:
    """Nombres de las variables ${VAR} de `val` que se resolverían a cadena vacía."""
    return [
        name
        for name in _ENV_VAR_PATTERN.findall(val)
        if not env_source.get(name, os.getenv(name, ""))
    ]


def read_token_file(path: str) -> str:
    """Lee un token de un fichero local; devuelve "" sin lanzar si falta, no se puede leer o no vale.

    Exige fichero regular de hasta `MAX_TOKEN_FILE_BYTES`, en POSIX sin permisos de grupo u otros,
    y un token de una sola línea ASCII imprimible sin espacios (nunca se registra su contenido).
    """
    token_path = Path(path).expanduser()
    try:
        st = token_path.stat()
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_TOKEN_FILE_BYTES:
            return ""
        if os.name == "posix" and st.st_mode & 0o077:
            logger.warning("Fichero de token MCP ignorado: tiene permisos inseguros (usa 0600).")
            return ""
        token = token_path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return ""
    if token and all(0x21 <= ord(ch) <= 0x7E for ch in token):
        return token
    if token:
        logger.warning("Fichero de token MCP ignorado: formato no válido (una línea ASCII).")
    return ""


def _first_error(error: BaseException) -> BaseException:
    """Primer error concreto dentro de un grupo de excepciones (anyio)."""
    while isinstance(error, BaseExceptionGroup) and error.exceptions:
        error = error.exceptions[0]
    return error


def _describe_error(error: BaseException) -> str:
    """Primer error concreto de un grupo de excepciones (anyio) para el log, con su tipo."""
    error = _first_error(error)
    return f"{type(error).__name__}: {error}"


def _error_type_name(error: BaseException) -> str:
    """Solo el tipo del primer error concreto, sin su mensaje (puede contener cabeceras)."""
    return type(_first_error(error)).__name__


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
    """Gestiona conexiones MCP (stdio o HTTP), descubrimiento y llamada a herramientas."""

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
        self._sessions: Dict[str, ClientSession] = {}
        self._tools: Dict[str, ToolSpec] = {}
        self._tool_to_server: Dict[str, str] = {}
        self._server_configs: Dict[str, Dict[str, Any]] = {}
        self._lazy_tools: Dict[str, List[ToolSpec]] = {}
        self._server_tasks: Dict[str, asyncio.Task[None]] = {}
        self._server_stop_events: Dict[str, asyncio.Event] = {}
        self._connect_locks: Dict[str, asyncio.Lock] = {}
        self._inflight: Dict[str, int] = {}
        self._idle_tasks: Dict[str, asyncio.Task[None]] = {}
        self._last_reconnect: Dict[str, float] = {}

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
            # Adjuntos de Telegram que `drive_upload` puede subir (ADR-034)
            "DRIVE_OUTBOX_DIR": str(Path(self.settings.drive_outbox_dir).expanduser()),
            # Token de Folio (ADR-028): solo se lee del fichero local, nunca se registra en logs
            "FOLIO_TOKEN": read_token_file(self.settings.folio_token_path),
        }

    def _obsidian_running(self) -> bool:
        return is_obsidian_running(self.settings.obsidian_host, self.settings.obsidian_port)

    def _register_lazy_server(self, s_name: str, s_conf: Dict[str, Any]) -> None:
        """Registra las herramientas declaradas de un servidor bajo demanda sin arrancar su proceso."""
        declared: List[ToolSpec] = []
        for raw_tool in s_conf.get("tools") or []:
            tool_name = str(raw_tool.get("name", "")).strip()
            if not tool_name:
                continue
            spec = ToolSpec(
                name=tool_name,
                description=str(raw_tool.get("description") or ""),
                parameters=dict(raw_tool.get("parameters") or {}),
            )
            declared.append(spec)
            self._tools[spec.name] = spec
            self._tool_to_server[spec.name] = s_name

        self._lazy_tools[s_name] = declared
        idle = s_conf.get("idle_timeout_seconds", 0)
        logger.info(
            "Servidor MCP '%s' en modo bajo demanda (%d herramientas declaradas; idle=%ss).",
            s_name,
            len(declared),
            idle,
        )

    async def start(self) -> None:
        """Inicializa en paralelo los servidores MCP activos y registra los diferidos."""
        servers = self._load_servers_config()
        self._server_configs = dict(servers)
        eager: List[tuple[str, Dict[str, Any]]] = []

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

            if s_conf.get("lazy", False):
                self._register_lazy_server(s_name, s_conf)
                continue

            eager.append((s_name, s_conf))

        if eager:
            await asyncio.gather(*(self._connect(s_name, s_conf) for s_name, s_conf in eager))

    async def connect_server(self, name: str) -> bool:
        """Conecta en caliente un servidor configurado (p. ej. mcp-obsidian tras abrir Obsidian)."""
        lock = self._connect_locks.setdefault(name, asyncio.Lock())
        async with lock:
            if name in self._sessions:
                return True
            conf = self._server_configs.get(name) or self._load_servers_config().get(name)
            if not conf or conf.get("disabled", False):
                return False
            self._server_configs[name] = conf
            return await self._connect(name, conf)

    def is_connected(self, name: str) -> bool:
        """Indica si el servidor tiene una sesión abierta."""
        return name in self._sessions

    def _in_reconnect_cooldown(self, name: str) -> bool:
        last = self._last_reconnect.get(name)
        return last is not None and time.monotonic() - last < RECONNECT_COOLDOWN_SECONDS

    async def _drop_server(self, name: str) -> None:
        """Olvida la sesión del servidor y cierra limpiamente su tarea propietaria."""
        await self._disconnect_server(name, restore_lazy_tools=name in self._lazy_tools)

    async def reconnect_server(self, name: str, *, force: bool = False) -> bool:
        """Cierra la sesión del servidor (si la hay) y vuelve a conectarlo.

        Respeta un enfriamiento de `RECONNECT_COOLDOWN_SECONDS` por servidor para no martillear
        un servicio caído; `force=True` (botón de /status) lo salta.
        """
        conf = self._load_servers_config().get(name)
        if not conf or conf.get("disabled", False):
            return False
        if not force and self._in_reconnect_cooldown(name):
            return name in self._sessions
        self._last_reconnect[name] = time.monotonic()
        self._server_configs[name] = conf
        await self._drop_server(name)
        logger.info("Reconectando servidor MCP '%s'...", name)
        return await self._connect(name, conf)

    async def ensure_http_servers(self) -> None:
        """Reconecta los servidores HTTP activos declarados que no están conectados (con enfriamiento)."""
        for name, conf in self._load_servers_config().items():
            if (
                conf.get("url")
                and not conf.get("disabled", False)
                and not conf.get("lazy", False)
                and name not in self._sessions
            ):
                await self.reconnect_server(name)

    @staticmethod
    def _stdio_params(s_conf: Dict[str, Any], env_map: Dict[str, str]) -> StdioServerParameters:
        """Parámetros del subproceso stdio con las variables ${VAR} ya resueltas."""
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
        return StdioServerParameters(command=command, args=args, env=merged_env)

    @staticmethod
    async def _open_http(
        s_name: str,
        s_conf: Dict[str, Any],
        env_map: Dict[str, str],
        server_stack: AsyncExitStack,
    ) -> Optional[Any]:
        """Abre el transporte Streamable HTTP; None si falta una variable de las cabeceras."""
        raw_headers = {str(k): str(v) for k, v in (s_conf.get("headers") or {}).items()}
        missing = sorted(
            {name for value in raw_headers.values() for name in _missing_env_vars(value, env_map)}
        )
        if missing:
            # Solo el nombre de la variable: nunca el valor de la cabecera
            logger.warning(
                "Servidor MCP '%s' omitido: falta %s para sus cabeceras.",
                s_name,
                ", ".join(missing),
            )
            return None
        url = _expand_env_vars(str(s_conf["url"]), env_map)
        parsed = urlparse(url)
        hostname = parsed.hostname or ""
        has_auth = any(k.lower() == "authorization" for k in raw_headers)
        if parsed.scheme not in ("http", "https") or not hostname:
            logger.warning(
                "Servidor MCP '%s' omitido: URL no válida (se exige http/https).", s_name
            )
            return None
        if has_auth and parsed.scheme == "http" and hostname not in LOOPBACK_HOSTS:
            # Una credencial nunca viaja en claro fuera de loopback
            logger.warning(
                "Servidor MCP '%s' omitido: cabecera Authorization sobre http fuera de loopback.",
                s_name,
            )
            return None
        headers = {k: _expand_env_vars(v, env_map) for k, v in raw_headers.items()}
        # Sin proxies del entorno ni redirecciones: la cabecera solo va al destino configurado
        http_client = await server_stack.enter_async_context(
            httpx2.AsyncClient(
                headers=headers,
                timeout=MCP_HTTP_TIMEOUT,
                follow_redirects=False,
                trust_env=False,
            )
        )
        return await server_stack.enter_async_context(
            streamable_http_client(url, http_client=http_client)
        )

    async def _connect(self, s_name: str, s_conf: Dict[str, Any]) -> bool:
        if s_name in self._sessions:
            return True

        loop = asyncio.get_running_loop()
        ready: asyncio.Future[bool] = loop.create_future()
        stop_event = asyncio.Event()

        async def _owner() -> None:
            env_map = self._env_map()
            server_stack = AsyncExitStack()
            try:
                logger.info("Conectando con servidor MCP '%s'...", s_name)
                if s_conf.get("url"):
                    streams = await self._open_http(s_name, s_conf, env_map, server_stack)
                    if streams is None:
                        if not ready.done():
                            ready.set_result(False)
                        return
                    read_stream, write_stream = streams
                else:
                    read_stream, write_stream = await server_stack.enter_async_context(
                        stdio_client(self._stdio_params(s_conf, env_map))
                    )
                session = await server_stack.enter_async_context(
                    ClientSession(read_stream, write_stream)
                )
                await asyncio.wait_for(session.initialize(), timeout=self.init_timeout_seconds)
                tools_res = await asyncio.wait_for(
                    session.list_tools(), timeout=self.init_timeout_seconds
                )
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
                if not ready.done():
                    ready.set_result(True)
                await stop_event.wait()
            except (Exception, asyncio.CancelledError) as e:
                # El transporte HTTP falla dentro de un grupo de tareas de anyio: su error llega
                # aquí como cancelación y solo al cerrar la pila en esta misma tarea aflora el fallo
                error: BaseException = e
                try:
                    await server_stack.aclose()
                except Exception as close_error:
                    error = close_error
                if isinstance(error, asyncio.CancelledError):
                    if not ready.done():
                        ready.set_result(False)
                    raise
                if s_conf.get("url"):
                    # Transporte HTTP: solo el tipo; el mensaje podría incluir valores de cabecera
                    detail = _error_type_name(error)
                else:
                    detail = _describe_error(error)
                logger.error("Error al conectar con servidor MCP '%s': %s", s_name, detail)
                if not ready.done():
                    ready.set_result(False)
                return

            try:
                await server_stack.aclose()
            except Exception as close_error:
                logger.debug(
                    "Aviso al cerrar sesión MCP '%s' (%s).", s_name, _error_type_name(close_error)
                )

        # Cada servidor vive en su propia tarea para permitir arranque paralelo y cierre individual
        # respetando la afinidad de tarea que exige anyio para sus cancel scopes.
        owner_task = asyncio.create_task(_owner(), name=f"mcp-owner-{s_name}")
        try:
            connected = await ready
        except asyncio.CancelledError:
            owner_task.cancel()
            try:
                await owner_task
            except asyncio.CancelledError:
                pass
            raise

        if not connected:
            try:
                await owner_task
            except Exception:
                pass
            return False

        self._server_tasks[s_name] = owner_task
        self._server_stop_events[s_name] = stop_event
        return True

    async def _disconnect_server(self, s_name: str, *, restore_lazy_tools: bool) -> None:
        """Cierra la sesión y el subproceso de un servidor concreto."""
        idle_task = self._idle_tasks.pop(s_name, None)
        if idle_task is not None and idle_task is not asyncio.current_task():
            idle_task.cancel()

        self._sessions.pop(s_name, None)
        stop_event = self._server_stop_events.pop(s_name, None)
        owner_task = self._server_tasks.pop(s_name, None)

        if stop_event is not None:
            stop_event.set()
        if owner_task is not None:
            try:
                await asyncio.wait_for(owner_task, CLOSE_STACK_TIMEOUT_SECONDS)
            except Exception as e:
                logger.debug("Aviso al detener tarea MCP '%s' (%s).", s_name, _error_type_name(e))

        for tool_name in [t for t, srv in self._tool_to_server.items() if srv == s_name]:
            self._tool_to_server.pop(tool_name, None)
            self._tools.pop(tool_name, None)

        if restore_lazy_tools and s_name in self._lazy_tools:
            for spec in self._lazy_tools[s_name]:
                self._tools[spec.name] = spec
                self._tool_to_server[spec.name] = s_name

    def _schedule_idle_disconnect(self, s_name: str) -> None:
        """Programa el cierre automático de un servidor bajo demanda tras inactividad."""
        conf = self._server_configs.get(s_name, {})
        idle_timeout = float(conf.get("idle_timeout_seconds", 0) or 0)
        if idle_timeout <= 0:
            return

        prev = self._idle_tasks.pop(s_name, None)
        if prev is not None and not prev.done():
            prev.cancel()

        async def _idle_close() -> None:
            try:
                await asyncio.sleep(idle_timeout)
            except asyncio.CancelledError:
                return
            lock = self._connect_locks.setdefault(s_name, asyncio.Lock())
            async with lock:
                if self._inflight.get(s_name, 0) > 0 or s_name not in self._sessions:
                    return
                logger.info(
                    "Servidor MCP bajo demanda '%s' inactivo tras %.0fs; cerrando para liberar RAM.",
                    s_name,
                    idle_timeout,
                )
                await self._disconnect_server(s_name, restore_lazy_tools=True)

        self._idle_tasks[s_name] = asyncio.create_task(_idle_close(), name=f"mcp-idle-{s_name}")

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
        is_upload = name == DRIVE_UPLOAD_TOOL
        try:
            result = await asyncio.wait_for(
                session.call_tool(name=name, arguments=arguments),
                timeout=DRIVE_UPLOAD_TIMEOUT_SECONDS if is_upload else self.call_timeout_seconds,
            )
        except TimeoutError:
            if not is_upload:
                raise
            raise MCPToolError(
                name,
                "La subida tarda demasiado, pero puede completarse sola. Antes de repetirla, "
                "comprueba con drive_search si el fichero ya está.",
            ) from None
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
        if not server_name:
            raise ValueError(f"Herramienta '{name}' no disponible o su servidor no está conectado.")

        is_lazy = server_name in self._lazy_tools
        if server_name not in self._sessions:
            if not is_lazy or not await self.connect_server(server_name):
                raise ValueError(
                    f"Herramienta '{name}' no disponible o su servidor no está conectado."
                )

        if is_lazy:
            prev_idle = self._idle_tasks.pop(server_name, None)
            if prev_idle is not None and not prev_idle.done():
                prev_idle.cancel()
            self._inflight[server_name] = self._inflight.get(server_name, 0) + 1

        logger.debug("Ejecutando herramienta MCP '%s' en servidor '%s'...", name, server_name)
        try:
            combined = await self._execute_session_tool(server_name, name, arguments)
            # Solo en mcp-obsidian y solo si el propio servidor devolvió un error textual de conexión
            if server_name == OBSIDIAN_SERVER and _looks_like_obsidian_connection_error(combined):
                fallback = await self._handle_obsidian_fallback(name, arguments)
                if fallback is not None:
                    return fallback
            logger.debug(
                "Herramienta '%s' ejecutada exitosamente (retorno: %d caracteres).",
                name,
                len(combined),
            )
            return combined
        except Exception as e:
            # Solo fallos de transporte: un error de la propia herramienta no se reintenta
            if not isinstance(e, (MCPToolError, PermissionError)) and self._is_http_server(
                server_name
            ):
                return await self._retry_http_call(server_name, name, arguments, e)
            err_str = str(e)
            if server_name == OBSIDIAN_SERVER and (
                isinstance(e, TimeoutError)
                or any(phrase in err_str for phrase in _CONNECTION_ERROR_PHRASES)
            ):
                fallback = await self._handle_obsidian_fallback(name, arguments)
                if fallback is not None:
                    return fallback
            raise
        finally:
            if is_lazy:
                remaining = max(0, self._inflight.get(server_name, 1) - 1)
                self._inflight[server_name] = remaining
                if remaining == 0 and server_name in self._sessions:
                    self._schedule_idle_disconnect(server_name)

    def _is_http_server(self, server_name: str) -> bool:
        conf = self._load_servers_config().get(server_name) or {}
        return bool(conf.get("url"))

    async def _retry_http_call(
        self, server_name: str, name: str, arguments: Dict[str, Any], error: Exception
    ) -> str:
        """Fallo de transporte en un servidor HTTP: una reconexión y un único reintento."""
        # Solo el tipo: el mensaje de un error HTTP puede llevar cabeceras
        logger.warning(
            "Fallo de transporte en '%s' (%s); reconectando.", server_name, _error_type_name(error)
        )
        if self._in_reconnect_cooldown(server_name):
            # Dentro del enfriamiento no se reconecta: se olvida la sesión muerta para que
            # `ensure_http_servers` la recupere después, y no se reintenta sobre ella
            await self._drop_server(server_name)
            raise error
        if not await self.reconnect_server(server_name) or server_name not in self._sessions:
            raise error
        if self._tool_to_server.get(name) != server_name:
            raise error
        return await self._execute_session_tool(server_name, name, arguments)

    async def close(self) -> None:
        """Cierra todas las sesiones MCP de forma limpia."""
        had_state = bool(self._server_tasks or self._sessions or self._idle_tasks)
        for idle_task in list(self._idle_tasks.values()):
            if not idle_task.done():
                idle_task.cancel()
        self._idle_tasks.clear()

        if self._server_tasks:
            await asyncio.gather(
                *(
                    self._disconnect_server(s_name, restore_lazy_tools=False)
                    for s_name in list(self._server_tasks)
                )
            )

        self._sessions.clear()
        self._tools.clear()
        self._tool_to_server.clear()
        self._lazy_tools.clear()
        self._server_configs.clear()
        self._inflight.clear()
        if had_state:
            logger.info("Sesiones MCP cerradas limpiamente.")
