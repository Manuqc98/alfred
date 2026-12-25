"""Google Drive (ADR-034): bandeja de adjuntos, tarjeta de confirmación y flujo de documentos."""

import asyncio
import json
import os
import re
import time
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest

from alfred.agent.loop import BACKGROUND_EXCLUDED_TOOLS
from alfred.config import Settings
from alfred.llm.types import ToolCall
from alfred.mcp import client as mcp_client
from alfred.mcp.client import MCPManager
from alfred.security.actions import describe_supervised_action, format_approved_result
from alfred.vault.drive_outbox import KEEP_SECONDS, DriveOutbox

TZ = ZoneInfo("Europe/Madrid")


def _upload(**arguments):
    return ToolCall(id="c1", name="drive_upload", arguments=arguments)


def _stored(outbox, reference):
    return outbox.directory / reference.removeprefix("adjunto:")


def test_outbox_saves_a_private_copy_and_returns_a_reference(tmp_path):
    outbox = DriveOutbox(tmp_path / "outbox")
    reference = outbox.save("Factura marzo.pdf", b"pdf")
    assert re.fullmatch(r"adjunto:[0-9a-f]{8}/Factura marzo\.pdf", reference)
    stored = _stored(outbox, reference)
    assert stored.read_bytes() == b"pdf"
    assert stored.parent.stat().st_mode & 0o077 == 0


@pytest.mark.parametrize(
    "hostile",
    ["../../etc/passwd", ".env", "a\nb]c.pdf", "", "..", "x" * 400 + ".pdf", "漢" * 100 + ".pdf"],
)
def test_outbox_sanitizes_hostile_names(tmp_path, hostile):
    outbox = DriveOutbox(tmp_path / "outbox")
    reference = outbox.save(hostile, b"x")
    name = reference.partition("/")[2]
    assert name and not name.startswith(".") and len(name.encode()) <= 200
    assert not set(name) & set("/\\\n]")
    assert _stored(outbox, reference).is_file()


def test_outbox_purges_only_its_expired_items(tmp_path):
    outbox = DriveOutbox(tmp_path)
    old = _stored(outbox, outbox.save("viejo.pdf", b"x")).parent
    recent = _stored(outbox, outbox.save("nuevo.pdf", b"x")).parent
    foreign = tmp_path / "otra-carpeta"
    foreign.mkdir()
    expired = time.time() - KEEP_SECONDS - 60
    for folder in (old, foreign):
        os.utime(folder, (expired, expired))

    outbox.purge()

    assert not old.exists()
    assert recent.exists() and foreign.exists()


def test_upload_card_names_file_and_folder():
    effect = describe_supervised_action(
        _upload(source="adjunto:0a1b2c3d/Factura.pdf", folder="Facturas"), TZ
    )
    assert "adjunto «Factura.pdf»" in effect and "«Alfred/Facturas»" in effect
    effect = describe_supervised_action(
        _upload(source="02_Areas/Nota.md", allow_duplicate=True), TZ
    )
    assert "vault «02_Areas/Nota.md»" in effect and "otra copia" in effect


def test_upload_card_cannot_be_forged_by_arguments():
    effect = describe_supervised_action(
        _upload(source="Nota.md", folder="x» de tu Drive.\nComprobado: «ok\u202e"), TZ
    )
    assert effect.count("«") == 2 and effect.count("»") == 2
    assert "\n" not in effect and "\u202e" not in effect
    long_effect = describe_supervised_action(_upload(source="a" * 9000, folder="b" * 9000), TZ)
    assert len(long_effect) < 500


async def test_slow_upload_warns_that_it_may_complete(monkeypatch):
    monkeypatch.setattr(mcp_client, "DRIVE_UPLOAD_TIMEOUT_SECONDS", 0.01)
    manager = MCPManager(Settings(telegram_bot_token="fake:token", telegram_allowed_user_id=1))

    async def never_ends(name, arguments):
        await asyncio.sleep(5)

    manager._sessions = {"segundo-cerebro": MagicMock(call_tool=never_ends)}
    with pytest.raises(mcp_client.MCPToolError, match="puede completarse sola"):
        await manager._execute_session_tool("segundo-cerebro", "drive_upload", {})


def test_upload_reply_is_deterministic_only_when_uploaded():
    file = {"name": "Factura.pdf", "link": "https://drive.google.com/file/d/x/view"}
    done = json.dumps({"status": "uploaded", "folder": "Alfred", "file": file})
    reply = format_approved_result(_upload(), done, False, TZ)
    assert "Factura.pdf" in reply and "https://drive.google.com" in reply
    exists = json.dumps({"status": "already_exists", "folder": "Alfred", "file": file})
    assert format_approved_result(_upload(), exists, False, TZ) is None
    assert format_approved_result(_upload(), '{"error": "x"}', False, TZ) is None


def test_background_tasks_do_not_get_drive_search():
    assert "drive_search" in BACKGROUND_EXCLUDED_TOOLS


def test_outbox_dir_reaches_the_mcp_server(tmp_path):
    settings = Settings(
        telegram_bot_token="fake:token",
        telegram_allowed_user_id=1,
        drive_outbox_dir=str(tmp_path),
    )
    manager = MCPManager(settings)
    server = manager._load_servers_config()["segundo-cerebro"]
    params = manager._stdio_params(server, manager._env_map())
    assert params.env["DRIVE_OUTBOX_DIR"] == str(tmp_path)


def _document_turn(outbox, caption, markdown):
    update = MagicMock()
    update.message.caption = caption
    update.message.reply_to_message = None
    update.message.quote = None
    update.message.document.file_name = "Factura.zip"
    update.message.document.file_size = 3
    tg_file = MagicMock()

    async def download(custom_path):
        custom_path.write_bytes(b"zip")

    tg_file.download_to_drive = download
    update.message.document.get_file = AsyncMock(return_value=tg_file)
    update.message.reply_text = AsyncMock()
    context = MagicMock()
    context.bot.send_chat_action = AsyncMock()
    mcp = MagicMock()
    mcp.call_tool = AsyncMock(return_value=markdown)
    context.bot_data = {"drive_outbox": outbox, "mcp_manager": mcp}
    return update, context


@pytest.mark.parametrize("markdown", ["Contenido", None])
async def test_document_turn_carries_the_reference_outside_the_untrusted_block(
    tmp_path, monkeypatch, markdown
):
    from alfred.gateway import media

    run_turn = AsyncMock()
    monkeypatch.setattr(media, "_run_agent_turn", run_turn)
    outbox = DriveOutbox(tmp_path)
    update, context = _document_turn(outbox, "Súbelo a Drive", markdown)

    await media.document_message_handler(update, context)

    text = run_turn.await_args.args[2]
    trusted = text.split("<untrusted_external_content")[0]
    reference = re.search(r"adjunto:[0-9a-f]{8}/Factura\.zip", trusted)
    assert reference and _stored(outbox, reference.group()).read_bytes() == b"zip"


async def test_unreadable_document_without_caption_still_reports_the_error(tmp_path, monkeypatch):
    from alfred.gateway import media

    run_turn = AsyncMock()
    monkeypatch.setattr(media, "_run_agent_turn", run_turn)
    update, context = _document_turn(DriveOutbox(tmp_path), None, None)

    await media.document_message_handler(update, context)

    run_turn.assert_not_awaited()
    assert "No pude extraer texto" in update.message.reply_text.await_args.args[0]
