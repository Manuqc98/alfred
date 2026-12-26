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
import re
import time
from dataclasses import dataclass
from typing import FrozenSet, List, Optional

from alfred.agent.loop import SILENT_TOKEN, AgentOrchestrator, ProcessResult, _shorten_result
from alfred.agent.prompt import (
    DEEP_GATHER_PROMPT,
    DEEP_THINK_PROMPT,
    TONOS_DISPONIBLES,
    current_time_note,
)
from alfred.llm.antigravity import MAX_PROMPT_BYTES, AntigravityClient, AntigravityError
from alfred.llm.base import LLMProvider
from alfred.llm.types import Role, ToolResult
from alfred.memory.db import get_recent_messages

logger = logging.getLogger("alfred.agent.deep_think")

# Lecturas con las que se prepara el dossier: nada que cree, edite, sincronice o borre
DEEP_GATHER_TOOLS: FrozenSet[str] = frozenset(
    {
        "vault_status_and_index",
        "vault_search",
        "vault_semantic_search",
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
        "ledger_import_status",
        "ledger_balances",
        "ledger_positions",
        "ledger_net_worth",
        "ledger_consents",
        "ledger_spending",
        "ledger_kpis",
        "books_search",
        "books_get_summary",
        "letterboxd_search",
        "letterboxd_get_summary",
        "termo_estado",
        "termo_plan",
        "pvpc_precios",
        "health_summary",
        "tradeando_status",
        "tradeando_today",
        "stocks200wma_status",
        "web_search",
        "web_browse",
        "conversation_search",
    }
)

CONTEXT_MESSAGES = 12
CONTEXT_MESSAGE_CHARS = 1500
CONTEXT_CHARS = 12_000
DOSSIER_CHARS = 60_000
MIN_PARTIAL_RESULT_CHARS = 500
# Hilos de correo que Alfred lee completos: los que abrió el modelo (con el límite corto de
# la herramienta) y, si no abrió ninguno, los primeros que encontró
AUTO_READ_THREADS = 2
THREAD_CHARS = 30_000
_THREAD_ID = re.compile(r'"thread_id":\s*"([^"]+)"')
NO_DATA = "(no ha hecho falta consultar nada más)"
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


def _threads_to_read(research: ProcessResult) -> List[str]:
    """Hilos que se leen completos: primero los que abrió el modelo y luego los encontrados."""
    ordered = [
        str(call.arguments.get("thread_id"))
        for call in research.executed_calls
        if call.name == "gmail_read_thread" and call.arguments.get("thread_id")
    ]
    for result in research.tool_results:
        if result.name == "gmail_search" and not result.is_error:
            ordered += _THREAD_ID.findall(result.content)
    return list(dict.fromkeys(ordered))[:AUTO_READ_THREADS]


def _assemble(results: List[ToolResult], budget: int) -> str:
    """Une los resultados hasta `budget` caracteres; el último que cabe a medias va recortado."""
    blocks: List[str] = []
    used = 0
    for result in results:
        remaining = budget - used
        if len(result.content) > remaining:
            if remaining > MIN_PARTIAL_RESULT_CHARS:
                blocks.append(_shorten_result(result, remaining - 200).content)
            omitted = len(results) - len(blocks)
            if omitted:
                blocks.append(f"[… {omitted} resultados más omitidos por tamaño]")
            break
        blocks.append(result.content)
        used += len(result.content)
    return "\n\n".join(blocks) or NO_DATA


def _tail(text: str, limit: int) -> str:
    return text if len(text) <= limit else "[…]\n" + text[-limit:]


