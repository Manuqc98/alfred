"""Escritura append-only en el vault de Obsidian para capturas rápidas."""

import logging
import os
import re
from datetime import date, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Dict, Iterable, List, Optional
from zoneinfo import ZoneInfo

import yaml

from alfred.config import get_config_path

logger = logging.getLogger("alfred.vault.capture")

_HASHTAG_REGEX = re.compile(r"(?<!\w)#[\wáéíóúñü\-]+", re.IGNORECASE)
_LIST_MARKERS = ("- ", "* ", "> ")
_ARCHIVE_INDEX_LINE = re.compile(
    r"- \d{4}-\d{2}-\d{2} \| [\w ]{1,40} \| [\w .\-]{1,200} \| (?:\d{1,7},\d{2} €)? \|"
    r"(?: https://drive\.google\.com/[^\s\"'<>|]{1,275})?"
)


def _ends_with_newline(path: Path) -> bool:
    """Comprueba en O(1) si un fichero termina en salto de línea (o está vacío)."""
    with path.open("rb") as fh:
        fh.seek(0, os.SEEK_END)
        if fh.tell() == 0:
            return True
        fh.seek(-1, os.SEEK_END)
        return fh.read(1) == b"\n"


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

    Única excepción (ADR-022): el planificador de gimnasio añade su plan a la nota
    `Planificacion_Semana_AAAA-MM-DD_a_AAAA-MM-DD.md` de `plan_dir`, y solo con `append_plan_note`.
    """

    def __init__(
        self,
        vault_path: Path,
        inbox_template: str = "00_Inbox/{date}.md",
        routes: Optional[Dict[str, str]] = None,
        timezone: str = "Europe/Madrid",
        extra_notes: Iterable[str] = (),
        plan_dir: Optional[str] = None,
        archive_index_note: str = "",
    ) -> None:
        self.vault_path = Path(vault_path)
        self.inbox_template = inbox_template
        self.routes = routes if routes is not None else load_capture_routes()
        self.tz = ZoneInfo(timezone)
        self.inbox_dir = PurePosixPath(inbox_template).parent
        self.allowed_notes = {PurePosixPath(n) for n in (*self.routes.values(), *extra_notes)}
        self.plan_dir = plan_dir.strip().strip("/") if plan_dir and plan_dir.strip() else None
        # Índice de documentos archivados (ADR-035): fuera de `allowed_notes`, así que
        # `vault_append` no puede escribir en él; solo `append_archive_index`
        self.archive_index_note = (archive_index_note or "").strip()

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
        elif not _ends_with_newline(target):
            prefix = "\n"
        with target.open("a", encoding="utf-8") as fh:
            fh.write(f"{prefix}{entry}\n")

        written = str(target.relative_to(self.vault_path.resolve()))
        logger.info("Captura añadida a '%s' (%d caracteres).", written, len(entry))
        return written

    def plan_note_path(self, monday: date) -> str:
        if not self.plan_dir:
            raise ValueError("No hay carpeta para los planes de gimnasio (GYM_PLAN_DIR).")
        sunday = monday + timedelta(days=6)
        return (
            f"{self.plan_dir}/Planificacion_Semana_{monday.isoformat()}_a_{sunday.isoformat()}.md"
        )

    def append_plan_note(self, monday: date, markdown: str) -> str:
        """Añade el plan de la semana a su nota (la crea con su frontmatter si no existe).

        Devuelve la ruta relativa. Como el resto de VaultWriter, nunca sobrescribe.
        """
        content = markdown.strip()
        if not content:
            raise ValueError("El plan a guardar está vacío.")
        if not self.vault_path.is_dir():
            raise ValueError(f"El vault no existe en '{self.vault_path}'.")
        target = self.resolve(self.plan_note_path(monday))
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            prefix = "\n" if _ends_with_newline(target) else "\n\n"
        else:
            label = f"{monday:%d/%m}–{monday + timedelta(days=6):%d/%m}"
            prefix = (
                "---\n"
                f'title: "Planificación de la semana {label}"\n'
                f"date: {monday.isoformat()}\n"
                "category: Gym\n"
                "tags: [gym, hevy, planificacion]\n"
                'source: "Planificador de Alfred (Hevy + Google Calendar)"\n'
                "---\n\n"
                f"# Planificación de la semana {label}\n\n"
            )
        with target.open("a", encoding="utf-8") as fh:
            fh.write(f"{prefix}{content}\n")
        written = str(target.relative_to(self.vault_path.resolve()))
        logger.info("Plan de gimnasio añadido a '%s' (%d caracteres).", written, len(content))
        return written

    def append_archive_index(self, line: str) -> Optional[str]:
        """Añade una línea al índice de `#archivar` tras una subida confirmada (ADR-035).

        Solo con `ARCHIVE_INDEX_NOTE` configurada; la línea la compone el código y se vuelve a
        validar aquí. La nota tiene que estar dentro del vault, sin enlaces simbólicos en la ruta,
        y se crea con su cabecera si no existe. Devuelve la ruta escrita o None si está apagado.
        """
        if not self.archive_index_note:
            return None
        if not _ARCHIVE_INDEX_LINE.fullmatch(line):
            raise ValueError("Línea de índice no válida.")
        target = self.resolve(self.archive_index_note)
        root = self.vault_path.resolve()
        # Si la ruta tal cual no coincide con la resuelta, pasa por un enlace simbólico (o por «..»)
        if root / self.archive_index_note.strip() != target:
            raise ValueError("La nota del índice no puede pasar por enlaces simbólicos.")
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            prefix = "" if _ends_with_newline(target) else "\n"
        else:
            prefix = (
                "# Documentos archivados en Drive\n\n"
                "Fecha | Carpeta | Nombre | Importe | Enlace\n\n"
            )
        with target.open("a", encoding="utf-8") as fh:
            fh.write(f"{prefix}{line}\n")
        written = str(target.relative_to(root))
        logger.info("Índice de documentos archivados actualizado en '%s'.", written)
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


EXTRACT_SUFFIXES = frozenset({".pdf", ".csv", ".xlsx", ".xls"})
_UNSAFE_NAME_CHARS = re.compile(r"[^\w.\- ]+", re.UNICODE)


class ExtractStore:
    """Guarda en la carpeta de extractos del vault los documentos financieros que envía el usuario.

    Es la única escritura binaria sin confirmación: solo ocurre cuando el usuario manda el
    fichero con `#extracto`, solo en esa carpeta, solo con extensiones de extracto y sin
    sobrescribir nunca (si el nombre existe, se añade la fecha y hora).
    """

    def __init__(
        self, vault_path: Path, extracts_dir: str, timezone: str = "Europe/Madrid"
    ) -> None:
        self.vault_path = Path(vault_path)
        self.extracts_dir = extracts_dir
        self.tz = ZoneInfo(timezone)

    def directory(self) -> Path:
        rel = self.extracts_dir.strip()
        if Path(rel).is_absolute():
            raise ValueError("La carpeta de extractos debe ser relativa al vault.")
        root = self.vault_path.resolve()
        target = (root / rel).resolve()
        if root not in target.parents:
            raise ValueError("La carpeta de extractos queda fuera del vault.")
        if any(part.startswith(".") for part in target.relative_to(root).parts):
            raise ValueError("La carpeta de extractos no puede estar oculta.")
        return target

    def save(self, filename: str, data: bytes, now: Optional[datetime] = None) -> Path:
        name = _UNSAFE_NAME_CHARS.sub("_", Path(filename).name).strip(" ._") or "extracto"
        suffix = Path(name).suffix.lower()
        if suffix not in EXTRACT_SUFFIXES:
            raise ValueError(
                f"Solo guardo extractos {', '.join(sorted(EXTRACT_SUFFIXES))}; no {suffix or 'sin extensión'}."
            )
        folder = self.directory()
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / name
        if target.exists():
            stamp = (now or datetime.now(self.tz)).strftime("%Y%m%d-%H%M%S")
            target = folder / f"{Path(name).stem}_{stamp}{suffix}"
        with target.open("xb") as handle:  # "x": nunca sobrescribe
            handle.write(data)
        logger.info("Extracto guardado en la carpeta de extractos (%d bytes).", len(data))
        return target
