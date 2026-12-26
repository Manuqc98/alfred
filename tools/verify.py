#!/usr/bin/env python3
"""Verificación paralela antes de commit (ruff, mypy, check-repo y pytest).

Usa directamente los binarios de `.venv/bin/` para evitar el coste repetido de
`uv run` (y cae a `uv run --no-sync` si no existe `.venv`), lanzando todas las
comprobaciones en paralelo y mostrando el detalle solo de las que fallen.

Uso:
  python3 tools/verify.py                       # verificación completa en paralelo
  python3 tools/verify.py --no-tests            # solo checks estáticos (~0.8 s)
  python3 tools/verify.py tests/test_agent.py   # checks estáticos + tests concretos
  python3 tools/verify.py -- -k "not slow"      # pasa flags extra a pytest
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Sequence

RAIZ = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class CheckResult:
    """Resultado de una comprobación individual."""

    name: str
    command: tuple[str, ...]
    returncode: int
    duration_s: float
    output: str


def resolve_tool(tool: str, repo_root: Path = RAIZ) -> List[str]:
    """Devuelve el prefijo ejecutable para `tool`, prefiriendo `.venv/bin/`."""
    candidate = repo_root / ".venv" / "bin" / tool
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return [str(candidate)]
    return ["uv", "run", "--no-sync", tool]


def build_checks(
    *,
    repo_root: Path = RAIZ,
    include_tests: bool = True,
    pytest_args: Sequence[str] = (),
) -> List[tuple[str, List[str]]]:
    """Construye la lista de comprobaciones a ejecutar en paralelo."""
    checks: List[tuple[str, List[str]]] = [
        ("ruff check", [*resolve_tool("ruff", repo_root), "check"]),
        ("ruff format", [*resolve_tool("ruff", repo_root), "format", "--check"]),
        ("mypy", [*resolve_tool("mypy", repo_root), "src/"]),
        ("check-repo", [sys.executable, str(repo_root / "tools" / "check-repo.py")]),
    ]
    if include_tests:
        checks.append(("pytest", [*resolve_tool("pytest", repo_root), "-q", *pytest_args]))
    return checks


def run_single_check(
    name: str,
    command: Sequence[str],
    *,
    cwd: Path = RAIZ,
) -> CheckResult:
    """Ejecuta una comprobación capturando salida combinada y tiempo real."""
    started = time.monotonic()
    try:
        proc = subprocess.run(
            list(command),
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            check=False,
        )
        returncode = proc.returncode
        output = proc.stdout or ""
    except OSError as exc:
        returncode = 127
        output = f"{type(exc).__name__}: {exc}\n"
    return CheckResult(
        name=name,
        command=tuple(command),
        returncode=returncode,
        duration_s=time.monotonic() - started,
        output=output,
    )


def run_checks_parallel(
    checks: Sequence[tuple[str, Sequence[str]]],
    *,
    runner: Callable[[str, Sequence[str]], CheckResult] | None = None,
    cwd: Path = RAIZ,
) -> List[CheckResult]:
    """Lanza todas las comprobaciones en paralelo preservando el orden original."""
    if not checks:
        return []
    exec_fn = runner or (lambda n, cmd: run_single_check(n, cmd, cwd=cwd))
    results: dict[int, CheckResult] = {}
    with ThreadPoolExecutor(max_workers=len(checks)) as pool:
        future_to_idx = {
            pool.submit(exec_fn, name, cmd): idx for idx, (name, cmd) in enumerate(checks)
        }
        for future in as_completed(future_to_idx):
            idx = future_to_idx[future]
            results[idx] = future.result()
    return [results[i] for i in range(len(checks))]


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parsea argumentos CLI; cualquier argumento extra se reenvía a pytest."""
    parser = argparse.ArgumentParser(
        description="Ejecuta ruff, mypy, check-repo y pytest en paralelo.",
    )
    parser.add_argument(
        "--no-tests",
        action="store_true",
        help="Omite pytest y ejecuta solo las comprobaciones estáticas.",
    )
    args, extra = parser.parse_known_args(argv)
    if extra and extra[0] == "--":
        extra = extra[1:]
    args.pytest_args = extra
    return args


def main(argv: Sequence[str] | None = None) -> int:
    """Punto de entrada CLI."""
    args = parse_args(argv)
    checks = build_checks(
        repo_root=RAIZ,
        include_tests=not args.no_tests,
        pytest_args=args.pytest_args,
    )
    wall_start = time.monotonic()
    results = run_checks_parallel(checks, cwd=RAIZ)
    wall_total = time.monotonic() - wall_start
    seq_total = sum(r.duration_s for r in results)

    failed: List[CheckResult] = []
    for res in results:
        icon = "✓" if res.returncode == 0 else "✗"
        print(f"{icon} {res.name:<12} {res.duration_s:5.2f}s")
        if res.returncode != 0:
            failed.append(res)

    print(f"Total: {wall_total:.2f}s (secuencial estimado: {seq_total:.2f}s)")

    for res in failed:
        print(f"\n--- FALLO: {res.name} (exit {res.returncode}) ---", file=sys.stderr)
        if res.output.strip():
            print(res.output.rstrip(), file=sys.stderr)

    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
