"""Los trece vigilantes periódicos de Alfred y su lógica pura de estado a avisos (ADR-027).

Cada vigilante se compone de:
1. Funciones puras (`evaluate_*` / `build_*`) que transforman estado + lectura en `WatchOutcome`,
   probables directamente sin `ProactivityEngine`, `mock_app`, `bot_data` ni SQLite.
2. Un adaptador ligero `Watcher` que obtiene los datos de su fuente y declara su disparador,
   claves de estado y precondiciones para que el motor lo registre y ejecute de forma uniforme.
"""

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, FrozenSet, List, Literal, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

import httpx
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from alfred.finance import stocks200wma
from alfred.finance.ibkr_report import folio_provider_label
from alfred.gateway.formatting import escape_html
from alfred.proactivity import github_watch, sm1_close
from alfred.proactivity.briefing_data import parse_unread_emails, serialize_emails_for_llm
from alfred.proactivity.due_dates import (
    describe_due,
    parse_due_dates,
    pending_threshold,
    prune_state,
)
from alfred.proactivity.heartbeat import (
    HEARTBEAT_RECENT_KEY,
    HEARTBEAT_SEEN_IDS_KEY,
    MAX_ATTACHMENT_EMAILS,
    attachment_buttons,
    checklist_only_email,
    evaluate_heartbeat_custom,
    evaluate_heartbeat_email_only,
    filter_unseen_emails,
    load_seen_ids,
    parse_heartbeat_email_response,
    update_seen_ids,
)
from alfred.proactivity.prompts import (
    HEARTBEAT_EMAIL_JSON_PROMPT,
    HEARTBEAT_PROMPT,
    IMPORTANT_EMAILS,
)
from alfred.proactivity.sm1_odds import HTTP_TIMEOUT_SECONDS as SM1_ODDS_TIMEOUT
from alfred.proactivity.sm1_odds import TICK_MINUTES as SM1_ODDS_TICK_MINUTES
from alfred.proactivity.sm1_odds import Sm1Alert, check_sm1_odds, mark_sent
from alfred.proactivity.sm1_odds import is_enabled as sm1_odds_enabled
from alfred.proactivity.sm1_odds import needs_network as sm1_odds_needs_network
from alfred.proactivity.sm1_pass import format_failure as format_sm1_pass_failure
from alfred.proactivity.sm1_pass import format_pass as format_sm1_pass
from alfred.proactivity.sm1_pass import is_enabled as sm1_pass_enabled
from alfred.proactivity.sm1_pass import report_signature as sm1_pass_signature
from alfred.proactivity.sm1_pass import run_pass as run_sm1_pass
from alfred.proactivity.termo_showers import (
    first_matching_event,
    handled_today,
    off_night_warning,
    parse_keywords,
    showers_to_skip,
)
from alfred.proactivity.watch import (
    WatchAlert,
    WatchContext,
    Watcher,
    WatchOutcome,
    dump_json,
    load_int,
    load_json_dict,
    load_json_list,
    tool_result_text,
)
from alfred.system import deadman, pc_watch

logger = logging.getLogger("alfred.proactivity.watchers")

# ----------------------------------------------------------------------
# Constantes de herramientas, claves de kv_state y ventanas
# ----------------------------------------------------------------------

DEFAULT_HEARTBEAT_CHECKLIST = (
    "- Correos sin leer importantes que requieran respuesta o acción hoy (gmail_list_unread)."
)
HEARTBEAT_SOURCES: List[Tuple[str, Dict[str, Any]]] = [
    ("gmail_list_unread", {"max_results": 10}),
]
# Solo para checklists personalizadas (no de correo): el caso de correo usa JSON estricto sin tools
HEARTBEAT_TOOLS: FrozenSet[str] = frozenset(
    {"gmail_read_thread", "vault_search", "vault_read_note"}
)

TERMO_STATUS_TOOL = "termo_estado"
TERMO_FIRST_RUN_MAX_AGE = timedelta(hours=24)
TERMO_LAST_ALERT_KEY = "termo_last_alert_id"
TERMO_DOWN_SINCE_KEY = "termo_down_since"
TERMO_OFF_WARNED_STATE = "termo_off_warned_date"

TERMO_SHOWERS_HOURS = "7,11"
TERMO_SHOWERS_MINUTE = 45
TERMO_PLAN_TOOL = "termo_plan"
TERMO_SHOWER_TOOL = "termo_ducha"
TERMO_SKIP_STATE = "termo_skipped_showers"

TRADEANDO_STATUS_TOOL = "tradeando_status"
TRADEANDO_DOWN_SINCE_KEY = "tradeando_down_since"
TRADEANDO_PENDING_KEY = "tradeando_pending"

DUE_DATES_STATE_KEY = "due_dates_notified"
PC_WATCH_STATE_KEY = "pc_watch_state"

SM1_ODDS_STATE_KEY = "sm1_odds_watch"
SM1_ODDS_DEADLINE_SECONDS = 120

FOLIO_SERVER = "folio"
# Estados de `ledger_consents` que piden renovar el consentimiento (ADR-028)
FOLIO_REAUTH_STATUSES = frozenset({"needs_reauth", "expired"})
FOLIO_CONSENTS_TOOL = "ledger_consents"
FOLIO_CONSENTS_STATE_KEY = "folio_consent_reminders"
FOLIO_CONSENTS_HOUR = 9
FOLIO_CONSENTS_MINUTE = 30
# Folio sincroniza a diario y reintenta solo: a los dos días ya no es un fallo puntual
FOLIO_STALE_AFTER = timedelta(days=2)
FOLIO_CALENDAR_TOOLS: FrozenSet[str] = frozenset(
    {"gcal_list_events", "gcal_create_event", "gcal_update_event"}
)
FOLIO_MARKER_PREFIX = "folio-consent"
# Identificador de proveedor admitido: evita inyectar saltos de línea o «:» en el marcador
FOLIO_PROVIDER_PATTERN = re.compile(r"[a-z0-9_-]{1,32}")

ING_MONTHLY_STATE_KEY = "folio_ing_monthly_reminders"
ING_MONTHLY_MARKER_PREFIX = "folio-ing-monthly:"
ING_MONTHLY_EVENT_SUMMARY = "🏦 Cargar extractos mensuales de ING (Folio)"
ING_MONTHLY_EVENT_MINUTES = 30
# Meses de eventos que se recuerdan en kv_state: el resto se poda para que no crezca
ING_MONTHLY_KEEP_MONTHS = 12
ING_CALENDAR_TOOLS: FrozenSet[str] = frozenset({"gcal_list_events", "gcal_create_event"})
# Cuentas de ING que no ofrece PSD2: (nombre, tipo de cuenta en Folio)
ING_MANUAL_ACCOUNTS: Tuple[Tuple[str, str], ...] = (
    ("Cuenta Naranja", "savings"),
    ("Plan de Pensiones", "pension"),
    ("Préstamo Personal", "loan"),
)


# ----------------------------------------------------------------------
# 1. Vigilante del termo (wiz-termo-pvpc)
# ----------------------------------------------------------------------


def evaluate_termo_down(state: Mapping[str, str], now: datetime) -> WatchOutcome:
    """Decide si avisar de que el demonio del termo no responde (una sola vez por caída)."""
    if state.get(TERMO_DOWN_SINCE_KEY):
        return WatchOutcome()
    text = (
        "🚿 <b>Termo</b>\n⚠️ El servicio que controla el termo no responde. El enchufe "
        "se queda como estaba hasta que vuelva."
    )
    return WatchOutcome(
        alerts=(WatchAlert(text=text, state_updates={TERMO_DOWN_SINCE_KEY: now.isoformat()}),)
    )


