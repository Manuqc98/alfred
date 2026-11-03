"""Escritura append-only en el vault de Obsidian para capturas rápidas."""

import logging
import re
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Dict, Iterable, List, Optional
from zoneinfo import ZoneInfo

import yaml

from alfred.config import get_config_path

logger = logging.getLogger("alfred.vault.capture")

_HASHTAG_REGEX = re.compile(r"(?<!\w)#[\wáéíóúñü\-]+", re.IGNORECASE)
_LIST_MARKERS = ("- ", "* ", "> ")


def load_capture_routes(config_path: Optional[Path] = None) -> Dict[str, str]:
    """Carga el mapa hashtag → nota desde config/capture_routes.yaml (vacío si no existe)."""
    path = config_path or get_config_path("capture_routes.yaml")
    if not path.exists():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        return {str(k).lower(): str(v) for k, v in (data.get("routes") or {}).items()}
    except Exception as e:
        logger.error("Error leyendo rutas de captura '%s': %s", path, e)
        return {}


class VaultWriter:
    """Añade contenido al final de notas del vault sin sobrescribir nunca nada.

    Como escribe sin confirmación, solo admite como destino la carpeta del inbox, las notas
    asociadas a hashtags en `capture_routes.yaml` y las notas extra indicadas (p. ej. la de
    lectura). Para cualquier otra nota están `vault_write_note` / `obsidian_append_content`,
    que pasan por el Permission Gate.
    """

    def __init__(
        self,
        vault_path: Path,
        inbox_template: str = "00_Inbox/{date}.md",
        routes: Optional[Dict[str, str]] = None,
        timezone: str = "Europe/Madrid",
        extra_notes: Iterable[str] = (),
    ) -> None:
        self.vault_path = Path(vault_path)
        self.inbox_template = inbox_template
        self.routes = routes if routes is not None else load_capture_routes()
        self.tz = ZoneInfo(timezone)
        self.inbox_dir = PurePosixPath(inbox_template).parent
        self.allowed_notes = {PurePosixPath(n) for n in (*self.routes.values(), *extra_notes)}

    def _check_allowed(self, relative: str) -> None:
        rel = PurePosixPath(relative.strip())
        if rel in self.allowed_notes or self.inbox_dir in rel.parents:
            return
        raise ValueError(
            f"Sin confirmación solo se puede añadir al inbox ({self.inbox_dir}/) o a las notas de "
            "captura configuradas. Para otras notas usa vault_write_note u obsidian_append_content."
        )

    def resolve(self, relative_path: str) -> Path:
        """Resuelve una ruta relativa dentro del vault rechazando path traversal y carpetas ocultas."""
        rel = relative_path.strip()
        if Path(rel).is_absolute():
            raise ValueError("Usa una ruta relativa al vault.")
        if not rel.lower().endswith(".md"):
            raise ValueError("Solo se puede escribir en notas Markdown (.md).")
        root = self.vault_path.resolve()
        target = (root / rel).resolve()
        if target != root and root not in target.parents:
            raise ValueError("La ruta queda fuera del vault.")
        if any(part.startswith(".") for part in target.relative_to(root).parts):
            raise ValueError("No se permite escribir en carpetas ocultas del vault.")
        return target

    def route_for(self, text: str) -> Optional[str]:
        for tag in _HASHTAG_REGEX.findall(text):
            route = self.routes.get(tag.lower())
            if route:
                return route
        return None

    def inbox_path(self, now: Optional[datetime] = None) -> str:
        current = now or datetime.now(self.tz)
        return self.inbox_template.format(date=current.strftime("%Y-%m-%d"))

    def append(self, text: str, note: Optional[str] = None, now: Optional[datetime] = None) -> str:
        """Añade `text` a `note` (o a la nota de su hashtag, o a la nota diaria del inbox).

        Devuelve la ruta relativa de la nota escrita.
        """
        content = text.strip()
        if not content:
            raise ValueError("El texto a guardar está vacío.")
        if not self.vault_path.is_dir():
            raise ValueError(f"El vault no existe en '{self.vault_path}'.")

        current = now or datetime.now(self.tz)
        explicit = bool(note and note.strip())
        relative = (
            note.strip()
            if explicit and note
            else (self.route_for(content) or self.inbox_path(current))
        )
        target = self.resolve(relative)
        self._check_allowed(str(target.relative_to(self.vault_path.resolve())))

        if explicit or content.startswith(_LIST_MARKERS):
            entry = content if content.startswith(_LIST_MARKERS) else f"- {content}"
        else:
            entry = f"- {current.strftime('%H:%M')} {content}"

        target.parent.mkdir(parents=True, exist_ok=True)
        prefix = ""
        if not target.exists():
            prefix = f"# {target.stem}\n\n"
        elif not target.read_text(encoding="utf-8").endswith("\n"):
            prefix = "\n"
        with target.open("a", encoding="utf-8") as fh:
            fh.write(f"{prefix}{entry}\n")

        written = str(target.relative_to(self.vault_path.resolve()))
        logger.info("Captura añadida a '%s' (%d caracteres).", written, len(entry))
        return written

    def pending_items(self, relative_path: str, limit: int = 15) -> List[str]:
        """Devuelve las casillas sin marcar (`- [ ]`) de una nota, las más recientes al final."""
        try:
            target = self.resolve(relative_path)
            lines = target.read_text(encoding="utf-8").splitlines()
        except (ValueError, FileNotFoundError):
            return []
        items = [ln.strip()[6:].strip() for ln in lines if ln.strip().startswith("- [ ]")]
        return items[-limit:]
