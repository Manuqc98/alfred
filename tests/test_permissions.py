"""Tests para el motor de permisos y Permission Gate."""

from alfred.llm.types import ToolSpec
from alfred.security.permissions import PermissionGate, PermissionLevel


def test_permission_gate_classification(tmp_path):
    """Verifica que el Permission Gate clasifique correctamente cada herramienta."""
    yaml_file = tmp_path / "permissions.yaml"
    yaml_file.write_text(
        """
tools:
  vault_read_note: auto
  vault_write_note: confirm
  obsidian_delete_file: confirm_destructive
  broker_live_login: deny
"""
    )

    gate = PermissionGate(config_path=yaml_file)

    assert gate.get_level("vault_read_note") == PermissionLevel.AUTO
    assert gate.get_level("vault_write_note") == PermissionLevel.CONFIRM
    assert gate.get_level("obsidian_delete_file") == PermissionLevel.CONFIRM_DESTRUCTIVE
    assert gate.get_level("broker_live_login") == PermissionLevel.DENY

    # Herramienta no registrada en yaml -> fail-safe CONFIRM por defecto
    assert gate.get_level("herramienta_desconocida") == PermissionLevel.CONFIRM


def test_permission_gate_filter_deny(tmp_path):
    """Verifica que las herramientas DENY sean excluidas de las enviadas al LLM."""
    yaml_file = tmp_path / "permissions.yaml"
    yaml_file.write_text(
        """
tools:
  vault_search: auto
  broker_live_login: deny
  obsidian_execute_command: deny
"""
    )
    gate = PermissionGate(config_path=yaml_file)

    tools = [
        ToolSpec(name="vault_search", description="Buscar", parameters={}),
        ToolSpec(name="broker_live_login", description="2FA", parameters={}),
        ToolSpec(name="obsidian_execute_command", description="Exec", parameters={}),
    ]

    filtered = gate.filter_tools_for_llm(tools)
    assert len(filtered) == 1
    assert filtered[0].name == "vault_search"


def test_default_permissions_file():
    """Verifica la configuración real en config/permissions.yaml."""
    from pathlib import Path

    default_config = Path("config/permissions.yaml")
    if default_config.exists():
        gate = PermissionGate(config_path=default_config)
        assert gate.get_level("hevy_check_new_workouts") == PermissionLevel.AUTO
        assert gate.get_level("web_search") == PermissionLevel.AUTO
        assert gate.get_level("web_browse") == PermissionLevel.AUTO
        assert gate.get_level("gcal_create_event") == PermissionLevel.AUTO
        assert gate.get_level("gcal_update_event") == PermissionLevel.AUTO
        assert gate.get_level("hevy_sync_incremental") == PermissionLevel.AUTO
        assert gate.get_level("hevy_regenerate_dashboards") == PermissionLevel.AUTO
        assert gate.get_level("hevy_create_folder") == PermissionLevel.AUTO
        assert gate.get_level("hevy_create_routine") == PermissionLevel.AUTO
        assert gate.get_level("hevy_update_routine") == PermissionLevel.AUTO
        assert gate.get_level("vault_write_note") == PermissionLevel.CONFIRM
        # Borrados: eventos, rutinas y carpetas Hevy sin confirmar (decisión del usuario); tareas, doble confirmación
        assert gate.get_level("hevy_delete_routine") == PermissionLevel.AUTO
        assert gate.get_level("hevy_delete_folder") == PermissionLevel.AUTO
        assert gate.get_level("gcal_delete_event") == PermissionLevel.AUTO
        assert gate.get_level("gtasks_delete_task") == PermissionLevel.CONFIRM_DESTRUCTIVE
        # Herramientas internas append-only / reversibles
        for name in (
            "vault_append",
            "memory_add",
            "memory_replace",
            "memory_remove",
            "conversation_search",
            "schedule_create",
            "schedule_list",
            "schedule_cancel",
            "gmail_search",
            "gmail_list_unread",
            "gmail_read_thread",
        ):
            assert gate.get_level(name) == PermissionLevel.AUTO, name
        # Gmail es solo lectura: no hay herramientas de envío registradas como auto
        assert gate.get_level("gmail_send") == PermissionLevel.CONFIRM
        assert gate.get_level("broker_live_login") == PermissionLevel.DENY
        assert gate.get_level("hevy_delete_account") == PermissionLevel.DENY


FOLIO_LEDGER_TOOLS = (
    "ledger_import_status",
    "ledger_balances",
    "ledger_positions",
    "ledger_net_worth",
    "ledger_consents",
    "ledger_spending",
)


LEGACY_FINANCE_TOOLS = (
    "finance_get_summary",
    "finance_list_positions",
    "finance_sync",
    "broker_live_sync",
    "broker_sync",
    "openbanking_sync",
    "broker_live_login",
    "broker_configure",
)


def test_folio_ledger_tools_are_the_only_finance_tools_in_auto():
    """Folio (ADR-028/029): solo las 6 lecturas agregadas en auto; extracción legada en deny."""
    from pathlib import Path

    import yaml

    config = Path("config/permissions.yaml")
    raw = yaml.safe_load(config.read_text(encoding="utf-8"))["tools"]
    gate = PermissionGate(config_path=config)
    for name in FOLIO_LEDGER_TOOLS:
        assert gate.get_level(name) == PermissionLevel.AUTO, name
    auto_ledger = sorted(n for n in raw if n.startswith("ledger_") and raw[n] == "auto")
    assert auto_ledger == sorted(FOLIO_LEDGER_TOOLS)
    # Movimientos uno a uno: denegado explícitamente (defensa en profundidad)
    assert raw["ledger_transactions"] == "deny"
    assert gate.get_level("ledger_transactions") == PermissionLevel.DENY
    for name in LEGACY_FINANCE_TOOLS:
        assert raw[name] == "deny", name
        assert gate.get_level(name) == PermissionLevel.DENY, name
    finance_auto = sorted(
        n
        for n, level in raw.items()
        if level == "auto" and n.startswith(("finance_", "broker_", "openbanking_", "ledger_"))
    )
    assert finance_auto == sorted(FOLIO_LEDGER_TOOLS)
    # Ocultas al LLM: el modelo no ve ninguna herramienta de extracción directa
    specs = [
        ToolSpec(name=n, description="", parameters={})
        for n in (*LEGACY_FINANCE_TOOLS, "ledger_transactions", *FOLIO_LEDGER_TOOLS)
    ]
    visible = {t.name for t in gate.filter_tools_for_llm(specs)}
    assert visible == set(FOLIO_LEDGER_TOOLS)


def test_permission_gate_fail_closed_on_missing_file(tmp_path):
    """S2: Si el archivo permissions.yaml no existe, se deniegan todas las herramientas (fail-closed)."""
    non_existent = tmp_path / "does_not_exist.yaml"
    gate = PermissionGate(config_path=non_existent)

    # Debe retornar DENY para cualquier herramienta
    assert gate.get_level("vault_search") == PermissionLevel.DENY
    assert gate.get_level("vault_write_note") == PermissionLevel.DENY
    assert gate.get_level("cualquier_cosa") == PermissionLevel.DENY
    assert (
        gate.filter_tools_for_llm([ToolSpec(name="vault_search", description="", parameters={})])
        == []
    )
