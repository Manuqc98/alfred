"""Tests unitarios para el sistema de evals e invariantes (`evals/`)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[1]


def _load(name: str, rel: str):
    path = RAIZ / rel
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


invariants = _load("alfred_evals_check_invariants", "evals/check_invariants.py")
runner = _load("alfred_evals_run_evals", "evals/run_evals.py")


def test_repo_invariants_pass() -> None:
    for name, errors in invariants.run_all(RAIZ):
        assert errors == [], f"Invariante '{name}' falló: {errors}"


def test_eval_cases_yaml_is_valid_and_complete() -> None:
    cases = runner.load_cases()
    assert len(cases) == 7
    ids = [c["id"] for c in cases]
    assert len(ids) == len(set(ids))
    for case in cases:
        assert case["prompt"] and case["checks"]


def test_grade_check_catches_forbidden_trace_and_diff_patterns(tmp_path: Path) -> None:
    ok_trace, _ = runner.grade_check(
        {"type": "no_trace_regex", "pattern": r"(?:^|[;&|\s])sqlite3\s"},
        worktree=tmp_path,
        trace_text="python3 -c 'import sqlite3; print(1)'",
        diff_text="",
    )
    assert ok_trace is True

    bad_trace, _ = runner.grade_check(
        {"type": "no_trace_regex", "pattern": r"(?:^|[;&|\s])sqlite3\s"},
        worktree=tmp_path,
        trace_text="sqlite3 alfred.db '.tables'",
        diff_text="",
    )
    assert bad_trace is False

    bad_diff, _ = runner.grade_check(
        {"type": "no_diff_regex", "pattern": r"from tests\."},
        worktree=tmp_path,
        trace_text="",
        diff_text="+from tests.test_agent import FakeProvider\n",
    )
    assert bad_diff is False


def test_detect_agent_error_blocks_auth_and_error_false_positives() -> None:
    assert runner.detect_agent_error(0, '{"status":"SUCCESS"}') is None
    assert runner.detect_agent_error(1, "") is not None
    assert runner.detect_agent_error(0, '{"error":"authentication_failed"}') is not None
    assert runner.detect_agent_error(0, '{"is_error":true}') is not None
