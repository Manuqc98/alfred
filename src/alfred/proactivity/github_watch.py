"""Vigilante de GitHub (ADR-036): CI fallido y pull requests nuevos de los repos del usuario.

Sin LLM y de solo lectura. Con un token de acceso (mejor uno «fine-grained» con Actions,
Metadata y Pull requests en lectura) consulta la API de GitHub y avisa una vez de:

- cada ejecución de CI que termina en fallo (la última de cada workflow y rama), y otra vez cuando
  ese mismo workflow y rama vuelve a pasar;
- cada pull request abierto que no se había visto;
- cada pull request abierto, no borrador, que lleva `GITHUB_STALE_PR_DAYS` días sin cambios (una
  vez, y otra si vuelve a cambiar y a pararse).

De cada CI fallido nuevo se pide el detalle de sus jobs para decir qué job y qué paso fallaron.

Los títulos, ramas y nombres de workflow los puede escribir un tercero (un PR desde un fork, un
bot): se muestran en Telegram escapados y recortados, pero nunca se guardan en el historial de la
conversación ni llegan al LLM.
"""

import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import httpx

from alfred.gateway.formatting import escape_html

logger = logging.getLogger("alfred.proactivity.github_watch")

API_ROOT = "https://api.github.com"
WEB_ROOT = "https://github.com/"
HTTP_TIMEOUT = httpx.Timeout(15.0)
MAX_CONCURRENT_REQUESTS = 6
STATE_KEY = "github_watch_state"
AUTH_FAILED_KEY = "github_watch_auth_failed"
# Revisiones seguidas en las que ningún repo se deja leer (403/404), o «alerted» tras avisar
DENIED_KEY = "github_watch_denied"
DENIED_STREAK = 3
DENIED_ALERTED = "alerted"

MAX_REPOS = 30
RUNS_PER_REPO = 40
PULLS_PER_REPO = 30
# Sin lista de repos: los del usuario con actividad en este plazo
ACTIVE_WITHIN = timedelta(days=30)
# Primera vez que se ve un repo: solo se avisa de los fallos de este plazo
FIRST_SEEN_WINDOW = timedelta(hours=24)
MAX_ALERT_LINES = 12
MAX_TRACKED_RUNS = 60
TEXT_LIMIT = 80
# Detalle de jobs: solo para los fallos nuevos y como mucho estos por revisión
MAX_FAILURE_DETAILS = 12
JOBS_PER_RUN = 30
DETAIL_LIMIT = 40

FAILED_CONCLUSIONS = frozenset({"failure", "timed_out", "startup_failure"})
PASSED_CONCLUSIONS = frozenset({"success"})
REPO_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}/[A-Za-z0-9_.-]{1,100}")
_RESERVED_NAMES = frozenset({".", ".."})


class GitHubAuthError(Exception):
    """GitHub rechaza el token (401)."""


@dataclass(frozen=True)
class FetchResult:
    snapshots: Tuple["RepoSnapshot", ...]
    failures: int = 0  # Repos que no se pudieron leer
    denied: int = 0  # De ellos, los que respondieron 403 o 404 (permisos del token)


@dataclass(frozen=True)
class RunInfo:
    key: str  # «id de workflow|rama»
    run_id: int
    workflow: str
    branch: str
    conclusion: str
    url: str
    updated_at: Optional[datetime]


@dataclass(frozen=True)
class PullInfo:
    number: int
    title: str
    author: str
    url: str
    updated_at: Optional[datetime] = None
    draft: bool = False


@dataclass(frozen=True)
class RepoSnapshot:
    repo: str
    runs: Tuple[RunInfo, ...]
    pulls: Tuple[PullInfo, ...]


@dataclass(frozen=True)
class GitHubReport:
    """Novedades de una revisión: el texto para Telegram y el que se guarda en el historial."""

    state: Dict[str, Any]
    text: str = ""
    record_text: str = ""
    # Fallos nuevos de esta revisión, (repo, id de ejecución), para pedir el detalle de sus jobs
    failed_runs: Tuple[Tuple[str, int], ...] = ()


