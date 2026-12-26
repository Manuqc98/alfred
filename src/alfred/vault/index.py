"""Índice híbrido local (SQLite FTS5 + embeddings semánticos con RRF) del Segundo Cerebro (ADR-033).

- Indexa incrementalmente las notas `.md` del vault en `alfred.db` (`vault_files`, `vault_chunks`,
  `vault_chunks_fts`), rechazando symlinks externos y ficheros desmedidos.
- Enmascara cada fragmento con `redact_sensitive_data` ANTES de enviarlo a la API de embeddings.
- Combina ranking léxico (BM25) y semántico (similitud coseno) mediante Reciprocal Rank Fusion.
- Si no hay API key, falla la red o se agota el tiempo límite, degrada limpiamente a FTS5 puro.
"""

import array
import asyncio
import hashlib
import logging
import math
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Protocol, Sequence, Tuple

from google import genai
from google.genai import types

from alfred.memory.db import connect_db
from alfred.security.redaction import redact_sensitive_data
from alfred.vault.context import (
    _STOP_WORDS,
    _WORD_RE,
    _YAML_FRONTMATTER_RE,
    DEFAULT_EXCLUDED_DIRS,
    MAX_VAULT_FILES,
    MAX_VAULT_NOTE_BYTES,
    VaultHit,
    VaultMapCache,
    _clean_inline,
    extract_note_title,
    fold_text,
    iter_vault_markdown_files,
    normalize_excluded_prefixes,
    stem_word,
)

logger = logging.getLogger("alfred.vault.index")

DEFAULT_EMBEDDING_MODEL = "gemini-embedding-001"
DEFAULT_EMBEDDING_DIMENSIONS = 768
DEFAULT_CHUNK_CHARS = 900
DEFAULT_CHUNK_OVERLAP = 120
MAX_CHUNKS_PER_NOTE = 40
MAX_EMBED_INPUT_CHARS = 2000
EMBED_BACKOFF_SECONDS = 300.0
# Parte del plazo total que puede gastar la búsqueda semántica; el resto es margen para fusionar
SEMANTIC_BUDGET_SHARE = 0.8
RRF_K = 60.0

_HEADING_RE = re.compile(r"^(#{1,4})\s+(.+?)\s*$")
_INLINE_TAG_RE = re.compile(r"(?<!\w)#([a-zA-Z0-9_\-/áéíóúÁÉÍÓÚñÑ]+)")


def _escape_like(prefix: str) -> str:
    """Escapa comodines SQL LIKE (`%`, `_`, `\\`) para prefijos de carpeta seguros."""
    return prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@dataclass(frozen=True)
class SyncStats:
    """Resumen numérico de una sincronización léxica del vault (sin rutas ni contenido)."""

    indexed: int = 0
    unchanged: int = 0
    removed: int = 0
    skipped: int = 0


class EmbeddingProvider(Protocol):
    """Proveedor asíncrono de vectores de texto para búsqueda semántica."""

    @property
    def model_name(self) -> str: ...

    @property
    def dimensions(self) -> int: ...

    async def embed_texts(
        self, texts: Sequence[str], *, task_type: str = "RETRIEVAL_DOCUMENT"
    ) -> List[List[float]]: ...


class GeminiEmbeddingProvider:
    """Adaptador ligero sobre `google-genai` (`gemini-embedding-001`, 0 MB de RAM extra)."""

    def __init__(
        self,
        api_key: str,
        *,
        model_name: str = DEFAULT_EMBEDDING_MODEL,
        dimensions: int = DEFAULT_EMBEDDING_DIMENSIONS,
        timeout_ms: int = 15_000,
    ) -> None:
        self._model_name = model_name
        self._dimensions = dimensions
        self._client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(
                timeout=timeout_ms,
                retry_options=types.HttpRetryOptions(attempts=1),
            ),
        )

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def dimensions(self) -> int:
        return self._dimensions

    async def embed_texts(
        self, texts: Sequence[str], *, task_type: str = "RETRIEVAL_DOCUMENT"
    ) -> List[List[float]]:
        if not texts:
            return []
        bounded = [t[:MAX_EMBED_INPUT_CHARS] for t in texts]
        response = await self._client.aio.models.embed_content(
            model=self._model_name,
            contents=bounded,
            config=types.EmbedContentConfig(
                task_type=task_type,
                output_dimensionality=self._dimensions,
            ),
        )
        embeddings = response.embeddings or []
        vectors: List[List[float]] = []
        for item in embeddings:
            vals = list(item.values or [])
            if vals:
                vectors.append([float(v) for v in vals])
        if len(vectors) != len(texts):
            raise ValueError(f"Número inesperado de embeddings ({len(vectors)} != {len(texts)}).")
        return vectors


