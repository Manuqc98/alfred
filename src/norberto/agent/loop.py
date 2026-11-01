"""Orquestador conversacional principal de Norberto."""

import logging
from pathlib import Path
from typing import Optional

from norberto.agent.prompt import build_system_prompt
from norberto.config import Settings
from norberto.llm.base import LLMProvider
from norberto.llm.types import Message
from norberto.memory.db import get_recent_messages, save_message

logger = logging.getLogger("norberto.agent.loop")


class AgentOrchestrator:
    """Gestiona el flujo completo: recepción, memoria, prompt dinámico y respuesta del LLM."""

    def __init__(
        self,
        settings: Settings,
        provider: LLMProvider,
        db_path: Optional[Path] = None,
    ) -> None:
        self.settings = settings
        self.provider = provider
        self.db_path = db_path or settings.database_path

    async def process_user_message(
        self,
        text: str,
        session_id: str = "default",
    ) -> str:
        """Procesa un mensaje de usuario recuperando contexto previo y actualizando la memoria."""
        # 1. Recuperar ventana activa de mensajes anteriores
        history = await get_recent_messages(
            self.db_path,
            limit=self.settings.memory_window_size,
            session_id=session_id,
        )

        # 2. Guardar el nuevo mensaje del usuario en memoria
        user_msg = Message.user(text)
        await save_message(self.db_path, user_msg, session_id=session_id)

        # 3. Construir system prompt dinámico con fecha/hora actual
        system_instruction = build_system_prompt()
        prompt_messages = [Message.system(system_instruction)] + history + [user_msg]

        # 4. Invocar proveedor LLM agnóstico
        logger.info(
            "Enviando consulta a %s (%s) con %d mensajes de contexto...",
            self.provider.provider_name,
            self.provider.model_name,
            len(prompt_messages),
        )
        response = await self.provider.generate(
            messages=prompt_messages,
            tools=None,  # En Fase 3 se integran las herramientas MCP aquí
        )

        reply_text = response.content or "Entendido."

        # 5. Guardar la respuesta del asistente en memoria
        assistant_msg = Message.assistant(
            text=reply_text,
            tool_calls=response.tool_calls,
            provider_meta=response.provider_meta,
        )
        await save_message(self.db_path, assistant_msg, session_id=session_id)

        logger.info(
            "Respuesta generada con éxito (tokens: %s).",
            response.usage.total_tokens,
        )
        return reply_text
