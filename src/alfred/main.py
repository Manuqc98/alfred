"""Punto de entrada principal para la ejecución de Alfred como daemon."""

import logging
import os
import sys
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from alfred.agent.budget import BudgetMonitor
from alfred.agent.deep_think import DeepThinker
from alfred.agent.loop import AgentOrchestrator
from alfred.config import get_settings
from alfred.gateway.bot import create_bot_application
from alfred.gateway.handlers import shutdown_exit_code
from alfred.gym.planner import GymPlanner
from alfred.llm.antigravity import AntigravityClient, find_agy
from alfred.llm.factory import get_light_llm_provider, get_llm_provider
from alfred.mcp.client import MCPManager
from alfred.memory.longterm import LongTermMemory
from alfred.security.permissions import PermissionGate
from alfred.security.redaction import parse_allowlist, redact_sensitive_data
from alfred.tools import LocalToolRegistry
from alfred.tools.capture import build_capture_tools
from alfred.tools.gym import build_gym_tools
from alfred.tools.health import build_health_tools
from alfred.tools.markets import build_market_tools
from alfred.tools.memory import build_memory_tools, build_search_tools
from alfred.tools.schedule import build_schedule_tools
from alfred.tools.streaming import build_streaming_tools
from alfred.tools.vault import build_vault_tools
from alfred.vault.capture import VaultWriter
from alfred.vault.context import DEFAULT_EXCLUDED_DIRS, VaultMapCache
from alfred.vault.index import GeminiEmbeddingProvider, HybridVaultIndex
from alfred.voice.transcriber import create_transcriber


def setup_logging(log_level: str = "INFO") -> None:
    """Configura el formato y nivel de logging del sistema."""
    numeric_level = getattr(logging, log_level.upper(), logging.INFO)
    logging.basicConfig(
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        level=numeric_level,
    )
    # Reducir verbosidad de librerías de red, servidores y polling periódico
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("telegram").setLevel(logging.INFO)
    logging.getLogger("mcp").setLevel(logging.WARNING)
    logging.getLogger("apscheduler.executors.default").setLevel(logging.WARNING)


