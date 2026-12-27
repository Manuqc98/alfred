"""Orquestador conversacional principal de Alfred con integración MCP y Permission Gate."""

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, FrozenSet, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from alfred.agent.budget import BudgetMonitor
from alfred.agent.prompt import (
    CONSOLIDATION_PROMPT,
    build_background_system_prompt,
    build_system_prompt,
    current_time_note,
)
from alfred.config import Settings
from alfred.llm.base import LLMProvider
from alfred.llm.types import (
    Attachment,
    GenerateOptions,
    LLMResponse,
    Message,
    Role,
    ToolCall,
    ToolResult,
    ToolSpec,
)
from alfred.mcp.client import MCPManager, MCPToolError
from alfred.memory.db import get_recent_messages, save_message
from alfred.memory.longterm import MEMORY_FILES, LongTermMemory
from alfred.security.actions import format_approved_result, requires_memory_confirmation
from alfred.security.approval import ActionRegistry, MemoryUndoRegistry, PendingAction
from alfred.security.permissions import PermissionGate, PermissionLevel
from alfred.security.redaction import parse_allowlist, redact_sensitive_data
from alfred.tools.registry import LocalToolRegistry
from alfred.vault.context import (
    VaultMapCache,
    VaultRetriever,
    extract_prefetch_query,
    format_vault_hints,
    sanitize_vault_text,
)

logger = logging.getLogger("alfred.agent.loop")

MAX_TOOL_OUTPUT_CHARS: int = 12000
SILENT_TOKEN = "[SILENT]"
STEP_LIMIT_REPLY = "He completado las consultas pero alcancé el límite de pasos operativos."

MEMORY_TOOLS: FrozenSet[str] = frozenset({"memory_add", "memory_replace", "memory_remove"})
# Herramientas AUTO que mutan el mismo fichero Markdown local y no deben ejecutarse a la vez
SERIAL_AUTO_TOOLS: FrozenSet[str] = MEMORY_TOOLS | frozenset({"vault_append"})
VAULT_CONTEXT_TOOLS: FrozenSet[str] = frozenset(
    {"vault_read_note", "vault_search", "vault_status_and_index", "vault_semantic_search"}
)
# Borrados que el usuario permite sin confirmar en la conversación, pero no a una tarea de
# fondo: el heartbeat lee correo no confiable y nadie revisaría lo que borra.
AUTO_DELETE_TOOLS: FrozenSet[str] = frozenset(
    {"gcal_delete_event", "hevy_delete_routine", "hevy_delete_folder"}
)
# Herramientas que una tarea de fondo no debe usar por su cuenta (evita tareas que se
# reprograman a sí mismas, que reescriben la memoria o que borran sin que el usuario esté presente).
BACKGROUND_EXCLUDED_TOOLS: FrozenSet[str] = (
    MEMORY_TOOLS
    | AUTO_DELETE_TOOLS
    | {
        "schedule_create",
        "schedule_cancel",
        # El planificador de gimnasio crea y borra rutinas y eventos: solo a petición del usuario
        # o desde la revisión del viernes, en código (ADR-022)
        "gym_plan_week",
        # Drive solo se consulta cuando el usuario lo pide (drive_upload ya exige confirmación)
        "drive_search",
        # Hace hasta cientos de peticiones a TMDB: solo cuando el usuario lo pregunta (ADR-040)
        "watchlist_streaming",
    }
)

# Herramientas que siguen existiendo para el código (precargas, recetas, planificador) pero que no
# se ofrecen al LLM en ningún catálogo: solo las usa el código o repiten lo que ya hacen las
# `vault_*` (ADR-042). No cambia su nivel de permiso: `permissions.yaml` y `MCPManager` siguen igual
LLM_HIDDEN_TOOLS: FrozenSet[str] = frozenset(
    {
        # Solo código
        "hevy_exercise_catalog",
        "hevy_regenerate_dashboards",
        "hevy_check_new_workouts",
        "hevy_sync_incremental",
        "hevy_sync_csv",
        "gcal_status",
        "convert_to_markdown",
        "vault_convert_to_markdown",
        "gmail_list_attachments",
        "gmail_stage_attachment",
        # Redundantes con vault_* (que leen del disco aunque Obsidian esté cerrado)
        "obsidian_get_file_contents",
        "obsidian_batch_get_file_contents",
        "obsidian_list_files_in_vault",
        "obsidian_list_files_in_dir",
        "obsidian_simple_search",
        "obsidian_complex_search",
        "obsidian_search_by_tag",
        "obsidian_get_frontmatter",
        "obsidian_get_recent_changes",
        "obsidian_list_commands",
        "obsidian_put_content",
        "obsidian_append_content",
    }
)