def evaluate_termo_status(
    state: Mapping[str, str],
    status: Mapping[str, Any],
    now: datetime,
    tz: ZoneInfo,
) -> WatchOutcome:
    """Evalúa la respuesta de `termo_estado`: recuperación, aviso de modo OFF y alertas nuevas."""
    base: Dict[str, str] = {}
    alerts: List[WatchAlert] = []

    if state.get(TERMO_DOWN_SINCE_KEY):
        base[TERMO_DOWN_SINCE_KEY] = ""

    off_warned = state.get(TERMO_OFF_WARNED_STATE, "")
    if status.get("modo") != "off":
        if off_warned:
            base[TERMO_OFF_WARNED_STATE] = ""
    else:
        warning = off_night_warning(dict(status), now, tz)
        today = now.astimezone(tz).date().isoformat()
        if warning and off_warned != today:
            alerts.append(
                WatchAlert(
                    text=f"🚿 <b>Termo</b>\n{escape_html(warning)}",
                    state_updates={TERMO_OFF_WARNED_STATE: today},
                )
            )

    last_id = load_int(state.get(TERMO_LAST_ALERT_KEY))
    latest = load_int(str(status.get("ultima_alerta_id") or 0))
    raw_alerts = [
        a
        for a in (status.get("alertas") or [])
        if isinstance(a, Mapping) and load_int(str(a.get("id", 0))) > last_id
    ]
    if not last_id:
        oldest = now - TERMO_FIRST_RUN_MAX_AGE
        raw_alerts = [a for a in raw_alerts if datetime.fromisoformat(str(a["ts"])) >= oldest]

    if not raw_alerts:
        # Si el demonio estrenó base de datos o filtramos alertas viejas en la primera pasada
        if latest != last_id:
            base[TERMO_LAST_ALERT_KEY] = str(latest)
    else:
        # El demonio marca con `resuelta` las incidencias ya cerradas (p. ej. tras horario de
        # silencio). Las puntuales llevan None y un demonio antiguo no lo trae: no se marcan
        lines = []
        for item in raw_alerts:
            moment = datetime.fromisoformat(str(item["ts"])).astimezone(tz)
            line = f"• {moment:%d/%m %H:%M} — {escape_html(str(item.get('mensaje', '')))}"
            if item.get("resuelta") is True:
                line += " ✅ Ya resuelto."
            lines.append(line)
        alerts.append(
            WatchAlert(
                text="🚿 <b>Termo</b>\n" + "\n".join(lines),
                state_updates={TERMO_LAST_ALERT_KEY: str(latest)},
            )
        )

    return WatchOutcome(state_updates=base, alerts=tuple(alerts))


async def _check_termo_watch(
    ctx: WatchContext, state: Mapping[str, str], now: datetime
) -> WatchOutcome:
    last_id = load_int(state.get(TERMO_LAST_ALERT_KEY))
    try:
        status = await ctx.mcp_manager.call_json(TERMO_STATUS_TOOL, {"desde_alerta": last_id})
    except Exception as err:
        logger.warning("Vigilante del termo: el demonio no responde (%s).", type(err).__name__)
        return evaluate_termo_down(state, now)

    if state.get(TERMO_DOWN_SINCE_KEY):
        logger.info("Vigilante del termo: el demonio vuelve a responder.")
    return evaluate_termo_status(state, status, now, ctx.tz)


# ----------------------------------------------------------------------
# 2. Duchas del termo tras un entreno (ADR-020)
# ----------------------------------------------------------------------


async def _check_termo_showers(
    ctx: WatchContext, state: Mapping[str, str], now: datetime
) -> WatchOutcome:
    keywords = parse_keywords(ctx.settings.termo_skip_shower_keywords)
    today = now.date()
    if not keywords or handled_today(state.get(TERMO_SKIP_STATE), today):
        return WatchOutcome()

    skipped: List[str] = []
    event = keyword = ""
    try:
        events = await ctx.mcp_manager.call_tool(
            "gcal_list_events", {"days_ahead": 0, "days_behind": 0}
        )
        found = first_matching_event(events, today, ctx.tz, keywords)
        if not found:
            return WatchOutcome()
        event, keyword = f"{found[0]:%H:%M}", found[1]
        plan = await ctx.mcp_manager.call_tool(TERMO_PLAN_TOOL, {"fecha": today.isoformat()})
        hours = [h for h in showers_to_skip(plan, today) if h > f"{now:%H:%M}"]
        for hour in hours:
            result = await ctx.mcp_manager.call_json(
                TERMO_SHOWER_TOOL,
                {"fecha": today.isoformat(), "hora": hour, "omitir": True},
            )
            if not result.get("omitida"):
                raise ValueError("el termo no confirmó la ducha omitida")
            skipped.append(hour)
    except Exception as err:
        # Solo el tipo: los mensajes pueden llevar títulos del calendario u horas de la casa
        logger.warning("Duchas del termo: no se ha podido revisar (%s).", type(err).__name__)

    if not skipped:
        return WatchOutcome()

    # También tras un fallo a medias: las ya omitidas salen en el briefing y no se repiten
    payload = {
        "date": today.isoformat(),
        "showers": skipped,
        "event": event,
        "keyword": keyword,
    }
    logger.info("Duchas del termo: %d omitida(s) por un evento del calendario.", len(skipped))
    return WatchOutcome(state_updates={TERMO_SKIP_STATE: json.dumps(payload)})


# ----------------------------------------------------------------------
# 3. Vigilante del bot de Tradeando (tradeando-bot)
# ----------------------------------------------------------------------


def evaluate_tradeando_health(
    state: Mapping[str, str], health: Mapping[str, Any], now: datetime
) -> WatchOutcome:
    """Evalúa `health` de `tradeando_status`: dos fallos seguidos para avisar, y aviso al volver."""
    base: Dict[str, str] = {}
    down_since = state.get(TRADEANDO_DOWN_SINCE_KEY, "")
    pending = state.get(TRADEANDO_PENDING_KEY, "")

    if down_since:
        try:
            same_day = datetime.fromisoformat(down_since).date() == now.date()
        except ValueError:
            same_day = False
        if not same_day:
            down_since = ""
            base[TRADEANDO_DOWN_SINCE_KEY] = ""

    if not health.get("alert"):
        if pending:
            base[TRADEANDO_PENDING_KEY] = ""
        if down_since and health.get("ok"):
            text = "📈 <b>Bot de Tradeando</b>\n✅ Vuelve a funcionar."
            return WatchOutcome(
                state_updates=base,
                alerts=(WatchAlert(text=text, state_updates={TRADEANDO_DOWN_SINCE_KEY: ""}),),
            )
        return WatchOutcome(state_updates=base)

    if down_since:
        return WatchOutcome(state_updates=base)
    if not pending:
        base[TRADEANDO_PENDING_KEY] = now.isoformat()
        return WatchOutcome(state_updates=base)

    problem = str(health.get("problem") or "No responde")
    text = (
        f"📈 <b>Bot de Tradeando</b>\n⚠️ {escape_html(problem)}.\n"
        "<i>Mientras siga así no te llegarán sus alertas.</i>"
    )
    return WatchOutcome(
        state_updates=base,
        alerts=(
            WatchAlert(
                text=text,
                state_updates={
                    TRADEANDO_DOWN_SINCE_KEY: now.isoformat(),
                    TRADEANDO_PENDING_KEY: "",
                },
            ),
        ),
    )


async def _check_tradeando_watch(
    ctx: WatchContext, state: Mapping[str, str], now: datetime
) -> WatchOutcome:
    try:
        report = await ctx.mcp_manager.call_json(TRADEANDO_STATUS_TOOL)
        health = report["health"]
        if not isinstance(health, Mapping):
            raise ValueError("campo health no válido")
    except Exception as err:
        logger.warning(
            "Vigilante de Tradeando: no se pudo consultar el bot (%s).", type(err).__name__
        )
        return WatchOutcome()

    outcome = evaluate_tradeando_health(state, health, now)
    if outcome.alerts:
        if health.get("alert"):
            logger.warning("Vigilante de Tradeando: incidencia confirmada en dos revisiones.")
        else:
            logger.info("Vigilante de Tradeando: el bot vuelve a funcionar.")
    return outcome


# ----------------------------------------------------------------------
# 4. Vencimientos (VENCIMIENTOS.md)
# ----------------------------------------------------------------------


def _due_state_commit(
    item_key: str, threshold: int
) -> Callable[[Mapping[str, str]], Mapping[str, str]]:
    def _apply(current_state: Mapping[str, str]) -> Mapping[str, str]:
        data = load_json_dict(current_state.get(DUE_DATES_STATE_KEY))
        data[item_key] = threshold
        return {DUE_DATES_STATE_KEY: dump_json(data)}

    return _apply