def pack_vector(values: Sequence[float]) -> bytes:
    """Normaliza a norma L2=1 y serializa como float32 compacto."""
    norm = math.sqrt(sum(v * v for v in values))
    if norm <= 0.0 or not math.isfinite(norm):
        return b""
    inv = 1.0 / norm
    arr = array.array("f", (v * inv for v in values))
    return arr.tobytes()


def _dot_similarities(blobs: Sequence[bytes], query_vec: Sequence[float], dim: int) -> List[float]:
    """Similitud coseno por lotes usando numpy si está disponible, con respaldo en Python puro."""
    if not blobs or dim <= 0:
        return []
    q_norm = math.sqrt(sum(v * v for v in query_vec))
    if q_norm <= 0.0 or not math.isfinite(q_norm):
        return [0.0] * len(blobs)
    q_unit = [v / q_norm for v in query_vec]

    expected_bytes = dim * 4
    valid_indices: List[int] = []
    valid_blobs: List[bytes] = []
    for idx, blob in enumerate(blobs):
        if len(blob) == expected_bytes:
            valid_indices.append(idx)
            valid_blobs.append(blob)

    scores = [0.0] * len(blobs)
    if not valid_blobs:
        return scores

    try:
        import numpy as np

        matrix = np.frombuffer(b"".join(valid_blobs), dtype=np.float32).reshape(
            len(valid_blobs), dim
        )
        q_arr = np.asarray(q_unit, dtype=np.float32)
        dots = (matrix @ q_arr).tolist()
        for idx, sim in zip(valid_indices, dots):
            scores[idx] = float(sim)
        return scores
    except Exception:
        pass

    q_arr_py = array.array("f", q_unit)
    for idx, blob in zip(valid_indices, valid_blobs):
        vec = array.array("f")
        vec.frombytes(blob)
        scores[idx] = float(sum(a * b for a, b in zip(vec, q_arr_py)))
    return scores


def _build_vector_matrix(valid_blobs: Sequence[bytes], dim: int) -> Any:
    """Empaqueta blobs float32 en una matriz numpy contigua (o lista de bytes si falta numpy)."""
    if not valid_blobs or dim <= 0:
        return None
    try:
        import numpy as np

        raw = bytearray(len(valid_blobs) * dim * 4)
        stride = dim * 4
        for idx, blob in enumerate(valid_blobs):
            offset = idx * stride
            raw[offset : offset + stride] = blob
        return np.frombuffer(raw, dtype=np.float32).reshape(len(valid_blobs), dim)
    except Exception:
        return list(valid_blobs)


def _score_cached_vectors(
    matrix_or_blobs: Any,
    query_vec: Sequence[float],
    dim: int,
    indices: Optional[Sequence[int]] = None,
) -> List[float]:
    """Calcula similitud coseno sobre la caché compacta sin copiar ni concatenar blobs."""
    if matrix_or_blobs is None or dim <= 0:
        return []
    count = len(indices) if indices is not None else len(matrix_or_blobs)
    if count == 0:
        return []

    q_norm = math.sqrt(sum(v * v for v in query_vec))
    if q_norm <= 0.0 or not math.isfinite(q_norm):
        return [0.0] * count
    q_unit = [v / q_norm for v in query_vec]

    if isinstance(matrix_or_blobs, list):
        selected = [matrix_or_blobs[i] for i in indices] if indices is not None else matrix_or_blobs
        return _dot_similarities(selected, q_unit, dim)

    import numpy as np

    q_arr = np.asarray(q_unit, dtype=np.float32)
    target = matrix_or_blobs if indices is None else matrix_or_blobs[list(indices)]
    return [float(s) for s in (target @ q_arr).tolist()]


def extract_note_tags(text: str) -> str:
    """Extrae etiquetas del frontmatter YAML y etiquetas inline `#tag` en una cadena limpia."""
    tags: List[str] = []
    fm = _YAML_FRONTMATTER_RE.match(text)
    body = text[fm.end() :] if fm else text
    if fm:
        in_tags = False
        for line in fm.group(1).splitlines():
            stripped = line.strip()
            if stripped.lower().startswith("tags:"):
                rest = stripped[5:].strip()
                if rest.startswith("[") and rest.endswith("]"):
                    for part in rest[1:-1].split(","):
                        clean = part.strip().strip("\"'#")
                        if clean:
                            tags.append(clean)
                    in_tags = False
                elif rest:
                    for part in rest.split(","):
                        clean = part.strip().strip("\"'#")
                        if clean:
                            tags.append(clean)
                    in_tags = False
                else:
                    in_tags = True
            elif in_tags:
                if stripped.startswith("- "):
                    clean = stripped[2:].strip().strip("\"'#")
                    if clean:
                        tags.append(clean)
                elif stripped:
                    in_tags = False

    for match in _INLINE_TAG_RE.findall(body):
        if match and not match.isdigit():
            tags.append(match)
    return " ".join(dict.fromkeys(tags))[:300]


