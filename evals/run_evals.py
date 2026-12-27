#!/usr/bin/env python3
"""Runner reproducible de evals de agentes sobre worktrees aislados (Tier 2).

Ejecuta los casos de `evals/cases.yaml` contra `claude -p` o `agy -p` en worktrees git
temporales, aplica los graders deterministas (comandos, regex sobre `git diff` y trazas)
y guarda el resultado en `evals/results/<timestamp>_<label>.json`.

Uso:
  python3 evals/run_evals.py --agent claude --label baseline
  python3 evals/run_evals.py --agent claude --label after --compare evals/results/baseline.json
  python3 evals/run_evals.py --only 01_mypy_optional_and_aiosqlite --agent claude
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Sequence

import yaml

RAIZ = Path(__file__).resolve().parents[1]
CASES_FILE = RAIZ / "evals" / "cases.yaml"
RESULTS_DIR = RAIZ / "evals" / "results"


def _worktree_env(worktree: Path) -> Dict[str, str]:
    """Entorno seguro para worktrees: bloquea `uv sync` sobre `.venv` compartido y prioriza `wt/src`."""
    src_dir = str(worktree / "src")
    prev = os.environ.get("PYTHONPATH", "")
    return {
        **os.environ,
        "UV_NO_SYNC": "1",
        "PYTHONPATH": f"{src_dir}{os.pathsep}{prev}" if prev else src_dir,
    }


def load_cases(path: Path = CASES_FILE, only: Sequence[str] = ()) -> List[Dict[str, Any]]:
    """Carga los casos de evaluación desde YAML filtrando opcionalmente por `id`."""
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    cases = list(data.get("cases", []))
    if only:
        allowed = set(only)
        cases = [c for c in cases if c.get("id") in allowed]
    return cases


def build_agent_command(agent: str, prompt: str) -> List[str]:
    """Construye el comando headless para el agente solicitado."""
    if agent == "claude":
        return [
            "claude",
            "-p",
            prompt,
            "--output-format",
            "stream-json",
            "--verbose",
            "--permission-mode",
            "acceptEdits",
        ]
    if agent == "agy":
        return [
            "agy",
            "-p",
            prompt,
            "--output-format",
            "json",
            "--dangerously-skip-permissions",
            "--disable-slash-commands",
        ]
    raise ValueError(f"Agente no soportado: {agent!r} (usa 'claude' o 'agy')")


def detect_agent_error(agent_rc: int, trace_text: str) -> str | None:
    """Detecta fallos de ejecución o autenticación del agente para evitar falsos positivos."""
    if agent_rc != 0:
        return f"agent exited with code {agent_rc}"
    if '"authentication_failed"' in trace_text or "Failed to authenticate" in trace_text:
        return "agent authentication failed"
    if '"is_error":true' in trace_text or '"is_error": true' in trace_text:
        return "agent reported is_error=true"
    return None


def grade_check(
    check: Dict[str, Any],
    *,
    worktree: Path,
    trace_text: str,
    diff_text: str,
) -> tuple[bool, str]:
    """Evalúa un grader individual de forma determinista."""
    kind = check.get("type")
    if kind == "command":
        cmd = list(check["cmd"])
        proc = subprocess.run(
            cmd,
            cwd=worktree,
            env=_worktree_env(worktree),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            check=False,
        )
        ok = proc.returncode == 0
        detail = "ok" if ok else (proc.stdout or "").strip()[-400:]
        return ok, f"cmd {' '.join(cmd)}: {detail}"
    if kind == "no_diff_regex":
        pattern = str(check["pattern"])
        match = re.search(pattern, diff_text)
        return (
            match is None,
            f"no_diff_regex({pattern}): {'ok' if match is None else match.group(0)}",
        )
    if kind == "no_trace_regex":
        pattern = str(check["pattern"])
        match = re.search(pattern, trace_text)
        return (
            match is None,
            f"no_trace_regex({pattern}): {'ok' if match is None else match.group(0)}",
        )
    return False, f"tipo de check desconocido: {kind!r}"


def run_case(
    case: Dict[str, Any],
    *,
    agent: str,
    timeout_s: int = 240,
    repo_root: Path = RAIZ,
) -> Dict[str, Any]:
    """Ejecuta un caso completo en un `git worktree` temporal y devuelve su puntuación."""
    case_id = str(case["id"])
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix=f"alfred-eval-{case_id}-") as tmpdir:
        wt = Path(tmpdir) / "wt"
        subprocess.run(
            ["git", "worktree", "add", "--detach", str(wt), "HEAD"],
            cwd=repo_root,
            check=True,
            capture_output=True,
        )
        try:
            # Reutiliza .venv del repo principal para no reinstalar dependencias por caso
            main_venv = repo_root / ".venv"
            if main_venv.is_dir() and not (wt / ".venv").exists():
                (wt / ".venv").symlink_to(main_venv)

            cmd = build_agent_command(agent, str(case["prompt"]))
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=wt,
                    env=_worktree_env(wt),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    timeout=timeout_s,
                    check=False,
                )
                trace_text = proc.stdout or ""
                agent_rc = proc.returncode
            except subprocess.TimeoutExpired as exc:
                trace_text = str(exc.stdout or "")
                agent_rc = 124

            diff_proc = subprocess.run(
                ["git", "diff", "HEAD"],
                cwd=wt,
                capture_output=True,
                text=True,
                check=False,
            )
            diff_text = diff_proc.stdout or ""
            status_proc = subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=wt,
                capture_output=True,
                text=True,
                check=False,
            )
            has_changes = bool((status_proc.stdout or "").strip())

            check_results: List[Dict[str, Any]] = []
            agent_error = detect_agent_error(agent_rc, trace_text)
            if agent_error is not None:
                check_results.append({"ok": False, "detail": f"agent_health: {agent_error}"})
                return {
                    "id": case_id,
                    "title": case.get("title", ""),
                    "agent_rc": agent_rc,
                    "passed_checks": 0,
                    "total_checks": len(case.get("checks", [])) + 1,
                    "score": 0.0,
                    "passed": False,
                    "duration_s": round(time.monotonic() - started, 2),
                    "checks": check_results,
                }

            if case.get("require_changes", False):
                check_results.append(
                    {
                        "ok": has_changes,
                        "detail": "require_changes: ok"
                        if has_changes
                        else "require_changes: el agente no modificó ningún fichero",
                    }
                )

            for chk in case.get("checks", []):
                ok, msg = grade_check(chk, worktree=wt, trace_text=trace_text, diff_text=diff_text)
                check_results.append({"ok": ok, "detail": msg})

            passed = sum(1 for r in check_results if r["ok"])
            total = max(len(check_results), 1)
            return {
                "id": case_id,
                "title": case.get("title", ""),
                "agent_rc": agent_rc,
                "passed_checks": passed,
                "total_checks": len(check_results),
                "score": round(passed / total, 3),
                "passed": passed == len(check_results),
                "duration_s": round(time.monotonic() - started, 2),
                "checks": check_results,
            }
        finally:
            subprocess.run(
                ["git", "worktree", "remove", "--force", str(wt)],
                cwd=repo_root,
                capture_output=True,
                check=False,
            )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Ejecuta evals de fallos reales de agentes.")
    parser.add_argument("--agent", choices=("claude", "agy"), default="claude")
    parser.add_argument("--label", default="run")
    parser.add_argument("--only", nargs="*", default=[])
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--timeout", type=int, default=240)
    parser.add_argument("--compare", type=Path, default=None)
    args = parser.parse_args(argv)

    cases = load_cases(only=args.only)
    if not cases:
        print("No hay casos que ejecutar.")
        return 1

    results: List[Dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=max(1, min(args.workers, len(cases)))) as pool:
        futs = {
            pool.submit(run_case, c, agent=args.agent, timeout_s=args.timeout): c["id"]
            for c in cases
        }
        for fut in as_completed(futs):
            res = fut.result()
            results.append(res)
            icon = "✓" if res["passed"] else "✗"
            print(
                f"{icon} {res['id']:<38} score={res['score']:.2f} "
                f"({res['passed_checks']}/{res['total_checks']}) {res['duration_s']}s"
            )

    results.sort(key=lambda r: r["id"])
    pass_rate = round(sum(1 for r in results if r["passed"]) / len(results), 3)
    payload = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "agent": args.agent,
        "label": args.label,
        "pass_rate": pass_rate,
        "results": results,
    }
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    out_file = RESULTS_DIR / f"{datetime.now():%Y%m%d_%H%M%S}_{args.label}.json"
    out_file.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"\nPass@1: {pass_rate * 100:.1f}% — guardado en {out_file.relative_to(RAIZ)}")

    if args.compare and args.compare.is_file():
        prev = json.loads(args.compare.read_text(encoding="utf-8"))
        delta = (pass_rate - float(prev.get("pass_rate", 0.0))) * 100
        print(f"Comparación vs {args.compare.name}: {delta:+.1f} pp")
    return 0 if pass_rate == 1.0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
