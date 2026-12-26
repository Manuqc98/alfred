"""Contexto del Segundo Cerebro (Obsidian Vault) para los turnos de Alfred (ADR-033).

- Fase 1: mapa compacto y cacheado del vault (`VaultMapCache`) para el system prompt.
- Fase 2: prefetch automático ligero por turno (`VaultRetriever`, `LexicalVaultRetriever`,
  `extract_prefetch_query`, `format_vault_hints`) sin gastar llamadas LLM.
"""

import asyncio
import logging
import os
import re
import time
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Optional, Protocol, Sequence, Tuple

logger = logging.getLogger("alfred.vault.context")

DEFAULT_EXCLUDED_DIRS: Tuple[str, ...] = ("99_Templates", "99_Attachments")
MAX_VAULT_NOTE_BYTES: int = 512 * 1024
MAX_VAULT_FILES: int = 5000

_CLOSE_UNTRUSTED_RE = re.compile(r"</?\s*untrusted_external_content[^>]*>", re.IGNORECASE)
_VOICE_PREFIX_RE = re.compile(r"^\[Nota de voz transcrita\]\s*", re.IGNORECASE)
_REPLY_HEADER_RE = re.compile(r"^\[↩️[^\]]*\]\s*", re.MULTILINE)
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_WORD_RE = re.compile(r"[a-z0-9]+", re.IGNORECASE)
_CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-zà-ÿ])(?=[A-ZÀ-Þ])")
_YAML_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*(?:\n|$)", re.DOTALL)

# Palabras vacías y saludos conversacionales que no aportan señal para buscar en el vault
_STOP_WORDS = frozenset(
    {
        "al",
        "alfred",
        "algo",
        "algun",
        "alguna",
        "algunas",
        "alguno",
        "algunos",
        "aqui",
        "asi",
        "aun",
        "bien",
        "buen",
        "buena",
        "buenas",
        "bueno",
        "buenos",
        "cada",
        "como",
        "con",
        "cual",
        "cuales",
        "cuando",
        "cuanta",
        "cuantas",
        "cuanto",
        "cuantos",
        "dale",
        "dar",
        "dato",
        "datos",
        "de",
        "del",
        "desde",
        "dias",
        "dicho",
        "dime",
        "donde",
        "dos",
        "el",
        "ella",
        "ellas",
        "ello",
        "ellos",
        "en",
        "entonces",
        "entre",
        "era",
        "eres",
        "es",
        "esa",
        "esas",
        "ese",
        "eso",
        "esos",
        "esta",
        "estaba",
        "estan",
        "estar",
        "estas",
        "este",
        "esto",
        "estos",
        "estoy",
        "favor",
        "genial",
        "gracias",
        "haber",
        "habia",
        "hace",
        "hacer",
        "hacia",
        "han",
        "has",
        "hasta",
        "hay",
        "he",
        "hecho",
        "hey",
        "hola",
        "hoy",
        "igual",
        "info",
        "informacion",
        "ir",
        "la",
        "las",
        "le",
        "les",
        "listo",
        "lo",
        "los",
        "luego",
        "manana",
        "mas",
        "me",
        "mejor",
        "mi",
        "mira",
        "mis",
        "mucho",
        "muy",
        "nada",
        "necesito",
        "ni",
        "no",
        "noches",
        "nos",
        "o",
        "ok",
        "okay",
        "otra",
        "otro",
        "otros",
        "para",
        "parece",
        "perfecto",
        "pero",
        "poco",
        "podemos",
        "poder",
        "podrias",
        "poner",
        "por",
        "porfa",
        "porque",
        "puede",
        "puedes",
        "puedo",
        "que",
        "quien",
        "quiero",
        "recuerda",
        "saber",
        "saludos",
        "se",
        "sea",
        "ser",
        "si",
        "siempre",
        "sin",
        "sobre",
        "solo",
        "somos",
        "son",
        "soy",
        "su",
        "sus",
        "tal",
        "tambien",
        "tampoco",
        "tardes",
        "te",
        "tema",
        "tengo",
        "tenia",
        "tenias",
        "tiene",
        "tienen",
        "tienes",
        "toda",
        "todas",
        "todo",
        "todos",
        "tu",
        "tus",
        "un",
        "una",
        "unas",
        "uno",
        "unos",
        "vale",
        "vamos",
        "ver",
        "vez",
        "voy",
        "y",
        "ya",
        "yo",
    }
)


