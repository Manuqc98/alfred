import logging
from datetime import datetime, timezone
from typing import Optional

from telegram import Update
from telegram.ext import ApplicationHandlerStop, ContextTypes

logger = logging.getLogger("alfred.gateway.auth")

MAX_MESSAGE_AGE_SECONDS: float = 600.0  # 10 minutos máximo para procesar mensajes pendientes


def is_user_authorized(user_id: Optional[int], allowed_user_id: int) -> bool:
    """Verifica si un ID de usuario coincide con el ID autorizado en la whitelist."""
    if user_id is None:
        return False
    return user_id == allowed_user_id


async def auth_guard(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handler global de prioridad máxima (-100).

    Descarta silenciosamente cualquier actualización (mensaje, callback, comando)
    que provenga de un usuario no autorizado o mensajes obsoletos tras un reinicio.
    """
    allowed_id: int = context.bot_data.get("allowed_user_id", 0)
    user = update.effective_user

    user_id = user.id if user else None
    if not is_user_authorized(user_id, allowed_id):
        username = user.username if user else "Desconocido"
        first_name = user.first_name if user else "Desconocido"
        logger.warning(
            "Intento de acceso NO AUTORIZADO descartado: id=%s username=@%s nombre='%s'",
            user_id,
            username,
            first_name,
        )
        # Detiene inmediatamente la propagación del update a cualquier otro handler
        raise ApplicationHandlerStop

    # B5: Descartar ráfagas de mensajes obsoletos si el bot estuvo apagado mucho tiempo.
    # Los callbacks de botones se excluyen: su `message.date` es la fecha del mensaje que
    # contiene el teclado, no la del toque; su caducidad la gestiona el ActionRegistry.
    if getattr(update, "callback_query", None) is not None:
        return
    msg = getattr(update, "effective_message", None)
    msg_date = getattr(msg, "date", None)
    if msg and isinstance(msg_date, datetime):
        age_seconds = (datetime.now(timezone.utc) - msg_date).total_seconds()
        if age_seconds > MAX_MESSAGE_AGE_SECONDS:
            logger.info(
                "Mensaje pendiente obsoleto ignorado (>10 min): id=%s fecha=%s (antigüedad: %.0f s)",
                msg.message_id,
                msg.date,
                age_seconds,
            )
            raise ApplicationHandlerStop

    # Si está autorizado y es reciente, se permite continuar la cadena de handlers