def evaluate_due_dates(note_text: str, state: Mapping[str, str], today: date) -> WatchOutcome:
    """Calcula avisos con botón «Hecho» y poda entradas antiguas de `due_dates_notified`."""
    raw_stored = state.get(DUE_DATES_STATE_KEY, "")
    raw_dict = load_json_dict(raw_stored)
    notified: Dict[str, int] = {
        str(k): v for k, v in raw_dict.items() if isinstance(v, int) and not isinstance(v, bool)
    }
    items, invalid = parse_due_dates(note_text, today)
    if invalid:
        logger.warning("Vencimientos: %d líneas de la nota no se entienden.", invalid)
    pruned = prune_state(notified, today)

    base: Dict[str, str] = {}
    if pruned != raw_dict or (raw_stored and not raw_dict and raw_stored != "{}"):
        base[DUE_DATES_STATE_KEY] = dump_json(pruned)

    alerts: List[WatchAlert] = []
    seen_keys: set[str] = set()
    for item in items:
        if item.key in seen_keys:
            continue
        threshold = pending_threshold(item, today, pruned)
        if threshold is None:
            continue
        seen_keys.add(item.key)
        text = f"📅 <b>{escape_html(item.title)}</b>\n{describe_due(item, today)}"
        alerts.append(
            WatchAlert(
                text=text,
                buttons=((("✅ Hecho", f"due_done:{item.token}"),),),
                redact_record=True,
                on_sent=_due_state_commit(item.key, threshold),
            )
        )

    return WatchOutcome(state_updates=base, alerts=tuple(alerts))


async def _check_due_dates(
    ctx: WatchContext, state: Mapping[str, str], now: datetime
) -> WatchOutcome:
    if not ctx.long_term_memory:
        return WatchOutcome()
    return evaluate_due_dates(ctx.long_term_memory.read_due_dates(), state, now.date())


# ----------------------------------------------------------------------
# 5. Vigilante del PC (config/pc_watch.yaml)
# ----------------------------------------------------------------------


def evaluate_pc_watch(
    state: Mapping[str, str],
    current: Mapping[str, pc_watch.Problem],
    unknown: Sequence[str] = (),
) -> WatchOutcome:
    """Aplica `pc_watch.advance_state` y formatea el aviso HTML de incidencias y resoluciones."""
    previous = load_json_dict(state.get(PC_WATCH_STATE_KEY))
    new_state, alerts, resolved = pc_watch.advance_state(previous, current, unknown)
    new_value = dump_json(new_state, sort_keys=True)
    if not alerts and not resolved:
        return WatchOutcome(state_updates={PC_WATCH_STATE_KEY: new_value})

    logger.info(
        "Vigilante del PC: %d incidencias nuevas y %d resueltas.", len(alerts), len(resolved)
    )
    lines = ["🖥️ <b>PC</b>"]
    lines += [f"⚠️ {escape_html(problem.text)}" for problem in alerts]
    lines += [f"✅ Resuelto: {escape_html(title)}" for title in resolved]
    return WatchOutcome(
        alerts=(WatchAlert(text="\n".join(lines), state_updates={PC_WATCH_STATE_KEY: new_value}),),
    )


async def _check_pc_watch(
    ctx: WatchContext, state: Mapping[str, str], now: datetime
) -> WatchOutcome:
    del ctx
    config = pc_watch.load_pc_watch_config()
    if not config:
        return WatchOutcome()
    try:
        current, unknown = await pc_watch.collect_problems(config, now)
    except Exception as err:
        logger.warning("Vigilante del PC: no se pudo revisar (%s).", type(err).__name__)
        return WatchOutcome()
    return evaluate_pc_watch(state, current, unknown)


# ----------------------------------------------------------------------
# 6. Cuotas de la SM1 (ADR-021)
# ----------------------------------------------------------------------


def _sm1_http_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=SM1_ODDS_TIMEOUT)


def _sm1_state_commit(
    alert: Sm1Alert, now: datetime
) -> Callable[[Mapping[str, str]], Mapping[str, str]]:
    def _apply(current_state: Mapping[str, str]) -> Mapping[str, str]:
        data = load_json_dict(current_state.get(SM1_ODDS_STATE_KEY))
        mark_sent(data, alert, now)
        return {SM1_ODDS_STATE_KEY: dump_json(data, sort_keys=True)}

    return _apply


def build_sm1_outcome(
    working_state: Mapping[str, Any],
    alerts: Sequence[Sm1Alert],
    now: datetime,
    extra: Sequence[WatchAlert] = (),
) -> WatchOutcome:
    """Convierte el estado actualizado y los `Sm1Alert` en un `WatchOutcome` aviso a aviso.

    `extra` (el pase del sábado) va detrás de los avisos de cuotas.
    """
    watch_alerts = tuple(
        WatchAlert(text=alert.text, on_sent=_sm1_state_commit(alert, now)) for alert in alerts
    )
    return WatchOutcome(
        state_updates={SM1_ODDS_STATE_KEY: dump_json(dict(working_state), sort_keys=True)},
        alerts=watch_alerts + tuple(extra),
    )


def _sm1_pass_commit(signature: str) -> Callable[[Mapping[str, str]], Mapping[str, str]]:
    def _apply(current_state: Mapping[str, str]) -> Mapping[str, str]:
        data = load_json_dict(current_state.get(SM1_ODDS_STATE_KEY))
        data["pass_sent"] = signature
        return {SM1_ODDS_STATE_KEY: dump_json(data, sort_keys=True)}

    return _apply


async def sm1_pass_alerts(
    working_state: Mapping[str, Any], alerts: Sequence[Sm1Alert], ctx: WatchContext
) -> List[WatchAlert]:
    """Pase del sábado (ADR-032) si esta revisión guardó una instantánea de cuotas.

    Solo se envía si las apuestas cambian respecto al último pase entregado de la jornada.
    """
    if not sm1_pass_enabled(ctx.settings) or not any(alert.snapshot for alert in alerts):
        return []
    try:
        result = await run_sm1_pass(ctx.settings)
    except Exception as err:
        logger.warning("Pase del sábado: fallo inesperado (%s).", type(err).__name__)
        return [WatchAlert(text=format_sm1_pass_failure("fallo inesperado al ejecutar el bot"))]
    if result.report is None:
        return [WatchAlert(text=format_sm1_pass_failure(result.error))]
    signature = sm1_pass_signature(result.report)
    if working_state.get("pass_sent") == signature:
        logger.info("Pase del sábado: las apuestas no cambian; no se repite el aviso.")
        return []
    return [
        WatchAlert(text=format_sm1_pass(result.report, ctx.tz), on_sent=_sm1_pass_commit(signature))
    ]


async def _check_sm1_odds(
    ctx: WatchContext, state: Mapping[str, str], now: datetime
) -> WatchOutcome:
    working = load_json_dict(state.get(SM1_ODDS_STATE_KEY))
    # Casi siempre no toca nada (fuera de la ventana o con el calendario reciente)
    if not sm1_odds_needs_network(working, now, ctx.settings):
        return WatchOutcome()
    try:
        async with _sm1_http_client() as client:
            # Un servidor que responde gota a gota no debe dejar el job colgado
            alerts = await asyncio.wait_for(
                check_sm1_odds(working, now, ctx.settings, client), SM1_ODDS_DEADLINE_SECONDS
            )
    except Exception as err:
        # Solo el tipo: un error de httpx lleva la URL, con la clave de OddsPapi
        logger.warning("Cuotas de la SM1: no se pudo revisar (%s).", type(err).__name__)
        alerts = []
    # Fuera del plazo de OddsPapi: el bot tiene su propio límite (PASS_TIMEOUT_SECONDS)
    extra = await sm1_pass_alerts(working, alerts, ctx)
    return build_sm1_outcome(working, alerts, now, extra)


# ----------------------------------------------------------------------
# 7. Heartbeat (deduplicación determinista por ID, ADR-024)
# ----------------------------------------------------------------------


GMAIL_ATTACHMENTS_TOOL = "gmail_list_attachments"


async def _heartbeat_attachment_buttons(
    ctx: WatchContext, picked: Sequence[Any]
) -> Tuple[Tuple[Tuple[str, str], ...], ...]:
    """Botones «🗂️ Archivar» de los adjuntos de los correos avisados (ADR-041).

    Solo si `gmail_list_attachments` está disponible; ante cualquier fallo, el aviso sale sin
    botones. El código llama a la herramienta: el LLM no la ve (LLM_HIDDEN_TOOLS).
    """
    mcp = ctx.mcp_manager
    if not mcp or not mcp.has_tool(GMAIL_ATTACHMENTS_TOOL):
        return ()
    listings: List[Tuple[str, Optional[Mapping[str, Any]]]] = []
    try:
        for email in list(picked)[:MAX_ATTACHMENT_EMAILS]:
            message_id = str(getattr(email, "id", "") or "")
            if not message_id:
                continue
            listing = await mcp.call_json(GMAIL_ATTACHMENTS_TOOL, {"message_id": message_id})
            listings.append((message_id, listing))
    except Exception as err:
        logger.info("Heartbeat: sin botones de adjuntos (%s).", type(err).__name__)
        return ()
    return attachment_buttons(listings)


