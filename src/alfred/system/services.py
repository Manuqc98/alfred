"""Reinicio de servicios de systemd de usuario desde `/status` (ADR-039), sin shell ni LLM.

Solo se pueden reiniciar las unidades `*.service` de la lista cerrada `restartable_units` de
`config/pc_watch.yaml`, y solo en el ámbito `--user`. La lista se vuelve a leer justo antes de
reiniciar: quitar una unidad del YAML la retira sin reiniciar Alfred. Nunca es una herramienta
para el LLM.
"""

import asyncio
import contextlib
import logging
import re
from typing import Any, Awaitable, Callable, List, Mapping, Optional, Sequence

from alfred.system.pc_watch import load_pc_watch_config

logger = logging.getLogger("alfred.system.services")

UNIT_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9@_.-]{0,50}\.service$")
SYSTEMCTL_TIMEOUT_SECONDS = 10
SETTLE_SECONDS = 5.0
# callback_data de Telegram admite 64 bytes: «svc:ask:» + unidad
CALLBACK_MAX_BYTES = 64

Runner = Callable[[Sequence[str]], Awaitable[Optional[str]]]


def is_valid_unit(unit: str) -> bool:
    return isinstance(unit, str) and bool(UNIT_PATTERN.fullmatch(unit))


def restartable_units(config: Optional[Mapping[str, Any]] = None) -> List[str]:
    """Unidades reiniciables válidas, sin duplicados (relee `pc_watch.yaml` si no se pasa)."""
    data = load_pc_watch_config() if config is None else config
    raw = data.get("restartable_units") if isinstance(data, Mapping) else None
    units: List[str] = []
    for item in raw if isinstance(raw, list) else []:
        unit = str(item).strip()
        if is_valid_unit(unit) and unit not in units:
            units.append(unit)
    return units


async def run_systemctl(args: Sequence[str]) -> Optional[str]:
    """Ejecuta `systemctl --user …` sin shell; devuelve la salida o None si falla o tarda."""
    try:
        process = await asyncio.create_subprocess_exec(
            "systemctl",
            "--user",
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError:
        return None
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), SYSTEMCTL_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        await process.wait()
        return None
    text = stdout.decode("utf-8", errors="replace").strip()
    # `is-active` sale con código distinto de 0 si la unidad no está activa: interesa el texto
    if process.returncode != 0 and not (args and args[0] == "is-active"):
        return None
    return text


async def restart_user_unit(
    unit: str,
    *,
    runner: Runner = run_systemctl,
    settle_seconds: float = SETTLE_SECONDS,
) -> str:
    """Reinicia la unidad si sigue en la lista; devuelve su estado (`active`, `failed`…).

    Lanza `ValueError` si la unidad no es válida o ya no está en `restartable_units`.
    """
    if not is_valid_unit(unit) or unit not in restartable_units():
        raise ValueError("unidad no permitida")
    if await runner(["restart", "--no-block", "--", unit]) is None:
        logger.warning("No se pudo pedir el reinicio de una unidad de usuario.")
        return "error"
    await asyncio.sleep(settle_seconds)
    state = await runner(["is-active", "--", unit])
    return (state or "desconocido").splitlines()[0][:20] if state else "desconocido"