_UNFULFILLED_ACTION_RE = re.compile(
    r"(?i)\b(?:"
    r"procedo a\s+(?:limpiar|reconstruir|crear|eliminar|borrar|actualizar|modificar|revisar|hacer|ejecutar)|"
    r"voy a\s+(?:solucionarlo|eliminarl[oa]s?|recrearl[oa]s?|crearl[oa]s?|actualizarl[oa]s?|modificarl[oa]s?|limpiar|reconstruir)\b|"
    r"empiezo\s+(?:a|por)\s+(?:eliminar|borrar|crear|recrear|limpiar)|"
    r"(?:eliminaré|borraré|recrearé|crearé|actualizaré)\s+(?:las?|los?|el|esta|estas|ahora)\b"
    r")"
)
_DEFERRAL_GUARD_RE = re.compile(
    r"(?i)(?:\?|no puedo|no es posible|no tengo acceso|necesito que|¿quieres|confirma)"
)
_UNFULFILLED_ACTION_NUDGE = (
    "[Sistema: No describas acciones pendientes ni pasos futuros como respuesta final. "
    "Ejecuta AHORA mediante llamadas a herramientas todo lo que acabas de anunciar y "
    "responde al usuario únicamente cuando los cambios estén ya hechos y verificados.]"
)
_UNVERIFIED_MUTATION_RE = re.compile(
    r"(?i)\b(?:"
    r"he\s+(?:apagado|encendido|activado|desactivado|puesto|cambiado|creado|recreado|"
    r"borrado|eliminado|actualizado|modificado|omitido|recuperado|programado|cancelado|"
    r"guardado|anotado|reservado)\b|"
    r"queda\s+(?:anotado|guardado|apagado|encendido|programado|eliminado|borrado|creado)\b"
    r")"
)
_UNVERIFIED_NEGATION_RE = re.compile(
    r"(?i)(?:\?|\bno\s+he\b|\bno\s+(?:puedo|pude|es\s+posible|tengo|hay)\b|\bsin\s+haber\b|"
    r"\bantes\s+de\b|\bnecesito\s+que\b|\bconfirma)"
)
_UNVERIFIED_MUTATION_NUDGE = (
    "[Sistema: Has afirmado haber realizado una acción o cambio sin haber ejecutado ninguna "
    "herramienta en este turno. Ejecuta AHORA la herramienta correspondiente o corrige tu "
    "respuesta indicando con honestidad que el cambio no se ha aplicado.]"
)


def _looks_like_unfulfilled_action(text: str) -> bool:
    """Detecta respuestas que anuncian ejecución inmediata sin haber lanzado herramientas."""
    return bool(_UNFULFILLED_ACTION_RE.search(text)) and not _DEFERRAL_GUARD_RE.search(text)


def _looks_like_unverified_mutation(text: str) -> bool:
    """Detecta afirmaciones en pasado de haber aplicado un cambio sin ejecutar herramientas."""
    return bool(_UNVERIFIED_MUTATION_RE.search(text)) and not _UNVERIFIED_NEGATION_RE.search(text)


# Historial que se envía al LLM: los resultados de herramientas de turnos anteriores a estos
# últimos se recortan (la base de datos conserva el resultado completo)
FULL_TOOL_RESULT_TURNS = 2
OLD_TOOL_RESULT_CHARS = 500
PROACTIVE_PREFIX = "[Mensaje automático de Alfred — "
MAX_PROACTIVE_HISTORY_PAIRS = 2
CONVERSATION_TASK = "Conversación"

_WRAPPED_CONTENT = re.compile(
    r"^(<untrusted_external_content[^>]*>)\n(.*)\n(</untrusted_external_content>)$", re.S
)

ProgressCallback = Callable[[str], Awaitable[None]]


def _truncate_output(text: str, max_chars: int = MAX_TOOL_OUTPUT_CHARS) -> str:
    """Limita la longitud del texto de salida de una herramienta para controlar consumo de contexto."""
    if len(text) > max_chars:
        excess = len(text) - max_chars
        return f"{text[:max_chars]}\n\n[... Truncado: {excess} caracteres omitidos por límite de contexto ...]"
    return text


def _trim_to_turn_boundary(history: List[Message]) -> List[Message]:
    """Descarta los mensajes iniciales hasta el primer turno de usuario.

    La ventana de memoria puede cortar a mitad de un par llamada/resultado de herramienta;
    Gemini rechaza un `function_response` sin su `function_call` previo.
    """
    for i, msg in enumerate(history):
        if msg.role == Role.USER:
            return history[i:]
    return []


def _prune_proactive_noise(
    history: List[Message], keep_recent: int = MAX_PROACTIVE_HISTORY_PAIRS
) -> List[Message]:
    """Conserva solo los últimos `keep_recent` intercambios proactivos en la ventana del LLM.

    Los briefings, alertas de cuotas o heartbeats antiguos siguen en SQLite y FTS5 para
    `conversation_search`, pero no saturan ni distraen la conversación activa.
    """
    proactive_spans: List[Tuple[int, int]] = []
    i = 0
    while i < len(history):
        msg = history[i]
        if msg.role == Role.USER and (msg.content or "").startswith(PROACTIVE_PREFIX):
            end = i + 1
            if (
                end < len(history)
                and history[end].role == Role.ASSISTANT
                and not history[end].tool_calls
            ):
                end += 1
            proactive_spans.append((i, end))
            i = end
            continue
        i += 1

    if len(proactive_spans) <= keep_recent:
        return history

    drop_indices = {
        idx
        for start, end in proactive_spans[: len(proactive_spans) - keep_recent]
        for idx in range(start, end)
    }
    return [msg for idx, msg in enumerate(history) if idx not in drop_indices]


def _wrap_untrusted(source: str, body: str, extra_attrs: str = "") -> str:
    safe_body = sanitize_vault_text(body)
    return f'<untrusted_external_content source="{source}"{extra_attrs}>\n{safe_body}\n</untrusted_external_content>'


def _shorten_result(result: ToolResult, max_chars: int) -> ToolResult:
    """Recorta un resultado antiguo manteniendo el encapsulado de contenido no confiable."""
    match = _WRAPPED_CONTENT.match(result.content)
    head, body, tail = match.groups() if match else ("", result.content, "")
    if len(body) <= max_chars:
        return result
    short = (
        f"{body[:max_chars]}\n[… resultado de un turno anterior recortado: "
        f"{len(body) - max_chars} caracteres omitidos. Si lo necesitas, vuelve a consultarlo.]"
    )
    return replace(result, content=f"{head}\n{short}\n{tail}" if match else short)


