"""Cliente del CLI de Antigravity (`agy`) en modo no interactivo, para el modo «piensa a fondo».

Se lanza el binario oficial como proceso hijo, solo a petición del usuario, en una carpeta
temporal vacía, con `--sandbox` y un entorno mínimo (sin los secretos de Alfred). Sin
`--dangerously-skip-permissions`, el modo headless deniega la terminal, la lectura de
ficheros fuera de esa carpeta y las herramientas MCP; solo queda la búsqueda web de Google.
"""

import asyncio
import json
import logging
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional

logger = logging.getLogger("alfred.llm.antigravity")

AGY_SETTINGS = Path.home() / ".gemini" / "antigravity-cli" / "settings.json"
# Linux limita cada argumento de exec a 128 KiB y el prompt va en `-p`
MAX_PROMPT_BYTES = 120_000
# Variables que necesita agy (sesión de Google en $HOME); nada del .env de Alfred
_ENV_KEYS = (
    "HOME",
    "USER",
    "LANG",
    "LC_ALL",
    "PATH",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_CACHE_HOME",
    "XDG_RUNTIME_DIR",
)


class AntigravityError(Exception):
    """agy no está disponible o no devolvió una respuesta utilizable."""


@dataclass
class AgyResult:
    text: str
    model: str
    duration_seconds: float
    input_tokens: int = 0
    output_tokens: int = 0
    thinking_tokens: int = 0


def find_agy(configured: str = "") -> Optional[Path]:
    """Ruta del binario: la configurada, la del PATH o ~/.local/bin/agy (fuera del PATH de systemd)."""
    candidates = [configured] if configured else []
    candidates += [shutil.which("agy") or "", str(Path.home() / ".local" / "bin" / "agy")]
    for candidate in candidates:
        if candidate and os.access(candidate, os.X_OK):
            return Path(candidate)
    return None


def has_allow_rules(settings_path: Path = AGY_SETTINGS) -> bool:
    """Indica si la configuración de agy auto-aprueba herramientas (`permissions.allow`).

    Esas reglas valdrían también para Alfred en modo headless, así que con ellas no se usa agy.
    """
    try:
        settings = json.loads(settings_path.read_text())
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return True  # Fail-closed: sin poder leerla, no se sabe qué aprueba
    permissions = settings.get("permissions") if isinstance(settings, dict) else None
    return bool(isinstance(permissions, dict) and permissions.get("allow"))


class AntigravityClient:
    """Envía un prompt de solo texto a `agy -p` y devuelve su respuesta."""

    def __init__(
        self,
        binary: Path,
        model: str,
        timeout_seconds: int,
        settings_path: Path = AGY_SETTINGS,
        kill_grace_seconds: float = 30.0,
    ) -> None:
        self.binary = binary
        self.model = model
        self.timeout_seconds = timeout_seconds
        self.settings_path = settings_path
        self.kill_grace_seconds = kill_grace_seconds

    def _env(self) -> Dict[str, str]:
        return {key: os.environ[key] for key in _ENV_KEYS if key in os.environ}

    async def ask(self, prompt: str) -> AgyResult:
        if has_allow_rules(self.settings_path):
            raise AntigravityError(
                "la configuración de agy auto-aprueba herramientas (permissions.allow)"
            )
        if len(prompt.encode("utf-8")) > MAX_PROMPT_BYTES:
            raise AntigravityError("el prompt supera el tamaño máximo de un argumento")

        with tempfile.TemporaryDirectory(prefix="alfred-agy-") as workdir:
            process = await asyncio.create_subprocess_exec(
                str(self.binary),
                "-p",
                prompt,
                "--model",
                self.model,
                "--output-format",
                "json",
                "--sandbox",
                "--disable-slash-commands",
                "--print-timeout",
                f"{self.timeout_seconds}s",
                cwd=workdir,
                env=self._env(),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout, _ = await asyncio.wait_for(
                    process.communicate(), self.timeout_seconds + self.kill_grace_seconds
                )
            except asyncio.TimeoutError as err:
                process.kill()
                await process.wait()
                raise AntigravityError(f"sin respuesta en {self.timeout_seconds} s") from err

        if process.returncode != 0:
            raise AntigravityError(f"agy terminó con código {process.returncode}")
        try:
            data = json.loads(stdout)
        except ValueError as err:
            raise AntigravityError("salida de agy no válida") from err
        if data.get("status") != "SUCCESS":
            raise AntigravityError(f"agy devolvió el estado {data.get('status')}")
        text = str(data.get("response") or "").strip()
        if not text:
            denied = [a.get("action") for a in data.get("denied_actions") or []]
            raise AntigravityError(
                f"respuesta vacía (acciones denegadas: {denied})" if denied else "respuesta vacía"
            )

        usage = data.get("usage") or {}
        result = AgyResult(
            text=text,
            model=self.model,
            duration_seconds=float(data.get("duration_seconds") or 0.0),
            input_tokens=int(usage.get("input_tokens") or 0),
            output_tokens=int(usage.get("output_tokens") or 0),
            thinking_tokens=int(usage.get("thinking_tokens") or 0),
        )
        logger.info(
            "Antigravity (%s): %.0f s, entrada %d, salida %d, pensamiento %d",
            result.model,
            result.duration_seconds,
            result.input_tokens,
            result.output_tokens,
            result.thinking_tokens,
        )
        return result