async def _check_heartbeat(
    ctx: WatchContext, state: Mapping[str, str], now: datetime
) -> WatchOutcome:
    orchestrator = ctx.orchestrator
    if not orchestrator:
        return WatchOutcome()
    if not (ctx.settings.heartbeat_start_hour <= now.hour < ctx.settings.heartbeat_end_hour):
        return WatchOutcome()

    checklist = (
        ctx.long_term_memory.read_heartbeat() if ctx.long_term_memory else ""
    ).strip() or DEFAULT_HEARTBEAT_CHECKLIST
    recent = [str(item) for item in load_json_list(state.get(HEARTBEAT_RECENT_KEY))]
    seen_ids = load_seen_ids(state.get(HEARTBEAT_SEEN_IDS_KEY))

    try:
        results = await orchestrator.collect_tool_results(HEARTBEAT_SOURCES)
        gmail_raw = tool_result_text(results, "gmail_list_unread")
        emails = parse_unread_emails(gmail_raw)
        unseen = filter_unseen_emails(emails, seen_ids) if emails is not None else None

        if checklist_only_email(checklist):
            if emails is None:
                logger.warning(
                    "Heartbeat: Gmail no devolvió una lista válida de correos; se omite el latido."
                )
                return WatchOutcome()
            if not emails:
                logger.info("Heartbeat: no hay correos sin leer, no se consulta al LLM.")
                return WatchOutcome()
            if not unseen:
                logger.info(
                    "Heartbeat: %d correo(s) sin leer ya evaluado(s), no se consulta al LLM.",
                    len(emails),
                )
                refreshed = update_seen_ids(seen_ids, [e.uid for e in emails])
                if refreshed != seen_ids:
                    return WatchOutcome(
                        state_updates={HEARTBEAT_SEEN_IDS_KEY: dump_json(refreshed)}
                    )
                return WatchOutcome()

            prompt = HEARTBEAT_EMAIL_JSON_PROMPT.format(
                now=f"{now:%d/%m/%Y %H:%M}",
                data=orchestrator.external_block(
                    "gmail_list_unread", serialize_emails_for_llm(unseen)
                ),
                important_emails=IMPORTANT_EMAILS,
            )
            raw_json = await orchestrator.run_background_task(
                prompt,
                tone=ctx.tone,
                deliver_session_id=None,
                title="Heartbeat",
                light=True,
                include_tools=frozenset(),
                response_mime_type="application/json",
            )
            picked = parse_heartbeat_email_response(raw_json, unseen or [])
            buttons = (
                await _heartbeat_attachment_buttons(ctx, [email for email, _ in picked])
                if picked
                else ()
            )
            outcome, valid = evaluate_heartbeat_email_only(
                seen_ids, recent, emails, raw_json, now, buttons=buttons
            )
            if not valid:
                logger.warning(
                    "Heartbeat: respuesta JSON no válida; se reevaluarán los correos en el siguiente latido."
                )
            return outcome

        # Checklist personalizada con puntos distintos al correo: se filtra lo ya visto
        if unseen is not None:
            email_block = orchestrator.external_block(
                "gmail_list_unread",
                serialize_emails_for_llm(unseen) if unseen else "(sin correos sin leer nuevos)",
            )
        else:
            email_block = gmail_raw or "(sin datos)"
        prompt = HEARTBEAT_PROMPT.format(
            now=f"{now:%d/%m/%Y %H:%M}",
            data=email_block,
            checklist=checklist,
            recent="\n".join(f"- {r}" for r in recent) or "(ninguno)",
            important_emails=IMPORTANT_EMAILS,
        )
        text = await orchestrator.run_background_task(
            prompt,
            tone=ctx.tone,
            deliver_session_id=None,
            title="Heartbeat",
            light=True,
            include_tools=HEARTBEAT_TOOLS,
        )
        return evaluate_heartbeat_custom(seen_ids, recent, emails, text, now)
    except Exception as err:
        logger.warning("Error silencioso en heartbeat (%s).", type(err).__name__)
        if ctx.notify_billing_error is not None:
            await ctx.notify_billing_error(err)
        return WatchOutcome()


# ----------------------------------------------------------------------
# 8. Consentimientos bancarios de Folio (ADR-028)
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class FolioCalendarAction:
    """Evento de día completo que el adaptador debe crear, adoptar o mover en Google Calendar.

    - `ensure`: busca el marcador en el calendario y adopta el evento; si no está, lo crea.
    - `update`: mueve el evento ya conocido (`event_id`) a la nueva fecha de renovación.
    """

    kind: Literal["ensure", "update"]
    provider: str
    valid_until: str
    event_date: str
    title: str
    marker: str
    description: str
    event_id: str = ""


@dataclass(frozen=True)
class FolioConsentPlan:
    """Decisión pura del vigilante: estado base, acciones de calendario y avisos de Telegram."""

    state: Dict[str, Dict[str, Any]]
    actions: Tuple[FolioCalendarAction, ...] = ()
    alerts: Tuple[WatchAlert, ...] = ()


def folio_consent_marker(provider: str, valid_until: str) -> str:
    """Marcador idempotente que se guarda en la descripción del evento de renovación."""
    return f"{FOLIO_MARKER_PREFIX}:{provider}:{valid_until}"


def _parse_last_synced(raw: Any) -> Optional[datetime]:
    """Instante de `lastSyncedAt`; None si falta, no vale o no lleva zona horaria."""
    if not raw or not isinstance(raw, str):
        return None
    try:
        moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


def _stale_sync_alert(
    provider: str, label: str, raw_synced: Any, entry: Mapping[str, Any], now: datetime
) -> Optional[WatchAlert]:
    """Aviso de proveedor `active` que lleva `FOLIO_STALE_AFTER` sin sincronizar (uno por parón)."""
    synced = _parse_last_synced(raw_synced)
    if synced is None or now - synced < FOLIO_STALE_AFTER:
        return None
    if entry.get("stale_notified_for") == raw_synced:
        return None
    text = (
        f"🔄 <b>Folio</b>\n⚠️ {escape_html(label)} no sincroniza desde el "
        f"{synced.astimezone(now.tzinfo):%d/%m/%Y}, aunque su acceso sigue activo. Folio lo "
        "reintenta solo cada día; hasta entonces, sus cifras son las de esa fecha."
    )
    return WatchAlert(
        text=text, on_sent=_reminders_commit(provider, {"stale_notified_for": raw_synced})
    )


def _parse_valid_until(raw: Any, tz: Optional[ZoneInfo]) -> Optional[date]:
    """Fecha local de caducidad desde `validUntil` (ISO con o sin hora); None si falta o no vale."""
    if not raw or not isinstance(raw, str):
        return None
    try:
        moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if moment.tzinfo is not None and tz is not None:
            # 9999-12-31T23:30Z en Europe/Madrid cae en el año 10000: irrepresentable
            moment = moment.astimezone(tz)
    except (ValueError, OverflowError):
        return None
    return moment.date()


def _reminders_commit(
    provider: str, updates: Mapping[str, Any]
) -> Callable[[Mapping[str, str]], Mapping[str, str]]:
    def _apply(current_state: Mapping[str, str]) -> Mapping[str, str]:
        data = load_json_dict(current_state.get(FOLIO_CONSENTS_STATE_KEY))
        entry = data.get(provider)
        entry = dict(entry) if isinstance(entry, Mapping) else {}
        entry.update(updates)
        data[provider] = entry
        return {FOLIO_CONSENTS_STATE_KEY: dump_json(data, sort_keys=True)}

    return _apply


def _reauth_hint(provider: str) -> str:
    if provider == "trade_republic":
        return "Vuelve a iniciar sesión con <code>tools/tr-fetch.py login</code> en Folio."
    if provider == "ibkr":
        return (
            "Genera un token nuevo del Flex Web Service en IBKR, ponlo en "
            "<code>Folio__Ibkr__Token</code> y reinicia Folio: lo prueba al arrancar."
        )
    return (
        "Pide la URL del banco a Folio (<code>POST /api/v1/sync/banks/auth-url</code>) y ábrela en "
        "el navegador del portátil antes de 30 minutos. Si Folio tiene configurada la redirección, "
        "se completa solo; si no, envíale el código a mano (<code>exchange-code</code>)."
    )