@dataclass(frozen=True)
class VaultHit:
    """Resultado de una búsqueda en el vault (léxica, semántica o híbrida)."""

    rel_path: str
    title: str
    snippet: str
    score: float
    heading: str = ""
    match_kind: str = "lexical"


class VaultRetriever(Protocol):
    """Contrato común para motores de búsqueda del vault usados en prefetch y herramientas."""

    async def search(
        self, query: str, *, limit: int = 3, budget_seconds: Optional[float] = None
    ) -> List[VaultHit]:
        """Busca pistas; con `budget_seconds` debe responder dentro de ese plazo total."""
        ...


def sanitize_vault_text(text: str) -> str:
    """Neutraliza etiquetas de cierre y caracteres de control antes de encapsular contenido."""
    cleaned = _CLOSE_UNTRUSTED_RE.sub("[etiqueta-filtrada]", text)
    return cleaned.replace("\x00", "")


def _clean_inline(text: str, max_len: int = 120) -> str:
    no_angles = sanitize_vault_text(text).replace("<", "").replace(">", "")
    collapsed = " ".join(no_angles.split())
    if len(collapsed) <= max_len:
        return collapsed
    return collapsed[: max_len - 1].rstrip() + "…"


def fold_text(text: str) -> str:
    """Minúsculas y sin tildes para comparaciones tolerantes en español."""
    decomposed = unicodedata.normalize("NFKD", text.lower())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def stem_word(word: str) -> str:
    """Raíz aproximada de una palabra en español sin bajar de 4 caracteres."""
    if len(word) <= 4 or not word.isalpha():
        return word
    return word[: max(4, len(word) - (1 if len(word) <= 7 else 2))]


def is_safe_vault_file(path: Path, vault_root: Path) -> bool:
    """Comprueba que `path` existe, es fichero y su destino real permanece dentro del vault."""
    try:
        resolved = path.resolve(strict=True)
    except OSError:
        return False
    if not resolved.is_file():
        return False
    return resolved.is_relative_to(vault_root)


def is_excluded_rel_path(rel: Path, excluded_prefixes: Sequence[Tuple[str, ...]]) -> bool:
    """Descarta rutas ocultas (`.obsidian`, `.git`…) y prefijos configurados."""
    parts = rel.parts
    if any(part.startswith(".") for part in parts):
        return True
    lowered = tuple(part.casefold() for part in parts)
    for prefix in excluded_prefixes:
        if prefix and lowered[: len(prefix)] == prefix:
            return True
    return False


def normalize_excluded_prefixes(
    exclude_dirs: Iterable[str],
) -> Tuple[Tuple[str, ...], ...]:
    prefixes: List[Tuple[str, ...]] = []
    for raw in exclude_dirs:
        parts = tuple(
            p.casefold() for p in Path(raw.strip("/")).parts if p and p not in (".", "..")
        )
        if parts:
            prefixes.append(parts)
    return tuple(dict.fromkeys(prefixes))