def main() -> None:
    """Función de arranque principal."""
    # S3: Asegurar que cualquier fichero creado (DB, logs) solo sea legible por el usuario actual
    os.umask(0o077)
    try:
        settings = get_settings()
    except ValidationError as err:
        print("\n❌ Error de configuración en Alfred:", file=sys.stderr)
        for error in err.errors():
            campo = " -> ".join(str(loc) for loc in error["loc"])
            print(f"  • Variable requerida o inválida '{campo}': {error['msg']}", file=sys.stderr)
        print(
            "\n💡 Asegúrate de configurar las variables en tu archivo .env (ver .env.example).\n",
            file=sys.stderr,
        )
        sys.exit(1)

    setup_logging(settings.log_level)
    logger = logging.getLogger("alfred.main")
    logger.info("Iniciando Alfred 🎩🤖...")

    # 1. Componentes de seguridad y MCP
    permission_gate = PermissionGate()
    mcp_manager = MCPManager(settings=settings, permission_gate=permission_gate)

    # 2. Memoria a largo plazo, captura en el vault y herramientas internas
    long_term_memory = LongTermMemory(
        settings.vault_path,
        settings.alfred_vault_dir,
        max_chars=settings.long_term_memory_max_chars,
    )
    vault_writer = VaultWriter(
        settings.vault_path,
        inbox_template=settings.capture_note_template,
        timezone=settings.timezone,
        extra_notes=[settings.read_later_note],
        plan_dir=settings.gym_plan_dir,
        archive_index_note=settings.archive_index_note,
    )
    local_tools = LocalToolRegistry()
    local_tools.register_many(build_memory_tools(long_term_memory))
    local_tools.register_many(build_search_tools(settings.database_path))
    local_tools.register_many(build_capture_tools(vault_writer))
    local_tools.register_many(build_health_tools(settings.database_path, settings.timezone))
    if settings.stocks200wma_db_path.strip():
        local_tools.register_many(build_market_tools(settings))
    local_tools.register_many(build_streaming_tools(settings))

    vault_excluded = (*DEFAULT_EXCLUDED_DIRS, settings.alfred_vault_dir)
    vault_map = VaultMapCache(
        settings.vault_path,
        max_chars=settings.vault_map_max_chars,
        ttl_seconds=settings.vault_map_ttl_seconds,
        exclude_dirs=vault_excluded,
    )
    allowlist = parse_allowlist(settings.redaction_allowlist)
    embedding_provider = None
    if settings.vault_semantic_enabled and settings.gemini_api_key:
        try:
            embedding_provider = GeminiEmbeddingProvider(
                settings.gemini_api_key.get_secret_value(),
                model_name=settings.vault_embedding_model,
                dimensions=settings.vault_embedding_dimensions,
            )
        except Exception as exc:
            logger.warning(
                "No se pudo inicializar el proveedor de embeddings del vault (%s); "
                "se usará solo FTS5 local.",
                type(exc).__name__,
            )
    vault_index = HybridVaultIndex(
        settings.vault_path,
        settings.database_path,
        embedding_provider=embedding_provider,
        exclude_dirs=vault_excluded,
        redact_fn=lambda text: redact_sensitive_data(text, allowlist),
        vault_map=vault_map,
        min_semantic_score=settings.vault_semantic_min_score,
    )
    local_tools.register_many(build_vault_tools(vault_index))

    # 3. Inicializar Proveedor LLM Agnóstico y Orquestador
    orchestrator = None
    try:
        provider = get_llm_provider(settings)
        orchestrator = AgentOrchestrator(
            settings=settings,
            provider=provider,
            mcp_manager=mcp_manager,
            permission_gate=permission_gate,
            local_tools=local_tools,
            long_term_memory=long_term_memory,
            vault_map=vault_map,
            vault_retriever=vault_index,
            light_provider=get_light_llm_provider(settings),
            # El aviso por Telegram lo conecta create_bot_application
            budget=BudgetMonitor(
                settings.database_path,
                ZoneInfo(settings.timezone),
                settings.llm_monthly_budget_usd,
            ),
        )
        logger.info(
            "Orquestador LLM listo: %s (%s)",
            provider.provider_name,
            provider.model_name,
        )
    except Exception as e:
        logger.warning(
            "No fue posible inicializar el LLM (%s). El bot responderá a comandos base pero no a conversación libre hasta configurar las API keys.",
            e,
        )

    # 3b. Modo /pensar: Argon vía Antigravity con respaldo capaz de la API (nunca Flash-Lite)
    deep_thinker = None
    if orchestrator and settings.deep_think_enabled:
        agy = find_agy(settings.agy_path)
        client = (
            AntigravityClient(agy, settings.deep_think_model, settings.deep_think_timeout_seconds)
            if agy
            else None
        )
        dt_fallback_provider = None
        if settings.deep_think_fallback_model.strip():
            try:
                dt_fallbacks = [
                    m.strip() for m in settings.deep_think_fallback_models.split(",") if m.strip()
                ]
                dt_fallback_provider = get_llm_provider(
                    settings,
                    settings.deep_think_fallback_model.strip(),
                    fallback_chain=dt_fallbacks,
                    timeout_ms=180_000,
                )
            except Exception as e:
                logger.warning(
                    "No se pudo crear el respaldo capaz de /pensar (%s).", type(e).__name__
                )
        deep_thinker = DeepThinker(orchestrator, client, fallback_provider=dt_fallback_provider)
        logger.info(
            "Modo /pensar listo: %s (respaldo API: %s)",
            f"agy ({settings.deep_think_model})" if client else "sin agy",
            dt_fallback_provider.model_name if dt_fallback_provider else provider.model_name,
        )

    # 3c. Planificador semanal de gimnasio (ADR-022): un modelo capaz por la API, nunca Flash-Lite
    gym_planner = None
    if orchestrator and settings.gym_planner_enabled:
        try:
            fallbacks = [
                m.strip() for m in settings.gym_planner_fallback_models.split(",") if m.strip()
            ]
            gym_planner = GymPlanner(
                settings,
                orchestrator,
                mcp_manager,
                get_llm_provider(
                    settings,
                    settings.gym_planner_model,
                    fallback_chain=fallbacks,
                    timeout_ms=180_000,
                ),
                vault_writer,
            )
            logger.info("Planificador de gimnasio listo: %s", settings.gym_planner_model)
        except Exception as e:
            logger.warning("No se pudo crear el planificador de gimnasio (%s).", type(e).__name__)

    # 4. Inicializar Transcriptor de Voz (Whisper local o Gemini multimodal)
    transcriber = create_transcriber(settings)

    # 5. Construir y arrancar aplicación de Telegram (gestiona lifecycle de DB y MCP en post_init)
    application = create_bot_application(
        settings=settings,
        orchestrator=orchestrator,
        transcriber=transcriber,
        mcp_manager=mcp_manager,
        long_term_memory=long_term_memory,
        vault_writer=vault_writer,
        vault_index=vault_index,
        deep_thinker=deep_thinker,
        gym_planner=gym_planner,
    )
    # Las herramientas de recordatorios dependen del motor proactivo creado con la aplicación
    local_tools.register_many(build_schedule_tools(application.bot_data["proactivity_engine"]))
    if gym_planner:
        local_tools.register_many(build_gym_tools(application))

    logger.info("Bot en escucha activa por Long Polling. Esperando mensajes...")
    # B5: Procesar actualizaciones pendientes recientes (los mensajes viejos >10m se descartan en auth_guard)
    try:
        application.run_polling(drop_pending_updates=False)
    finally:
        # /shutdown sale con su propio código para que systemd no lo relance (ADR-026)
        code = shutdown_exit_code(application.bot_data)
        if code is not None:
            raise SystemExit(code)


if __name__ == "__main__":
    main()