def evaluate_folio_consents(
    consents: Sequence[Mapping[str, Any]],
    state: Mapping[str, Any],
    now: datetime,
    lead_days: int,
    tz: Optional[ZoneInfo] = None,
) -> FolioConsentPlan:
    """Decide eventos de renovación y avisos a partir de `ledger_consents` (sin E/S).

    - `active` que lleva dos días o más sin sincronizar (`lastSyncedAt`): un aviso por parón. Sin
      `lastSyncedAt` (nunca sincronizó) no hay referencia y no se avisa.
    - `active` sin `validUntil` (IBKR): sin evento ni aviso de caducidad.
    - `active` con `validUntil`: evento de día completo en `max(hoy, caducidad - lead_days)` y un
      aviso por Telegram cuando quedan `lead_days` días o menos (una vez por caducidad).
    - `needs_reauth` o `expired`: solo aviso por Telegram, una vez hasta que vuelva a `active`.
      Nunca se crea, mueve ni borra un evento por ello.
    - Estado vacío o desconocido: se ignora, sin aviso ni cambio de estado.
    """
    reminders: Dict[str, Dict[str, Any]] = {
        str(k): dict(v) for k, v in state.items() if isinstance(v, Mapping)
    }
    actions: List[FolioCalendarAction] = []
    alerts: List[WatchAlert] = []
    today = now.date()

    for item in consents:
        provider = str(item.get("provider") or "").strip()
        if not FOLIO_PROVIDER_PATTERN.fullmatch(provider):
            continue
        status = str(item.get("status") or "").strip().lower()
        label = folio_provider_label(provider)
        entry = reminders.get(provider, {})

        if status in FOLIO_REAUTH_STATUSES:
            if entry.get("reauth_notified"):
                continue
            what = "ha caducado" if status == "expired" else "necesita reautorización"
            text = (
                f"🔐 <b>Folio</b>\n⚠️ El consentimiento de {escape_html(label)} {what}: "
                f"Folio no puede sincronizarlo hasta renovarlo.\n{_reauth_hint(provider)}"
            )
            reauth_buttons = (
                (((f"🔐 Renovar {label}", f"fin_reauth:{provider}"),),)
                if provider in {"ing", "kutxabank", "n26"}
                else ()
            )
            alerts.append(
                WatchAlert(
                    text=text,
                    buttons=reauth_buttons,
                    on_sent=_reminders_commit(provider, {"reauth_notified": True}),
                )
            )
            continue
        if status != "active":
            continue

        if entry.get("reauth_notified"):
            entry = {**entry, "reauth_notified": False}
            reminders[provider] = entry

        stale = _stale_sync_alert(provider, label, item.get("lastSyncedAt"), entry, now)
        if stale is not None:
            alerts.append(stale)

        valid_until = _parse_valid_until(item.get("validUntil", item.get("valid_until")), tz)
        if valid_until is None:
            continue

        valid_iso = valid_until.isoformat()
        try:
            event_date = max(today, valid_until - timedelta(days=lead_days))
            # El evento de día completo termina al día siguiente: también debe ser representable
            _ = event_date + timedelta(days=1)
        except OverflowError:
            continue
        marker = folio_consent_marker(provider, valid_iso)
        known_id = str(entry.get("event_id") or "")
        if not (known_id and entry.get("valid_until") == valid_iso):
            actions.append(
                FolioCalendarAction(
                    kind="update" if known_id else "ensure",
                    provider=provider,
                    valid_until=valid_iso,
                    event_date=event_date.isoformat(),
                    title=f"🔐 Renovar consentimiento {label} (Folio)",
                    marker=marker,
                    description=(
                        f"El consentimiento de {label} en Folio caduca el "
                        f"{valid_until:%d/%m/%Y}. Recordatorio automático de Alfred.\n{marker}"
                    ),
                    event_id=known_id,
                )
            )

        days_remaining = (valid_until - today).days
        if days_remaining <= lead_days and entry.get("soon_notified_for") != valid_iso:
            if days_remaining > 0:
                when = f"caduca el {valid_until:%d/%m/%Y} (quedan {days_remaining} días)"
            else:
                when = f"caduca el {valid_until:%d/%m/%Y}"
            text = (
                f"🔐 <b>Folio</b>\nEl consentimiento de {escape_html(label)} {when}. "
                f"{_reauth_hint(provider)}"
            )
            reauth_buttons = (
                (((f"🔐 Renovar {label}", f"fin_reauth:{provider}"),),)
                if provider in {"ing", "kutxabank", "n26"}
                else ()
            )
            alerts.append(
                WatchAlert(
                    text=text,
                    buttons=reauth_buttons,
                    on_sent=_reminders_commit(provider, {"soon_notified_for": valid_iso}),
                )
            )

    return FolioConsentPlan(state=reminders, actions=tuple(actions), alerts=tuple(alerts))


def _created_event_id(result: Mapping[str, Any]) -> str:
    event = result.get("event")
    return str(event.get("id") or "") if isinstance(event, Mapping) else ""


async def _find_folio_event(
    mcp: Any, action: FolioCalendarAction, today: date, lead_days: int
) -> str:
    """Busca en el calendario un evento con el marcador exacto; devuelve su id o ""."""
    days_ahead = max(0, (date.fromisoformat(action.event_date) - today).days) + 1
    listing = await mcp.call_json(
        "gcal_list_events",
        {"days_ahead": days_ahead, "days_behind": lead_days + 1, "query": FOLIO_MARKER_PREFIX},
    )
    for event in listing.get("events") or []:
        if not isinstance(event, Mapping):
            continue
        # Solo como línea completa: un marcador incrustado en otro texto no se adopta
        lines = str(event.get("description") or "").splitlines()
        if action.marker in (line.strip() for line in lines):
            return str(event.get("id") or "")
    return ""


async def _apply_folio_action(
    mcp: Any, action: FolioCalendarAction, today: date, lead_days: int
) -> str:
    """Ejecuta una acción de calendario y devuelve el id del evento resultante."""
    end_date = (date.fromisoformat(action.event_date) + timedelta(days=1)).isoformat()
    fields = {
        "summary": action.title,
        "start_time": action.event_date,
        "end_time": end_date,
        "description": action.description,
    }
    if action.kind == "update":
        try:
            await mcp.call_json("gcal_update_event", {"event_id": action.event_id, **fields})
            return action.event_id
        except Exception as err:
            # El evento pudo borrarse a mano: se busca o se vuelve a crear
            logger.info(
                "Consentimientos de Folio: no se pudo mover el evento (%s).", type(err).__name__
            )
    found = await _find_folio_event(mcp, action, today, lead_days)
    if found:
        return found
    return _created_event_id(await mcp.call_json("gcal_create_event", fields))


async def _check_folio_consents(
    ctx: WatchContext, state: Mapping[str, str], now: datetime
) -> WatchOutcome:
    mcp = ctx.mcp_manager
    lead_days = ctx.settings.folio_consent_lead_days
    if mcp is None or lead_days <= 0:
        return WatchOutcome()
    try:
        # Folio pudo arrancar después que Alfred: se reconecta aquí y no en el prólogo del motor
        if not mcp.has_tool(FOLIO_CONSENTS_TOOL):
            await mcp.connect_server(FOLIO_SERVER)
        if not mcp.has_tool(FOLIO_CONSENTS_TOOL):
            return WatchOutcome()
        report = await mcp.call_json(FOLIO_CONSENTS_TOOL)
        consents = report.get("consents")
        if not isinstance(consents, list):
            raise ValueError("campo consents no válido")
    except Exception as err:
        logger.warning(
            "Consentimientos de Folio: no se pudo consultar Folio (%s).", type(err).__name__
        )
        return WatchOutcome()

    local_now = now.astimezone(ctx.tz)
    today = local_now.date()
    plan = evaluate_folio_consents(
        [c for c in consents if isinstance(c, Mapping)],
        load_json_dict(state.get(FOLIO_CONSENTS_STATE_KEY)),
        local_now,
        lead_days,
        ctx.tz,
    )
    reminders = plan.state
    for action in plan.actions:
        try:
            event_id = await _apply_folio_action(mcp, action, today, lead_days)
        except Exception as err:
            # Sin guardar nada: se reintenta en la próxima revisión
            logger.warning(
                "Consentimientos de Folio: no se pudo apuntar la renovación (%s).",
                type(err).__name__,
            )
            continue
        if event_id:
            entry = reminders.setdefault(action.provider, {})
            entry.update({"valid_until": action.valid_until, "event_id": event_id})
            logger.info("Consentimientos de Folio: renovación apuntada en el calendario.")

    previous = state.get(FOLIO_CONSENTS_STATE_KEY, "")
    new_value = dump_json(reminders, sort_keys=True)
    base = {FOLIO_CONSENTS_STATE_KEY: new_value} if reminders or previous else {}
    return WatchOutcome(state_updates=base, alerts=plan.alerts)


