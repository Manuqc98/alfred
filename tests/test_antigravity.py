"""Tests del cliente de agy con un binario falso: aislamiento, permisos y errores."""

import json
import os
import sys
from pathlib import Path

import pytest

from alfred.llm.antigravity import (
    MAX_PROMPT_BYTES,
    AntigravityClient,
    AntigravityError,
    find_agy,
    has_allow_rules,
)

FAKE_AGY = """#!{python}
import json, os, pathlib, sys, time
here = pathlib.Path(__file__).parent
mode = (here / "mode").read_text().strip()
(here / "call.json").write_text(json.dumps({{
    "argv": sys.argv[1:], "cwd": os.getcwd(), "files": os.listdir("."), "env": sorted(os.environ),
}}))
if mode == "ok":
    print(json.dumps({{"status": "SUCCESS", "response": "Respuesta pensada\\n",
        "duration_seconds": 12.5,
        "usage": {{"input_tokens": 100, "output_tokens": 20, "thinking_tokens": 300}}}}))
elif mode == "denied":
    print(json.dumps({{"status": "SUCCESS", "response": "",
        "denied_actions": [{{"action": "command"}}]}}))
elif mode == "fail":
    sys.exit(3)
elif mode == "slow":
    time.sleep(10)
"""


@pytest.fixture
def fake_agy(tmp_path):
    binary = tmp_path / "agy"
    binary.write_text(FAKE_AGY.format(python=sys.executable))
    binary.chmod(0o755)
    (tmp_path / "mode").write_text("ok")
    return binary


def _client(binary: Path, tmp_path: Path, **kwargs) -> AntigravityClient:
    return AntigravityClient(
        binary,
        "gemini-4-argon-high",
        timeout_seconds=kwargs.pop("timeout_seconds", 60),
        settings_path=tmp_path / "settings.json",
        **kwargs,
    )


def _call(binary: Path) -> dict:
    return json.loads((binary.parent / "call.json").read_text())


async def test_ask_runs_isolated_and_parses_response(fake_agy, tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "secreto")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "secreto")

    result = await _client(fake_agy, tmp_path).ask("¿Qué opinas?")

    assert result.text == "Respuesta pensada"
    assert (result.duration_seconds, result.thinking_tokens) == (12.5, 300)
    call = _call(fake_agy)
    argv = call["argv"]
    assert argv[:2] == ["-p", "¿Qué opinas?"]
    assert {"--sandbox", "--disable-slash-commands"} <= set(argv)
    assert argv[argv.index("--model") + 1] == "gemini-4-argon-high"
    assert argv[argv.index("--output-format") + 1] == "json"
    assert "--dangerously-skip-permissions" not in argv
    # Carpeta temporal vacía que se borra al terminar, sin los secretos de Alfred
    assert Path(call["cwd"]).name.startswith("alfred-agy-") and call["files"] == []
    assert not Path(call["cwd"]).exists()
    assert "HOME" in call["env"]
    assert "GEMINI_API_KEY" not in call["env"] and "TELEGRAM_BOT_TOKEN" not in call["env"]


@pytest.mark.parametrize(
    ("mode", "message"),
    [("denied", "acciones denegadas: ['command']"), ("fail", "código 3")],
)
async def test_ask_errors(fake_agy, tmp_path, mode, message):
    (tmp_path / "mode").write_text(mode)
    with pytest.raises(AntigravityError, match=message.replace("[", r"\[").replace("]", r"\]")):
        await _client(fake_agy, tmp_path).ask("hola")


async def test_ask_kills_agy_after_timeout(fake_agy, tmp_path):
    (tmp_path / "mode").write_text("slow")
    client = _client(fake_agy, tmp_path, timeout_seconds=0.15, kill_grace_seconds=0.05)
    with pytest.raises(AntigravityError, match="sin respuesta"):
        await client.ask("hola")


async def test_allow_rules_or_huge_prompt_skip_agy(fake_agy, tmp_path):
    client = _client(fake_agy, tmp_path)
    with pytest.raises(AntigravityError, match="tamaño"):
        await client.ask("x" * (MAX_PROMPT_BYTES + 1))

    (tmp_path / "settings.json").write_text(json.dumps({"permissions": {"allow": ["command(*)"]}}))
    with pytest.raises(AntigravityError, match="auto-aprueba"):
        await client.ask("hola")
    assert not (tmp_path / "call.json").exists()  # agy ni siquiera se lanza


def test_has_allow_rules_is_fail_closed(tmp_path):
    settings = tmp_path / "settings.json"
    assert not has_allow_rules(settings)  # Sin fichero: configuración por defecto
    settings.write_text(json.dumps({"trustedWorkspaces": ["/x"]}))
    assert not has_allow_rules(settings)
    settings.write_text("{roto")
    assert has_allow_rules(settings)


def test_find_agy(fake_agy, tmp_path, monkeypatch):
    assert find_agy(str(fake_agy)) == fake_agy
    monkeypatch.setenv("PATH", str(tmp_path / "vacio"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert find_agy("/no/existe") is None
    local_bin = tmp_path / "home" / ".local" / "bin"
    local_bin.mkdir(parents=True)
    (local_bin / "agy").symlink_to(fake_agy)
    assert find_agy() == local_bin / "agy"
    assert os.access(find_agy() or "", os.X_OK)
