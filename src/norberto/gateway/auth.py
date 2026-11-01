"""Middleware de autenticación y autorización Zero-Trust para Telegram."""

import logging
from typing import Optional
from telegram import Update
from telegram.ext import ApplicationHandlerStop, ContextTypes

logger = logging.getLogger("norberto.gateway.auth")


def is_user_authorized(user_id: Optional[int], allowed_user_id: int) -> bool:
    """Verifica si un ID de usuario coincide con el ID autorizado en la whitelist."""
    if user_id is None:
        return False
    return user_id == allowed_user_id


async def auth_guard(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handler global de prioridad máxima (-100).

    Descarta silenciosamente cualquier actualización (mensaje, callback, comando)
    que provenga de un usuario no autorizado, evitando ejecución de lógica o consumo de cuotas.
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

    # Si está autorizado, se permite continuar la cadena de handlers