# ----------------------------------------------------------------------
# 9. Extractos mensuales de ING fuera de PSD2 (ADR-029)
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class IngCalendarAction:
    """Evento de 30 minutos que el adaptador debe adoptar (por marcador) o crear en el calendario."""

    month: str
    start_time: str
    end_time: str
    title: str
    marker: str
    description: str


@dataclass(frozen=True)
class IngMonthlyPlan:
    """Decisión pura del vigilante: estado base, evento a asegurar y aviso de Telegram."""

    state: Dict[str, Any]
    action: Optional[IngCalendarAction] = None
    alerts: Tuple[WatchAlert, ...] = ()


def first_sunday_of_month(year: int, month: int) -> date:
    """Primer domingo del mes: el único día 1..7 con `weekday() == 6`."""
    first = date(year, month, 1)
    return first + timedelta(days=(6 - first.weekday()) % 7)


def _next_month_first_sunday(day: date) -> date:
    year, month = (day.year + 1, 1) if day.month == 12 else (day.year, day.month + 1)
    return first_sunday_of_month(year, month)


def target_ing_sunday(today: date) -> date:
    """Primer domingo de este mes si aún no ha pasado (hoy incluido); si no, el del mes siguiente."""
    current = first_sunday_of_month(today.year, today.month)
    return current if today <= current else _next_month_first_sunday(today)


def ing_monthly_marker(month: str) -> str:
    """Marcador idempotente (`folio-ing-monthly:YYYY-MM`) de la descripción del evento."""
    return f"{ING_MONTHLY_MARKER_PREFIX}{month}"


def _ing_checklist() -> str:
    accounts = "\n".join(f"☐ {name}" for name, _ in ING_MANUAL_ACCOUNTS)
    return (
        f"{accounts}\nDescarga el PDF de cada cuenta en ING y envíaselo a Alfred por Telegram "
        "con #extracto en el pie: Folio lo convierte, lo valida y lo importa."
    )


def _ing_event_action(
    sunday: date, reminder_hour: int, tz: Optional[ZoneInfo]
) -> IngCalendarAction:
    start = datetime.combine(sunday, datetime.min.time(), tzinfo=tz).replace(hour=reminder_hour)
    end = start + timedelta(minutes=ING_MONTHLY_EVENT_MINUTES)
    month = f"{sunday:%Y-%m}"
    marker = ing_monthly_marker(month)
    description = (
        "Descarga de ING los extractos del mes de las cuentas que no van por PSD2, guárdalos en "
        "Extractos/ y conviértelos con Folio antes de importarlos:\n"
        f"{_ing_checklist()}\nRecordatorio automático de Alfred.\n{marker}"
    )
    return IngCalendarAction(
        month=month,
        start_time=start.isoformat(),
        end_time=end.isoformat(),
        title=ING_MONTHLY_EVENT_SUMMARY,
        marker=marker,
        description=description,
    )


def _ing_notified_commit(month: str) -> Callable[[Mapping[str, str]], Mapping[str, str]]:
    def _apply(current_state: Mapping[str, str]) -> Mapping[str, str]:
        data = load_json_dict(current_state.get(ING_MONTHLY_STATE_KEY))
        data["last_notified_month"] = month
        return {ING_MONTHLY_STATE_KEY: dump_json(data, sort_keys=True)}

    return _apply


def evaluate_ing_monthly_extracts(
    state: Mapping[str, Any],
    today: date,
    reminder_hour: int,
    tz: Optional[ZoneInfo] = None,
) -> IngMonthlyPlan:
    """Decide el evento del próximo primer domingo y el aviso mensual (sin E/S).

    - Calendario: asegura el primer domingo de este mes si aún no ha llegado; desde ese mismo
      domingo, el del mes siguiente. Nunca crea un evento en el pasado ni lo borra.
    - Telegram: el primer domingo del mes, un único aviso con el checklist de las 3 cuentas.
    """
    raw_events = state.get("events")
    events = {
        str(k): str(v)
        for k, v in (raw_events.items() if isinstance(raw_events, Mapping) else ())
        if v
    }
    events = dict(sorted(events.items())[-ING_MONTHLY_KEEP_MONTHS:])
    base: Dict[str, Any] = {"events": events}
    last_notified = state.get("last_notified_month")
    if isinstance(last_notified, str) and last_notified:
        base["last_notified_month"] = last_notified

    sunday = target_ing_sunday(today)
    if sunday == today:
        sunday = _next_month_first_sunday(today)
    action = None if f"{sunday:%Y-%m}" in events else _ing_event_action(sunday, reminder_hour, tz)

    alerts: List[WatchAlert] = []
    month = f"{today:%Y-%m}"
    if today == first_sunday_of_month(today.year, today.month) and last_notified != month:
        lines = "\n".join(f"☐ <b>{escape_html(name)}</b>" for name, _ in ING_MANUAL_ACCOUNTS)
        text = (
            "🏦 <b>Extractos mensuales de ING</b>\n"
            "Toca cargar en Folio las cuentas de ING que no van por PSD2:\n"
            f"{lines}\n"
            "Descarga el PDF de cada una en ING y envíamelo aquí con <code>#extracto</code> en "
            "el pie: lo guardo en <code>Extractos/</code> y Folio lo convierte, lo valida y lo "
            "importa. Te digo al momento qué ha hecho con cada fichero."
        )
        alerts.append(WatchAlert(text=text, on_sent=_ing_notified_commit(month)))

    return IngMonthlyPlan(state=base, action=action, alerts=tuple(alerts))


async def _ensure_ing_event(mcp: Any, action: IngCalendarAction, today: date) -> str:
    """Adopta el evento con el marcador exacto o lo crea; devuelve su id ("" si no hay)."""
    days_ahead = max(0, (date.fromisoformat(action.start_time[:10]) - today).days) + 1
    listing = await mcp.call_json(
        "gcal_list_events",
        {
            "days_ahead": days_ahead,
            "days_behind": 0,
            "query": ING_MONTHLY_MARKER_PREFIX.rstrip(":"),
        },
    )
    for event in listing.get("events") or []:
        if not isinstance(event, Mapping):
            continue
        # Solo como línea completa: un marcador incrustado en otro texto no se adopta
        lines = str(event.get("description") or "").splitlines()
        if action.marker in (line.strip() for line in lines):
            return str(event.get("id") or "")
    created = await mcp.call_json(
        "gcal_create_event",
        {
            "summary": action.title,
            "start_time": action.start_time,
            "end_time": action.end_time,
            "description": action.description,
        },
    )
    return _created_event_id(created)


async def _check_ing_monthly_extracts(
    ctx: WatchContext, state: Mapping[str, str], now: datetime
) -> WatchOutcome:
    settings = ctx.settings
    if not settings.folio_ing_monthly_reminder_enabled:
        return WatchOutcome()
    today = now.astimezone(ctx.tz).date()
    plan = evaluate_ing_monthly_extracts(
        load_json_dict(state.get(ING_MONTHLY_STATE_KEY)),
        today,
        settings.folio_ing_monthly_reminder_hour,
        ctx.tz,
    )
    if plan.action is not None and ctx.mcp_manager is not None:
        try:
            event_id = await _ensure_ing_event(ctx.mcp_manager, plan.action, today)
        except Exception as err:
            # Sin guardar nada: se reintenta en la próxima revisión
            logger.warning(
                "Extractos de ING: no se pudo apuntar el recordatorio (%s).", type(err).__name__
            )
        else:
            if event_id:
                plan.state["events"][plan.action.month] = event_id
                logger.info("Extractos de ING: recordatorio mensual apuntado en el calendario.")
    return WatchOutcome(
        state_updates={ING_MONTHLY_STATE_KEY: dump_json(plan.state, sort_keys=True)},
        alerts=plan.alerts,
    )


# ----------------------------------------------------------------------
# 10. GitHub: CI fallido, pull requests nuevos y parados (ADR-036)
# ----------------------------------------------------------------------


def _github_token(settings: Any) -> str:
    secret = getattr(settings, "github_token", None)
    return secret.get_secret_value().strip() if secret else ""


def github_watch_enabled(settings: Any) -> bool:
    return bool(_github_token(settings)) and settings.github_watch_interval_minutes > 0