class DeepThinker:
    """Coordina dossier, Antigravity y respaldo capaz por API para el comando /pensar."""

    def __init__(
        self,
        orchestrator: AgentOrchestrator,
        client: Optional[AntigravityClient],
        fallback_provider: Optional[LLMProvider] = None,
    ) -> None:
        self.orchestrator = orchestrator
        self.client = client
        self.fallback_provider = fallback_provider
        self._lock = asyncio.Lock()

    @property
    def busy(self) -> bool:
        return self._lock.locked()

    @property
    def _api_provider(self) -> LLMProvider:
        return self.fallback_provider or self.orchestrator.provider

    @property
    def model_label(self) -> str:
        return self.client.model if self.client else self._api_provider.model_name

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

    async def _gather(self, question: str, conversation: str, tone: str) -> List[ToolResult]:
        """Resultados de las lecturas de Alfred (temperature=0.0), tal cual y ya enmascarados.

        No se pide un resumen: el modelo pequeño pierde detalles y puede cerrar sin devolver
        nada aunque haya leído justo lo que hacía falta.
        """
        research = await self.orchestrator.run_research(
            DEEP_GATHER_PROMPT.format(conversation=conversation, question=question),
            tone=tone,
            title=GATHER_TASK,
            include_tools=DEEP_GATHER_TOOLS,
            temperature=0.0,
        )
        # Los correos se leen completos aquí: la herramienta corta a 8.000 caracteres y
        # Flash-Lite a menudo se queda en el listado de gmail_search
        threads = _threads_to_read(research)
        reread = {
            call.id
            for call in research.executed_calls
            if call.name == "gmail_read_thread" and str(call.arguments.get("thread_id")) in threads
        }
        opened: List[ToolResult] = []
        for thread_id in threads:
            content = await self.orchestrator.collect_tool_context(
                [("gmail_read_thread", {"thread_id": thread_id, "max_chars": THREAD_CHARS})],
                max_output_chars=THREAD_CHARS + 1000,
            )
            if content:
                opened.append(
                    ToolResult(call_id=thread_id, name="gmail_read_thread", content=content)
                )
        results = opened + [
            r for r in research.tool_results if not r.is_error and r.call_id not in reread
        ]
        logger.info(
            "Dossier de /pensar: %d resultados (%d hilos leídos completos), %d caracteres.",
            len(results),
            len(opened),
            sum(len(r.content) for r in results),
        )
        return results

    async def think(self, question: str, session_id: str, tone: str = "jarvis") -> DeepThinkResult:
        async with self._lock:
            started = time.monotonic()
            question = question.strip()[:QUESTION_CHARS]
            conversation = await self._conversation(session_id)
            results = await self._gather(question, conversation, tone)
            # El prompt va en un argumento de agy: se recorta el dossier hasta que quepa
            budget = DOSSIER_CHARS
            while True:
                prompt = DEEP_THINK_PROMPT.format(
                    tone=TONOS_DISPONIBLES.get(tone, tone),
                    profile=self._profile(),
                    conversation=conversation,
                    dossier=_assemble(results, budget),
                    now=current_time_note(self.orchestrator.settings.timezone),
                    question=question,
                )
                if len(prompt.encode("utf-8")) <= MAX_PROMPT_BYTES or budget < 10_000:
                    break
                budget = budget * 3 // 4

            result: Optional[DeepThinkResult] = None
            if self.client:
                try:
                    answer = await self.client.ask(prompt)
                    result = DeepThinkResult(answer.text, "antigravity", answer.model, 0.0)
                except (AntigravityError, OSError) as err:
                    logger.warning(
                        "Antigravity no disponible (%s); respondo con la API.", type(err).__name__
                    )
            if result is None:
                api_provider = self._api_provider
                fallback_res = await self.orchestrator.run_research(
                    prompt,
                    tone=tone,
                    title=FALLBACK_TASK,
                    include_tools=frozenset(),
                    provider=api_provider,
                    thinking_level="high",
                )
                text = (fallback_res.text or "").strip()
                if not text or SILENT_TOKEN in text:
                    raise RuntimeError("El modelo de respaldo no devolvió respuesta.")
                actual_model = fallback_res.model_name or api_provider.model_name
                result = DeepThinkResult(text, "api", actual_model, 0.0)
            result.seconds = time.monotonic() - started

            await self.orchestrator.record_exchange(
                session_id, f"🧠 Piensa a fondo: {question}", result.text
            )
            return result