def _compact_old_tool_results(
    history: List[Message],
    keep_turns: int = FULL_TOOL_RESULT_TURNS,
    max_chars: int = OLD_TOOL_RESULT_CHARS,
) -> List[Message]:
    """Recorta los resultados de herramientas anteriores a los últimos `keep_turns` turnos.

    Las parejas llamada/resultado se conservan (Gemini las exige) y solo cambia lo que se
    envía al LLM: listados de eventos o correos de hace varios turnos ya no se pagan en
    cada petición.
    """
    user_turns = [i for i, m in enumerate(history) if m.role == Role.USER]
    if len(user_turns) <= keep_turns:
        return history
    cutoff = user_turns[-keep_turns]
    return [
        replace(msg, tool_results=[_shorten_result(r, max_chars) for r in msg.tool_results])
        if i < cutoff and msg.role == Role.TOOL and msg.tool_results
        else msg
        for i, msg in enumerate(history)
    ]


def _stamp_current_time(messages: List[Message], note: str) -> List[Message]:
    """Antepone la fecha y hora al último mensaje del usuario, sin persistirla.

    Fuera del system prompt, las instrucciones y las herramientas son idénticas entre
    peticiones y Gemini puede servirlas desde su caché implícita (se cobran al 10 %).
    """
    for i in range(len(messages) - 1, -1, -1):
        if messages[i].role == Role.USER:
            stamped = replace(messages[i], content=f"{note}\n{messages[i].content or ''}")
            return messages[:i] + [stamped] + messages[i + 1 :]
    return list(messages)


@dataclass
class ProcessResult:
    """Resultado devuelto por el orquestador tras procesar un turno."""

    text: Optional[str] = None
    pending_action: Optional[PendingAction] = None
    executed_calls: List[ToolCall] = field(default_factory=list)
    # Resultados (ya enmascarados y encapsulados) de las herramientas ejecutadas en el turno
    tool_results: List[ToolResult] = field(default_factory=list)
    # Instantánea previa de USER.md / MEMORY.md para el botón «Deshacer» (ADR-025)
    memory_undo_id: Optional[str] = None
    # Modelo real que generó la respuesta (p. ej. tras conmutación en la cadena de respaldo)
    model_name: Optional[str] = None

    @property
    def requires_approval(self) -> bool:
        return self.pending_action is not None


