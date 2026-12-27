"""Vigilante del PC: comprobaciones locales sin LLM (systemd, timers, ficheros recientes, discos,
batería y memoria).

Qué se vigila se declara en `config/pc_watch.yaml`, local y sin versionar (la plantilla es
`config/pc_watch.example.yaml`). Cada comprobación devuelve sus incidencias, o
None cuando no ha podido evaluarse; en ese caso se conserva lo que ya se sabía de ella.
"""

import asyncio
import contextlib
import glob
import logging
import os
import re
import shutil
from dataclasses import dataclass
from datetime import datetime, timezone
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
TIMER_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9@_.-]{0,50}\.timer$")
PRESSURE_PATH = Path("/proc/pressure/memory")
_PRESSURE_AVG60 = re.compile(r"^some\b.*\bavg60=(\d+(?:\.\d+)?)", re.M)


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
        await process.wait()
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


def read_memory_pressure(path: Path = PRESSURE_PATH) -> Optional[float]:
    """`avg60` de la línea `some` de PSI de memoria (porcentaje), o None si no se puede leer."""
    try:
        text = path.read_text(encoding="ascii")
    except (OSError, UnicodeDecodeError):
        return None
    match = _PRESSURE_AVG60.search(text)
    return float(match.group(1)) if match else None


def memory_problems(
    rule: Mapping[str, Any], pressure_path: Path = PRESSURE_PATH
) -> Tuple[List[Problem], List[str]]:
    """Regla `memory`: RAM disponible, uso de swap y presión de memoria (PSI)."""
    problems: List[Problem] = []
    unknown: List[str] = []
    min_available = float(rule.get("min_available_percent") or 0)
    max_swap = float(rule.get("max_swap_percent") or 0)
    max_pressure = float(rule.get("max_pressure_avg60") or 0)
    if min_available > 0:
        mem = psutil.virtual_memory()
        available = mem.available / mem.total * 100 if mem.total else 100.0
        if available < min_available:
            problems.append(
                Problem(
                    key="mem:available",
                    title="Memoria RAM",
                    text=f"Queda un {available:.0f} % de RAM disponible (mínimo: {min_available:.0f} %).",
                )
            )
    if max_swap > 0:
        swap = psutil.swap_memory()
        if swap.total and swap.percent > max_swap:
            problems.append(
                Problem(
                    key="mem:swap",
                    title="Swap",
                    text=f"La swap está al {swap.percent:.0f} % (máximo: {max_swap:.0f} %).",
                )
            )
    if max_pressure > 0:
        pressure = read_memory_pressure(pressure_path)
        if pressure is None:
            unknown.append("mem:pressure")
        elif pressure > max_pressure:
            problems.append(
                Problem(
                    key="mem:pressure",
                    title="Presión de memoria",
                    text=(
                        f"Presión de memoria alta: {pressure:.1f} % del último minuto esperando "
                        f"memoria (máximo: {max_pressure:.1f} %)."
                    ),
                )
            )
    return problems, unknown