def iter_vault_markdown_files(
    vault_root: Path,
    excluded_prefixes: Sequence[Tuple[str, ...]],
) -> Iterator[Tuple[Path, Path]]:
    """Recorre los `.md` del vault podando carpetas ocultas/excluidas y symlinks inseguros."""
    for dirpath, dirnames, filenames in os.walk(vault_root, followlinks=False):
        current = Path(dirpath)
        rel_dir = current.relative_to(vault_root)

        # Poda in-place: evita entrar en .obsidian, .git, 99_Attachments o carpetas excluidas
        kept_dirs: List[str] = []
        for name in sorted(dirnames):
            if name.startswith("."):
                continue
            cand_dir = current / name
            if cand_dir.is_symlink():
                continue
            cand_rel = rel_dir / name if rel_dir != Path(".") else Path(name)
            if is_excluded_rel_path(cand_rel, excluded_prefixes):
                continue
            kept_dirs.append(name)
        dirnames[:] = kept_dirs

        for filename in sorted(filenames):
            if not filename.endswith(".md") or filename.startswith("."):
                continue
            full_path = current / filename
            rel_path = rel_dir / filename if rel_dir != Path(".") else Path(filename)
            if is_excluded_rel_path(rel_path, excluded_prefixes):
                continue
            if not is_safe_vault_file(full_path, vault_root):
                continue
            yield full_path, rel_path


def extract_note_title(path: Path, text: str) -> str:
    """Extrae el título del frontmatter YAML, el primer H1 o el nombre del fichero."""
    fm = _YAML_FRONTMATTER_RE.match(text)
    if fm:
        for line in fm.group(1).splitlines():
            stripped = line.strip()
            if stripped.lower().startswith("title:"):
                val = stripped[6:].strip().strip("\"'")
                if val:
                    return val
    for line in text.splitlines()[:30]:
        stripped = line.strip()
        if stripped.startswith("# "):
            heading = stripped[2:].strip()
            if heading:
                return heading
    return path.stem


def _folder_priority(folder: str) -> Tuple[int, str]:
    """Prioriza raíz, proyectos y áreas activas frente a recursos extensos."""
    if folder == "(raíz)":
        return (0, folder)
    low = folder.casefold()
    if low.startswith("01_"):
        return (1, low)
    if low.startswith("02_"):
        return (2, low)
    if low.startswith("00_"):
        return (3, low)
    return (4, low)


def _group_key(rel: Path) -> str:
    """Agrupa por carpeta hasta profundidad 2 para mantener el mapa legible y compacto."""
    parents = rel.parent.parts
    if not parents or parents == (".",):
        return "(raíz)"
    return "/".join(parents[:2])


