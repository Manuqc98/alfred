"""Planificador semanal de gimnasio (ADR-022).

El código reúne los datos sin LLM, un modelo capaz de la API (Argon) diseña la semana en JSON,
`validate_plan` la comprueba (con una ronda de corrección) y el código crea la carpeta, las
rutinas de Hevy, los eventos de Calendar y la nota del vault. El modelo nunca llama a
herramientas: solo devuelve el plan.
"""

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode

from alfred.config import Settings
from alfred.gateway.formatting import escape_html, strip_html_tags
from alfred.gym.data import (
    calendar_text,
    catalog_text,
    extract_section,
    history_sql,
    history_text,
    items,
    parse_catalog,
    parse_events,
    parse_history,
)
from alfred.gym.plan import (
    GYM_COLOR_ID,
    PlanError,
    PlanningContext,
    WeekPlan,
    folder_title,
    parse_plan,
    plan_message,
    plan_note,
    routine_payload,
    routine_title,
    session_label,
    validate_plan,
    week_label,
)
from alfred.gym.prompts import GYM_PLANNER_CORRECTION, GYM_PLANNER_PROMPT
from alfred.health.summary import week_summary
from alfred.llm.base import LLMProvider
from alfred.llm.errors import describe_llm_error
from alfred.llm.types import GenerateOptions, Message
from alfred.mcp.client import parse_mcp_json
from alfred.memory.db import get_json_state, set_state
from alfred.proactivity.hevy_week import plan_summary, week_folders, week_routines
from alfred.security.permissions import PermissionLevel
from alfred.vault.capture import VaultWriter

logger = logging.getLogger("alfred.gym.planner")

PLANNER_TASK = "Planificación de gimnasio"
HISTORY_DAYS = 28
NOTE_CHARS = 6000
PLAN_NOTES = 2
PROFILE_CHARS = 8000
MAX_ATTEMPTS = 2
STATE_PREFIX = "gym_plan:"
REDO_PREFIX = "gym_redo:"
_JSON_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$")


class PlannerError(RuntimeError):
    """No se pudo planificar (faltan datos o herramientas)."""


@dataclass
class PlanResult:
    ok: bool
    text: str  # HTML para Telegram
    monday: date


@dataclass
class _WeekData:
    ctx: PlanningContext
    blocks: Dict[str, str]
    previous: Dict[str, Any]
    replace_routines: List[Dict[str, Any]] = field(default_factory=list)
    replace_folder_ids: List[Any] = field(default_factory=list)


def _load_json(raw: str) -> Any:
    try:
        return json.loads(_JSON_FENCE.sub("", raw.strip()))
    except ValueError:
        raise PlanError("La respuesta no es un JSON válido.") from None


def _status_ok(data: Any) -> bool:
    return isinstance(data, dict) and str(data.get("status", "")).lower() in ("success", "ok")


