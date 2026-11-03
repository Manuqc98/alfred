"""Tests para el middleware de autorización Zero-Trust."""

from unittest.mock import MagicMock

import pytest
from telegram.ext import ApplicationHandlerStop

from alfred.gateway.auth import auth_guard, is_user_authorized


def test_is_user_authorized():
    """Comprueba la lógica pura de verificación de ID."""
    allowed = 123456789
    assert is_user_authorized(123456789, allowed) is True
    assert is_user_authorized(987654321, allowed) is False
    assert is_user_authorized(None, allowed) is False


@pytest.mark.asyncio
async def test_auth_guard_allows_authorized_user():
    """Usuario autorizado no genera excepción y continúa la ejecución."""
    allowed_id = 424242
    update = MagicMock()
    update.effective_user.id = allowed_id
    update.effective_user.username = "authorized_user"
    update.effective_user.first_name = "User"

    context = MagicMock()
    context.bot_data = {"allowed_user_id": allowed_id}

    # No debe levantar ApplicationHandlerStop
    await auth_guard(update, context)


@pytest.mark.asyncio
async def test_auth_guard_blocks_unauthorized_user():
    """Usuario no autorizado debe levantar ApplicationHandlerStop inmediatamente."""
    allowed_id = 424242
    update = MagicMock()
    update.effective_user.id = 999999
    update.effective_user.username = "hacker"
    update.effective_user.first_name = "Intruder"

    context = MagicMock()
    context.bot_data = {"allowed_user_id": allowed_id}

    with pytest.raises(ApplicationHandlerStop):
        await auth_guard(update, context)


@pytest.mark.asyncio
async def test_auth_guard_blocks_none_user():
    """Update sin usuario asociado debe ser bloqueado."""
    allowed_id = 424242
    update = MagicMock()
    update.effective_user = None

    context = MagicMock()
    context.bot_data = {"allowed_user_id": allowed_id}

    with pytest.raises(ApplicationHandlerStop):
        await auth_guard(update, context)


@pytest.mark.asyncio
async def test_auth_guard_drops_stale_messages():
    """B5: Mensajes pendientes con más de 10 minutos de antigüedad son descartados."""
    from datetime import datetime, timedelta, timezone

    allowed_id = 424242
    update = MagicMock()
    update.effective_user.id = allowed_id
    update.callback_query = None
    update.effective_message.date = datetime.now(timezone.utc) - timedelta(minutes=15)

    context = MagicMock()
    context.bot_data = {"allowed_user_id": allowed_id}

    with pytest.raises(ApplicationHandlerStop):
        await auth_guard(update, context)


@pytest.mark.asyncio
async def test_auth_guard_processes_recent_messages():
    """B5: Mensajes pendientes recientes (p. ej. 2 min) se procesan con normalidad."""
    from datetime import datetime, timedelta, timezone

    allowed_id = 424242
    update = MagicMock()
    update.effective_user.id = allowed_id
    update.effective_message.date = datetime.now(timezone.utc) - timedelta(minutes=2)

    context = MagicMock()
    context.bot_data = {"allowed_user_id": allowed_id}

    # No debe levantar ApplicationHandlerStop
    await auth_guard(update, context)


@pytest.mark.asyncio
async def test_auth_guard_lets_old_button_callbacks_through():
    """B3: un toque en un botón de un mensaje antiguo no se descarta en silencio.

    La fecha de `effective_message` en un callback es la del mensaje con el teclado; la
    caducidad de las acciones la gestiona el ActionRegistry, que responde "expirada".
    """
    from datetime import datetime, timedelta, timezone

    allowed_id = 424242
    update = MagicMock()
    update.effective_user.id = allowed_id
    update.callback_query = MagicMock()
    update.effective_message.date = datetime.now(timezone.utc) - timedelta(hours=3)

    context = MagicMock()
    context.bot_data = {"allowed_user_id": allowed_id}

    await auth_guard(update, context)