class VaultMapCache:
    """Construye y cachea un mapa compacto del vault (.md) para el system prompt.

    Determinista y con TTL para no invalidar la caché implícita de Gemini entre turnos (ADR-014).
    """

    def __init__(
        self,
        vault_path: Path,
        *,
        max_chars: int = 2500,
        ttl_seconds: int = 600,
        exclude_dirs: Sequence[str] = DEFAULT_EXCLUDED_DIRS,
        max_notes_per_folder: int = 10,
    ) -> None:
        self.vault_path = Path(vault_path)
        self.max_chars = max(0, int(max_chars))
        self.ttl_seconds = max(0, int(ttl_seconds))
        self.max_notes_per_folder = max(1, int(max_notes_per_folder))
        self._excluded_prefixes = normalize_excluded_prefixes(exclude_dirs)
        self._cached_text: Optional[str] = None
        self._expires_at: float = 0.0

    def invalidate(self) -> None:
        """Fuerza la regeneración del mapa en la siguiente lectura."""
        self._cached_text = None
        self._expires_at = 0.0

    def get(self, *, now: Optional[float] = None) -> str:
        """Devuelve el mapa compacto del vault (vacío si está desactivado o no existe)."""
        if self.max_chars <= 0:
            return ""
        current = time.monotonic() if now is None else now
        if self._cached_text is not None and self.ttl_seconds > 0 and current < self._expires_at:
            return self._cached_text

        rendered = self._build_map()
        if self.ttl_seconds > 0:
            self._cached_text = rendered
            self._expires_at = current + self.ttl_seconds
        return rendered

    def _build_map(self) -> str:
        try:
            vault_root = self.vault_path.resolve(strict=True)
        except OSError:
            return ""
        if not vault_root.is_dir():
            return ""

        grouped: Dict[str, List[str]] = defaultdict(list)
        total_notes = 0

        for _, rel in iter_vault_markdown_files(vault_root, self._excluded_prefixes):
            if total_notes >= MAX_VAULT_FILES:
                logger.warning("Mapa del vault limitado a %d notas.", MAX_VAULT_FILES)
                break
            total_notes += 1
            group = _group_key(rel)
            if len(rel.parts) > 3:
                label = "/".join(rel.parts[2:]).removesuffix(".md")
            else:
                label = rel.stem
            grouped[group].append(_clean_inline(label, max_len=60))

        if not grouped:
            return ""

        header = f"Mapa del vault ({total_notes} notas .md en {len(grouped)} carpetas):"
        lines: List[str] = [header]
        used = len(header)
        omitted_folders = 0
        sorted_groups = sorted(grouped.keys(), key=_folder_priority)

        for idx, folder in enumerate(sorted_groups):
            notes = sorted(grouped[folder], key=str.casefold)
            shown = notes[: self.max_notes_per_folder]
            extra = len(notes) - len(shown)
            tail = f", … (+{extra})" if extra > 0 else ""
            safe_folder = _clean_inline(folder, max_len=80)
            line = f"- {safe_folder} ({len(notes)}): {', '.join(shown)}{tail}"

            remaining = len(sorted_groups) - idx - 1
            footer_reserve = 70 if remaining > 0 else 0
            if used + 1 + len(line) + footer_reserve > self.max_chars:
                omitted_folders = len(sorted_groups) - idx
                break
            lines.append(line)
            used += 1 + len(line)

        if omitted_folders > 0:
            footer = f"… (+{omitted_folders} carpetas más; usa vault_status_and_index para el árbol completo)"
            if used + 1 + len(footer) <= self.max_chars:
                lines.append(footer)

        return "\n".join(lines)[: self.max_chars]


# ------------------------------------------------------------------
# Fase 2: Prefetch automático por turno (sin LLM)
# ------------------------------------------------------------------


def extract_prefetch_query(user_text: str, *, max_chars: int = 240) -> str:
    """Destila palabras con señal del mensaje del usuario; devuelve '' para saludos o comandos."""
    raw = (user_text or "").strip()
    if not raw or raw.startswith("/"):
        return ""
    cleaned = _VOICE_PREFIX_RE.sub("", raw)
    cleaned = _REPLY_HEADER_RE.sub("", cleaned)
    cleaned = _URL_RE.sub(" ", cleaned)
    folded = fold_text(cleaned)
    tokens = [tok for tok in _WORD_RE.findall(folded) if len(tok) >= 3 and tok not in _STOP_WORDS]
    if not tokens:
        return ""
    # Conserva el texto limpio original (acotado) para beneficiar tanto a léxico como a embeddings
    compact = " ".join(cleaned.split())
    return compact[:max_chars]


def _extract_snippet(lines: Sequence[str], stems: Sequence[str], max_len: int = 220) -> str:
    """Devuelve la línea del cuerpo con más coincidencias o el arranque útil de la nota."""
    body_lines: List[str] = []
    in_fm = False
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if idx == 0 and stripped == "---":
            in_fm = True
            continue
        if in_fm:
            if stripped == "---":
                in_fm = False
            continue
        if not stripped or stripped == "---" or stripped.startswith("# "):
            continue
        body_lines.append(stripped)

    best_line = ""
    best_hits = 0
    for stripped in body_lines:
        folded_line = fold_text(stripped)
        hits = sum(1 for s in stems if s in folded_line)
        if hits > best_hits:
            best_hits = hits
            best_line = stripped
    if best_line:
        return _clean_inline(best_line, max_len=max_len)

    # Sin coincidencia exacta en el cuerpo (p. ej. coincidió en título/ruta): toma primera línea útil
    for stripped in body_lines[:20]:
        if not stripped.startswith("#"):
            return _clean_inline(stripped, max_len=max_len)
    return ""


