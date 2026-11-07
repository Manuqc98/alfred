"""Modo «piensa a fondo»: Alfred reúne los datos y un modelo potente razona sobre ellos.

1. Flash-Lite, con las herramientas de solo lectura de Alfred (y su Permission Gate y
   redacción), prepara un dossier con los datos que pide la pregunta.
2. Gemini 4 Argon, a través del CLI de Antigravity (`agy`), responde solo con texto.
3. Si agy no está disponible o falla, responde la API de Gemini con el mismo prompt.

Solo se usa a petición del usuario (`/pensar`), nunca desde tareas programadas: así el uso de
la cuenta de Antigravity sigue siendo local, personal y de bajo volumen (ADR-015).
"""

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import FrozenSet, List, Optional

from alfred.agent.loop import AgentOrchestrator
from alfred.agent.prompt import (
    DEEP_GATHER_PROMPT,
    DEEP_THINK_PROMPT,
    TONOS_DISPONIBLES,
    current_time_note,
)
from alfred.llm.antigravity import AntigravityClient, AntigravityError
from alfred.llm.types import Role
from alfred.memory.db import get_recent_messages

logger = logging.getLogger("alfred.agent.deep_think")

# Lecturas con las que se prepara el dossier: nada que cree, edite, sincronice o borre
DEEP_GATHER_TOOLS: FrozenSet[str] = frozenset(
    {
        "vault_status_and_index",
        "vault_search",
        "vault_read_note",
        "hevy_query_sql",
        "hevy_exercise_progression",
        "hevy_list_routines",
        "hevy_get_folders",
        "gcal_list_events",
        "gtasks_list_tasks",
        "gmail_list_unread",
        "gmail_search",
        "gmail_read_thread",
        "finance_get_summary",
        "finance_list_positions",
        "books_search",
        "books_get_summary",
        "letterboxd_search",
        "letterboxd_get_summary",
        "web_search",
        "web_browse",
        "conversation_search",
    }
)

CONTEXT_MESSAGES = 12
CONTEXT_MESSAGE_CHARS = 1500
CONTEXT_CHARS = 12_000
DOSSIER_CHARS = 20_000
PROFILE_CHARS = 8_000
QUESTION_CHARS = 4_000

GATHER_TASK = "Piensa a fondo: datos"
FALLBACK_TASK = "Piensa a fondo (API)"


@dataclass
class DeepThinkResult:
    text: str
    source: str  # "antigravity" | "api"
    model: str
    seconds: float


def _tail(text: str, limit: int) -> str:
    return text if len(text) <= limit else "[…]\n" + text[-limit:]


class DeepThinker:
    """Coordina dossier, Antigravity y respaldo por API para el comando /pensar."""

    def __init__(
        self, orchestrator: AgentOrchestrator, client: Optional[AntigravityClient]
    ) -> None:
        self.orchestrator = orchestrator
        self.client = client
        self._lock = asyncio.Lock()

    @property
    def busy(self) -> bool:
        return self._lock.locked()

    @property
    def model_label(self) -> str:
        return self.client.model if self.client else self.orchestrator.provider.model_name

    async def _conversation(self, session_id: str) -> str:
        messages = await get_recent_messages(
            self.orchestrator.db_path, limit=CONTEXT_MESSAGES * 3, session_id=session_id
        )
        lines: List[str] = []
        for msg in messages:
            if msg.role in (Role.USER, Role.ASSISTANT) and msg.content:
                who = "Usuario" if msg.role == Role.USER else "Alfred"
                lines.append(f"{who}: {msg.content[:CONTEXT_MESSAGE_CHARS]}")
        text = "\n".join(lines[-CONTEXT_MESSAGES:])
        return self.orchestrator.redact(_tail(text, CONTEXT_CHARS)) or "(sin conversación previa)"

    def _profile(self) -> str:
        memory = self.orchestrator.long_term_memory
        if not memory:
            return "(sin perfil)"
        text = f"{memory.read('user').strip()}\n\n{memory.read('memory').strip()}".strip()
        return self.orchestrator.redact(text[:PROFILE_CHARS]) or "(sin perfil)"

    async def _dossier(self, question: str, conversation: str, tone: str) -> str:
        """Datos frescos consultados con las herramientas de lectura de Alfred (Flash-Lite)."""
        dossier = await self.orchestrator.run_background_task(
            DEEP_GATHER_PROMPT.format(conversation=conversation, question=question),
            tone=tone,
            title=GATHER_TASK,
            include_tools=DEEP_GATHER_TOOLS,
        )
        if not dossier:
            return "(no ha hecho falta consultar nada más)"
        return self.orchestrator.redact(_tail(dossier, DOSSIER_CHARS))

    async def think(self, question: str, session_id: str, tone: str = "jarvis") -> DeepThinkResult:
        async with self._lock:
            started = time.monotonic()
            question = question.strip()[:QUESTION_CHARS]
            conversation = await self._conversation(session_id)
            dossier = await self._dossier(question, conversation, tone)
            prompt = DEEP_THINK_PROMPT.format(
                tone=TONOS_DISPONIBLES.get(tone, tone),
                profile=self._profile(),
                conversation=conversation,
                dossier=dossier,
                now=current_time_note(self.orchestrator.settings.timezone),
                question=question,
            )

            result: Optional[DeepThinkResult] = None
            if self.client:
                try:
                    answer = await self.client.ask(prompt)
                    result = DeepThinkResult(answer.text, "antigravity", answer.model, 0.0)
                except (AntigravityError, OSError) as err:
                    logger.warning("Antigravity no disponible (%s); respondo con la API.", err)
            if result is None:
                text = await self.orchestrator.run_background_task(
                    prompt, tone=tone, title=FALLBACK_TASK, include_tools=frozenset()
                )
                if not text:
                    raise RuntimeError("El modelo de respaldo no devolvió respuesta.")
                result = DeepThinkResult(text, "api", self.orchestrator.provider.model_name, 0.0)
            result.seconds = time.monotonic() - started

            await self.orchestrator.record_exchange(
                session_id, f"🧠 Piensa a fondo: {question}", result.text
            )
            return result