class AgentOrchestrator:
    """Gestiona el flujo completo: memoria, prompt dinámico, ejecución MCP y Permission Gate."""

    def __init__(
        self,
        settings: Settings,
        provider: LLMProvider,
        mcp_manager: Optional[MCPManager] = None,
        permission_gate: Optional[PermissionGate] = None,
        action_registry: Optional[ActionRegistry] = None,
        db_path: Optional[Path] = None,
        max_tool_iterations: Optional[int] = None,
        local_tools: Optional[LocalToolRegistry] = None,
        long_term_memory: Optional[LongTermMemory] = None,
        vault_map: Optional[VaultMapCache] = None,
        vault_retriever: Optional[VaultRetriever] = None,
        light_provider: Optional[LLMProvider] = None,
        budget: Optional[BudgetMonitor] = None,
    ) -> None:
        self.settings = settings
        self.provider = provider
        self.light_provider = light_provider
        self.budget = budget
        self.mcp_manager = mcp_manager
        self.permission_gate = permission_gate or PermissionGate()
        self.action_registry = action_registry or ActionRegistry()
        self.memory_undo_registry = MemoryUndoRegistry()
        self.local_tools = local_tools or LocalToolRegistry()
        self.long_term_memory = long_term_memory
        self.vault_map = vault_map
        self.vault_retriever = vault_retriever
        self.db_path = db_path or settings.database_path
        self.max_tool_iterations = max_tool_iterations or settings.max_tool_iterations
        self._redaction_allowlist = parse_allowlist(settings.redaction_allowlist)
        self._session_locks: Dict[str, asyncio.Lock] = {}

    # ------------------------------------------------------------------
    # Utilidades internas
    # ------------------------------------------------------------------

    def session_lock(self, session_id: str) -> asyncio.Lock:
        """Bloqueo por sesión: evita que tareas de fondo intercalen turnos a mitad de un ciclo."""
        lock = self._session_locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._session_locks[session_id] = lock
        return lock

    def redact(self, text: str) -> str:
        return redact_sensitive_data(text, self._redaction_allowlist)

    def _resolve_tone(self, tone: Optional[str]) -> str:
        return str(tone or self.settings.alfred_tone or "jarvis")

    def _system_prompt(
        self, tone: str, *, include_vault_map: bool = True, compact: bool = False
    ) -> str:
        profile = memory = vault_map_text = ""
        if self.long_term_memory:
            profile = self.redact(self.long_term_memory.read("user"))
            memory = self.redact(self.long_term_memory.read("memory"))
        if compact:
            return build_background_system_prompt(
                timezone_str=self.settings.timezone,
                tone=tone,
                user_profile=profile,
                long_term_memory=memory,
            )
        if include_vault_map and self.vault_map:
            try:
                vault_map_text = self.redact(self.vault_map.get())
            except Exception as exc:
                logger.warning("No se pudo generar el mapa del vault (%s).", type(exc).__name__)
        return build_system_prompt(
            timezone_str=self.settings.timezone,
            tone=tone,
            user_profile=profile,
            long_term_memory=memory,
            vault_map=vault_map_text,
        )

    def _available_tools(
        self,
        only_auto: bool = False,
        include: Optional[FrozenSet[str]] = None,
        exclude: FrozenSet[str] = frozenset(),
    ) -> List[ToolSpec]:
        """Herramientas internas + MCP, sin las DENY ni las ocultas y opcionalmente solo las AUTO."""
        specs: List[ToolSpec] = list(self.local_tools.get_tools())
        if self.mcp_manager:
            specs.extend(self.mcp_manager.get_tools())
        specs = [
            s
            for s in self.permission_gate.filter_tools_for_llm(specs)
            if s.name not in LLM_HIDDEN_TOOLS
        ]
        if include is not None:
            specs = [s for s in specs if s.name in include]
        if only_auto:
            specs = [
                s for s in specs if self.permission_gate.get_level(s.name) == PermissionLevel.AUTO
            ]
        return [s for s in specs if s.name not in exclude]

    async def _load_history(self, session_id: str) -> List[Message]:
        history = await get_recent_messages(
            self.db_path,
            limit=self.settings.memory_window_size,
            session_id=session_id,
        )
        return _compact_old_tool_results(_prune_proactive_noise(_trim_to_turn_boundary(history)))

    async def _close_orphan_calls(self, history: List[Message], session_id: str) -> None:
        """Invariante de Tool Calling: cierra llamadas sin resultado del turno previo.

        Ocurre si el usuario ignoró un botón de confirmación y envió un mensaje nuevo. Las
        acciones pendientes de esa sesión se invalidan para que un toque tardío no inserte
        resultados duplicados en el historial.
        """
        if not (history and history[-1].role == Role.ASSISTANT and history[-1].tool_calls):
            return
        orphan_calls = history[-1].tool_calls
        logger.info(
            "Detectadas %d llamadas a herramientas sin resolver en el turno previo; cerrando con resultado de cancelación.",
            len(orphan_calls),
        )
        cancellation_results = [
            ToolResult(
                call_id=c.id,
                name=c.name,
                content="Acción cancelada o ignorada por el usuario al enviar una nueva solicitud.",
                is_error=True,
            )
            for c in orphan_calls
        ]
        close_tool_msg = Message.tool(cancellation_results)
        await save_message(self.db_path, close_tool_msg, session_id=session_id)
        history.append(close_tool_msg)
        self.action_registry.discard_session(session_id)

    def _denied_result(self, call: ToolCall) -> ToolResult:
        logger.warning("Intento de ejecución bloqueado (DENY): '%s'", call.name)
        return ToolResult(
            call_id=call.id,
            name=call.name,
            content=_wrap_untrusted(
                call.name,
                f"Error de seguridad: La herramienta '{call.name}' está denegada por política de permisos y no puede ejecutarse.",
                ' security_block="true"',
            ),
            is_error=True,
        )

    def _hidden_result(self, call: ToolCall) -> ToolResult:
        """Resultado de error para una herramienta oculta al LLM (ADR-042): no se ejecuta."""
        logger.warning("El LLM pidió una herramienta oculta: '%s'; no se ejecuta.", call.name)
        return ToolResult(
            call_id=call.id,
            name=call.name,
            content=_wrap_untrusted(
                call.name,
                f"Error: la herramienta '{call.name}' no está disponible en la conversación.",
                ' security_block="true"',
            ),
            is_error=True,
        )

    def catalog_stats(self) -> Tuple[int, int, int]:
        """(herramientas visibles, ocultas, caracteres del catálogo) de la conversación."""
        visible = self._available_tools()
        all_names = {t.name for t in self.local_tools.get_tools()}
        if self.mcp_manager:
            all_names |= {t.name for t in self.mcp_manager.get_tools()}
        hidden = len(all_names & LLM_HIDDEN_TOOLS)
        chars = sum(
            len(t.name) + len(t.description or "") + len(json.dumps(t.parameters or {}))
            for t in visible
        )
        return len(visible), hidden, chars

    async def _execute_call(
        self, call: ToolCall, authorized: bool = False, max_output_chars: Optional[int] = None
    ) -> ToolResult:
        """Ejecuta una herramienta (interna o MCP), enmascara, trunca y encapsula su salida."""
        is_error = False
        try:
            if self.local_tools.has(call.name):
                raw_output = await self.local_tools.call(call.name, call.arguments)
            elif self.mcp_manager:
                raw_output = await self.mcp_manager.call_tool(call.name, call.arguments)
            else:
                raw_output = "Error: Gestor MCP no inicializado."
                is_error = True
        except MCPToolError as e:
            logger.warning("La herramienta MCP '%s' devolvió isError=True.", call.name)
            raw_output = e.content or str(e)
            is_error = True
        except Exception as e:
            logger.error("Error al ejecutar '%s' (%s).", call.name, type(e).__name__)
            raw_output = f"Error de ejecución: {e}"
            is_error = True

        # S6: Enmascarar datos financieros y personales sensibles
        # B3: Truncar salidas gigantes para no saturar tokens
        body = _truncate_output(
            self.redact(raw_output), max_output_chars or self.settings.max_tool_output_chars
        )
        extra = ' user_authorized="true"' if authorized else ""
        return ToolResult(
            call_id=call.id,
            name=call.name,
            content=_wrap_untrusted(call.name, body, extra),
            is_error=is_error,
        )

    def external_block(self, source: str, text: str) -> str:
        """Enmascara y encapsula datos externos obtenidos sin herramienta (p. ej. del vault)."""
        return _wrap_untrusted(source, self.redact(text))

    async def track_usage(self, response: LLMResponse, task: str, llm: LLMProvider) -> None:
        if not self.budget:
            return
        model = str(response.provider_meta.get("model") or llm.model_name)
        try:
            await self.budget.track(model, task, response.usage)
        except Exception as err:
            logger.warning("No se pudo registrar el consumo del LLM (%s).", type(err).__name__)

    async def collect_tool_results(
        self,
        calls: Sequence[Tuple[str, Dict[str, Any]]],
        max_output_chars: Optional[int] = None,
    ) -> List[ToolResult]:
        """Ejecuta herramientas AUTO en paralelo sin pasar por el LLM y devuelve sus resultados enmascarados."""
        allowed_calls: List[ToolCall] = []
        for idx, (name, arguments) in enumerate(calls):
            if (
                self.permission_gate.get_level(name) != PermissionLevel.AUTO
                or name in BACKGROUND_EXCLUDED_TOOLS
            ):
                logger.warning("Precarga de contexto: '%s' no está permitida, se omite.", name)
                continue
            allowed_calls.append(
                ToolCall(id=f"prefetch_{name}_{idx}", name=name, arguments=dict(arguments))
            )
        if not allowed_calls:
            return []
        return list(
            await asyncio.gather(
                *(
                    self._execute_call(call, max_output_chars=max_output_chars)
                    for call in allowed_calls
                )
            )
        )

    async def collect_tool_context(
        self,
        calls: Sequence[Tuple[str, Dict[str, Any]]],
        max_output_chars: Optional[int] = None,
    ) -> str:
        """Ejecuta herramientas AUTO sin pasar por el LLM y devuelve sus salidas ya enmascaradas.

        Lo usan las tareas de fondo para entregar los datos en el prompt en vez de confiar
        en que el modelo decida consultarlos.
        """
        results = await self.collect_tool_results(calls, max_output_chars=max_output_chars)
        return "\n\n".join(result.content for result in results)

    # ------------------------------------------------------------------
    # Turnos conversacionales
    # ------------------------------------------------------------------

    async def _build_vault_context_note(self, text: str) -> str:
        """Busca pistas breves en el vault para este turno, sin bloquear ni fallar si hay error."""
        if (
            not self.vault_retriever
            or not self.settings.vault_prefetch_enabled
            or self.settings.vault_prefetch_max_results <= 0
        ):
            return ""
        query = extract_prefetch_query(text)
        if not query:
            return ""
        # El retriever reparte el plazo: si los embeddings no llegan a tiempo devuelve lo léxico.
        # El wait_for exterior solo es la red de seguridad por si aun así se pasa
        timeout = self.settings.vault_prefetch_timeout_seconds
        try:
            hits = await asyncio.wait_for(
                self.vault_retriever.search(
                    query,
                    limit=self.settings.vault_prefetch_max_results,
                    budget_seconds=timeout,
                ),
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            logger.warning("Prefetch del vault superó el tiempo límite; continuando sin pistas.")
            return ""
        except Exception as exc:
            logger.warning("Prefetch del vault omitido (%s).", type(exc).__name__)
            return ""

        hints = format_vault_hints(hits, max_chars=self.settings.vault_prefetch_max_chars)
        if not hints:
            return ""
        return _wrap_untrusted("vault_context", self.redact(hints))

    async def process_user_message(
        self,
        text: str,
        session_id: str = "default",
        tone: Optional[str] = None,
        attachments: Optional[List[Attachment]] = None,
        progress: Optional[ProgressCallback] = None,
    ) -> ProcessResult:
        """Procesa un mensaje de usuario recuperando contexto, evaluando herramientas y permisos."""
        async with self.session_lock(session_id):
            history = await self._load_history(session_id)
            await self._close_orphan_calls(history, session_id)

            # Los adjuntos y pistas del vault se envían al LLM en este turno pero solo el texto se persiste
            user_msg = Message.user(text, attachments=attachments)
            await save_message(self.db_path, user_msg, session_id=session_id)

            vault_note = await self._build_vault_context_note(text)
            if vault_note:
                ephemeral_user_msg = replace(
                    user_msg,
                    content=f"{vault_note}\n\n{user_msg.content or ''}",
                )
            else:
                ephemeral_user_msg = user_msg

            active_tone = self._resolve_tone(tone)
            messages_to_send = (
                [Message.system(self._system_prompt(active_tone))] + history + [ephemeral_user_msg]
            )
            if self.mcp_manager:
                # Un servidor HTTP (Folio) que arrancó después o se cayó vuelve al catálogo
                try:
                    await self.mcp_manager.ensure_http_servers()
                except Exception as exc:
                    logger.warning(
                        "No se pudo reconectar un servidor MCP HTTP (%s).", type(exc).__name__
                    )

            return await self._run_tool_loop(
                messages_to_send=messages_to_send,
                available_tools=self._available_tools(),
                session_id=session_id,
                active_tone=active_tone,
                progress=progress,
                thinking_level=self.settings.llm_thinking_level,
            )

    async def _run_tool_loop(
        self,
        messages_to_send: List[Message],
        available_tools: List[ToolSpec],
        session_id: str,
        active_tone: str,
        *,
        persist: bool = True,
        interactive: bool = True,
        progress: Optional[ProgressCallback] = None,
        provider: Optional[LLMProvider] = None,
        task: str = CONVERSATION_TASK,
        thinking_level: Optional[str] = None,
        already_executed: bool = False,
        response_mime_type: Optional[str] = None,
        temperature: Optional[float] = None,
    ) -> ProcessResult:
        """Ejecuta el ciclo de razonamiento y despacho de herramientas hasta respuesta final o confirmación.

        En modo no interactivo (tareas de fondo) no se persiste nada, las herramientas que
        requieren confirmación devuelven error en lugar de pausar y solo se aceptan las
        herramientas ofrecidas.
        """
        llm = provider or self.provider
        options = GenerateOptions(
            temperature=self.settings.llm_temperature if temperature is None else temperature,
            thinking_level=thinking_level,
            response_mime_type=response_mime_type,
        )
        offered = {t.name for t in available_tools}
        executed: List[ToolCall] = []
        gathered: List[ToolResult] = []
        memory_snapshots: Dict[str, str] = {}
        last_model: Optional[str] = None
        nudged = False
        messages_to_send = _stamp_current_time(
            messages_to_send, current_time_note(self.settings.timezone)
        )

        def _finalize_memory_undo() -> Optional[str]:
            if not interactive or not self.long_term_memory or not memory_snapshots:
                return None
            changed = {
                file_key: prev
                for file_key, prev in memory_snapshots.items()
                if self.long_term_memory.read(file_key) != prev
            }
            if not changed:
                return None
            return self.memory_undo_registry.register(session_id, changed).id

        for iteration in range(1, self.max_tool_iterations + 1):
            logger.info(
                "Invocando LLM (iteración %d, %d mensajes, %d herramientas disponibles)...",
                iteration,
                len(messages_to_send),
                len(available_tools),
            )
            response = await llm.generate(
                messages=messages_to_send,
                tools=available_tools if available_tools else None,
                options=options,
            )
            last_model = str(response.provider_meta.get("model") or llm.model_name)
            await self.track_usage(response, task, llm)

            # Si el modelo no pide herramientas, comprobar antes si prometió ejecutar algo o
            # afirmó haber aplicado un cambio sin ejecutar ninguna herramienta en este turno
            if not response.has_tool_calls:
                nudge: Optional[str] = None
                if (
                    interactive
                    and available_tools
                    and not nudged
                    and iteration < self.max_tool_iterations
                    and response.content
                ):
                    if _looks_like_unfulfilled_action(response.content):
                        nudge = _UNFULFILLED_ACTION_NUDGE
                        logger.warning(
                            "El LLM anunció acciones inmediatas sin llamar herramientas; reintentando."
                        )
                    elif (
                        not executed
                        and not already_executed
                        and _looks_like_unverified_mutation(response.content)
                    ):
                        nudge = _UNVERIFIED_MUTATION_NUDGE
                        logger.warning(
                            "El LLM afirmó haber aplicado cambios sin ejecutar herramientas; reintentando."
                        )
                if nudge is not None:
                    nudged = True
                    messages_to_send.extend(
                        [
                            Message.assistant(
                                text=response.content, provider_meta=response.provider_meta
                            ),
                            Message.user(nudge),
                        ]
                    )
                    continue

                reply_text = response.content or ("Entendido." if interactive else None)
                if persist:
                    await save_message(
                        self.db_path,
                        Message.assistant(text=reply_text, provider_meta=response.provider_meta),
                        session_id=session_id,
                    )
                return ProcessResult(
                    text=reply_text,
                    executed_calls=executed,
                    tool_results=gathered,
                    memory_undo_id=_finalize_memory_undo(),
                    model_name=last_model,
                )

            logger.info("El LLM solicitó %d llamadas a herramientas.", len(response.tool_calls))
            assistant_msg = Message.assistant(
                text=response.content,
                tool_calls=response.tool_calls,
                provider_meta=response.provider_meta,
            )
            if persist:
                await save_message(self.db_path, assistant_msg, session_id=session_id)
            messages_to_send.append(assistant_msg)

            slots: List[Optional[ToolResult]] = []
            pending_batch: List[Tuple[int, ToolCall]] = []

            async def _flush_batch() -> None:
                if not pending_batch:
                    return
                batch = list(pending_batch)
                pending_batch.clear()
                if len(batch) == 1:
                    slot_idx, single_call = batch[0]
                    slots[slot_idx] = await self._execute_call(single_call)
                    executed.append(single_call)
                    return
                results_batch = await asyncio.gather(
                    *(self._execute_call(batch_call) for _, batch_call in batch)
                )
                for (slot_idx, batch_call), res in zip(batch, results_batch):
                    slots[slot_idx] = res
                    executed.append(batch_call)

            for i, call in enumerate(response.tool_calls):
                level = self.permission_gate.get_level(call.name)
                escalated_memory = level == PermissionLevel.AUTO and requires_memory_confirmation(
                    call
                )
                if escalated_memory:
                    level = PermissionLevel.CONFIRM
                logger.info("Herramienta solicitada: '%s' (Nivel: %s)", call.name, level.value)

                # Una herramienta oculta no se ejecuta ni se encola aunque el LLM la invente
                if call.name in LLM_HIDDEN_TOOLS:
                    slots.append(self._hidden_result(call))
                    continue

                # S1: Si es DENY (o no se ofreció en una tarea de fondo), bloquear la ejecución
                if level == PermissionLevel.DENY or (not interactive and call.name not in offered):
                    slots.append(self._denied_result(call))
                    continue

                # B1: Si requiere confirmación interactiva (🟡 o 🟠):
                if level in (PermissionLevel.CONFIRM, PermissionLevel.CONFIRM_DESTRUCTIVE):
                    if not interactive:
                        err_msg = (
                            "Error: MEMORY.md solo guarda hechos duraderos, no automatismos periódicos."
                            if escalated_memory
                            else "Error: esta acción requiere confirmación del usuario y no está disponible en tareas de segundo plano."
                        )
                        slots.append(
                            ToolResult(
                                call_id=call.id,
                                name=call.name,
                                content=err_msg,
                                is_error=True,
                            )
                        )
                        continue
                    await _flush_batch()
                    completed_results = [r for r in slots if r is not None]
                    action = self.action_registry.register(
                        tool_call=call,
                        permission=level,
                        session_id=session_id,
                        tone=active_tone,
                        completed_results=completed_results,
                        remaining_calls=response.tool_calls[i + 1 :],
                    )
                    logger.info("Acción '%s' pausada a la espera de autorización.", action.id)
                    return ProcessResult(
                        text=response.content,
                        pending_action=action,
                        executed_calls=executed,
                        tool_results=gathered,
                        memory_undo_id=_finalize_memory_undo(),
                        model_name=last_model,
                    )

                # 🟢 AUTO: ejecución autónoma (paralela para herramientas independientes)
                if progress:
                    try:
                        await progress(call.name)
                    except Exception as err:
                        logger.debug("Error notificando progreso: %s", err)
                if call.name in SERIAL_AUTO_TOOLS:
                    await _flush_batch()
                    if interactive and self.long_term_memory and call.name in MEMORY_TOOLS:
                        file_key = str((call.arguments or {}).get("file") or "memory")
                        if file_key in MEMORY_FILES and file_key not in memory_snapshots:
                            memory_snapshots[file_key] = self.long_term_memory.read(file_key)
                    slots.append(await self._execute_call(call))
                    executed.append(call)
                else:
                    slot_idx = len(slots)
                    slots.append(None)
                    pending_batch.append((slot_idx, call))

            await _flush_batch()
            tool_results = [r for r in slots if r is not None]

            # Inyectar resultados de herramientas para la siguiente iteración
            gathered.extend(tool_results)
            tool_msg = Message.tool(tool_results)
            if persist:
                await save_message(self.db_path, tool_msg, session_id=session_id)
            messages_to_send.append(tool_msg)

        # Si supera el número de iteraciones máximas:
        logger.warning("Límite de %d iteraciones alcanzado.", self.max_tool_iterations)
        if not interactive:
            return ProcessResult(
                text=None, executed_calls=executed, tool_results=gathered, model_name=last_model
            )
        if persist:
            await save_message(
                self.db_path, Message.assistant(text=STEP_LIMIT_REPLY), session_id=session_id
            )
        return ProcessResult(
            text=STEP_LIMIT_REPLY,
            executed_calls=executed,
            tool_results=gathered,
            memory_undo_id=_finalize_memory_undo(),
            model_name=last_model,
        )

    async def execute_approved_action(
        self, action: PendingAction, progress: Optional[ProgressCallback] = None
    ) -> str:
        """Ejecuta una acción autorizada por el usuario y completa el ciclo conversacional."""
        call = action.tool_call
        session_id = action.session_id
        async with self.session_lock(session_id):
            logger.info("Ejecutando acción aprobada por el usuario: %s (%s)", call.name, action.id)

            approved_result = await self._execute_call(call, authorized=True)
            all_results = list(action.completed_results) + [approved_result]

            # B1: Procesar cualquier llamada restante tras la aprobada
            for rem_call in action.remaining_calls:
                rem_level = self.permission_gate.get_level(rem_call.name)
                if rem_level == PermissionLevel.AUTO and requires_memory_confirmation(rem_call):
                    rem_level = PermissionLevel.CONFIRM
                if rem_call.name in LLM_HIDDEN_TOOLS:
                    all_results.append(self._hidden_result(rem_call))
                elif rem_level == PermissionLevel.DENY:
                    all_results.append(self._denied_result(rem_call))
                elif rem_level == PermissionLevel.AUTO:
                    all_results.append(await self._execute_call(rem_call))
                else:
                    all_results.append(
                        ToolResult(
                            call_id=rem_call.id,
                            name=rem_call.name,
                            content=f"Operación '{rem_call.name}' requiere confirmación independiente y ha sido omitida.",
                            is_error=True,
                        )
                    )

            # Guardar todos los resultados combinados en la base de datos
            await save_message(self.db_path, Message.tool(all_results), session_id=session_id)

            # Para acciones acotadas de efecto conocido que salieron bien sin más llamadas,
            # responder en código desde el JSON real: 0 tokens extra y 0 riesgo de alucinación
            if not action.completed_results and not action.remaining_calls:
                direct = format_approved_result(
                    call,
                    approved_result.content,
                    approved_result.is_error,
                    ZoneInfo(self.settings.timezone),
                )
                if direct is not None:
                    await save_message(
                        self.db_path, Message.assistant(text=direct), session_id=session_id
                    )
                    return direct

            # Reconstruir contexto y continuar el bucle con herramientas disponibles
            history = await self._load_history(session_id)
            active_tone = self._resolve_tone(action.tone)
            prompt_messages = [Message.system(self._system_prompt(active_tone))] + history

            result = await self._run_tool_loop(
                messages_to_send=prompt_messages,
                available_tools=self._available_tools(),
                session_id=session_id,
                active_tone=active_tone,
                progress=progress,
                thinking_level=self.settings.llm_thinking_level,
                already_executed=True,
            )
            return result.text or f"Acción '{call.name}' ejecutada con éxito."

    async def reject_action(self, action: PendingAction) -> str:
        """Registra el rechazo de la acción por parte del usuario."""
        call = action.tool_call
        session_id = action.session_id
        async with self.session_lock(session_id):
            logger.info("Acción rechazada por el usuario: %s (%s)", call.name, action.id)

            current_result = ToolResult(
                call_id=call.id,
                name=call.name,
                content="Acción cancelada/rechazada por el usuario.",
                is_error=True,
            )
            all_results = list(action.completed_results) + [current_result]

            # B1: Cancelar también cualquier llamada restante para preservar coherencia en la BD
            for rem_call in action.remaining_calls:
                all_results.append(
                    ToolResult(
                        call_id=rem_call.id,
                        name=rem_call.name,
                        content="Operación omitida por cancelación de la acción previa.",
                        is_error=True,
                    )
                )

            tool_msg = Message.tool(all_results)
            await save_message(self.db_path, tool_msg, session_id=session_id)

            notification = f"❌ Operación '{call.name}' cancelada a petición suya."
            await save_message(
                self.db_path, Message.assistant(text=notification), session_id=session_id
            )
            return notification

    # ------------------------------------------------------------------
    # Tareas en segundo plano (motor proactivo, /briefing, consolidación)
    # ------------------------------------------------------------------

    async def run_background_task(
        self,
        prompt: str,
        *,
        tone: Optional[str] = None,
        deliver_session_id: Optional[str] = None,
        title: str = "Tarea programada",
        light: bool = False,
        include_tools: Optional[FrozenSet[str]] = None,
        response_mime_type: Optional[str] = None,
        provider: Optional[LLMProvider] = None,
        temperature: Optional[float] = None,
        thinking_level: Optional[str] = None,
        system_prompt: Optional[str] = None,
        attachments: Optional[List[Attachment]] = None,
    ) -> Optional[str]:
        """Ejecuta un prompt autocontenido sin historial y solo con herramientas AUTO.

        Devuelve None si el modelo responde `[SILENT]` o no produce texto. Si se indica
        `deliver_session_id`, la respuesta se añade a esa conversación para que el usuario
        pueda contestarla con contexto. `system_prompt` sustituye al de Alfred (sin perfil ni
        memoria): lo usan las tareas que procesan contenido no confiable (ADR-031).
        """
        result = await self.run_research(
            prompt,
            tone=tone,
            title=title,
            light=light,
            include_tools=include_tools,
            response_mime_type=response_mime_type,
            provider=provider,
            temperature=temperature,
            thinking_level=thinking_level,
            system_prompt=system_prompt,
            attachments=attachments,
        )
        text = (result.text or "").strip()
        if not text or SILENT_TOKEN in text:
            logger.info("Tarea de fondo '%s' sin nada que comunicar.", title)
            return None
        if deliver_session_id:
            await self.record_proactive_message(deliver_session_id, title, text)
        return text

    async def run_research(
        self,
        prompt: str,
        *,
        tone: Optional[str] = None,
        title: str = "Tarea programada",
        light: bool = False,
        include_tools: Optional[FrozenSet[str]] = None,
        response_mime_type: Optional[str] = None,
        provider: Optional[LLMProvider] = None,
        temperature: Optional[float] = None,
        thinking_level: Optional[str] = None,
        system_prompt: Optional[str] = None,
        attachments: Optional[List[Attachment]] = None,
    ) -> ProcessResult:
        """Bucle de fondo (sin historial, solo AUTO) que devuelve también los resultados de herramientas.

        `/pensar` lo usa para pasar a otro modelo los datos consultados tal cual, sin depender
        de que el modelo pequeño los resuma. Con `system_prompt` no se usa el de Alfred, así que
        no van ni el perfil (`USER.md`) ni la memoria (`MEMORY.md`).
        """
        active_tone = self._resolve_tone(tone)
        tools = self._available_tools(
            only_auto=True,
            include=include_tools,
            exclude=BACKGROUND_EXCLUDED_TOOLS if include_tools is None else frozenset(),
        )
        has_vault_tools = any(t.name in VAULT_CONTEXT_TOOLS for t in tools)
        use_compact = include_tools is not None and not tools
        system = (
            system_prompt
            if system_prompt is not None
            else self._system_prompt(
                active_tone, include_vault_map=has_vault_tools, compact=use_compact
            )
        )
        messages = [Message.system(system), Message.user(prompt, attachments=attachments)]
        llm = provider or (
            self.light_provider if (light and self.light_provider) else self.provider
        )
        bg_thinking = thinking_level or (
            "minimal"
            if light or (self.settings.llm_thinking_level or "").strip().lower() == "minimal"
            else "low"
        )
        return await self._run_tool_loop(
            messages_to_send=messages,
            available_tools=tools,
            session_id="background",
            active_tone=active_tone,
            persist=False,
            interactive=False,
            provider=llm,
            task=title,
            thinking_level=bg_thinking,
            response_mime_type=response_mime_type,
            temperature=temperature,
        )

    async def record_proactive_message(self, session_id: str, title: str, text: str) -> None:
        """Añade un mensaje proactivo a la conversación principal como par usuario/asistente."""
        await self.record_exchange(session_id, f"[Mensaje automático de Alfred — {title}]", text)

    async def record_exchange(self, session_id: str, user_text: str, text: str) -> None:
        """Añade a la conversación un par usuario/asistente generado fuera del bucle."""
        async with self.session_lock(session_id):
            last = await get_recent_messages(self.db_path, limit=1, session_id=session_id)
            if last and last[-1].role == Role.ASSISTANT and last[-1].tool_calls:
                # Hay una confirmación pendiente: no romper el par llamada/resultado
                logger.info("Sesión con acción pendiente; el mensaje no se añade al historial.")
                return
            await save_message(self.db_path, Message.user(user_text), session_id=session_id)
            await save_message(self.db_path, Message.assistant(text=text), session_id=session_id)

    async def consolidate_session(self, session_id: str) -> Optional[str]:
        """Extrae hechos duraderos de la sesión activa a la memoria a largo plazo."""
        if not self.long_term_memory:
            return None
        history = await get_recent_messages(
            self.db_path, limit=self.settings.memory_window_size, session_id=session_id
        )
        lines = [
            f"{'Usuario' if m.role == Role.USER else 'Alfred'}: {m.content}"
            for m in history
            if m.role in (Role.USER, Role.ASSISTANT) and m.content
        ]
        if not lines:
            return None
        transcript = "\n".join(lines)[-12000:]
        return await self.run_background_task(
            CONSOLIDATION_PROMPT.format(transcript=transcript),
            title="Consolidación de memoria",
            include_tools=MEMORY_TOOLS,
        )