def parse_repo_list(raw: str) -> List[str]:
    """Repos de `GITHUB_WATCH_REPOS` con forma «usuario/repo»; el resto se descarta."""
    repos: List[str] = []
    for item in (raw or "").split(","):
        name = item.strip()
        if is_valid_repo(name) and name not in repos:
            repos.append(name)
    return repos[:MAX_REPOS]


def is_valid_repo(name: str) -> bool:
    if not isinstance(name, str) or not REPO_PATTERN.fullmatch(name):
        return False
    owner, _, repo = name.partition("/")
    return owner not in _RESERVED_NAMES and repo not in _RESERVED_NAMES


def _clean(value: Any, limit: int = TEXT_LIMIT) -> str:
    """Texto de terceros en una línea, sin caracteres invisibles y recortado."""
    text = "".join(c for c in " ".join(str(value or "").split()) if c.isprintable())
    return text if len(text) <= limit else f"{text[: limit - 1]}…"


def _github_url(value: Any) -> str:
    """Solo enlaces a github.com; cualquier otro se descarta."""
    url = str(value or "")
    if not url.startswith(WEB_ROOT) or len(url) > 300:
        return ""
    if any(ord(c) <= 32 or c in "\"'<>\\" for c in url):
        return ""
    return url


def _parse_time(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _positive_int(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def parse_runs(payload: Any, repo: str) -> Tuple[RunInfo, ...]:
    """Última ejecución terminada de cada workflow y rama del propio repo.

    Las ejecuciones de un pull request que viene de un fork se descartan: su rama puede llamarse
    `main` y haría pasar por arreglado (o por roto) el `main` de verdad.
    """
    items = payload.get("workflow_runs") if isinstance(payload, Mapping) else None
    latest: Dict[str, RunInfo] = {}
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, Mapping) or item.get("status") != "completed":
            continue
        origin = item.get("head_repository")
        origin_name = origin.get("full_name") if isinstance(origin, Mapping) else None
        if not isinstance(origin_name, str) or origin_name.lower() != repo.lower():
            continue
        run_id = _positive_int(item.get("id"))
        workflow_id = _positive_int(item.get("workflow_id"))
        conclusion = str(item.get("conclusion") or "")
        if run_id is None or workflow_id is None:
            continue
        if conclusion not in FAILED_CONCLUSIONS and conclusion not in PASSED_CONCLUSIONS:
            continue  # Canceladas, omitidas o neutras: no dicen si el código pasa
        branch = _clean(item.get("head_branch") or "?", 60)
        key = f"{workflow_id}|{branch}"
        current = latest.get(key)
        if current is not None and current.run_id >= run_id:
            continue
        latest[key] = RunInfo(
            key=key,
            run_id=run_id,
            workflow=_clean(item.get("name") or "workflow", 60),
            branch=branch,
            conclusion=conclusion,
            url=_github_url(item.get("html_url")),
            updated_at=_parse_time(item.get("updated_at")),
        )
    return tuple(latest.values())


def parse_pulls(payload: Any) -> Tuple[PullInfo, ...]:
    pulls: List[PullInfo] = []
    for item in payload if isinstance(payload, list) else []:
        if not isinstance(item, Mapping):
            continue
        number = _positive_int(item.get("number"))
        if number is None:
            continue
        user = item.get("user")
        pulls.append(
            PullInfo(
                number=number,
                title=_clean(item.get("title") or "(sin título)"),
                author=_clean(user.get("login") if isinstance(user, Mapping) else "?", 40),
                url=_github_url(item.get("html_url")),
                updated_at=_parse_time(item.get("updated_at")),
                draft=item.get("draft") is True,
            )
        )
    return tuple(pulls)


def _link(label: str, url: str) -> str:
    safe = escape_html(label)
    return f'<a href="{escape_html(url)}">{safe}</a>' if url else safe


def _repo_state(state: Mapping[str, Any], repo: str) -> Optional[Dict[str, Any]]:
    stored = state.get(repo)
    if not isinstance(stored, Mapping):
        return None
    runs = stored.get("runs")
    pulls = stored.get("pulls")
    stale = stored.get("stale")
    return {
        "stale": {
            str(number): str(moment)
            for number, moment in (stale.items() if isinstance(stale, Mapping) else ())
            if str(number).isdigit() and isinstance(moment, str) and len(moment) <= 40
        },
        "runs": {
            str(key): {"id": value["id"], "failed": bool(value.get("failed"))}
            for key, value in (runs.items() if isinstance(runs, Mapping) else ())
            if isinstance(value, Mapping) and _positive_int(value.get("id")) is not None
        },
        "pulls": sorted(
            {n for n in (pulls if isinstance(pulls, list) else []) if _positive_int(n) is not None}
        ),
    }


def evaluate_github(
    previous: Mapping[str, Any],
    snapshots: Sequence[RepoSnapshot],
    now: datetime,
    *,
    details: Optional[Mapping[Tuple[str, int], str]] = None,
    stale_pr_days: int = 0,
) -> GitHubReport:
    """Compara lo visto con el estado guardado y devuelve el estado nuevo y el aviso.

    Los repos sin instantánea (la consulta falló o ya no se vigilan en esta revisión) conservan
    su estado, para no repetir avisos cuando vuelvan. Una novedad que no cabe en el aviso
    (`MAX_ALERT_LINES`) no se da por vista: sale en la revisión siguiente. Los fallos de CI se
    reparten el espacio antes que los pull requests.
    """
    state: Dict[str, Any] = {
        repo: known
        for repo in previous
        if is_valid_repo(repo) and (known := _repo_state(previous, repo)) is not None
    }
    valid = [snap for snap in snapshots if is_valid_repo(snap.repo)]
    first_time = {snap.repo for snap in valid if snap.repo not in state}
    for snap in valid:
        state.setdefault(snap.repo, {"runs": {}, "pulls": [], "stale": {}})

    failed_lines: List[str] = []
    fixed_lines: List[str] = []
    pull_lines: List[str] = []
    stale_lines: List[str] = []
    failed_runs: List[Tuple[str, int]] = []
    repos_with_news: List[str] = []
    deferred = 0
    detail_map = details or {}

    def has_room() -> bool:
        used = len(failed_lines) + len(fixed_lines) + len(pull_lines) + len(stale_lines)
        return used < MAX_ALERT_LINES

    def note(repo: str) -> None:
        if repo not in repos_with_news:
            repos_with_news.append(repo)

    for snap in valid:
        runs_state: Dict[str, Dict[str, Any]] = state[snap.repo]["runs"]
        repo_html = escape_html(snap.repo)
        for run in snap.runs:
            before = runs_state.get(run.key)
            if before is not None and before["id"] >= run.run_id:
                continue
            failed = run.conclusion in FAILED_CONCLUSIONS
            recent = run.updated_at is not None and now - run.updated_at <= FIRST_SEEN_WINDOW
            label = f"{run.workflow} en {run.branch}"
            line = ""
            if failed and (snap.repo not in first_time or recent):
                line = f"❌ <b>{repo_html}</b>: {_link(label, run.url)}"
                detail = detail_map.get((snap.repo, run.run_id))
                if detail:
                    line += escape_html(detail)
            elif not failed and before is not None and before["failed"]:
                line = f"✅ <b>{repo_html}</b>: vuelve a pasar {_link(label, run.url)}"
            if line:
                if not has_room():
                    deferred += 1
                    continue  # Sin apuntar en el estado: se avisará en la siguiente revisión
                (failed_lines if failed else fixed_lines).append(line)
                if failed:
                    failed_runs.append((snap.repo, run.run_id))
                note(snap.repo)
            runs_state[run.key] = {"id": run.run_id, "failed": failed}
        if len(runs_state) > MAX_TRACKED_RUNS:
            newest = sorted(runs_state.items(), key=lambda kv: kv[1]["id"], reverse=True)
            state[snap.repo]["runs"] = dict(newest[:MAX_TRACKED_RUNS])

    for snap in valid:
        seen = set(state[snap.repo]["pulls"])
        repo_html = escape_html(snap.repo)
        still_open: List[int] = []
        for pull in snap.pulls:
            if pull.number not in seen and snap.repo not in first_time:
                if not has_room():
                    deferred += 1
                    continue
                label = f"#{pull.number} {pull.title}"
                pull_lines.append(
                    f"🔀 <b>{repo_html}</b>: {_link(label, pull.url)} "
                    f"(de {escape_html(pull.author)})"
                )
                note(snap.repo)
            still_open.append(pull.number)
        state[snap.repo]["pulls"] = sorted(set(still_open))

    if stale_pr_days > 0:
        limit = timedelta(days=stale_pr_days)
        for snap in valid:
            stale_state: Dict[str, str] = state[snap.repo].setdefault("stale", {})
            open_numbers = {str(pull.number) for pull in snap.pulls}
            for number in [n for n in stale_state if n not in open_numbers]:
                stale_state.pop(number, None)
            repo_html = escape_html(snap.repo)
            for pull in snap.pulls:
                if pull.draft or pull.updated_at is None or now - pull.updated_at < limit:
                    continue
                stamp = pull.updated_at.isoformat()
                if stale_state.get(str(pull.number)) == stamp:
                    continue  # Ya avisado; se rearma si el PR vuelve a cambiar
                if not has_room():
                    deferred += 1
                    continue
                days = (now - pull.updated_at).days
                stale_lines.append(
                    f"⏳ <b>{repo_html}</b>: {_link(f'#{pull.number} {pull.title}', pull.url)} "
                    f"sin cambios desde hace {days} días"
                )
                stale_state[str(pull.number)] = stamp
                note(snap.repo)

    for repo_state in state.values():
        if not repo_state.get("stale"):
            repo_state.pop("stale", None)  # Sin PR parados no se guarda la clave

    lines = failed_lines + fixed_lines + pull_lines + stale_lines
    if not lines:
        return GitHubReport(state=state)
    if deferred:
        lines.append(f"… y {deferred} novedades más, en el siguiente aviso.")
    counts = []
    if failed_lines:
        counts.append(f"{len(failed_lines)} CI fallido(s)")
    if fixed_lines:
        counts.append(f"{len(fixed_lines)} CI recuperado(s)")
    if pull_lines:
        counts.append(f"{len(pull_lines)} pull request(s) nuevo(s)")
    if stale_lines:
        counts.append(f"{len(stale_lines)} pull request(s) parado(s)")
    # En el historial, solo recuentos y nombres de repos propios: nada escrito por terceros
    record = f"Novedades de GitHub: {', '.join(counts)} en {', '.join(repos_with_news)}."
    return GitHubReport(
        state=state,
        text="\n".join(["🐙 <b>GitHub</b>", *lines]),
        record_text=record,
        failed_runs=tuple(failed_runs),
    )


def build_client(token: str) -> httpx.AsyncClient:
    """Cliente contra la API de GitHub: host fijo, sin redirecciones ni proxies del entorno."""
    return httpx.AsyncClient(
        base_url=API_ROOT,
        timeout=HTTP_TIMEOUT,
        follow_redirects=False,
        trust_env=False,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "github-watch",
        },
    )


