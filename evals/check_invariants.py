#!/usr/bin/env python3
"""Comprobador determinista de invariantes derivados de fallos reales de agentes (Tier 1, 0 tokens).

Verifica en <2 s cuatro fuentes recurrentes de error detectadas en el historial de sesiones:
  1. `imports`: importa módulos clave en subprocesos limpios para impedir imports circulares.
  2. `naming`: asegura que no quedan referencias al nombre heredado antiguo en código/docs.
  3. `permissions`: verifica que cada `LocalTool(name=...)` figure en `config/permissions.yaml`.
  4. `env_example`: comprueba que las variables obligatorias de `Settings` estén en `.env.example`.

Uso:
  python3 evals/check_invariants.py
"""

from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import List, Tuple

RAIZ = Path(__file__).resolve().parents[1]
LEGACY_NAME_RE = re.compile(r"\bnorberto\b", re.IGNORECASE)
ISOLATED_MODULES = (
    "alfred.gateway.formatting",
    "alfred.llm.types",
    "alfred.proactivity.engine",
    "alfred.gym.planner",
    "alfred.agent.loop",
)


def _python_bin(repo_root: Path) -> str:
    candidate = repo_root / ".venv" / "bin" / "python"
    return str(candidate) if candidate.is_file() else sys.executable


def check_isolated_imports(repo_root: Path = RAIZ) -> List[str]:
    """Importa cada módulo crítico en un subproceso limpio para atrapar ciclos de importación."""
    py = _python_bin(repo_root)
    src_dir = str(repo_root / "src")
    prev_py_path = os.environ.get("PYTHONPATH", "")
    env = {
        **os.environ,
        "PYTHONPATH": f"{src_dir}{os.pathsep}{prev_py_path}" if prev_py_path else src_dir,
    }
    errors: List[str] = []
    for mod in ISOLATED_MODULES:
        proc = subprocess.run(
            [py, "-c", f"import {mod}"],
            cwd=repo_root,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            tail = (proc.stderr or proc.stdout).strip().splitlines()[-3:]
            errors.append(f"import {mod} falló: {' | '.join(tail)}")
    return errors


def check_no_legacy_name(repo_root: Path = RAIZ) -> List[str]:
    """Comprueba que el nombre antiguo del proyecto no se filtre en src/, docs/ ni AGENTS.md."""
    errors: List[str] = []
    targets: List[Path] = []
    agents_md = repo_root / "AGENTS.md"
    if agents_md.is_file():
        targets.append(agents_md)
    for folder in ("src", "docs"):
        root = repo_root / folder
        if root.is_dir():
            targets.extend(sorted(p for p in root.rglob("*") if p.suffix in {".py", ".md"}))
    for path in targets:
        text = path.read_text(encoding="utf-8", errors="ignore")
        for lineno, line in enumerate(text.splitlines(), 1):
            if LEGACY_NAME_RE.search(line):
                rel = path.relative_to(repo_root)
                errors.append(f"{rel}:{lineno}: referencia al nombre antiguo del repo")
    return errors


def _extract_local_tool_names(tools_dir: Path) -> List[str]:
    """Extrae los nombres literales pasados a `LocalTool(name=...)` vía AST."""
    names: List[str] = []
    if not tools_dir.is_dir():
        return names
    for py_file in sorted(tools_dir.glob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            func_name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
            if func_name != "LocalTool":
                continue
            # LocalTool(name="...") o primer argumento posicional literal
            name_node = None
            for kw in node.keywords:
                if kw.arg == "name":
                    name_node = kw.value
                    break
            if name_node is None and node.args:
                name_node = node.args[0]
            if isinstance(name_node, ast.Constant) and isinstance(name_node.value, str):
                names.append(name_node.value)
    return sorted(set(names))


def check_local_tools_in_permissions(repo_root: Path = RAIZ) -> List[str]:
    """Asegura que toda herramienta `LocalTool` tenga regla explícita en `config/permissions.yaml`."""
    perm_file = repo_root / "config" / "permissions.yaml"
    if not perm_file.is_file():
        return ["config/permissions.yaml no existe"]
    perm_text = perm_file.read_text(encoding="utf-8")
    errors: List[str] = []
    for name in _extract_local_tool_names(repo_root / "src" / "alfred" / "tools"):
        if not re.search(rf"^\s*{re.escape(name)}\s*:", perm_text, re.M):
            errors.append(f"LocalTool '{name}' falta en config/permissions.yaml")
    return errors


def check_required_env_vars_documented(repo_root: Path = RAIZ) -> List[str]:
    """Verifica que las variables obligatorias de `config.py` figuren en `.env.example`."""
    env_example = repo_root / ".env.example"
    if not env_example.is_file():
        return [".env.example no existe"]
    text = env_example.read_text(encoding="utf-8")
    errors: List[str] = []
    for required in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_ALLOWED_USER_ID"):
        if not re.search(rf"^\s*#?\s*{required}\s*=", text, re.M):
            errors.append(f"{required} no está documentada en .env.example")
    return errors


def run_all(repo_root: Path = RAIZ) -> List[Tuple[str, List[str]]]:
    """Ejecuta todas las comprobaciones y devuelve `(nombre, errores)`."""
    return [
        ("imports", check_isolated_imports(repo_root)),
        ("naming", check_no_legacy_name(repo_root)),
        ("permissions", check_local_tools_in_permissions(repo_root)),
        ("env_example", check_required_env_vars_documented(repo_root)),
    ]


def main() -> int:
    failed = False
    for name, errors in run_all(RAIZ):
        if errors:
            failed = True
            print(f"✗ {name}: {len(errors)} fallo(s)")
            for err in errors:
                print(f"  - {err}")
        else:
            print(f"✓ {name}: OK")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
