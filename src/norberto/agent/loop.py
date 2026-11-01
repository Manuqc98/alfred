"""Orquestador conversacional principal de Norberto con integración MCP y Permission Gate."""

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

from norberto.agent.prompt import build_system_prompt
from norberto.config import Settings
from norberto.llm.base import LLMProvider
from norberto.llm.types import Message, ToolCall, ToolResult
from norberto.mcp.client import MCPManager
from norberto.memory.db import get_recent_messages, save_message
from norberto.security.approval import ActionRegistry, PendingAction
from norberto.security.permissions import PermissionGate, PermissionLevel

logger = logging.getLogger("norberto.agent.loop")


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
    ) -> ProcessResult:
        """Procesa un mensaje de usuario recuperando contexto, evaluando herramientas y permisos."""
        # 1. Recuperar ventana activa de mensajes anteriores
        history = await get_recent_messages(
            self.db_path,
            limit=self.settings.memory_window_size,
            session_id=session_id,
        )

        # 2. Guardar el nuevo mensaje del usuario en memoria
        user_msg = Message.user(text)
        await save_message(self.db_path, user_msg, session_id=session_id)

        # 3. Filtrar herramientas disponibles excluyendo aquellas con nivel DENY
        available_tools = []
        if self.mcp_manager:
            all_tools = self.mcp_manager.get_tools()
            available_tools = self.permission_gate.filter_tools_for_llm(all_tools)

        # 4. Construir lista de mensajes con system instruction
        system_instruction = build_system_prompt()
        messages_to_send = [Message.system(system_instruction)] + history + [user_msg]

        # 5. Bucle de razonamiento y ejecución de herramientas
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
            for call in response.tool_calls:
                level = self.permission_gate.get_level(call.name)
                logger.info("Herramienta solicitada: '%s' (Nivel: %s)", call.name, level.value)

                # Si requiere confirmación interactiva (🟡 o 🟠):
                if level in (PermissionLevel.CONFIRM, PermissionLevel.CONFIRM_DESTRUCTIVE):
                    action = self.action_registry.register(
                        tool_call=call,
                        permission=level,
                        session_id=session_id,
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

                # Encapsular en delimitadores de seguridad para mitigar inyecciones
                safe_wrapped = (
                    f'<untrusted_external_content source="{call.name}">\n'
                    f"{raw_output}\n"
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
        await save_message(self.db_path, Message.assistant(text=fallback_reply), session_id=session_id)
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

        safe_wrapped = (
            f'<untrusted_external_content source="{call.name}" user_authorized="true">\n'
            f"{raw_output}\n"
            f"</untrusted_external_content>"
        )

        # Guardar resultado de herramienta
        tool_result = ToolResult(call_id=call.id, name=call.name, content=safe_wrapped)
        tool_msg = Message.tool([tool_result])
        await save_message(self.db_path, tool_msg, session_id=session_id)

        # Reconstruir contexto y solicitar respuesta final al LLM
        history = await get_recent_messages(
            self.db_path,
            limit=self.settings.memory_window_size,
            session_id=session_id,
        )
        system_instruction = build_system_prompt()
        prompt_messages = [Message.system(system_instruction)] + history

        response = await self.provider.generate(messages=prompt_messages, tools=None)
        final_text = response.content or f"Acción '{call.name}' ejecutada con éxito."

        assistant_msg = Message.assistant(text=final_text)
        await save_message(self.db_path, assistant_msg, session_id=session_id)
        return final_text

    async def reject_action(self, action: PendingAction) -> str:
        """Registra el rechazo de la acción por parte del usuario."""
        call = action.tool_call
        session_id = action.session_id
        logger.info("Acción rechazada por el usuario: %s (%s)", call.name, action.id)

        tool_result = ToolResult(
            call_id=call.id,
            name=call.name,
            content="Acción cancelada/rechazada por el usuario.",
            is_error=True,
        )
        tool_msg = Message.tool([tool_result])
        await save_message(self.db_path, tool_msg, session_id=session_id)

        notification = f"❌ Operación '{call.name}' cancelada a petición suya."
        await save_message(self.db_path, Message.assistant(text=notification), session_id=session_id)
        return notification
