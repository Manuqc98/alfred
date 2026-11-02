"""Punto de entrada principal para la ejecución de Norberto como daemon."""

import logging
import os
import sys

from pydantic import ValidationError

from norberto.agent.loop import AgentOrchestrator
from norberto.config import get_settings
from norberto.gateway.bot import create_bot_application
from norberto.llm.factory import get_llm_provider
from norberto.mcp.client import MCPManager
from norberto.security.permissions import PermissionGate
from norberto.voice.transcriber import WhisperTranscriber


def setup_logging(log_level: str = "INFO") -> None:
    """Configura el formato y nivel de logging del sistema."""
    numeric_level = getattr(logging, log_level.upper(), logging.INFO)
    logging.basicConfig(
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        level=numeric_level,
    )
    # Reducir verbosidad de librerías de red y servidores
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("telegram").setLevel(logging.INFO)
    logging.getLogger("mcp").setLevel(logging.WARNING)


def main() -> None:
    """Función de arranque principal."""
    # S3: Asegurar que cualquier fichero creado (DB, logs) solo sea legible por el usuario actual
    os.umask(0o077)
    try:
        settings = get_settings()
    except ValidationError as err:
        print("\n❌ Error de configuración en Norberto:", file=sys.stderr)
        for error in err.errors():
            campo = " -> ".join(str(loc) for loc in error["loc"])
            print(f"  • Variable requerida o inválida '{campo}': {error['msg']}", file=sys.stderr)
        print(
            "\n💡 Asegúrate de configurar las variables en tu archivo .env (ver .env.example).\n",
            file=sys.stderr,
        )
        sys.exit(1)

    setup_logging(settings.log_level)
    logger = logging.getLogger("norberto.main")
    logger.info("Iniciando Norberto 🎩🤖 (Fase 3: MCP & Permission Gate)...")

    # 1. Componentes de seguridad y MCP
    permission_gate = PermissionGate()
    mcp_manager = MCPManager(settings=settings, permission_gate=permission_gate)

    # 2. Inicializar Proveedor LLM Agnóstico y Orquestador
    orchestrator = None
    try:
        provider = get_llm_provider(settings)
        orchestrator = AgentOrchestrator(
            settings=settings,
            provider=provider,
            mcp_manager=mcp_manager,
            permission_gate=permission_gate,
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

    # 3. Inicializar Transcriptor de Voz Faster-Whisper
    transcriber = WhisperTranscriber(
        model_name=settings.whisper_model,
        device=settings.whisper_device,
        compute_type=settings.whisper_compute_type,
    )

    # 4. Construir y arrancar aplicación de Telegram (gestiona lifecycle de DB y MCP en post_init)
    application = create_bot_application(
        settings=settings,
        orchestrator=orchestrator,
        transcriber=transcriber,
        mcp_manager=mcp_manager,
    )

    logger.info("Bot en escucha activa por Long Polling. Esperando mensajes...")
    # B5: Procesar actualizaciones pendientes recientes (los mensajes viejos >10m se descartan en auth_guard)
    application.run_polling(drop_pending_updates=False)


if __name__ == "__main__":
    main()