class LexicalVaultRetriever:
    """Buscador léxico rápido sobre el vault en disco (fallback sin BD ni embeddings)."""

    def __init__(
        self,
        vault_path: Path,
        *,
        exclude_dirs: Sequence[str] = DEFAULT_EXCLUDED_DIRS,
        max_file_bytes: int = MAX_VAULT_NOTE_BYTES,
    ) -> None:
        self.vault_path = Path(vault_path)
        self.max_file_bytes = max_file_bytes
        self._excluded_prefixes = normalize_excluded_prefixes(exclude_dirs)

    async def search(
        self, query: str, *, limit: int = 3, budget_seconds: Optional[float] = None
    ) -> List[VaultHit]:
        if limit <= 0 or not query.strip():
            return []
        return await asyncio.to_thread(self._search_sync, query, limit)

    def _search_sync(self, query: str, limit: int) -> List[VaultHit]:
        try:
            vault_root = self.vault_path.resolve(strict=True)
        except OSError:
            return []
        if not vault_root.is_dir():
            return []

        folded_q = fold_text(query)
        terms = [
            tok for tok in _WORD_RE.findall(folded_q) if len(tok) >= 3 and tok not in _STOP_WORDS
        ]
        if not terms:
            return []
        unique_terms = list(dict.fromkeys(terms))
        stems = list(dict.fromkeys(stem_word(t) for t in unique_terms))
        min_hits = 1 if len(stems) <= 3 else max(2, len(stems) // 2)

        scored: List[VaultHit] = []
        for full_path, rel_path in iter_vault_markdown_files(vault_root, self._excluded_prefixes):
            try:
                if full_path.stat().st_size > self.max_file_bytes:
                    continue
                text = full_path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue

            rel_str = rel_path.as_posix()
            title = extract_note_title(full_path, text)
            folded_body = fold_text(text)
            folded_meta = fold_text(_CAMEL_BOUNDARY_RE.sub(" ", f"{rel_str} {title}"))

            stem_hits = sum(1 for s in stems if s in folded_body or s in folded_meta)
            meta_hits = sum(1 for s in stems if s in folded_meta)
            if stem_hits < min_hits and meta_hits == 0:
                continue

            exact_hits = sum(1 for t in unique_terms if t in folded_body or t in folded_meta)
            coverage = stem_hits / len(stems)
            score = coverage * 2.0 + (exact_hits / len(unique_terms)) + meta_hits * 1.5
            snippet = _extract_snippet(text.splitlines(), stems)
            scored.append(
                VaultHit(
                    rel_path=rel_str,
                    title=_clean_inline(title, max_len=100),
                    snippet=snippet,
                    score=score,
                    match_kind="lexical",
                )
            )

        scored.sort(key=lambda h: (-h.score, h.rel_path))
        return scored[:limit]


def format_vault_hints(hits: Sequence[VaultHit], *, max_chars: int = 1200) -> str:
    """Formatea pistas compactas para el último mensaje del usuario sin volcar notas enteras."""
    if not hits or max_chars <= 0:
        return ""
    header = (
        "Pistas automáticas del Segundo Cerebro (solo extractos; usa `vault_read_note` "
        "si alguna encaja con la consulta):"
    )
    lines: List[str] = [header]
    used = len(header)
    for hit in hits:
        path = _clean_inline(hit.rel_path, max_len=120)
        title = _clean_inline(hit.title, max_len=80)
        heading = f" § {_clean_inline(hit.heading, max_len=60)}" if hit.heading else ""
        snippet = _clean_inline(hit.snippet, max_len=200)
        entry = f"- `{path}` («{title}»{heading})" + (f": {snippet}" if snippet else "")
        if used + 1 + len(entry) > max_chars:
            if len(lines) == 1:
                lines.append(entry[: max(0, max_chars - used - 1)])
            break
        lines.append(entry)
        used += 1 + len(entry)
    return "\n".join(lines)[:max_chars] if len(lines) > 1 else ""