def chunk_markdown(
    text: str,
    *,
    max_chars: int = DEFAULT_CHUNK_CHARS,
    overlap_chars: int = DEFAULT_CHUNK_OVERLAP,
    max_chunks: int = MAX_CHUNKS_PER_NOTE,
) -> List[Tuple[str, str]]:
    """Trocea una nota Markdown por encabezados y párrafos conservando el encabezado activo."""
    fm = _YAML_FRONTMATTER_RE.match(text)
    body = text[fm.end() :] if fm else text

    sections: List[Tuple[str, List[str]]] = []
    current_heading = ""
    current_lines: List[str] = []

    for line in body.splitlines():
        m = _HEADING_RE.match(line)
        if m:
            if any(ln.strip() for ln in current_lines):
                sections.append((current_heading, current_lines))
            current_heading = _clean_inline(m.group(2), max_len=100)
            current_lines = []
        else:
            current_lines.append(line)
    if any(ln.strip() for ln in current_lines):
        sections.append((current_heading, current_lines))

    chunks: List[Tuple[str, str]] = []
    for heading, lines in sections:
        section_text = "\n".join(lines).strip()
        if not section_text:
            continue
        paragraphs = [p.strip() for p in re.split(r"\n\s*\n", section_text) if p.strip()]
        buf = ""
        for para in paragraphs:
            if len(para) > max_chars:
                if buf:
                    chunks.append((heading, buf))
                    buf = ""
                step = max(1, max_chars - overlap_chars)
                for pos in range(0, len(para), step):
                    piece = para[pos : pos + max_chars].strip()
                    if piece:
                        chunks.append((heading, piece))
                    if len(chunks) >= max_chunks:
                        return chunks[:max_chunks]
                continue

            candidate = f"{buf}\n\n{para}" if buf else para
            if len(candidate) <= max_chars:
                buf = candidate
            else:
                if buf:
                    chunks.append((heading, buf))
                tail = buf[-overlap_chars:].strip() if overlap_chars > 0 and buf else ""
                buf = (
                    f"{tail}\n\n{para}" if tail and len(tail) + 2 + len(para) <= max_chars else para
                )
                if len(chunks) >= max_chunks:
                    return chunks[:max_chunks]
        if buf:
            chunks.append((heading, buf))
            if len(chunks) >= max_chunks:
                return chunks[:max_chunks]

    if not chunks:
        fallback = body.strip()[:max_chars]
        if fallback:
            chunks.append(("", fallback))
    return chunks[:max_chunks]


def _normalize_folder_filter(folder: str) -> str:
    """Normaliza un filtro de carpeta relativo; rechaza rutas absolutas o traversal."""
    cleaned = folder.strip().replace("\\", "/").strip("/")
    if not cleaned:
        return ""
    parts = Path(cleaned).parts
    if any(p in ("", ".", "..") or p.startswith(".") for p in parts):
        raise ValueError("Carpeta de búsqueda no permitida.")
    return "/".join(parts)


def _fts_queries(query: str) -> Tuple[str, str, List[str]]:
    """Construye consultas FTS5 seguras (solo tokens alfanuméricos sin operadores inyectables)."""
    folded = fold_text(query)
    raw_tokens = [tok for tok in _WORD_RE.findall(folded) if len(tok) >= 2]
    meaningful = [tok for tok in raw_tokens if len(tok) >= 3 and tok not in _STOP_WORDS]
    tokens = list(dict.fromkeys(meaningful or raw_tokens))[:8]
    if not tokens:
        return "", "", []
    stems = list(dict.fromkeys(stem_word(t) for t in tokens))
    strict_q = " ".join(f"{t}*" for t in tokens)
    broad_q = " OR ".join(f"{s}*" for s in stems)
    return strict_q, broad_q, stems


def _chunk_snippet(content: str, stems: Sequence[str], max_len: int = 220) -> str:
    """Extrae la línea más representativa del fragmento o su inicio."""
    lines = [ln.strip() for ln in content.splitlines() if ln.strip()]
    if stems:
        best_line = ""
        best_hits = 0
        for line in lines:
            folded = fold_text(line)
            hits = sum(1 for s in stems if s in folded)
            if hits > best_hits:
                best_hits = hits
                best_line = line
        if best_line:
            return _clean_inline(best_line, max_len=max_len)
    return _clean_inline(" ".join(lines), max_len=max_len)