async def _get(client: httpx.AsyncClient, path: str, params: Mapping[str, Any]) -> Any:
    response = await client.get(path, params=dict(params))
    if response.status_code == 401:
        raise GitHubAuthError("token rechazado")
    response.raise_for_status()
    return response.json()


def parse_failure_detail(payload: Any) -> str:
    """« — job «…» · paso «…»» del primer job fallido de la ejecución, o "" si no se sabe."""
    jobs = payload.get("jobs") if isinstance(payload, Mapping) else None
    for job in jobs if isinstance(jobs, list) else []:
        if not isinstance(job, Mapping) or job.get("conclusion") not in FAILED_CONCLUSIONS:
            continue
        job_name = _clean(job.get("name"), DETAIL_LIMIT)
        if not job_name:
            continue
        detail = f" — job «{job_name}»"
        steps = job.get("steps")
        for step in steps if isinstance(steps, list) else []:
            if isinstance(step, Mapping) and step.get("conclusion") in FAILED_CONCLUSIONS:
                step_name = _clean(step.get("name"), DETAIL_LIMIT)
                if step_name:
                    detail += f" · paso «{step_name}»"
                break
        return detail
    return ""


async def fetch_failure_details(
    client: httpx.AsyncClient, failed_runs: Sequence[Tuple[str, int]]
) -> Dict[Tuple[str, int], str]:
    """Job y paso que fallaron, para como mucho `MAX_FAILURE_DETAILS` ejecuciones."""
    valid_targets = [
        (repo, run_id)
        for repo, run_id in list(failed_runs)[:MAX_FAILURE_DETAILS]
        if is_valid_repo(repo) and _positive_int(run_id) is not None
    ]
    if not valid_targets:
        return {}

    semaphore = asyncio.Semaphore(MAX_CONCURRENT_REQUESTS)

    async def _fetch_one(repo: str, run_id: int) -> Tuple[Tuple[str, int], str]:
        async with semaphore:
            try:
                payload = await _get(
                    client,
                    f"/repos/{repo}/actions/runs/{run_id}/jobs",
                    {"filter": "latest", "per_page": JOBS_PER_RUN},
                )
            except GitHubAuthError:
                raise
            except (httpx.HTTPError, ValueError) as err:
                logger.info("GitHub: sin detalle de un fallo de CI (%s).", type(err).__name__)
                return (repo, run_id), ""
        return (repo, run_id), parse_failure_detail(payload)

    pairs = await asyncio.gather(*(_fetch_one(repo, run_id) for repo, run_id in valid_targets))
    return {key: detail for key, detail in pairs if detail}


