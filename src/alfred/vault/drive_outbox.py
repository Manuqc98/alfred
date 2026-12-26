"""Bandeja temporal de adjuntos de Telegram que se pueden subir a Google Drive (ADR-034).

Guarda fuera del vault una copia privada de cada adjunto durante 24 horas y da una referencia
opaca (`adjunto:<id>/<nombre>`). `drive_upload` solo acepta esas referencias o rutas del vault, así
que el LLM nunca maneja rutas del disco.
"""

import logging
import re
import secrets
import shutil
import stat
import time
from pathlib import Path
from typing import Optional

from alfred.vault.capture import _UNSAFE_NAME_CHARS

logger = logging.getLogger("alfred.vault.drive_outbox")

KEEP_SECONDS = 24 * 3600
NAME_MAX_BYTES = 200  # El sistema de ficheros admite 255 por nombre
MAX_FILE_BYTES = 20 * 1024 * 1024
_REFERENCE = re.compile(r"adjunto:([0-9a-f]{8})/([^/\\\x00]{1,255})")


class DriveOutbox:
    """Copias temporales de adjuntos, una por carpeta aleatoria."""

    def __init__(self, directory: Path) -> None:
        self.directory = Path(directory)

    def save(self, filename: str, data: bytes) -> str:
        """Guarda el adjunto, purga los caducados y devuelve su referencia."""
        self.purge()
        name = _UNSAFE_NAME_CHARS.sub("_", Path(filename).name).strip(" ._") or "adjunto"
        path = Path(name)
        suffix = path.suffix if len(path.suffix.encode()) <= 20 else ""
        stem = path.stem.encode()[: NAME_MAX_BYTES - len(suffix.encode())]
        name = stem.decode(errors="ignore") + suffix
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        item_id = secrets.token_hex(4)
        folder = self.directory / item_id
        folder.mkdir(mode=0o700)
        with (folder / name).open("xb") as handle:
            handle.write(data)
        return f"adjunto:{item_id}/{name}"

    def path_for(self, reference: str) -> Path:
        """Fichero de una referencia `adjunto:<8hex>/<nombre>` de esta bandeja.

        Lanza `ValueError` si la referencia no tiene esa forma, sale de la carpeta, no es un
        fichero regular, pasa por un enlace simbólico o supera 20 MB.
        """
        match = _REFERENCE.fullmatch(reference or "")
        if not match or match.group(2) in (".", ".."):
            raise ValueError("Referencia de adjunto no válida.")
        folder = self.directory / match.group(1)
        path = folder / match.group(2)
        try:
            if folder.is_symlink() or not folder.is_dir():
                raise ValueError("El adjunto ya no está en la bandeja.")
            info = path.lstat()
        except OSError:
            raise ValueError("El adjunto ya no está en la bandeja.") from None
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("El adjunto no es un fichero normal.")
        if info.st_size > MAX_FILE_BYTES:
            raise ValueError("El adjunto pasa de 20 MB.")
        if (
            path.resolve().parent != folder.resolve()
            or folder.resolve().parent != self.directory.resolve()
        ):
            raise ValueError("El adjunto queda fuera de la bandeja.")
        return path

    def purge(self, now: Optional[float] = None) -> None:
        """Borra las copias de más de 24 horas. Solo toca carpetas creadas por `save`."""
        if not self.directory.is_dir():
            return
        limit = (now if now is not None else time.time()) - KEEP_SECONDS
        for folder in self.directory.iterdir():
            is_item = len(folder.name) == 8 and all(c in "0123456789abcdef" for c in folder.name)
            if not is_item or folder.is_symlink() or not folder.is_dir():
                continue
            try:
                if folder.stat().st_mtime < limit:
                    shutil.rmtree(folder)
            except OSError as err:
                logger.warning("No se pudo purgar un adjunto temporal (%s).", type(err).__name__)
