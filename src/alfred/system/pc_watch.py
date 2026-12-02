"""Vigilante del PC: comprobaciones locales sin LLM (systemd, ficheros recientes, discos, batería).

Qué se vigila se declara en `config/pc_watch.yaml`, local y sin versionar (la plantilla es
`config/pc_watch.example.yaml`). Cada comprobación devuelve sus incidencias, o
None cuando no ha podido evaluarse; en ese caso se conserva lo que ya se sabía de ella.
"""

import asyncio
import contextlib
import glob
import logging
import os
import shutil
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import psutil
import yaml

from alfred.config import get_config_path

logger = logging.getLogger(__name__)

SYSTEMCTL_TIMEOUT_SECONDS = 10
# Las sesiones y scopes de aplicaciones de escritorio fallan a menudo y no interesan
UNIT_TYPES = ("service", "timer")
_SCOPE_LABELS = {"user": "usuario", "system": "sistema"}


@dataclass(frozen=True)
class Problem:
    key: str  # Identificador estable de la incidencia; su prefijo indica la comprobación
    title: str  # Nombre corto y estable, para el aviso de «resuelto»
    text: str  # Descripción con los datos del momento (texto plano)


def load_pc_watch_config(config_path: Optional[Path] = None) -> Dict[str, Any]:
    """Carga config/pc_watch.yaml (vacío si no existe o no es válido: no se vigila nada)."""
    path = config_path or get_config_path("pc_watch.yaml")
    if not path.exists():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if not isinstance(data, dict):
            raise ValueError("se esperaba un mapa de secciones")
        return data
    except Exception as e:
        logger.error("Error leyendo la configuración del vigilante del PC '%s': %s", path, e)
        return {}


async def _list_failed_units(scope: str) -> Optional[str]:
    """Salida de `systemctl list-units --state=failed`, o None si no se ha podido consultar."""
    command = ["systemctl", "list-units", "--state=failed", "--no-legend", "--plain"]
    command += [f"--type={unit_type}" for unit_type in UNIT_TYPES]
    if scope == "user":
        command.insert(1, "--user")
    try:
        process = await asyncio.create_subprocess_exec(
            *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
        )
    except OSError:
        return None
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), SYSTEMCTL_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        return None
    if process.returncode != 0:
        return None
    return stdout.decode("utf-8", errors="replace")


def parse_failed_units(output: str, scope: str, ignore: Iterable[str] = ()) -> List[Problem]:
    """Una incidencia por unidad fallida («unidad loaded failed failed descripción»)."""
    ignored = set(ignore)
    label = _SCOPE_LABELS.get(scope, scope)
    problems: List[Problem] = []
    for line in output.splitlines():
        fields = line.replace("●", " ").split()
        if not fields or fields[0] in ignored:
            continue
        unit = fields[0]
        problems.append(
            Problem(
                key=f"unit:{scope}:{unit}",
                title=f"{unit} (systemd de {label})",
                text=f"{unit} (systemd de {label}) ha fallado.",
            )
        )
    return problems


def _newest_mtime(pattern: str) -> Optional[float]:
    newest: Optional[float] = None
    for path in glob.iglob(pattern, recursive=True):
        try:
            mtime = os.stat(path).st_mtime
        except OSError:
            continue
        if newest is None or mtime > newest:
            newest = mtime
    return newest


def _age(hours: float) -> str:
    if hours >= 48:
        return f"{int(hours // 24)} días"
    return f"{int(hours)} horas"


def stale_files(rules: Sequence[Mapping[str, Any]], now: datetime) -> List[Problem]:
    """Reglas `fresh_files`: el fichero más reciente de cada patrón no puede ser demasiado viejo.

    Sirve para detectar un cron o una copia de seguridad que ha dejado de ejecutarse.
    """
    problems: List[Problem] = []
    for rule in rules:
        pattern = os.path.expanduser(str(rule.get("glob") or ""))
        name = str(rule.get("name") or rule.get("glob") or "")
        max_age_hours = float(rule.get("max_age_hours") or 0)
        if not pattern or max_age_hours <= 0:
            continue
        newest = _newest_mtime(pattern)
        if newest is None:
            text = f"{name}: no aparece ningún fichero."
        else:
            age_hours = (now.timestamp() - newest) / 3600
            if age_hours <= max_age_hours:
                continue
            text = f"{name}: sin novedades desde hace {_age(age_hours)} (límite: {_age(max_age_hours)})."
        problems.append(Problem(key=f"fresh:{name}", title=name, text=text))
    return problems