class HybridVaultIndex:
    """Índice híbrido local (SQLite FTS5 + embeddings semánticos) que implementa `VaultRetriever`."""

    def __init__(
        self,
        vault_path: Path,
        db_path: Path,
        *,
        embedding_provider: Optional[EmbeddingProvider] = None,
        exclude_dirs: Sequence[str] = DEFAULT_EXCLUDED_DIRS,
        redact_fn: Optional[Callable[[str], str]] = None,
        vault_map: Optional[VaultMapCache] = None,
        sync_ttl_seconds: float = 30.0,
        min_semantic_score: float = 0.55,
        max_file_bytes: int = MAX_VAULT_NOTE_BYTES,
    ) -> None:
        self.vault_path = Path(vault_path)
        self.db_path = Path(db_path)
        self.embedding_provider = embedding_provider
        self._excluded_prefixes = normalize_excluded_prefixes(exclude_dirs)
        self._redact = redact_fn or redact_sensitive_data
        self._vault_map = vault_map
        self.sync_ttl_seconds = max(0.0, float(sync_ttl_seconds))
        self.min_semantic_score = float(min_semantic_score)
        self.max_file_bytes = max_file_bytes
        self._last_sync_at: float = 0.0
        self._embed_backoff_until: float = 0.0
        self._embed_task: Optional[asyncio.Task[int]] = None
        self._sync_lock = asyncio.Lock()
        self._embed_lock = asyncio.Lock()
        self._vec_cache_lock = asyncio.Lock()
        self._vec_cache_key: Optional[Tuple[str, int]] = None
        self._vec_cache_ids: List[int] = []
        self._vec_cache_paths: List[str] = []
        self._vec_cache_matrix: Any = None
        self._vec_cache_loaded: bool = False

    def invalidate_vector_cache(self) -> None:
        """Invalida la caché en memoria de vectores semánticos para forzar su recarga."""
        self._vec_cache_loaded = False
        self._vec_cache_key = None
        self._vec_cache_ids = []
        self._vec_cache_paths = []
        self._vec_cache_matrix = None

    def schedule_embedding_refresh(self, *, max_chunks: int = 5000) -> Optional[asyncio.Task[int]]:
        """Lanza un backfill de embeddings en segundo plano sin solapar tareas activas."""
        if self.embedding_provider is None:
            return None
        if time.monotonic() < self._embed_backoff_until:
            return None
        if self._embed_task is not None and not self._embed_task.done():
            return self._embed_task
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None

        async def _runner() -> int:
            try:
                return await self.sync_embeddings(max_chunks=max_chunks)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "Backfill de embeddings del vault interrumpido (%s).", type(exc).__name__
                )
                return 0

        self._embed_task = loop.create_task(_runner())
        return self._embed_task

    async def close(self) -> None:
        """Cancela limpiamente cualquier tarea de embeddings en segundo plano."""
        task = self._embed_task
        self._embed_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self.invalidate_vector_cache()

    def _scan_disk_metadata(self) -> Dict[str, Tuple[Path, int, int]]:
        """Escanea solo stat() de ficheros .md seguros del vault."""
        try:
            vault_root = self.vault_path.resolve(strict=True)
        except OSError:
            return {}
        if not vault_root.is_dir():
            return {}

        found: Dict[str, Tuple[Path, int, int]] = {}
        for full_path, rel_path in iter_vault_markdown_files(vault_root, self._excluded_prefixes):
            if len(found) >= MAX_VAULT_FILES:
                logger.warning("Índice del vault limitado a %d notas.", MAX_VAULT_FILES)
                break
            try:
                st = full_path.stat()
            except OSError:
                continue
            if st.st_size > self.max_file_bytes:
                continue
            found[rel_path.as_posix()] = (full_path, st.st_mtime_ns, st.st_size)
        return found

    async def sync_lexical(self, *, force: bool = False) -> SyncStats:
        """Sincroniza incrementalmente el índice FTS5 de notas del vault en SQLite."""
        now = time.monotonic()
        if (
            not force
            and self._last_sync_at > 0
            and (now - self._last_sync_at) < self.sync_ttl_seconds
        ):
            return SyncStats()

        async with self._sync_lock:
            now = time.monotonic()
            if (
                not force
                and self._last_sync_at > 0
                and (now - self._last_sync_at) < self.sync_ttl_seconds
            ):
                return SyncStats()

            disk_files = await asyncio.to_thread(self._scan_disk_metadata)
            if not disk_files and not self.vault_path.is_dir():
                self._last_sync_at = time.monotonic()
                return SyncStats()

            indexed = unchanged = removed = skipped = 0
            now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")

            async with connect_db(self.db_path) as db:
                cursor = await db.execute(
                    "SELECT rel_path, mtime_ns, size, content_hash FROM vault_files;"
                )
                existing = {
                    str(row[0]): (int(row[1]), int(row[2]), str(row[3]))
                    for row in await cursor.fetchall()
                }

                # 1. Eliminar notas borradas del disco
                deleted_paths = [p for p in existing if p not in disk_files]
                for rel_path in deleted_paths:
                    c_ids = await db.execute(
                        "SELECT id FROM vault_chunks WHERE rel_path = ?;", (rel_path,)
                    )
                    for (cid,) in await c_ids.fetchall():
                        await db.execute("DELETE FROM vault_chunks_fts WHERE rowid = ?;", (cid,))
                    await db.execute("DELETE FROM vault_chunks WHERE rel_path = ?;", (rel_path,))
                    await db.execute("DELETE FROM vault_files WHERE rel_path = ?;", (rel_path,))
                    removed += 1

                # 2. Insertar o actualizar notas nuevas/modificadas
                for rel_path, (full_path, mtime_ns, size) in disk_files.items():
                    prev = existing.get(rel_path)
                    if prev is not None and prev[0] == mtime_ns and prev[1] == size:
                        unchanged += 1
                        continue

                    try:
                        text = await asyncio.to_thread(
                            full_path.read_text, encoding="utf-8", errors="ignore"
                        )
                    except OSError:
                        skipped += 1
                        continue

                    content_hash = hashlib.sha256(text.encode("utf-8", errors="ignore")).hexdigest()
                    if prev is not None and prev[2] == content_hash:
                        # Solo cambió el mtime sin cambiar contenido: conserva embeddings existentes
                        await db.execute(
                            "UPDATE vault_files SET mtime_ns = ?, size = ?, indexed_at = ? "
                            "WHERE rel_path = ?;",
                            (mtime_ns, size, now_iso, rel_path),
                        )
                        unchanged += 1
                        continue

                    title = _clean_inline(extract_note_title(full_path, text), max_len=120)
                    tags = extract_note_tags(text)
                    chunks = chunk_markdown(text)

                    # Reemplazar chunks y entradas FTS5 de esta nota
                    old_ids = await db.execute(
                        "SELECT id FROM vault_chunks WHERE rel_path = ?;", (rel_path,)
                    )
                    for (cid,) in await old_ids.fetchall():
                        await db.execute("DELETE FROM vault_chunks_fts WHERE rowid = ?;", (cid,))
                    await db.execute("DELETE FROM vault_chunks WHERE rel_path = ?;", (rel_path,))

                    await db.execute(
                        """
                        INSERT INTO vault_files (rel_path, mtime_ns, size, content_hash, title, tags, indexed_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(rel_path) DO UPDATE SET
                            mtime_ns = excluded.mtime_ns,
                            size = excluded.size,
                            content_hash = excluded.content_hash,
                            title = excluded.title,
                            tags = excluded.tags,
                            indexed_at = excluded.indexed_at;
                        """,
                        (rel_path, mtime_ns, size, content_hash, title, tags, now_iso),
                    )
                    searchable_title = f"{title} {tags}".strip() if tags else title
                    for chunk_idx, (heading, content) in enumerate(chunks):
                        ins = await db.execute(
                            """
                            INSERT INTO vault_chunks (rel_path, chunk_index, heading, content)
                            VALUES (?, ?, ?, ?);
                            """,
                            (rel_path, chunk_idx, heading, content),
                        )
                        chunk_id = ins.lastrowid
                        await db.execute(
                            """
                            INSERT INTO vault_chunks_fts (rowid, title, rel_path, heading, content)
                            VALUES (?, ?, ?, ?, ?);
                            """,
                            (chunk_id, searchable_title, rel_path, heading, content),
                        )
                    indexed += 1

                await db.commit()

            self._last_sync_at = time.monotonic()
            if indexed > 0 or removed > 0:
                self.invalidate_vector_cache()
                if self._vault_map is not None:
                    self._vault_map.invalidate()
                logger.info(
                    "Índice del vault sincronizado: %d actualizadas, %d sin cambios, %d borradas.",
                    indexed,
                    unchanged,
                    removed,
                )
            if indexed > 0 and not force:
                self.schedule_embedding_refresh(max_chunks=256)
            return SyncStats(indexed=indexed, unchanged=unchanged, removed=removed, skipped=skipped)

    async def sync_embeddings(self, *, max_chunks: int = 5000, batch_size: int = 32) -> int:
        """Calcula embeddings en lotes para los fragmentos pendientes (siempre redactados)."""
        provider = self.embedding_provider
        if provider is None or max_chunks <= 0 or batch_size <= 0:
            return 0
        if time.monotonic() < self._embed_backoff_until:
            return 0

        async with self._embed_lock:
            model = provider.model_name
            dim = provider.dimensions
            async with connect_db(self.db_path) as db:
                cursor = await db.execute(
                    """
                    SELECT c.id, f.title, c.rel_path, c.heading, c.content
                    FROM vault_chunks c
                    JOIN vault_files f ON f.rel_path = c.rel_path
                    WHERE c.embedding IS NULL
                       OR c.embedding_model IS NULL
                       OR c.embedding_model != ?
                       OR c.embedding_dim != ?
                    ORDER BY c.rel_path, c.chunk_index
                    LIMIT ?;
                    """,
                    (model, dim, max_chunks),
                )
                pending = list(await cursor.fetchall())

            if not pending:
                return 0

            updated = 0
            for start in range(0, len(pending), batch_size):
                batch = pending[start : start + batch_size]
                texts = [
                    self._redact(
                        f"{row[1]} ({row[2]})\n{row[3]}\n{row[4]}"
                        if row[3]
                        else f"{row[1]} ({row[2]})\n{row[4]}"
                    )
                    for row in batch
                ]
                try:
                    vectors = await provider.embed_texts(texts, task_type="RETRIEVAL_DOCUMENT")
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._embed_backoff_until = time.monotonic() + EMBED_BACKOFF_SECONDS
                    logger.warning(
                        "Backfill de embeddings detenido tras %d fragmentos (%s).",
                        updated,
                        type(exc).__name__,
                    )
                    break

                self._embed_backoff_until = 0.0
                packed_rows: List[Tuple[bytes, str, int, int]] = []
                for row, vec in zip(batch, vectors):
                    blob = pack_vector(vec)
                    if blob:
                        packed_rows.append((blob, model, len(vec), int(row[0])))

                if packed_rows:
                    async with connect_db(self.db_path) as db:
                        await db.executemany(
                            """
                            UPDATE vault_chunks
                            SET embedding = ?, embedding_model = ?, embedding_dim = ?
                            WHERE id = ?;
                            """,
                            packed_rows,
                        )
                        await db.commit()
                    self.invalidate_vector_cache()
                    updated += len(packed_rows)

                # Cede el bucle de eventos entre lotes para no bloquear Telegram
                await asyncio.sleep(0.05)

            if updated:
                logger.info(
                    "Embeddings del vault actualizados: %d fragmentos (%s, %dd).",
                    updated,
                    model,
                    dim,
                )
            return updated

    async def _lexical_candidates(
        self, query: str, *, folder_prefix: str, limit: int
    ) -> List[Tuple[int, str, str, str, str, float]]:
        """Devuelve `(chunk_id, rel_path, title, heading, content, bm25)` ordenados por relevancia."""
        strict_q, broad_q, _ = _fts_queries(query)
        if not strict_q:
            return []

        folder_sql = ""
        folder_params: Tuple[Any, ...] = ()
        if folder_prefix:
            folder_sql = "AND (c.rel_path = ? OR c.rel_path LIKE ? ESCAPE '\\')"
            folder_params = (folder_prefix, f"{_escape_like(folder_prefix)}/%")

        sql = f"""
            SELECT c.id, c.rel_path, f.title, c.heading, c.content,
                   bm25(vault_chunks_fts, 4.0, 3.0, 2.0, 1.0) AS rank_score
            FROM vault_chunks_fts
            JOIN vault_chunks c ON c.id = vault_chunks_fts.rowid
            JOIN vault_files f ON f.rel_path = c.rel_path
            WHERE vault_chunks_fts MATCH ?
            {folder_sql}
            ORDER BY rank_score
            LIMIT ?;
        """

        results: List[Tuple[int, str, str, str, str, float]] = []
        seen_ids = set()
        async with connect_db(self.db_path) as db:
            for fts_q in (strict_q, broad_q):
                if not fts_q:
                    continue
                try:
                    cursor = await db.execute(sql, (fts_q, *folder_params, limit))
                    rows = await cursor.fetchall()
                except Exception as exc:
                    logger.warning("Consulta FTS5 del vault omitida (%s).", type(exc).__name__)
                    continue
                for row in rows:
                    cid = int(row[0])
                    if cid in seen_ids:
                        continue
                    seen_ids.add(cid)
                    results.append(
                        (cid, str(row[1]), str(row[2]), str(row[3]), str(row[4]), float(row[5]))
                    )
                if len(results) >= limit or fts_q == broad_q:
                    break
        return results

    async def _load_vector_cache(self, model: str, dim: int) -> Tuple[List[int], List[str], Any]:
        """Carga en caché solo `(id, rel_path, matriz_float32)` sin arrastrar el contenido de las notas."""
        key = (model, dim)
        if self._vec_cache_loaded and self._vec_cache_key == key:
            return self._vec_cache_ids, self._vec_cache_paths, self._vec_cache_matrix

        async with self._vec_cache_lock:
            if self._vec_cache_loaded and self._vec_cache_key == key:
                return self._vec_cache_ids, self._vec_cache_paths, self._vec_cache_matrix

            async with connect_db(self.db_path) as db:
                cursor = await db.execute(
                    """
                    SELECT id, rel_path, embedding
                    FROM vault_chunks
                    WHERE embedding IS NOT NULL
                      AND embedding_model = ?
                      AND embedding_dim = ?;
                    """,
                    (model, dim),
                )
                rows = await cursor.fetchall()

            expected_bytes = dim * 4
            ids: List[int] = []
            paths: List[str] = []
            valid_blobs: List[bytes] = []
            for row in rows:
                blob = bytes(row[2])
                if len(blob) == expected_bytes:
                    ids.append(int(row[0]))
                    paths.append(str(row[1]))
                    valid_blobs.append(blob)

            matrix = await asyncio.to_thread(_build_vector_matrix, valid_blobs, dim)
            self._vec_cache_key = key
            self._vec_cache_ids = ids
            self._vec_cache_paths = paths
            self._vec_cache_matrix = matrix
            self._vec_cache_loaded = True
            return ids, paths, matrix

    async def _semantic_candidates(
        self,
        query: str,
        *,
        folder_prefix: str,
        limit: int,
        timeout_seconds: Optional[float] = None,
    ) -> List[Tuple[int, str, str, str, str, float]]:
        """Devuelve `(chunk_id, rel_path, title, heading, content, cosine_sim)` en dos fases.

        Fase 1: puntúa contra la matriz de vectores en caché (sin leer el contenido de todo el vault).
        Fase 2: recupera título, cabecera y contenido en SQLite únicamente para los `limit` ganadores.
        """
        provider = self.embedding_provider
        if provider is None or limit <= 0 or time.monotonic() < self._embed_backoff_until:
            return []

        model = provider.model_name
        dim = provider.dimensions
        chunk_ids, rel_paths, matrix = await self._load_vector_cache(model, dim)
        if not chunk_ids or matrix is None:
            return []

        indices: Optional[List[int]] = None
        if folder_prefix:
            prefix_slash = f"{folder_prefix}/"
            indices = [
                i
                for i, path in enumerate(rel_paths)
                if path == folder_prefix or path.startswith(prefix_slash)
            ]
            if not indices:
                return []

        redacted_query = self._redact(query)
        try:
            coro = provider.embed_texts([redacted_query], task_type="RETRIEVAL_QUERY")
            vectors = (
                await asyncio.wait_for(coro, timeout=timeout_seconds)
                if timeout_seconds is not None
                else await coro
            )
        except asyncio.TimeoutError:
            self._embed_backoff_until = time.monotonic() + EMBED_BACKOFF_SECONDS
            logger.warning("Búsqueda semántica del vault degradada a léxica (TimeoutError).")
            return []
        except Exception as exc:
            self._embed_backoff_until = time.monotonic() + EMBED_BACKOFF_SECONDS
            logger.warning(
                "Búsqueda semántica del vault degradada a léxica (%s).", type(exc).__name__
            )
            return []

        if not vectors or len(vectors[0]) != dim:
            return []

        sims = await asyncio.to_thread(_score_cached_vectors, matrix, vectors[0], dim, indices)

        scored: List[Tuple[int, str, float]] = []
        if indices is None:
            for cid, rel_path, sim in zip(chunk_ids, rel_paths, sims):
                if sim >= self.min_semantic_score:
                    scored.append((cid, rel_path, float(sim)))
        else:
            for pos, sim in zip(indices, sims):
                if sim >= self.min_semantic_score:
                    scored.append((chunk_ids[pos], rel_paths[pos], float(sim)))

        if not scored:
            return []

        scored.sort(key=lambda item: (-item[2], item[1], item[0]))
        winners = scored[:limit]
        winner_ids = [item[0] for item in winners]
        placeholders = ",".join("?" for _ in winner_ids)

        async with connect_db(self.db_path) as db:
            cursor = await db.execute(
                f"""
                SELECT c.id, c.rel_path, f.title, c.heading, c.content
                FROM vault_chunks c
                JOIN vault_files f ON f.rel_path = c.rel_path
                WHERE c.id IN ({placeholders});
                """,
                winner_ids,
            )
            meta_rows = await cursor.fetchall()

        meta_by_id = {int(r[0]): (str(r[1]), str(r[2]), str(r[3]), str(r[4])) for r in meta_rows}
        results: List[Tuple[int, str, str, str, str, float]] = []
        for cid, _rel_path, sim in winners:
            meta = meta_by_id.get(cid)
            if meta is not None:
                results.append((cid, meta[0], meta[1], meta[2], meta[3], sim))
        return results

    async def search(
        self,
        query: str,
        *,
        limit: int = 3,
        folder: str = "",
        mode: str = "hybrid",
        semantic_timeout_seconds: Optional[float] = 2.0,
        budget_seconds: Optional[float] = None,
    ) -> List[VaultHit]:
        """Busca en el índice híbrido (FTS5 + embeddings con RRF), degradando a FTS5 si falla.

        `budget_seconds` es el plazo total de quien llama (prefetch): la parte semántica solo
        dispone de lo que quede tras la léxica, para devolver al menos los resultados FTS5.
        """
        if limit <= 0 or not query.strip():
            return []
        started = time.monotonic()

        folder_prefix = _normalize_folder_filter(folder)
        await self.sync_lexical()

        pool_size = max(limit * 4, 15)
        lex_rows: List[Tuple[int, str, str, str, str, float]] = []
        sem_rows: List[Tuple[int, str, str, str, str, float]] = []

        if mode in ("hybrid", "lexical"):
            lex_rows = await self._lexical_candidates(
                query, folder_prefix=folder_prefix, limit=pool_size
            )
        semantic_timeout = semantic_timeout_seconds
        if budget_seconds is not None:
            remaining = budget_seconds * SEMANTIC_BUDGET_SHARE - (time.monotonic() - started)
            semantic_timeout = (
                remaining if semantic_timeout is None else min(semantic_timeout, remaining)
            )
        if mode in ("hybrid", "semantic") and (semantic_timeout is None or semantic_timeout > 0):
            sem_rows = await self._semantic_candidates(
                query,
                folder_prefix=folder_prefix,
                limit=pool_size,
                timeout_seconds=semantic_timeout,
            )

        if not lex_rows and not sem_rows:
            return []

        _, _, stems = _fts_queries(query)

        # Fusión RRF por chunk y deduplicación por nota (nos quedamos con el mejor chunk por ruta)
        chunk_meta: Dict[int, Tuple[str, str, str, str]] = {}
        lex_rank: Dict[int, int] = {}
        sem_rank: Dict[int, int] = {}
        sem_sim: Dict[int, float] = {}

        for rank, row in enumerate(lex_rows, start=1):
            cid = row[0]
            chunk_meta[cid] = (row[1], row[2], row[3], row[4])
            lex_rank[cid] = rank

        for rank, row in enumerate(sem_rows, start=1):
            cid = row[0]
            chunk_meta.setdefault(cid, (row[1], row[2], row[3], row[4]))
            sem_rank[cid] = rank
            sem_sim[cid] = row[5]

        best_by_path: Dict[str, VaultHit] = {}
        for cid, (rel_path, title, heading, content) in chunk_meta.items():
            in_lex = cid in lex_rank
            in_sem = cid in sem_rank
            rrf = (1.0 / (RRF_K + lex_rank[cid]) if in_lex else 0.0) + (
                1.0 / (RRF_K + sem_rank[cid]) if in_sem else 0.0
            )
            # Pequeño empujón por similitud coseno alta para desempatar resultados puramente semánticos
            if in_sem:
                rrf += sem_sim[cid] * 0.005

            if in_lex and in_sem:
                kind = "hybrid"
            elif in_sem:
                kind = "semantic"
            else:
                kind = "lexical"

            hit = VaultHit(
                rel_path=rel_path,
                title=_clean_inline(title, max_len=100),
                heading=_clean_inline(heading, max_len=80),
                snippet=_chunk_snippet(content, stems if in_lex else ()),
                score=round(rrf, 5),
                match_kind=kind,
            )
            prev = best_by_path.get(rel_path)
            if prev is None or hit.score > prev.score:
                best_by_path[rel_path] = hit

        ranked = sorted(best_by_path.values(), key=lambda h: (-h.score, h.rel_path))
        return ranked[:limit]

    async def stats(self) -> Dict[str, Any]:
        """Contadores numéricos del estado del índice (sin contenido ni rutas)."""
        model = self.embedding_provider.model_name if self.embedding_provider else None
        async with connect_db(self.db_path) as db:
            c1 = await db.execute("SELECT COUNT(*) FROM vault_files;")
            files_row = await c1.fetchone()
            c2 = await db.execute("SELECT COUNT(*) FROM vault_chunks;")
            chunks_row = await c2.fetchone()
            if model:
                c3 = await db.execute(
                    "SELECT COUNT(*) FROM vault_chunks WHERE embedding IS NOT NULL AND embedding_model = ?;",
                    (model,),
                )
                emb_row = await c3.fetchone()
                embedded = int(emb_row[0]) if emb_row else 0
            else:
                embedded = 0
        return {
            "total_files": int(files_row[0]) if files_row else 0,
            "total_chunks": int(chunks_row[0]) if chunks_row else 0,
            "embedded_chunks": embedded,
            "embedding_model": model,
        }