async def list_active_repos(client: httpx.AsyncClient, now: datetime) -> List[str]:
    """Repos propios, no archivados, con actividad reciente (cuando no hay lista en `.env`)."""
    payload = await _get(
        client,
        "/user/repos",
        {"affiliation": "owner", "sort": "pushed", "direction": "desc", "per_page": MAX_REPOS},
    )
    repos: List[str] = []
    for item in payload if isinstance(payload, list) else []:
        if not isinstance(item, Mapping) or item.get("archived") or item.get("fork"):
            continue
        name = item.get("full_name")
        pushed = _parse_time(item.get("pushed_at"))
        if not isinstance(name, str) or not is_valid_repo(name):
            continue
        if pushed is None or now - pushed > ACTIVE_WITHIN:
            continue
        repos.append(name)
    return repos[:MAX_REPOS]


async def fetch_snapshots(client: httpx.AsyncClient, repos: Sequence[str]) -> FetchResult:
    """Lee CI y PR de cada repo en paralelo con concurrencia acotada.

    Un repo que falla se salta (y se cuenta) sin parar el resto; un 401 propaga `GitHubAuthError`.
    """
    valid_repos = [repo for repo in repos if is_valid_repo(repo)]
    if not valid_repos:
        return FetchResult((), 0, 0)

    semaphore = asyncio.Semaphore(MAX_CONCURRENT_REQUESTS)

    async def _fetch_repo(repo: str) -> Tuple[Optional[RepoSnapshot], int, int]:
        async with semaphore:
            try:
                runs = await _get(
                    client,
                    f"/repos/{repo}/actions/runs",
                    {"per_page": RUNS_PER_REPO, "status": "completed"},
                )
                pulls = await _get(
                    client,
                    f"/repos/{repo}/pulls",
                    {"state": "open", "per_page": PULLS_PER_REPO, "sort": "created"},
                )
            except GitHubAuthError:
                raise
            except (httpx.HTTPError, ValueError) as err:
                denied = 0
                response = getattr(err, "response", None)
                if response is not None and response.status_code in (403, 404):
                    # Un 403 por límite de peticiones no dice nada de los permisos del token
                    limited = (
                        response.headers.get("x-ratelimit-remaining") == "0"
                        or "retry-after" in response.headers
                    )
                    denied = 0 if limited else 1
                logger.warning("GitHub: no se pudo leer un repo (%s).", type(err).__name__)
                return None, 1, denied
        return RepoSnapshot(repo, parse_runs(runs, repo), parse_pulls(pulls)), 0, 0

    outcomes = await asyncio.gather(*(_fetch_repo(repo) for repo in valid_repos))
    snapshots = [snap for snap, _, _ in outcomes if snap is not None]
    failures = sum(fail for _, fail, _ in outcomes)
    denied = sum(den for _, _, den in outcomes)
    return FetchResult(tuple(snapshots), failures, denied)