async def _check_github(ctx: WatchContext, state: Mapping[str, str], now: datetime) -> WatchOutcome:
    token = _github_token(ctx.settings)
    if not token:
        return WatchOutcome()
    auth_failed = state.get(github_watch.AUTH_FAILED_KEY) == "1"
    previous = load_json_dict(state.get(github_watch.STATE_KEY))
    stale_days = ctx.settings.github_stale_pr_days
    details: Dict[Tuple[str, int], str] = {}
    try:
        async with github_watch.build_client(token) as client:
            repos = github_watch.parse_repo_list(ctx.settings.github_watch_repos)
            if not repos:
                repos = await github_watch.list_active_repos(client, now)
            fetched = await github_watch.fetch_snapshots(client, repos)
            # En seco: qué fallos son nuevos, para pedir solo su detalle de jobs
            dry = github_watch.evaluate_github(
                previous, fetched.snapshots, now, stale_pr_days=stale_days
            )
            if dry.failed_runs:
                try:
                    details = await github_watch.fetch_failure_details(client, dry.failed_runs)
                except github_watch.GitHubAuthError:
                    raise
                except Exception as err:
                    logger.info(
                        "Vigilante de GitHub: sin detalle de jobs (%s).", type(err).__name__
                    )
    except github_watch.GitHubAuthError:
        logger.warning("Vigilante de GitHub: el token no es válido o ha caducado.")
        if auth_failed:
            return WatchOutcome()
        return WatchOutcome(
            alerts=(
                WatchAlert(
                    text=(
                        "🐙 <b>GitHub</b>\n⚠️ El token de GitHub no es válido o ha caducado. "
                        "Crea otro y ponlo en <code>GITHUB_TOKEN</code> del <code>.env</code>; "
                        "hasta entonces no reviso el CI ni los pull requests."
                    ),
                    state_updates={github_watch.AUTH_FAILED_KEY: "1"},
                ),
            )
        )
    except Exception as err:
        logger.warning("Vigilante de GitHub: no se pudo consultar (%s).", type(err).__name__)
        return WatchOutcome()

    if fetched.failures:
        logger.info("Vigilante de GitHub: %d repos sin leer en esta revisión.", fetched.failures)
    # Todos los repos responden 403/404 varias revisiones seguidas: al token le faltan permisos
    denied_raw = state.get(github_watch.DENIED_KEY, "")
    if repos and not fetched.snapshots and fetched.denied == len(repos):
        if denied_raw == github_watch.DENIED_ALERTED:
            return WatchOutcome()
        streak = load_int(denied_raw) + 1
        if streak < github_watch.DENIED_STREAK:
            return WatchOutcome(state_updates={github_watch.DENIED_KEY: str(streak)})
        logger.warning("Vigilante de GitHub: el token no puede leer ningún repo.")
        return WatchOutcome(
            alerts=(
                WatchAlert(
                    text=(
                        "🐙 <b>GitHub</b>\n⚠️ El token no puede leer ninguno de los repos "
                        "vigilados. Comprueba que tiene acceso a ellos y los permisos "
                        "<b>Actions</b> y <b>Pull requests</b> en lectura."
                    ),
                    state_updates={github_watch.DENIED_KEY: github_watch.DENIED_ALERTED},
                ),
            )
        )
    report = github_watch.evaluate_github(
        previous, fetched.snapshots, now, details=details, stale_pr_days=stale_days
    )
    new_state = {github_watch.STATE_KEY: dump_json(report.state, sort_keys=True)}
    if auth_failed:
        new_state[github_watch.AUTH_FAILED_KEY] = ""
    if denied_raw and fetched.snapshots:
        new_state[github_watch.DENIED_KEY] = ""
    if not report.text:
        return WatchOutcome(state_updates=new_state)
    return WatchOutcome(
        state_updates={k: v for k, v in new_state.items() if k != github_watch.STATE_KEY},
        alerts=(
            WatchAlert(
                text=report.text,
                record_text=report.record_text,
                state_updates={github_watch.STATE_KEY: new_state[github_watch.STATE_KEY]},
            ),
        ),
    )


# ----------------------------------------------------------------------
# 11. Latido externo (ADR-036)
# ----------------------------------------------------------------------


def _deadman_url(settings: Any) -> str:
    secret = getattr(settings, "deadman_ping_url", None)
    return secret.get_secret_value().strip() if secret else ""


def deadman_enabled(settings: Any) -> bool:
    url = _deadman_url(settings)
    if settings.deadman_ping_interval_minutes <= 0 or not url:
        return False
    if deadman.validate_ping_url(url) is None:
        logger.warning("Latido externo: DEADMAN_PING_URL no es una URL https válida; desactivado.")
        return False
    return True


async def _check_deadman(
    ctx: WatchContext, state: Mapping[str, str], now: datetime
) -> WatchOutcome:
    del state, now
    await deadman.send_ping(_deadman_url(ctx.settings))
    return WatchOutcome()


# ----------------------------------------------------------------------
# 12. Señales nuevas del bot de 200 WMA (ADR-037)
# ----------------------------------------------------------------------

STOCKS200WMA_SEEN_KEY = "stocks200wma_seen"
STOCKS200WMA_MAX_SEEN = 300
STOCKS200WMA_MAX_LINES = 10


def stocks200wma_watch_enabled(settings: Any) -> bool:
    return stocks200wma.is_configured(settings) and settings.stocks200wma_watch_interval_minutes > 0


def evaluate_stocks200wma(
    state: Mapping[str, str], signals: Sequence[stocks200wma.Signal]
) -> WatchOutcome:
    """Avisa de las señales que no estaban vistas; la primera revisión solo siembra."""
    raw = state.get(STOCKS200WMA_SEEN_KEY)
    seen = [str(item) for item in load_json_list(raw)]
    known = set(seen)
    new = [sig for sig in signals if sig.key not in known]
    updated = (seen + [sig.key for sig in new])[-STOCKS200WMA_MAX_SEEN:]
    value = dump_json(updated)
    if not raw:
        return WatchOutcome(state_updates={STOCKS200WMA_SEEN_KEY: value})
    if not new:
        return WatchOutcome()
    labels = ", ".join(
        f"{sig.simbolo} ({'compra' if sig.senal == 'BUY' else 'venta'})"
        for sig in new[:STOCKS200WMA_MAX_LINES]
    )
    return WatchOutcome(
        alerts=(
            WatchAlert(
                text=stocks200wma.format_signal_alert(new, STOCKS200WMA_MAX_LINES),
                # Al historial solo símbolos validados: los nombres vienen de Yahoo
                record_text=f"Señales nuevas del bot de 200 WMA: {labels}.",
                state_updates={STOCKS200WMA_SEEN_KEY: value},
            ),
        )
    )


async def _check_stocks200wma(
    ctx: WatchContext, state: Mapping[str, str], now: datetime
) -> WatchOutcome:
    del now
    try:
        status = await asyncio.to_thread(stocks200wma.load_status, ctx.settings)
    except Exception as err:
        logger.warning("Vigilante de 200 WMA: no se pudo leer (%s).", type(err).__name__)
        return WatchOutcome()
    return evaluate_stocks200wma(state, status.signals)


# ----------------------------------------------------------------------
# 13. Cierre de jornada de la SM1 (ADR-038)
# ----------------------------------------------------------------------


def _sm1_close_commit(fingerprint: str) -> Callable[[Mapping[str, str]], Mapping[str, str]]:
    def _apply(current_state: Mapping[str, str]) -> Mapping[str, str]:
        raw = current_state.get(sm1_close.SM1_CLOSE_STATE_KEY)
        return {sm1_close.SM1_CLOSE_STATE_KEY: sm1_close.remember_fingerprint(raw, fingerprint)}

    return _apply


async def _check_sm1_close(
    ctx: WatchContext, state: Mapping[str, str], now: datetime
) -> WatchOutcome:
    """Lunes: resultado de las apuestas del pase y de las reales, sin LLM y una sola vez."""
    if not sm1_close.is_enabled(ctx.settings):
        return WatchOutcome()
    try:
        result = await sm1_close.run_close(ctx.settings)
    except Exception as err:
        logger.warning("Cierre de la SM1: fallo inesperado (%s).", type(err).__name__)
        return WatchOutcome(
            alerts=(
                WatchAlert(text=sm1_close.format_failure("fallo inesperado al ejecutar el bot")),
            )
        )
    if result.report is None:
        return WatchOutcome(alerts=(WatchAlert(text=sm1_close.format_failure(result.error)),))
    if not sm1_close.has_bets(result.report):
        logger.info("Cierre de la SM1: sin apuestas en la jornada; no se avisa.")
        return WatchOutcome()
    fingerprint = sm1_close.close_fingerprint(result.report)
    if fingerprint in sm1_close.load_fingerprints(state.get(sm1_close.SM1_CLOSE_STATE_KEY)):
        logger.info("Cierre de la SM1: ya enviado; no se repite.")
        return WatchOutcome()
    return WatchOutcome(
        alerts=(
            WatchAlert(
                text=sm1_close.format_close(result.report),
                on_sent=_sm1_close_commit(fingerprint),
            ),
        )
    )


