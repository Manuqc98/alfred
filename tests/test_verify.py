"""Tests unitarios para tools/verify.py."""

from __future__ import annotations

import importlib.util
import os
import stat
import sys
import threading
import time
from pathlib import Path
from typing import Any, Sequence

import pytest

_VERIFY_PATH = Path(__file__).resolve().parents[1] / "tools" / "verify.py"
_SPEC = importlib.util.spec_from_file_location("alfred_tools_verify", _VERIFY_PATH)
assert _SPEC is not None and _SPEC.loader is not None
verify = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = verify
_SPEC.loader.exec_module(verify)


def test_resolve_tool_prefers_executable_venv_binary(tmp_path: Path) -> None:
    bin_dir = tmp_path / ".venv" / "bin"
    bin_dir.mkdir(parents=True)
    ruff_bin = bin_dir / "ruff"
    ruff_bin.write_text("#!/bin/sh\nexit 0\n")
    ruff_bin.chmod(ruff_bin.stat().st_mode | stat.S_IEXEC)

    assert verify.resolve_tool("ruff", tmp_path) == [str(ruff_bin)]
    assert verify.resolve_tool("mypy", tmp_path) == ["uv", "run", "--no-sync", "mypy"]


def test_build_checks_respects_no_tests_and_pytest_args(tmp_path: Path) -> None:
    checks_full = verify.build_checks(
        repo_root=tmp_path,
        include_tests=True,
        pytest_args=["tests/test_verify.py", "-k", "resolve"],
    )
    names_full = [name for name, _ in checks_full]
    assert names_full == ["ruff check", "ruff format", "mypy", "check-repo", "pytest"]
    assert checks_full[-1][1][-3:] == ["tests/test_verify.py", "-k", "resolve"]

    checks_static = verify.build_checks(repo_root=tmp_path, include_tests=False)
    assert [name for name, _ in checks_static] == [
        "ruff check",
        "ruff format",
        "mypy",
        "check-repo",
    ]


def test_parse_args_strips_double_dash_separator() -> None:
    args = verify.parse_args(["--", "-k", "fast", "tests/test_verify.py"])
    assert args.no_tests is False
    assert args.pytest_args == ["-k", "fast", "tests/test_verify.py"]

    args_static = verify.parse_args(["--no-tests"])
    assert args_static.no_tests is True
    assert args_static.pytest_args == []


def test_run_checks_parallel_executes_concurrently_and_preserves_order() -> None:
    barrier = threading.Barrier(3, timeout=2.0)
    active = 0
    max_active = 0
    lock = threading.Lock()

    def fake_runner(name: str, cmd: Sequence[str]) -> Any:
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        barrier.wait()
        time.sleep(0.01)
        with lock:
            active -= 1
        return verify.CheckResult(
            name=name,
            command=tuple(cmd),
            returncode=0,
            duration_s=0.01,
            output="ok\n",
        )

    checks = [("c1", ["cmd1"]), ("c2", ["cmd2"]), ("c3", ["cmd3"])]
    results = verify.run_checks_parallel(checks, runner=fake_runner)

    assert max_active == 3
    assert [r.name for r in results] == ["c1", "c2", "c3"]


def test_main_returns_nonzero_and_prints_only_failed_output(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_results = [
        verify.CheckResult("ruff check", ("ruff", "check"), 0, 0.02, "All checks passed!\n"),
        verify.CheckResult("mypy", ("mypy", "src/"), 1, 0.40, "src/foo.py:1: error: boom\n"),
    ]
    monkeypatch.setattr(
        verify, "build_checks", lambda **_: [("ruff check", ["ruff"]), ("mypy", ["mypy"])]
    )
    monkeypatch.setattr(verify, "run_checks_parallel", lambda checks, cwd=verify.RAIZ: fake_results)

    rc = verify.main(["--no-tests"])
    captured = capsys.readouterr()

    assert rc == 1
    assert "✓ ruff check" in captured.out
    assert "✗ mypy" in captured.out
    assert "All checks passed!" not in captured.err
    assert "FALLO: mypy (exit 1)" in captured.err
    assert "src/foo.py:1: error: boom" in captured.err


def test_verify_script_is_executable_or_runnable_with_python() -> None:
    assert _VERIFY_PATH.is_file()
    assert os.access(_VERIFY_PATH, os.R_OK)
