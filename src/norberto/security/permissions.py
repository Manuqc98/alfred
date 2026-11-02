"""Controlador y verificador de permisos de ejecución para herramientas MCP."""

import logging
from enum import Enum
from pathlib import Path
from typing import Dict, List, Optional
import yaml

from norberto.config import get_config_path
from norberto.llm.types import ToolSpec

logger = logging.getLogger("norberto.security.permissions")


class PermissionLevel(str, Enum):
    """Niveles de autorización para las herramientas del sistema."""

    AUTO = "auto"                         # 🟢 Lectura libre sin confirmación
    CONFIRM = "confirm"                   # 🟡 Mutaciones y syncs (1 toque)
    CONFIRM_DESTRUCTIVE = "confirm_destructive"  # 🟠 Borrado irreversible (2 toques destacados)
    DENY = "deny"                         # 🔴 Oculto y bloqueado para el LLM


class PermissionGate:
    """Motor de validación de permisos basado en config/permissions.yaml."""

    def __init__(self, config_path: Optional[Path] = None) -> None:
        self.config_path = config_path or get_config_path("permissions.yaml")
        self._rules: Dict[str, PermissionLevel] = {}
        self._is_loaded: bool = False
        self.reload()

    def reload(self) -> None:
        """Carga o recarga las reglas desde el archivo YAML."""
        if not self.config_path.exists():
            logger.error(
                "CRÍTICO: No se encontró el archivo de permisos '%s'. "
                "Política fail-closed activada: todas las herramientas quedan bloqueadas (DENY).",
                self.config_path,
            )
            self._rules = {}
            self._is_loaded = False
            return

        try:
            with open(self.config_path, "r", encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}
            raw_tools = data.get("tools", {})
            self._rules = {
                name: PermissionLevel(level.lower())
                for name, level in raw_tools.items()
                if level.lower() in [p.value for p in PermissionLevel]
            }
            self._is_loaded = True
            logger.info("Permission Gate cargado con %d reglas configuradas desde '%s'.", len(self._rules), self.config_path)
        except Exception as e:
            logger.error("Error al parsear '%s': %s. Activando fail-closed.", self.config_path, e)
            self._rules = {}
            self._is_loaded = False

    def get_level(self, tool_name: str) -> PermissionLevel:
        """Devuelve el nivel de permiso de una herramienta.
        
        Si el archivo de permisos no se pudo cargar, actúa en modo fail-closed (DENY).
        Si el archivo cargó pero la herramienta no está listada, aplica CONFIRM por defecto.
        """
        if not self._is_loaded:
            return PermissionLevel.DENY
        return self._rules.get(tool_name, PermissionLevel.CONFIRM)

    def is_allowed_for_llm(self, tool_name: str) -> bool:
        """Determina si la herramienta puede exponerse en el schema del LLM."""
        return self.get_level(tool_name) != PermissionLevel.DENY

    def filter_tools_for_llm(self, tools: List[ToolSpec]) -> List[ToolSpec]:
        """Filtra una lista de ToolSpec excluyendo aquellas con nivel DENY."""
        allowed: List[ToolSpec] = []
        for tool in tools:
            if self.is_allowed_for_llm(tool.name):
                allowed.append(tool)
            else:
                logger.debug("Herramienta '%s' bloqueada (DENY). No se expone al LLM.", tool.name)
        return allowed