# ----------------------------------------------------------------------
# Registro declarativo de los trece vigilantes
# ----------------------------------------------------------------------

HEARTBEAT_WATCHER = Watcher(
    id="heartbeat",
    name="Heartbeat",
    state_keys=(HEARTBEAT_SEEN_IDS_KEY, HEARTBEAT_RECENT_KEY),
    trigger=lambda s, tz: (
        IntervalTrigger(minutes=s.heartbeat_interval_minutes, timezone=tz)
        if s.heartbeat_enabled
        else None
    ),
    check=_check_heartbeat,
    run_while_sleeping=False,
    respects_quiet_hours=True,
)

TERMO_WATCHER = Watcher(
    id="termo_watch",
    name="Vigilante del termo",
    state_keys=(TERMO_LAST_ALERT_KEY, TERMO_DOWN_SINCE_KEY, TERMO_OFF_WARNED_STATE),
    trigger=lambda s, tz: (
        IntervalTrigger(minutes=s.termo_watch_interval_minutes, timezone=tz)
        if s.termo_watch_interval_minutes > 0
        else None
    ),
    check=_check_termo_watch,
    required_mcp_tools=frozenset({TERMO_STATUS_TOOL}),
    run_while_sleeping=True,
    respects_quiet_hours=True,
)

TERMO_SHOWERS_WATCHER = Watcher(
    id="termo_showers",
    name="Duchas del termo",
    state_keys=(TERMO_SKIP_STATE,),
    trigger=lambda s, tz: (
        CronTrigger(hour=TERMO_SHOWERS_HOURS, minute=TERMO_SHOWERS_MINUTE, timezone=tz)
        if parse_keywords(s.termo_skip_shower_keywords)
        else None
    ),
    check=_check_termo_showers,
    requires_user=False,
    required_mcp_tools=frozenset({"gcal_list_events", TERMO_PLAN_TOOL, TERMO_SHOWER_TOOL}),
    run_while_sleeping=False,
    respects_quiet_hours=False,
)

TRADEANDO_WATCHER = Watcher(
    id="tradeando_watch",
    name="Vigilante del bot de Tradeando",
    record_title="Vigilante de Tradeando",
    state_keys=(TRADEANDO_DOWN_SINCE_KEY, TRADEANDO_PENDING_KEY),
    trigger=lambda s, tz: (
        IntervalTrigger(minutes=s.tradeando_watch_interval_minutes, timezone=tz)
        if s.tradeando_watch_interval_minutes > 0
        else None
    ),
    check=_check_tradeando_watch,
    required_mcp_tools=frozenset({TRADEANDO_STATUS_TOOL}),
    run_while_sleeping=True,
    respects_quiet_hours=True,
)

DUE_DATES_WATCHER = Watcher(
    id="due_dates",
    name="Vencimientos",
    state_keys=(DUE_DATES_STATE_KEY,),
    trigger=lambda s, tz: (
        IntervalTrigger(minutes=s.due_dates_interval_minutes, timezone=tz)
        if s.due_dates_interval_minutes > 0
        else None
    ),
    check=_check_due_dates,
    run_while_sleeping=True,
    respects_quiet_hours=True,
)

PC_WATCHER = Watcher(
    id="pc_watch",
    name="Vigilante del PC",
    state_keys=(PC_WATCH_STATE_KEY,),
    trigger=lambda s, tz: (
        IntervalTrigger(minutes=s.pc_watch_interval_minutes, timezone=tz)
        if s.pc_watch_interval_minutes > 0
        else None
    ),
    check=_check_pc_watch,
    run_while_sleeping=True,
    respects_quiet_hours=True,
)

SM1_ODDS_WATCHER = Watcher(
    id="sm1_odds_watch",
    name="Cuotas de la SM1",
    state_keys=(SM1_ODDS_STATE_KEY,),
    trigger=lambda s, tz: (
        IntervalTrigger(minutes=SM1_ODDS_TICK_MINUTES, timezone=tz) if sm1_odds_enabled(s) else None
    ),
    check=_check_sm1_odds,
    run_while_sleeping=True,
    respects_quiet_hours=True,
)

FOLIO_CONSENTS_WATCHER = Watcher(
    id="folio_consents",
    name="Consentimientos de Folio",
    state_keys=(FOLIO_CONSENTS_STATE_KEY,),
    trigger=lambda s, tz: (
        CronTrigger(hour=FOLIO_CONSENTS_HOUR, minute=FOLIO_CONSENTS_MINUTE, timezone=tz)
        if s.folio_consent_lead_days > 0
        else None
    ),
    check=_check_folio_consents,
    # Sin ledger_consents: el adaptador reconecta Folio si arrancó después que Alfred
    required_mcp_tools=FOLIO_CALENDAR_TOOLS,
    run_while_sleeping=True,
    respects_quiet_hours=True,
)

ING_MANUAL_EXTRACTS_WATCHER = Watcher(
    id="ing_manual_extracts",
    name="Extractos mensuales de ING",
    state_keys=(ING_MONTHLY_STATE_KEY,),
    trigger=lambda s, tz: (
        CronTrigger(hour=s.folio_ing_monthly_reminder_hour, minute=0, timezone=tz)
        if s.folio_ing_monthly_reminder_enabled
        else None
    ),
    check=_check_ing_monthly_extracts,
    # Nunca borra eventos: solo lista (para adoptar por marcador) y crea
    required_mcp_tools=ING_CALENDAR_TOOLS,
    run_while_sleeping=True,
    respects_quiet_hours=True,
)

GITHUB_WATCHER = Watcher(
    id="github_watch",
    name="GitHub",
    state_keys=(github_watch.STATE_KEY, github_watch.AUTH_FAILED_KEY, github_watch.DENIED_KEY),
    trigger=lambda s, tz: (
        IntervalTrigger(minutes=s.github_watch_interval_minutes, timezone=tz)
        if github_watch_enabled(s)
        else None
    ),
    check=_check_github,
    run_while_sleeping=True,
    respects_quiet_hours=True,
)

DEADMAN_WATCHER = Watcher(
    id="deadman_ping",
    name="Latido externo",
    state_keys=(),
    trigger=lambda s, tz: (
        IntervalTrigger(minutes=s.deadman_ping_interval_minutes, timezone=tz)
        if deadman_enabled(s)
        else None
    ),
    check=_check_deadman,
    # Es la señal de que el proceso vive: sale también de noche, hibernando y sin usuario
    requires_user=False,
    run_while_sleeping=True,
    respects_quiet_hours=False,
)

STOCKS200WMA_WATCHER = Watcher(
    id="stocks200wma_watch",
    name="Señales de 200 WMA",
    state_keys=(STOCKS200WMA_SEEN_KEY,),
    trigger=lambda s, tz: (
        IntervalTrigger(minutes=s.stocks200wma_watch_interval_minutes, timezone=tz)
        if stocks200wma_watch_enabled(s)
        else None
    ),
    check=_check_stocks200wma,
    run_while_sleeping=True,
    respects_quiet_hours=True,
)

SM1_CLOSE_WATCHER = Watcher(
    id="sm1_close",
    name="Cierre de jornada de la SM1",
    state_keys=(sm1_close.SM1_CLOSE_STATE_KEY,),
    trigger=lambda s, tz: (
        CronTrigger(day_of_week="mon", hour=s.sm1_close_hour, minute=0, timezone=tz)
        if sm1_close.is_enabled(s)
        else None
    ),
    check=_check_sm1_close,
    run_while_sleeping=True,
    respects_quiet_hours=True,
)

WATCHERS: Tuple[Watcher, ...] = (
    HEARTBEAT_WATCHER,
    TERMO_WATCHER,
    TERMO_SHOWERS_WATCHER,
    TRADEANDO_WATCHER,
    DUE_DATES_WATCHER,
    PC_WATCHER,
    SM1_ODDS_WATCHER,
    FOLIO_CONSENTS_WATCHER,
    ING_MANUAL_EXTRACTS_WATCHER,
    GITHUB_WATCHER,
    DEADMAN_WATCHER,
    STOCKS200WMA_WATCHER,
    SM1_CLOSE_WATCHER,
)
