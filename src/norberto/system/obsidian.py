"""Gestor del ciclo de vida de Obsidian en la sesión gráfica local."""

import asyncio
import logging
import os
import socket
from typing import Optional

logger = logging.getLogger("norberto.system.obsidian")


def is_obsidian_running(host: str = "127.0.0.1", port: int = 27124, timeout: float = 0.5) -> bool:
    """Verifica si la API REST local de Obsidian está respondiendo."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except (OSError, ConnectionRefusedError, TimeoutError):
        return False


async def start_obsidian(display: str = ":0", wait_timeout: float = 10.0) -> bool:
    """Lanza la aplicación Obsidian en la sesión gráfica del usuario y espera al puerto REST."""
    if is_obsidian_running():
        logger.info("Obsidian ya está en ejecución.")
        return True

    env = os.environ.copy()
    if "DISPLAY" not in env or not env["DISPLAY"]:
        env["DISPLAY"] = display

    logger.info("Iniciando Obsidian mediante Flatpak en DISPLAY=%s...", env.get("DISPLAY"))
    try:
        # Lanzar proceso en segundo plano desacoplado
        proc = await asyncio.create_subprocess_exec(
            "flatpak",
            "run",
            "md.obsidian.Obsidian",
            env=env,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except Exception as e:
        logger.error("Error al ejecutar flatpak run md.obsidian.Obsidian: %s", e)
        return False

    # Esperar hasta que el puerto 27124 comience a responder
    start_time = asyncio.get_event_loop().time()
    while (asyncio.get_event_loop().time() - start_time) < wait_timeout:
        await asyncio.sleep(1.0)
        if is_obsidian_running():
            logger.info("Obsidian arrancado con éxito y API REST disponible.")
            return True

    logger.warning("Tiempo de espera agotado esperando que Obsidian abra el puerto REST.")
    return False
