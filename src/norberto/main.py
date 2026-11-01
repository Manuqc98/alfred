"""Punto de entrada principal para la ejecución de Norberto como daemon."""

import sys
import logging
from pydantic import ValidationError

from norberto.config import get_settings
from norberto.gateway.bot import create_bot_application


def setup_logging(log_level: str = "INFO") -> None:
    """Configura el formato y nivel de logging del sistema."""
    numeric_level = getattr(logging, log_level.upper(), logging.INFO)
    logging.basicConfig(
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        level=numeric_level,
    )
    # Reducir verbosidad de librerías de red
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("telegram").setLevel(logging.INFO)


def main() -> None:
    """Función de arranque principal."""
    try:
        settings = get_settings()
    except ValidationError as err:
        print("\n❌ Error de configuración en Norberto:", file=sys.stderr)
        for error in err.errors():
            campo = " -> ".join(str(loc) for loc in error["loc"])
            print(f"  • Variable requerida o inválida '{campo}': {error['msg']}", file=sys.stderr)
        print("\n💡 Asegúrate de configurar las variables en tu archivo .env (ver .env.example).\n", file=sys.stderr)
        sys.exit(1)

    setup_logging(settings.log_level)
    logger = logging.getLogger("norberto.main")
    logger.info("Iniciando Norberto 🎩🤖 (Modo: Long Polling)...")

    application = create_bot_application(settings)

    # Iniciar Long Polling (bloqueante hasta SIGINT / SIGTERM)
    logger.info("Bot en escucha activa. Esperando mensajes...")
    application.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