class GymPlanner:
    """Diseña, valida y crea la semana de gimnasio. Un plan a la vez."""

    def __init__(
        self,
        settings: Settings,
        orchestrator: Any,
        mcp_manager: Any,
        provider: LLMProvider,
        vault_writer: Optional[VaultWriter] = None,
        now: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.settings = settings
        self.orchestrator = orchestrator
        self.mcp = mcp_manager
        self.provider = provider
        self.vault_writer = vault_writer
        self.tz = ZoneInfo(settings.timezone)
        self._now = now or (lambda: datetime.now(self.tz))
        self._lock = asyncio.Lock()

    @property
    def busy(self) -> bool:
        return self._lock.locked()

    @property
    def model_label(self) -> str:
        return self.provider.model_name

    # ------------------------------------------------------------------------------------
    # Herramientas, siempre desde el código
    # ------------------------------------------------------------------------------------

    async def _call(self, name: str, arguments: Dict[str, Any]) -> str:
        if self.orchestrator.permission_gate.get_level(name) != PermissionLevel.AUTO:
            raise PermissionError(f"'{name}' no es de nivel auto.")
        return str(await self.mcp.call_tool(name, arguments))

    async def _call_json(self, name: str, arguments: Dict[str, Any]) -> Any:
        raw = await self._call(name, arguments)
        try:
            return json.loads(raw)
        except ValueError:
            raise PlannerError(f"'{name}' no devolvió JSON.") from None

    async def _try_json(self, name: str, arguments: Dict[str, Any]) -> Any:
        """Invoca una herramienta y devuelve su objeto JSON, o None si falla o indica error."""
        try:
            return parse_mcp_json(name, await self._call(name, arguments))
        except Exception as err:
            logger.warning("Planificador: '%s' falló (%s).", name, type(err).__name__)
            return None

    # ------------------------------------------------------------------------------------
    # Datos
    # ------------------------------------------------------------------------------------

    def _read_note(self, spec: str) -> str:
        path, _, section = spec.partition("#")
        if not self.vault_writer or not path.strip():
            return ""
        try:
            text = self.vault_writer.resolve(path.strip()).read_text(encoding="utf-8")
        except (ValueError, OSError):
            logger.warning("Planificador: no se pudo leer una nota de GYM_PLANNER_NOTES.")
            return ""
        if section.strip():
            text = extract_section(text, section.strip())
        return text[:NOTE_CHARS]

    def _plan_notes(self, monday: date) -> List[str]:
        """Las últimas notas de planificación anteriores a la semana que se planifica."""
        if not self.vault_writer or not self.settings.gym_plan_dir.strip():
            return []
        try:
            target = self.vault_writer.plan_note_path(monday)
            folder = self.vault_writer.resolve(target).parent
        except ValueError:
            return []
        names = sorted(
            p.name for p in folder.glob("Planificacion_Semana_*.md") if p.name < Path(target).name
        )
        return [str(Path(target).parent / name) for name in names[-PLAN_NOTES:]]

    def _notes_text(self, monday: date) -> str:
        specs = [s.strip() for s in self.settings.gym_planner_notes.split(",") if s.strip()]
        blocks = []
        for spec in specs + self._plan_notes(monday):
            text = self._read_note(spec)
            if text.strip():
                blocks.append(f"### {spec}\n{text.strip()}")
        return "\n\n".join(blocks) or "(sin notas)"

    def _profile_text(self) -> str:
        memory = self.orchestrator.long_term_memory
        if not memory:
            return "(sin perfil)"
        text = f"{memory.read('user').strip()}\n\n{memory.read('memory').strip()}".strip()
        return text[:PROFILE_CHARS] or "(sin perfil)"

    async def _gather(
        self, monday: date, instructions: str, *, skip_sync: bool = False
    ) -> _WeekData:
        today = self._now().date()
        sunday = monday + timedelta(days=6)
        if not skip_sync:
            try:
                await self._call("hevy_sync_incremental", {})
            except Exception as err:
                logger.warning(
                    "Planificador: no se importaron entrenos nuevos (%s).", type(err).__name__
                )

        catalog_raw, history_data, folders, routines, calendar = await asyncio.gather(
            self._call_json("hevy_exercise_catalog", {}),
            self._call_json(
                "hevy_query_sql", {"sql_query": history_sql(today - timedelta(days=HISTORY_DAYS))}
            ),
            self._call_json("hevy_get_folders", {}),
            self._call_json("hevy_list_routines", {}),
            self._call_json(
                "gcal_list_events",
                {
                    "days_behind": max(0, (today - monday).days),
                    "days_ahead": max(1, (sunday - today).days + 1),
                },
            ),
        )
        catalog = parse_catalog(catalog_raw)
        if not catalog:
            raise PlannerError("El catálogo de ejercicios está vacío.")
        rows = items(history_data, "rows")
        events = [e for e in parse_events(calendar, self.tz) if monday <= e.day <= sunday]

        previous: Dict[str, Any] = await get_json_state(
            self.orchestrator.db_path, STATE_PREFIX + monday.isoformat(), {}
        )
        # La semana se rehace entera: su carpeta «Semana …» (sea de quien sea) y lo que creó
        # el planificador. El resto de rutinas ocupa sitio en Hevy
        label = week_label(monday)
        target_folders = [f for f in week_folders(folders) if label in str(f.get("title", ""))]
        folder_ids = [f.get("id") for f in target_folders]
        own_routines = {str(r) for r in previous.get("routines", {}).values()}
        all_routines = items(routines, "routines")
        replace = [
            r
            for r in all_routines
            if r.get("folder_id") in folder_ids or str(r.get("id")) in own_routines
        ]
        if previous.get("folder_id") is not None and previous["folder_id"] not in folder_ids:
            folder_ids.append(previous["folder_id"])
        other_week_routines = [r for r in week_routines(folders, routines) if r not in replace]

        ctx = PlanningContext(
            monday=monday,
            catalog=catalog,
            history=parse_history(rows),
            events=events,
            tz=self.tz,
            today=today,
            max_routines=self.settings.hevy_max_routines,
            other_routines=len(all_routines) - len(replace),
            event_margin_minutes=self.settings.gym_event_margin_minutes,
            match_keywords=[
                k.strip() for k in self.settings.gym_match_keywords.split(",") if k.strip()
            ],
            ignore_event_ids={str(e) for e in previous.get("events", {}).values()},
        )
        health = await week_summary(self.orchestrator.db_path, today, self.tz)
        used_titles = {str(r.get("exercise_title")) for r in rows}
        block = self.orchestrator.external_block
        blocks = {
            "profile": block("perfil", self._profile_text()),
            "notes": block("vault", self._notes_text(monday)),
            "history": block("hevy", history_text(rows)),
            "previous_plan": block(
                "hevy_rutinas",
                plan_summary(other_week_routines)
                if other_week_routines
                else "(las rutinas de esa semana ya se borraron: mira la última nota de planificación)",
            ),
            "calendar": block("calendario", calendar_text(events)),
            "health": block("salud", health or "(sin datos del reloj)"),
            "catalog": block("catalogo", catalog_text(catalog, used_titles)),
            "instructions": block("usuario", instructions.strip() or "(ninguna)"),
        }
        return _WeekData(
            ctx=ctx,
            blocks=blocks,
            previous=previous,
            replace_routines=replace,
            replace_folder_ids=folder_ids,
        )

    # ------------------------------------------------------------------------------------
    # Diseño con el modelo
    # ------------------------------------------------------------------------------------

    async def _design(
        self, prompt: str, ctx: PlanningContext
    ) -> Tuple[Optional[WeekPlan], List[str]]:
        messages = [Message.user(prompt)]
        errors: List[str] = []
        options = GenerateOptions(
            temperature=1.0, thinking_level="high", response_mime_type="application/json"
        )
        for attempt in range(1, MAX_ATTEMPTS + 1):
            response = await self.provider.generate(messages=messages, options=options)
            await self.orchestrator.track_usage(response, PLANNER_TASK, self.provider)
            used_model = response.provider_meta.get("model")
            if isinstance(used_model, str) and used_model and options.preferred_model is None:
                # Si el intento 1 conmutó a un modelo de respaldo, mantenerlo en el intento 2
                # aprovecha la caché implícita del prompt (~27k tokens) y evita repetir un 504.
                options = replace(options, preferred_model=used_model)
            raw = response.content or ""
            plan: Optional[WeekPlan] = None
            try:
                plan = parse_plan(_load_json(raw))
                errors = validate_plan(plan, ctx)
            except PlanError as err:
                errors = [str(err)]
            if plan is not None and not errors:
                return plan, []
            summary = "; ".join(" ".join(e.split())[:80] for e in errors[:3])
            logger.info(
                "Planificador: el plan tiene %d errores (intento %d): %s",
                len(errors),
                attempt,
                summary,
            )
            messages += [
                Message.assistant(raw),
                Message.user(
                    GYM_PLANNER_CORRECTION.format(errors="\n".join(f"- {e}" for e in errors))
                ),
            ]
        return None, errors

    # ------------------------------------------------------------------------------------
    # Creación
    # ------------------------------------------------------------------------------------

    async def _remove_previous(
        self, monday: date, data: _WeekData
    ) -> Tuple[List[str], Dict[str, Any]]:
        """Borra lo que el planificador creó para esa semana y su carpeta «Semana …» (ADR-022)."""
        problems: List[str] = []
        event_items = list(data.previous.get("events", {}).items())
        routine_items = list(enumerate(data.replace_routines))

        # Eventos y rutinas son independientes: se borran en paralelo antes de eliminar carpetas
        event_results, routine_results = await asyncio.gather(
            asyncio.gather(
                *(
                    self._try_json("gcal_delete_event", {"event_id": str(event_id)})
                    for _, event_id in event_items
                )
            ),
            asyncio.gather(
                *(
                    self._try_json("hevy_delete_routine", {"routine_id": str(routine["id"])})
                    for _, routine in routine_items
                )
            ),
        )

        remaining_events: Dict[str, str] = {}
        for (key, event_id), result in zip(event_items, event_results):
            if not _status_ok(result):
                remaining_events[
                    f"prev_{key}" if not str(key).startswith("prev_") else str(key)
                ] = str(event_id)

        remaining_routines: Dict[str, str] = {}
        failed_folder_ids: set[Any] = set()
        for (idx, routine), result in zip(routine_items, routine_results):
            rid = str(routine["id"])
            if not _status_ok(result):
                remaining_routines[f"prev_{idx}"] = rid
                if routine.get("folder_id") is not None:
                    failed_folder_ids.add(routine.get("folder_id"))

        remaining_folder_id: Optional[Any] = None
        deletable_folders: List[Any] = []
        for folder_id in data.replace_folder_ids:
            if folder_id is None:
                continue
            if folder_id in failed_folder_ids:
                remaining_folder_id = folder_id
            else:
                deletable_folders.append(folder_id)

        if deletable_folders:
            folder_results = await asyncio.gather(
                *(
                    self._try_json("hevy_delete_folder", {"folder_id": int(fid)})
                    for fid in deletable_folders
                )
            )
            for folder_id, result in zip(deletable_folders, folder_results):
                if not _status_ok(result):
                    remaining_folder_id = folder_id

        leftover: Dict[str, Any] = {
            "folder_id": remaining_folder_id,
            "routines": remaining_routines,
            "events": remaining_events,
        }
        has_leftover = bool(
            remaining_events or remaining_routines or remaining_folder_id is not None
        )
        await set_state(
            self.orchestrator.db_path,
            STATE_PREFIX + monday.isoformat(),
            json.dumps(leftover) if has_leftover else "",
        )
        if remaining_events:
            problems.append(
                f"No he podido borrar {len(remaining_events)} eventos del plan anterior."
            )
        if remaining_routines:
            problems.append(
                f"No he podido borrar {len(remaining_routines)} rutinas del plan anterior."
            )
        logger.info(
            "Planificador: plan anterior retirado (%d eventos, %d rutinas, %d carpetas; %d fallos).",
            len(data.previous.get("events", {})),
            len(data.replace_routines),
            len(data.replace_folder_ids),
            len(remaining_events) + len(remaining_routines),
        )
        return problems, leftover

    async def _apply(self, plan: WeekPlan, monday: date, data: _WeekData) -> Dict[str, Any]:
        problems, leftover = await self._remove_previous(monday, data)
        created: Dict[str, Any] = {
            "folder_id": None,
            "routines": dict(leftover["routines"]),
            "events": dict(leftover["events"]),
            "errors": problems,
        }
        state_key = STATE_PREFIX + monday.isoformat()

        async def save() -> None:
            # Tras cada paso: si algo falla a medias, «Rehacer» sabe qué borrar (y conserva fallos previos)
            state = {
                "folder_id": created["folder_id"] or leftover["folder_id"],
                "routines": created["routines"],
                "events": created["events"],
            }
            await set_state(self.orchestrator.db_path, state_key, json.dumps(state))

        folder = await self._try_json("hevy_create_folder", {"title": folder_title(plan, monday)})
        if _status_ok(folder):
            created["folder_id"] = (folder.get("data") or {}).get("id")
        if created["folder_id"] is None:
            created["errors"].append(
                "No he podido crear la carpeta de Hevy: las rutinas van sueltas."
            )
        await save()

        # Una vez creada la carpeta, las rutinas de Hevy y los eventos de Calendar son independientes
        async def _create_session(
            session: Any,
        ) -> Tuple[Any, Any]:
            arguments: Dict[str, Any] = {
                "title": routine_title(session),
                "exercises_json": json.dumps(routine_payload(session), ensure_ascii=False),
                "notes": session.notes,
            }
            if created["folder_id"] is not None:
                arguments["folder_id"] = created["folder_id"]
            start = datetime.combine(session.date, session.start, tzinfo=self.tz)
            end = datetime.combine(session.date, session.end, tzinfo=self.tz)
            routine_res, event_res = await asyncio.gather(
                self._try_json("hevy_create_routine", arguments),
                self._try_json(
                    "gcal_create_event",
                    {
                        "summary": f"🏋️ Gimnasio - {session.title}",
                        "start_time": start.isoformat(),
                        "end_time": end.isoformat(),
                        "description": f"Rutina de Hevy: {routine_title(session)}",
                        "location": self.settings.gym_event_location,
                        "color_id": GYM_COLOR_ID,
                    },
                ),
            )
            return routine_res, event_res

        if plan.sessions:
            session_results = await asyncio.gather(
                *(_create_session(session) for session in plan.sessions)
            )
            for index, (session, (routine, event)) in enumerate(
                zip(plan.sessions, session_results)
            ):
                key = str(index)
                routine_id = (
                    (routine.get("data") or {}).get("routineId") if _status_ok(routine) else None
                )
                if routine_id:
                    created["routines"][key] = str(routine_id)
                else:
                    created["errors"].append(
                        f"No he podido crear la rutina del {session_label(session)}."
                    )

                event_id = (event.get("event") or {}).get("id") if _status_ok(event) else None
                if event_id:
                    created["events"][key] = str(event_id)
                else:
                    created["errors"].append(
                        f"No he podido crear el evento del {session_label(session)}."
                    )
            await save()

        if self.vault_writer and self.settings.gym_plan_dir.strip():
            note = plan_note(
                plan,
                monday,
                data.ctx.catalog,
                created,
                self._now(),
                self.model_label,
                redone=bool(data.previous),
            )
            try:
                self.vault_writer.append_plan_note(monday, note)
            except (ValueError, OSError) as err:
                logger.warning("Planificador: no se pudo guardar la nota (%s).", type(err).__name__)
                created["errors"].append("No he podido guardar el plan en el vault.")
        return created

    # ------------------------------------------------------------------------------------
    # Entrada
    # ------------------------------------------------------------------------------------

    async def plan_week(
        self, monday: date, instructions: str = "", *, skip_sync: bool = False
    ) -> PlanResult:
        async with self._lock:
            try:
                data = await self._gather(monday, instructions, skip_sync=skip_sync)
            except Exception as err:
                logger.warning(
                    "Planificador: no se pudieron reunir los datos (%s).", type(err).__name__
                )
                return PlanResult(
                    False,
                    "⚠️ No he podido preparar la semana de gimnasio: Hevy, Calendar o el catálogo "
                    "de ejercicios no responden. No he creado nada.",
                    monday,
                )
            free = data.ctx.max_routines - data.ctx.other_routines
            if free <= 0:
                return PlanResult(
                    False,
                    f"⚠️ Hevy ya tiene {data.ctx.other_routines} rutinas de {data.ctx.max_routines}, "
                    "así que no cabe la semana. Borre alguna o espere a la revisión del viernes.",
                    monday,
                )
            prompt = GYM_PLANNER_PROMPT.format(
                week=week_label(monday),
                monday=monday.isoformat(),
                margin=data.ctx.event_margin_minutes,
                max_sessions=free,
                **data.blocks,
            )
            try:
                plan, errors = await self._design(prompt, data.ctx)
            except Exception as err:
                logger.warning("Planificador: el modelo falló (%s).", type(err).__name__)
                reason = describe_llm_error(err, self.tz) or "el modelo no ha respondido"
                return PlanResult(
                    False, f"⚠️ No he podido diseñar la semana: {escape_html(reason)}", monday
                )
            if plan is None:
                listed = "\n".join(f"• {escape_html(e)}" for e in errors[:8])
                return PlanResult(
                    False,
                    "⚠️ El plan de la semana no ha pasado las comprobaciones, así que no he "
                    f"creado nada:\n{listed}",
                    monday,
                )
            created = await self._apply(plan, monday, data)
            logger.info(
                "Planificador: semana %s planificada (%d sesiones, %d avisos).",
                monday.isoformat(),
                len(plan.sessions),
                len(created["errors"]),
            )
            return PlanResult(True, plan_message(plan, monday, data.ctx.catalog, created), monday)

    async def run_and_deliver(
        self,
        bot: Any,
        chat_id: int,
        monday: date,
        instructions: str = "",
        *,
        skip_sync: bool = False,
    ) -> PlanResult:
        """Planifica, envía el resultado con el botón «Rehacer» y lo guarda en la conversación."""
        result = await self.plan_week(monday, instructions, skip_sync=skip_sync)
        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "🔁 Rehacer", callback_data=f"{REDO_PREFIX}{monday.isoformat()}"
                    )
                ]
            ]
        )
        chunks = _chunks(result.text)
        for index, chunk in enumerate(chunks):
            try:
                await bot.send_message(
                    chat_id=chat_id,
                    text=chunk,
                    parse_mode=ParseMode.HTML,
                    reply_markup=keyboard if index == len(chunks) - 1 else None,
                )
            except Exception as err:
                logger.warning("Planificador: no se pudo enviar el plan (%s).", type(err).__name__)
        await self.orchestrator.record_proactive_message(
            str(chat_id), PLANNER_TASK, self.orchestrator.redact(strip_html_tags(result.text))
        )
        return result


def _chunks(text: str, limit: int = 3500) -> List[str]:
    """Trozos por líneas que caben en un mensaje de Telegram (el HTML va línea a línea)."""
    chunks: List[str] = []
    current = ""
    for line in text.split("\n"):
        if current and len(current) + len(line) + 1 > limit:
            chunks.append(current)
            current = line
        else:
            current = f"{current}\n{line}" if current else line
    return chunks + [current] if current else chunks
