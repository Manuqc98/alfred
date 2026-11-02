"""Orquestador conversacional principal de Norberto con integración MCP y Permission Gate."""

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

from norberto.agent.prompt import build_system_prompt
from norberto.config import Settings
from norberto.llm.base import LLMProvider
from norberto.llm.types import Message, Role, ToolResult, ToolSpec
from norberto.mcp.client import MCPManager
from norberto.memory.db import get_recent_messages, save_message
from norberto.security.approval import ActionRegistry, PendingAction
from norberto.security.permissions import PermissionGate, PermissionLevel
from norberto.security.redaction import redact_sensitive_data

logger = logging.getLogger("norberto.agent.loop")

MAX_TOOL_OUTPUT_CHARS: int = 4000


def _truncate_output(text: str, max_chars: int = MAX_TOOL_OUTPUT_CHARS) -> str:
    """Limita la longitud del texto de salida de una herramienta para controlar consumo de contexto."""
    if len(text) > max_chars:
        excess = len(text) - max_chars
        return f"{text[:max_chars]}\n\n[... Truncado: {excess} caracteres omitidos por límite de contexto ...]"
    return text


@dataclass
class ProcessResult:
    """Resultado devuelto por el orquestador tras procesar un turno."""

    text: Optional[str] = None
    pending_action: Optional[PendingAction] = None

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
        max_tool_iterations: int = 5,
    ) -> None:
        self.settings = settings
        self.provider = provider
        self.mcp_manager = mcp_manager
        self.permission_gate = permission_gate or PermissionGate()
        self.action_registry = action_registry or ActionRegistry()
        self.db_path = db_path or settings.database_path
        self.max_tool_iterations = max_tool_iterations

    async def process_user_message(
        self,
        text: str,
        session_id: str = "default",
        tone: Optional[str] = None,
    ) -> ProcessResult:
        """Procesa un mensaje de usuario recuperando contexto, evaluando herramientas y permisos."""
        # 1. Recuperar ventana activa de mensajes anteriores
        history = await get_recent_messages(
            self.db_path,
            limit=self.settings.memory_window_size,
            session_id=session_id,
        )

        # Invariante de Tool Calling: Sanear posibles llamadas a herramientas huérfanas
        # (ej. si el usuario ignoró un botón de confirmación anterior y envió un nuevo mensaje)
        if history and history[-1].role == Role.ASSISTANT and history[-1].tool_calls:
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

        # 2. Guardar el nuevo mensaje del usuario en memoria
        user_msg = Message.user(text)
        await save_message(self.db_path, user_msg, session_id=session_id)

        # 3. Filtrar herramientas disponibles excluyendo aquellas con nivel DENY
        available_tools = []
        if self.mcp_manager:
            all_tools = self.mcp_manager.get_tools()
            available_tools = self.permission_gate.filter_tools_for_llm(all_tools)

        # 4. Construir lista de mensajes con system instruction y tono activo
        active_tone: str = str(
            tone or getattr(self.settings, "norberto_tone", "jarvis") or "jarvis"
        )
        system_instruction = build_system_prompt(tone=active_tone)
        messages_to_send = [Message.system(system_instruction)] + history + [user_msg]

        # 5. Bucle de razonamiento y ejecución de herramientas
        return await self._run_tool_loop(
            messages_to_send=messages_to_send,
            available_tools=available_tools,
            session_id=session_id,
            active_tone=active_tone,
        )

    async def _run_tool_loop(
        self,
        messages_to_send: List[Message],
        available_tools: List[ToolSpec],
        session_id: str,
        active_tone: str,
    ) -> ProcessResult:
        """Ejecuta el ciclo de razonamiento y despacho de herramientas hasta respuesta final o confirmación."""
        iterations = 0
        while iterations < self.max_tool_iterations:
            iterations += 1
            logger.info(
                "Invocando LLM (iteración %d, %d mensajes, %d herramientas disponibles)...",
                iterations,
                len(messages_to_send),
                len(available_tools),
            )
            response = await self.provider.generate(
                messages=messages_to_send,
                tools=available_tools if available_tools else None,
            )

            # Si el modelo no pide herramientas, es la respuesta final
            if not response.has_tool_calls:
                reply_text = response.content or "Entendido."
                assistant_msg = Message.assistant(
                    text=reply_text,
                    provider_meta=response.provider_meta,
                )
                await save_message(self.db_path, assistant_msg, session_id=session_id)
                return ProcessResult(text=reply_text)

            # Si el modelo propone herramientas:
            logger.info("El LLM solicitó %d llamadas a herramientas.", len(response.tool_calls))
            assistant_msg = Message.assistant(
                text=response.content,
                tool_calls=response.tool_calls,
                provider_meta=response.provider_meta,
            )
            await save_message(self.db_path, assistant_msg, session_id=session_id)
            messages_to_send.append(assistant_msg)

            # Evaluar permisos de cada herramienta solicitada
            tool_results: List[ToolResult] = []
            for i, call in enumerate(response.tool_calls):
                level = self.permission_gate.get_level(call.name)
                logger.info("Herramienta solicitada: '%s' (Nivel: %s)", call.name, level.value)

                # S1: Si es DENY, bloquear terminantemente la ejecución
                if level == PermissionLevel.DENY:
                    logger.warning("Intento de ejecución bloqueado (DENY): '%s'", call.name)
                    safe_wrapped = (
                        f'<untrusted_external_content source="{call.name}" security_block="true">\n'
                        f"Error de seguridad: La herramienta '{call.name}' está denegada por política de permisos y no puede ejecutarse.\n"
                        f"</untrusted_external_content>"
                    )
                    tool_results.append(
                        ToolResult(
                            call_id=call.id,
                            name=call.name,
                            content=safe_wrapped,
                            is_error=True,
                        )
                    )
                    continue

                # B1: Si requiere confirmación interactiva (🟡 o 🟠):
                if level in (PermissionLevel.CONFIRM, PermissionLevel.CONFIRM_DESTRUCTIVE):
                    remaining = response.tool_calls[i + 1 :]
                    action = self.action_registry.register(
                        tool_call=call,
                        permission=level,
                        session_id=session_id,
                        tone=active_tone,
                        completed_results=tool_results,
                        remaining_calls=remaining,
                    )
                    logger.info("Acción '%s' pausada a la espera de autorización.", action.id)
                    return ProcessResult(
                        text=response.content,
                        pending_action=action,
                    )

                # Si es de ejecución automática libre (🟢 AUTO):
                try:
                    if self.mcp_manager:
                        raw_output = await self.mcp_manager.call_tool(call.name, call.arguments)
                    else:
                        raw_output = "Error: Gestor MCP no inicializado."
                except Exception as e:
                    logger.error("Error al ejecutar '%s': %s", call.name, e)
                    raw_output = f"Error de ejecución: {e}"

                # S6: Enmascarar datos financieros y personales sensibles
                # B3: Truncar salidas gigantes para no saturar tokens
                redacted_output = _truncate_output(redact_sensitive_data(raw_output))

                # Encapsular en delimitadores de seguridad para mitigar inyecciones
                safe_wrapped = (
                    f'<untrusted_external_content source="{call.name}">\n'
                    f"{redacted_output}\n"
                    f"</untrusted_external_content>"
                )
                tool_results.append(
                    ToolResult(
                        call_id=call.id,
                        name=call.name,
                        content=safe_wrapped,
                    )
                )

            # Inyectar resultados de herramientas para la siguiente iteración
            tool_msg = Message.tool(tool_results)
            await save_message(self.db_path, tool_msg, session_id=session_id)
            messages_to_send.append(tool_msg)

        # Si supera el número de iteraciones máximas:
        fallback_reply = "He completado las consultas pero alcancé el límite de pasos operativos."
        await save_message(
            self.db_path, Message.assistant(text=fallback_reply), session_id=session_id
        )
        return ProcessResult(text=fallback_reply)

    async def execute_approved_action(self, action: PendingAction) -> str:
        """Ejecuta una acción autorizada por el usuario y completa el ciclo conversacional."""
        call = action.tool_call
        session_id = action.session_id
        logger.info("Ejecutando acción aprobada por el usuario: %s (%s)", call.name, action.id)

        try:
            if self.mcp_manager:
                raw_output = await self.mcp_manager.call_tool(call.name, call.arguments)
            else:
                raw_output = "Error: Gestor MCP no disponible."
        except Exception as e:
            logger.error("Error en ejecución de acción aprobada '%s': %s", call.name, e)
            raw_output = f"Error al ejecutar la acción aprobada: {e}"

        # S6: Enmascarar datos sensibles
        # B3: Truncar salidas si exceden el límite de contexto
        redacted_output = _truncate_output(redact_sensitive_data(raw_output))

        safe_wrapped = (
            f'<untrusted_external_content source="{call.name}" user_authorized="true">\n'
            f"{redacted_output}\n"
            f"</untrusted_external_content>"
        )

        current_result = ToolResult(call_id=call.id, name=call.name, content=safe_wrapped)
        all_results = list(action.completed_results) + [current_result]

        # B1: Procesar cualquier llamada restante tras la aprobada
        for rem_call in action.remaining_calls:
            rem_level = self.permission_gate.get_level(rem_call.name)
            if rem_level == PermissionLevel.DENY:
                rem_wrapped = (
                    f'<untrusted_external_content source="{rem_call.name}" security_block="true">\n'
                    f"Error de seguridad: La herramienta '{rem_call.name}' está denegada por política de permisos.\n"
                    f"</untrusted_external_content>"
                )
                all_results.append(
                    ToolResult(
                        call_id=rem_call.id, name=rem_call.name, content=rem_wrapped, is_error=True
                    )
                )
            elif rem_level == PermissionLevel.AUTO:
                try:
                    if self.mcp_manager:
                        r_out = await self.mcp_manager.call_tool(rem_call.name, rem_call.arguments)
                    else:
                        r_out = "Error: Gestor MCP no disponible."
                except Exception as e:
                    r_out = f"Error de ejecución: {e}"
                r_redacted = _truncate_output(redact_sensitive_data(r_out))
                r_wrapped = (
                    f'<untrusted_external_content source="{rem_call.name}">\n'
                    f"{r_redacted}\n"
                    f"</untrusted_external_content>"
                )
                all_results.append(
                    ToolResult(call_id=rem_call.id, name=rem_call.name, content=r_wrapped)
                )
            else:
                rem_content = f"Operación '{rem_call.name}' requiere confirmación independiente y ha sido omitida."
                all_results.append(
                    ToolResult(
                        call_id=rem_call.id, name=rem_call.name, content=rem_content, is_error=True
                    )
                )

        # Guardar todos los resultados combinados en la base de datos
        tool_msg = Message.tool(all_results)
        await save_message(self.db_path, tool_msg, session_id=session_id)

        # Reconstruir contexto y continuar el bucle con herramientas disponibles
        history = await get_recent_messages(
            self.db_path,
            limit=self.settings.memory_window_size,
            session_id=session_id,
        )
        active_tone = action.tone or getattr(self.settings, "norberto_tone", "jarvis") or "jarvis"
        system_instruction = build_system_prompt(tone=active_tone)
        prompt_messages = [Message.system(system_instruction)] + history

        available_tools = []
        if self.mcp_manager:
            all_tools = self.mcp_manager.get_tools()
            available_tools = self.permission_gate.filter_tools_for_llm(all_tools)

        result = await self._run_tool_loop(
            messages_to_send=prompt_messages,
            available_tools=available_tools,
            session_id=session_id,
            active_tone=active_tone,
        )
        return result.text or f"Acción '{call.name}' ejecutada con éxito."

    async def reject_action(self, action: PendingAction) -> str:
        """Registra el rechazo de la acción por parte del usuario."""
        call = action.tool_call
        session_id = action.session_id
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
