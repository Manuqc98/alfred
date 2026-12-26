"""Ficheros Markdown de Alfred en el vault, editables por el usuario.

USER.md y MEMORY.md son la memoria a largo plazo; HEARTBEAT.md y VENCIMIENTOS.md, las listas que
revisa el motor proactivo.
"""

import logging
import re
from pathlib import Path
from typing import Dict

logger = logging.getLogger("alfred.memory.longterm")

MEMORY_FILES: Dict[str, str] = {
    "user": "USER.md",
    "memory": "MEMORY.md",
}
HEARTBEAT_FILE = "HEARTBEAT.md"
DUE_DATES_FILE = "VENCIMIENTOS.md"

_TEMPLATES: Dict[str, str] = {
    "USER.md": (
        "# Perfil del usuario (Alfred)\n\n"
        "<!-- Alfred lee este fichero en cada conversación. Edítalo libremente: nombre, trabajo, "
        "rutina, preferencias de formato y rutas útiles del vault. -->\n\n"
    ),
    "MEMORY.md": (
        "# Memoria de Alfred\n\n"
        "<!-- Hechos duraderos que Alfred ha aprendido. Puede añadir, corregir o borrar líneas. -->\n\n"
    ),
    HEARTBEAT_FILE: (
        "# Checklist del heartbeat\n\n"
        "<!-- Alfred revisa esta lista cada HEARTBEAT_INTERVAL_MINUTES en horario despierto y "
        "solo escribe si algo requiere atención. No recuerda eventos de Google Calendar ni "
        "tareas de Google Tasks: ya avisa Google y el Morning Briefing los resume. Si todos los "
        "puntos citan gmail_list_unread y no hay correos sin leer, ni siquiera consulta al LLM. "
        "-->\n\n"
        "- Correos sin leer importantes que requieran respuesta o acción hoy (gmail_list_unread).\n"
    ),
    DUE_DATES_FILE: (
        "# Vencimientos\n\n"
        "<!-- Alfred revisa esta lista cada hora y avisa por Telegram 30, 7 y 1 días antes de cada "
        "fecha, y el mismo día. Una línea por vencimiento:\n\n"
        "- AAAA-MM-DD | Qué vence | anual | avisar 30, 7, 1\n\n"
        "«anual» (se repite cada año) y «avisar …» (otros días de antelación) son opcionales. "
        "Las líneas marcadas con [x] se ignoran. -->\n\n"
    ),
}


# Vencimiento añadido por código: fecha ISO y un título de letras, números, espacios, . y -
_DUE_LINE = re.compile(r"- \d{4}-\d{2}-\d{2} \| [\w][\w .\-]{0,99}(?: \| anual)?")


def _due_identity(line: str) -> str:
    """«fecha | título» de una línea de vencimiento, sin opciones ni espacios sobrantes."""
    fields = [field.strip() for field in line.strip().split("|")]
    return " | ".join(fields[:2]).lower()


class LongTermMemory:
    """Gestiona los ficheros de memoria persistente de Alfred dentro del vault."""

    def __init__(self, vault_path: Path, alfred_dir: str, max_chars: int = 2500) -> None:
        self.vault_path = Path(vault_path)
        self.base_dir = self.vault_path / alfred_dir
        self.max_chars = max_chars

    def ensure_files(self) -> None:
        """Crea la carpeta y las plantillas si no existen (nunca sobrescribe)."""
        if not self.vault_path.is_dir():
            logger.warning(
                "Vault no encontrado en '%s'; memoria a largo plazo desactivada.", self.vault_path
            )
            return
        self.base_dir.mkdir(parents=True, exist_ok=True)
        for filename, template in _TEMPLATES.items():
            target = self.base_dir / filename
            if not target.exists():
                target.write_text(template, encoding="utf-8")
                logger.info("Creado fichero de memoria '%s'.", target)

    def _path(self, key: str) -> Path:
        if key not in MEMORY_FILES:
            raise ValueError(f"Fichero de memoria desconocido '{key}'. Usa 'user' o 'memory'.")
        return self.base_dir / MEMORY_FILES[key]

    def _read_file(self, path: Path) -> str:
        try:
            return path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return ""

    def read(self, key: str) -> str:
        return self._read_file(self._path(key))

    def read_heartbeat(self) -> str:
        return self._read_file(self.base_dir / HEARTBEAT_FILE)

    def read_due_dates(self) -> str:
        return self._read_file(self.base_dir / DUE_DATES_FILE)

    def add_due_date(self, line: str) -> bool:
        """Añade una línea de vencimiento a VENCIMIENTOS.md (ADR-035). False si ya estaba.

        Solo añade al final y solo una línea con la forma `- AAAA-MM-DD | título` y un título en
        texto plano: quien llama la compone en código tras la confirmación del usuario.
        """
        if not _DUE_LINE.fullmatch(line):
            raise ValueError("Línea de vencimiento no válida.")
        path = self.base_dir / DUE_DATES_FILE
        if path.is_symlink() or not self.base_dir.is_dir():
            raise ValueError("El fichero de vencimientos no está disponible.")
        current = self._read_file(path)
        # Mismo vencimiento = misma fecha y título, aunque cambien las opciones (`| anual`…)
        wanted = _due_identity(line)
        if any(_due_identity(existing) == wanted for existing in current.splitlines()):
            return False
        prefix = "" if not current or current.endswith("\n") else "\n"
        with path.open("a", encoding="utf-8") as handle:
            handle.write(f"{prefix}{line}\n")
        return True

    def _write_checked(self, key: str, content: str) -> str:
        if len(content) > self.max_chars:
            return (
                f"Error: {MEMORY_FILES[key]} superaría el límite ({len(content)}/{self.max_chars} "
                "caracteres). Consolida primero entradas con memory_replace o memory_remove."
            )
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return f"OK: {MEMORY_FILES[key]} actualizado ({len(content)}/{self.max_chars} caracteres)."

    def add(self, key: str, text: str) -> str:
        entry = " ".join(text.split())
        if not entry:
            return "Error: el texto a memorizar está vacío."
        current = self.read(key) or _TEMPLATES[MEMORY_FILES[key]]
        if entry in current:
            return f"Sin cambios: esa información ya estaba en {MEMORY_FILES[key]}."
        if not current.endswith("\n"):
            current += "\n"
        return self._write_checked(key, f"{current}- {entry}\n")

    def replace(self, key: str, old_text: str, new_text: str) -> str:
        current = self.read(key)
        occurrences = current.count(old_text) if old_text else 0
        if occurrences == 0:
            return f"Error: no se encontró el texto indicado en {MEMORY_FILES[key]}."
        if occurrences > 1:
            return "Error: el texto aparece varias veces; usa un fragmento más específico."
        return self._write_checked(key, current.replace(old_text, " ".join(new_text.split()), 1))

    def remove(self, key: str, text: str) -> str:
        current = self.read(key)
        lines = current.splitlines(keepends=True)
        matches = [i for i, line in enumerate(lines) if text and text in line]
        if not matches:
            return f"Error: no se encontró ninguna línea con ese texto en {MEMORY_FILES[key]}."
        if len(matches) > 1:
            return "Error: varias líneas coinciden; usa un fragmento más específico."
        del lines[matches[0]]
        return self._write_checked(key, "".join(lines))

    def restore(self, key: str, content: str) -> str:
        """Restaura exactamente el contenido previo de USER.md o MEMORY.md (botón «Deshacer»)."""
        path = self._path(key)
        if content:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        elif path.exists():
            path.unlink()
        return f"OK: {MEMORY_FILES[key]} restaurado."