def low_disks(rules: Sequence[Mapping[str, Any]]) -> List[Problem]:
    """Reglas `disks`: puntos de montaje ausentes o con menos espacio libre del indicado."""
    problems: List[Problem] = []
    for rule in rules:
        path = os.path.expanduser(str(rule.get("path") or ""))
        if not path:
            continue
        title = f"Disco {path}"
        text: Optional[str] = None
        if not os.path.ismount(path):
            text = f"{title}: no está montado."
        else:
            try:
                usage = shutil.disk_usage(path)
            except OSError:
                text = f"{title}: no se puede leer."
            else:
                free_percent = usage.free / usage.total * 100 if usage.total else 0.0
                if free_percent < float(rule.get("min_free_percent") or 0):
                    free_gb = usage.free / 1024**3
                    text = f"{title}: queda un {free_percent:.0f} % libre ({free_gb:.0f} GB)."
        if text:
            problems.append(Problem(key=f"disk:{path}", title=title, text=text))
    return problems


def battery_problems(rule: Mapping[str, Any]) -> Optional[List[Problem]]:
    """Regla `battery`: portátil desenchufado y batería por debajo del mínimo."""
    battery = psutil.sensors_battery()
    if battery is None or battery.power_plugged is None:
        return None
    if battery.power_plugged:
        return []
    percent = round(battery.percent)
    problems: List[Problem] = []
    if rule.get("alert_when_unplugged", True):
        problems.append(
            Problem(
                key="battery:unplugged",
                title="Portátil sin cargador",
                text=f"El portátil está funcionando con batería ({percent} %).",
            )
        )
    if percent < float(rule.get("min_percent") or 0):
        problems.append(
            Problem(
                key="battery:low",
                title="Batería baja",
                text=f"Batería baja: queda un {percent} %.",
            )
        )
    return problems


async def collect_problems(
    config: Mapping[str, Any], now: datetime
) -> Tuple[Dict[str, Problem], Tuple[str, ...]]:
    """Ejecuta las comprobaciones configuradas.

    Devuelve las incidencias actuales por clave y los prefijos de clave de las comprobaciones
    que no se han podido evaluar.
    """
    problems: List[Problem] = []
    unknown: List[str] = []

    systemd = config.get("systemd") or {}
    for scope in ("user", "system"):
        if not systemd.get(scope):
            continue
        output = await _list_failed_units(scope)
        if output is None:
            unknown.append(f"unit:{scope}:")
        else:
            problems += parse_failed_units(output, scope, systemd.get("ignore") or ())

    # Ficheros y discos pueden tardar (patrones recursivos, discos lentos): fuera del bucle
    if config.get("fresh_files"):
        problems += await asyncio.to_thread(stale_files, config["fresh_files"], now)
    if config.get("disks"):
        problems += await asyncio.to_thread(low_disks, config["disks"])

    if config.get("battery"):
        battery = battery_problems(config["battery"])
        if battery is None:
            unknown.append("battery:")
        else:
            problems += battery

    return {problem.key: problem for problem in problems}, tuple(unknown)


def advance_state(
    previous: Mapping[str, Any], current: Mapping[str, Problem], unknown: Sequence[str] = ()
) -> Tuple[Dict[str, Dict[str, str]], List[Problem], List[str]]:
    """Aplica una revisión al estado guardado ({"pending": {clave: título}, "active": {…}}).

    Una incidencia se avisa cuando aparece en dos revisiones seguidas (así no se avisa de un
    fallo momentáneo) y se da por resuelta en cuanto deja de aparecer. Lo que no se ha podido
    evaluar se queda como estaba. Devuelve el estado nuevo, las incidencias que hay que avisar
    y los títulos de las resueltas.
    """
    prefixes = tuple(unknown)
    pending: Mapping[str, str] = previous.get("pending") or {}
    active: Mapping[str, str] = previous.get("active") or {}
    new_pending: Dict[str, str] = {}
    new_active: Dict[str, str] = {}
    alerts: List[Problem] = []
    resolved: List[str] = []

    for key, problem in current.items():
        if key in active:
            new_active[key] = problem.title
        elif key in pending:
            new_active[key] = problem.title
            alerts.append(problem)
        else:
            new_pending[key] = problem.title
    for key, title in active.items():
        if key in current:
            continue
        if key.startswith(prefixes):
            new_active[key] = title
        else:
            resolved.append(title)
    for key, title in pending.items():
        if key not in current and key.startswith(prefixes):
            new_pending[key] = title
    return {"pending": new_pending, "active": new_active}, alerts, resolved