async def _show_timers_batch(units: Sequence[str], scope: str) -> Optional[Dict[str, str]]:
    """Consulta varios timers de un mismo scope en una sola invocación de `systemctl show`."""
    if not units:
        return {}
    command = ["systemctl", "show", "-p", "Id", "-p", "ActiveState", "-p", "LastTriggerUSec"]
    command += ["--timestamp=unix", "--", *units]
    if scope == "user":
        command.insert(1, "--user")
    # UTC y locale C: si systemd ignora --timestamp=unix (255), la fecha llega en formato fijo
    env = {**os.environ, "TZ": "UTC", "LC_ALL": "C"}
    try:
        process = await asyncio.create_subprocess_exec(
            *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, env=env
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
    if process.returncode != 0:
        return None
    text = stdout.decode("utf-8", errors="replace").strip()
    if not text:
        return {}
    blocks = [block for block in text.split("\n\n") if block.strip()]
    outputs: Dict[str, str] = {}
    for idx, block in enumerate(blocks):
        fields = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        unit_id = fields.get("Id", "").strip()
        if unit_id:
            outputs[unit_id] = block
        elif idx < len(units):
            outputs[units[idx]] = block
    return outputs


async def _show_timer(unit: str, scope: str) -> Optional[str]:
    """`systemctl show` del timer con ActiveState y LastTriggerUSec en segundos Unix."""
    batch = await _show_timers_batch([unit], scope)
    return None if batch is None else batch.get(unit)


_DEFAULT_SHOW_TIMER = _show_timer


def _parse_trigger_timestamp(value: str) -> Optional[float]:
    """Segundos Unix de `LastTriggerUSec`: `@<unix>`, `<unix>` o fecha UTC de systemd 255.

    None si el timer nunca se ha disparado (vacío, `n/a`, `0`, `null`) o el valor no se entiende.
    """
    raw = value.strip().lstrip("@")
    try:
        last = float(raw)
    except ValueError:
        try:
            parsed = datetime.strptime(raw, "%a %Y-%m-%d %H:%M:%S UTC")
        except ValueError:
            return None
        last = parsed.replace(tzinfo=timezone.utc).timestamp()
    return last if last > 0 else None


def evaluate_timer(
    unit: str, scope: str, max_age_hours: float, output: Optional[str], now: datetime
) -> Tuple[Optional[Problem], bool]:
    """(incidencia o None, si se ha podido evaluar) a partir de la salida de `systemctl show`."""
    if output is None:
        return None, False
    fields = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
    label = _SCOPE_LABELS.get(scope, scope)
    key = f"timer:{scope}:{unit}"
    title = f"{unit} (timer de {label})"
    state = fields.get("ActiveState", "").strip()
    if state and state != "active":
        return Problem(key=key, title=title, text=f"{title} no está activo ({state})."), True
    last = _parse_trigger_timestamp(fields.get("LastTriggerUSec", ""))
    if last is None:
        return None, False  # Nunca se ha disparado: no se puede evaluar
    age_hours = (now.timestamp() - last) / 3600
    if age_hours <= max_age_hours:
        return None, True
    return (
        Problem(
            key=key,
            title=title,
            text=f"{title}: no se dispara desde hace {_age(age_hours)} (límite: {_age(max_age_hours)}).",
        ),
        True,
    )


async def timer_problems(
    rules: Sequence[Mapping[str, Any]], now: datetime
) -> Tuple[List[Problem], List[str]]:
    """Regla `timers`: cada timer debe estar activo y haberse disparado hace poco."""
    valid_rules: List[Tuple[str, str, float]] = []
    by_scope: Dict[str, List[str]] = {}
    for rule in rules:
        if not isinstance(rule, Mapping):
            continue
        unit = str(rule.get("unit") or "").strip()
        scope = str(rule.get("scope") or "user").strip()
        max_age_hours = float(rule.get("max_age_hours") or 0)
        if not TIMER_PATTERN.fullmatch(unit) or scope not in _SCOPE_LABELS or max_age_hours <= 0:
            continue
        valid_rules.append((unit, scope, max_age_hours))
        scope_units = by_scope.setdefault(scope, [])
        if unit not in scope_units:
            scope_units.append(unit)

    if not valid_rules:
        return [], []

    if _show_timer is _DEFAULT_SHOW_TIMER:
        scopes = list(by_scope)
        batch_results = await asyncio.gather(
            *(_show_timers_batch(by_scope[scope], scope) for scope in scopes)
        )
        outputs_by_scope = dict(zip(scopes, batch_results))
        raw_outputs: List[Optional[str]] = [
            None if (sb := outputs_by_scope.get(scope)) is None else sb.get(unit)
            for unit, scope, _ in valid_rules
        ]
    else:
        raw_outputs = list(
            await asyncio.gather(*(_show_timer(unit, scope) for unit, scope, _ in valid_rules))
        )

    problems: List[Problem] = []
    unknown: List[str] = []
    for (unit, scope, max_age_hours), output in zip(valid_rules, raw_outputs):
        problem, known = evaluate_timer(unit, scope, max_age_hours, output, now)
        if not known:
            unknown.append(f"timer:{scope}:{unit}")
        elif problem:
            problems.append(problem)
    return problems, unknown


async def collect_problems(
    config: Mapping[str, Any], now: datetime
) -> Tuple[Dict[str, Problem], Tuple[str, ...]]:
    """Ejecuta las comprobaciones configuradas en paralelo.

    Devuelve las incidencias actuales por clave y los prefijos de clave de las comprobaciones
    que no se han podido evaluar.
    """
    problems: List[Problem] = []
    unknown: List[str] = []

    async def _check_systemd(scope: str, ignore: Iterable[str]) -> Tuple[List[Problem], List[str]]:
        output = await _list_failed_units(scope)
        if output is None:
            return [], [f"unit:{scope}:"]
        return parse_failed_units(output, scope, ignore), []

    async def _check_files(rules: Any) -> Tuple[List[Problem], List[str]]:
        return await asyncio.to_thread(stale_files, rules, now), []

    async def _check_disks(rules: Any) -> Tuple[List[Problem], List[str]]:
        return await asyncio.to_thread(low_disks, rules), []

    tasks = []
    systemd = config.get("systemd") or {}
    for scope in ("user", "system"):
        if systemd.get(scope):
            tasks.append(_check_systemd(scope, systemd.get("ignore") or ()))

    # Ficheros y discos pueden tardar (patrones recursivos, discos lentos): fuera del bucle
    if config.get("fresh_files"):
        tasks.append(_check_files(config["fresh_files"]))
    if config.get("disks"):
        tasks.append(_check_disks(config["disks"]))
    if config.get("timers"):
        tasks.append(timer_problems(config["timers"], now))

    if tasks:
        for found, not_evaluated in await asyncio.gather(*tasks):
            problems += found
            unknown += not_evaluated

    if isinstance(config.get("memory"), Mapping):
        found, not_evaluated = memory_problems(config["memory"])
        problems += found
        unknown += not_evaluated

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
