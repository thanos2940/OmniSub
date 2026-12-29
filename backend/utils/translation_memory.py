"""
Translation Memory — Vector-backed subtitle translation cache.

Stores source->target pairs with embeddings for semantic retrieval.
High-similarity matches bypass the LLM entirely, saving API calls.
Lower-similarity matches serve as few-shot examples in the prompt.

Uses LanceDB (file-based, no server) for vector storage and
ONNX Runtime (``all-MiniLM-L6-v2``) for embedding generation.
"""

from collections import OrderedDict
import hashlib
import threading
import logging
import os
from pathlib import Path
import warnings
from typing import Any, Iterable, List, Dict, Optional, Set, Tuple
from datetime import datetime, timedelta

import numpy as np

from utils.paths import TRANSLATION_MEMORY_DIR as TM_DIR
from utils.text_normalize import strip_subtitle_markup

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Singleton embedding model cache
# ---------------------------------------------------------------------------

_EMBEDDER_CACHE: Dict[str, object] = {}


def _similarity(hit: Dict) -> float:
    """Cosine similarity of a search hit. The embeddings are normalized and LanceDB's ``_distance`` is the
    squared L2 distance, so cos = 1 - d / 2. (Squaring it again, as before, rated a line with cosine 0.85 at
    0.955, enough for exact reuse.)"""
    d = hit.get("_distance", 4.0)
    return max(0.0, min(1.0, 1.0 - float(d) / 2.0))


def _normalize_line(text: str) -> str:
    """Canonical form for exact-match comparison and hashing: strip subtitle markup, casefold, alphanumeric tokens separated by single spaces."""
    stripped = strip_subtitle_markup(text or "")
    return " ".join("".join(ch if ch.isalnum() else " " for ch in stripped.casefold()).split())


def _clean_for_embedding(text: str) -> str:
    """Strip subtitle markup and collapse whitespace before vector encoding.

    Preserves letter case and punctuation so semantic embeddings reflect
    sentence structure. Falls back to ``(text or "").strip()`` when stripping
    markup leaves no visible characters so ``embedder.encode`` never receives
    empty text for non-empty input.
    """
    raw = (text or "").strip()
    if not raw:
        return ""
    cleaned = " ".join(strip_subtitle_markup(raw).split())
    return cleaned if cleaned else raw


def _same_line(a: str, b: str) -> bool:
    """The same subtitle line, give or take case, spacing and punctuation: what exact reuse may copy."""
    norm_a = _normalize_line(a)
    return bool(norm_a) and norm_a == _normalize_line(b)


def _normalize_speaker(speaker: Optional[str]) -> str:
    """Canonical speaker key matching get_exact_matches() speaker comparison."""
    return str(speaker or "").strip().lower()


def _sql_quote(value: str) -> str:
    """Escape a string literal for LanceDB SQL filter predicates."""
    return "'" + str(value).replace("'", "''") + "'"


def _delete_matching_rows(
    table,
    hash_char_pairs: List[Tuple[str, Optional[str]]],
    *,
    auto_only: bool,
) -> None:
    """Delete rows matching specific (source_hash, raw_character) pairs in batches."""
    if not hash_char_pairs:
        return
    hashes_by_char: Dict[Optional[str], List[str]] = {}
    for h, raw_char in hash_char_pairs:
        hashes_by_char.setdefault(raw_char, []).append(h)

    for raw_char, hashes in hashes_by_char.items():
        unique_hashes = list(dict.fromkeys(hashes))
        char_clause = "character IS NULL" if raw_char is None else f"character = {_sql_quote(raw_char)}"
        auto_clause = " AND is_user_edited = false" if auto_only else ""
        for start in range(0, len(unique_hashes), _HASH_FILTER_CHUNK_SIZE):
            chunk = unique_hashes[start : start + _HASH_FILTER_CHUNK_SIZE]
            hash_list = ", ".join(f"'{h}'" for h in chunk)
            try:
                table.delete(f"source_hash IN ({hash_list}) AND {char_clause}{auto_clause}")
            except Exception:
                pass  # Table may be empty or filter syntax may vary


def _table_names(db) -> List[str]:
    """The table names of a LanceDB connection. ``list_tables()`` gives a plain list in older LanceDB and a
    paged response (``.tables``) in newer ones, where ``name in db.list_tables()`` is always False: every
    fresh connection then missed the table, so reuse, examples, stats and clearing found nothing."""
    try:
        listing = db.list_tables()
    except AttributeError:
        return list(db.table_names())
    tables = getattr(listing, "tables", listing)
    return list(tables or [])
_EMBEDDING_CACHE_MAX_ENTRIES = 16_384
_EMBEDDING_VECTOR_CACHE: "OrderedDict[str, np.ndarray]" = OrderedDict()
_EMBEDDING_CACHE_LOCK = threading.Lock()
_GLOBAL_TM_CACHE: Dict[Tuple[str, Optional[str]], "TranslationMemory"] = {}
_GLOBAL_TM_CACHE_LOCK = threading.Lock()
_HASH_FILTER_CHUNK_SIZE = 200
_VECTOR_SEARCH_BATCH_SIZE = 512
_VECTOR_SEARCH_COLUMNS = ["source", "target", "episode", "is_user_edited", "character", "_distance"]
_VECTOR_SEARCH_BATCH_COLUMNS = [*_VECTOR_SEARCH_COLUMNS, "query_index"]
WHOLE_EPISODE_TM_SEARCH_CAP = 64


def sample_lines_for_few_shot(
    indices: List[int],
    max_lines: int = WHOLE_EPISODE_TM_SEARCH_CAP,
) -> List[int]:
    """Deterministically sample up to ``max_lines`` evenly spaced indices for whole-episode TM prefetch.

    Whole-episode prompts keep at most five few-shot examples, so querying every cue
    in a 1,200-line episode wastes embedding and vector-search work. Evenly spaced
    sampling preserves deterministic coverage across the entire episode while leaving
    episodes at or below ``max_lines`` untouched.
    """
    if max_lines <= 0 or len(indices) <= max_lines:
        return list(indices)
    if max_lines == 1:
        return [indices[0]]
    step = (len(indices) - 1) / (max_lines - 1)
    return [indices[round(k * step)] for k in range(max_lines)]


def _search_table_vectors(
    table,
    embeddings: np.ndarray,
    top_k: int,
    label: str,
) -> Dict[int, List[Dict]]:
    """Run batched, column-projected LanceDB vector search with safe per-line fallback.

    Executes native LanceDB batch vector queries (chunked by ``_VECTOR_SEARCH_BATCH_SIZE``)
    selecting only required metadata columns plus ``_distance`` (and ``query_index`` for
    multi-vector batches), omitting the 384-float ``vector`` column. If a lightweight test
    double does not support batch query arrays, ``.select()``, or ``query_index``, falls
    back cleanly to the sequential per-line query path.
    """
    emb_array = np.asarray(embeddings)
    n_queries = len(emb_array)
    if n_queries == 0:
        return {}

    hits_by_idx: Dict[int, List[Dict]] = {}
    try:
        for start in range(0, n_queries, _VECTOR_SEARCH_BATCH_SIZE):
            chunk = emb_array[start : start + _VECTOR_SEARCH_BATCH_SIZE]
            if len(chunk) == 1:
                query = table.search(chunk[0].tolist())
                if hasattr(query, "select"):
                    query = query.select(_VECTOR_SEARCH_COLUMNS)
                rows = query.limit(top_k).to_list()
                if rows:
                    hits_by_idx[start] = list(rows)
            else:
                query = table.search(chunk)
                if hasattr(query, "select"):
                    query = query.select(_VECTOR_SEARCH_BATCH_COLUMNS)
                rows = query.limit(top_k).to_list()
                for hit in rows:
                    qi = hit.get("query_index")
                    if qi is None:
                        raise ValueError("Batch vector search response missing query_index")
                    local_idx = int(qi)
                    if 0 <= local_idx < len(chunk):
                        hits_by_idx.setdefault(start + local_idx, []).append(hit)
        return hits_by_idx
    except Exception as batch_err:
        logger.debug(f"{label} TM batch vector search unavailable, falling back to per-line: {batch_err}")

    fallback_hits: Dict[int, List[Dict]] = {}
    for u_idx, emb in enumerate(emb_array):
        try:
            rows = (
                table.search(emb.tolist())
                .limit(top_k)
                .to_list()
            )
            if rows:
                fallback_hits[u_idx] = list(rows)
        except Exception as e:
            logger.debug(f"{label} TM search error for unique line {u_idx}: {e}")
    return fallback_hits


def _tm_db_path(project_name: str, lang_code: Optional[str]) -> Path:
    """Return the LanceDB directory path for ``(project_name, lang_code)`` without creating it."""
    norm_lang = lang_code.lower() if lang_code else None
    if norm_lang:
        return TM_DIR / f"{project_name}_{norm_lang}"
    return TM_DIR / project_name


def _open_existing_table(db_path: Path, table_name: str = "translations"):
    """Open an existing LanceDB table read-only without creating missing directories.

    Returns ``None`` if the directory or table does not exist or cannot be read.
    """
    try:
        if not db_path.is_dir():
            return None
        import lancedb
        db = lancedb.connect(str(db_path))
        if table_name not in _table_names(db):
            return None
        return db.open_table(table_name)
    except Exception as e:
        logger.debug(f"TM read-only table open skipped for {db_path}: {e}")
        return None


def _get_global_shared_tm(embedder_model: str, lang_code: Optional[str]) -> "TranslationMemory":
    """Return a cached global_shared TranslationMemory for (embedder_model, lang_code)."""
    norm_lang = lang_code.lower() if lang_code else None
    key = (embedder_model, norm_lang)
    expected_path = _tm_db_path("global_shared", norm_lang)
    with _GLOBAL_TM_CACHE_LOCK:
        cached = _GLOBAL_TM_CACHE.get(key)
        if cached is not None and cached._db_path == expected_path:
            return cached
        instance = TranslationMemory("global_shared", embedder_model, lang_code=norm_lang)
        _GLOBAL_TM_CACHE[key] = instance
        return instance


def _fetch_user_edited_hashes(table, hashes: List[str]) -> set:
    """Return the subset of ``hashes`` that already have an ``is_user_edited = true`` row.

    Falls back to an empty set if the table does not support scalar filtering
    (e.g. lightweight test doubles implementing only ``add`` and ``delete``).
    """
    if not hashes or not hasattr(table, "search"):
        return set()
    unique_hashes = list(dict.fromkeys(hashes))
    protected: set = set()
    for start in range(0, len(unique_hashes), _HASH_FILTER_CHUNK_SIZE):
        chunk = unique_hashes[start : start + _HASH_FILTER_CHUNK_SIZE]
        hash_list = ", ".join(f"'{h}'" for h in chunk)
        try:
            query = table.search().where(f"source_hash IN ({hash_list}) AND is_user_edited = true")
            if hasattr(query, "select"):
                query = query.select(["source_hash"])
            rows = query.to_list()
            for row in rows:
                h = row.get("source_hash")
                if h:
                    protected.add(h)
        except Exception:
            return set()
    return protected


def _query_rows_by_hashes(table, hashes: List[str]) -> Optional[List[Dict]]:
    """Fetch rows matching ``source_hash IN (...)`` via batched scalar filtering.

    Returns ``None`` if the table does not support scalar filtering so the caller
    can fall back safely.
    """
    if not hashes:
        return []
    if not hasattr(table, "search"):
        return None
    collected: List[Dict] = []
    cols = ["source_hash", "source", "target", "episode", "is_user_edited", "character"]
    for start in range(0, len(hashes), _HASH_FILTER_CHUNK_SIZE):
        chunk = hashes[start : start + _HASH_FILTER_CHUNK_SIZE]
        hash_list = ", ".join(f"'{h}'" for h in chunk)
        try:
            query = table.search().where(f"source_hash IN ({hash_list})")
            if hasattr(query, "select"):
                query = query.select(cols)
            collected.extend(query.to_list())
        except Exception:
            return None
    return collected


def _download_hub_file(repo_id: str, filename: str) -> str:
    """Fetch a model file from the local HF Hub cache first, falling back to online."""
    from huggingface_hub import hf_hub_download

    try:
        return hf_hub_download(repo_id=repo_id, filename=filename, local_files_only=True)
    except Exception:
        return hf_hub_download(repo_id=repo_id, filename=filename, local_files_only=False)


class OnnxMiniLMEmbedder:
    """Lightweight ONNX Runtime embedder for ``all-MiniLM-L6-v2`` (384-dim unit vectors)."""

    EMBEDDING_DIM = 384
    BATCH_SIZE = 64

    def __init__(
        self,
        model_name: str = "all-MiniLM-L6-v2",
        *,
        session=None,
        tokenizer=None,
    ):
        self.model_name = model_name
        repo_id = model_name if "/" in model_name else f"sentence-transformers/{model_name}"

        if tokenizer is None:
            from tokenizers import Tokenizer

        if session is None:
            import onnxruntime as ort

        if tokenizer is None:
            tokenizer_path = _download_hub_file(repo_id, "tokenizer.json")
            tokenizer = Tokenizer.from_file(tokenizer_path)
            tokenizer.enable_truncation(max_length=256)
            tokenizer.enable_padding(pad_id=0, pad_token="[PAD]")
        self._tokenizer = tokenizer

        if session is None:
            model_path = _download_hub_file(repo_id, "onnx/model.onnx")
            cpu_threads = max(1, min(2, (os.cpu_count() or 4) // 2))
            sess_options = ort.SessionOptions()
            sess_options.intra_op_num_threads = cpu_threads
            sess_options.inter_op_num_threads = 1

            available = ort.get_available_providers()
            providers = [
                p for p in ("DmlExecutionProvider", "CUDAExecutionProvider", "CPUExecutionProvider")
                if p in available
            ] or ["CPUExecutionProvider"]
            session = ort.InferenceSession(model_path, sess_options=sess_options, providers=providers)
            logger.info(
                f"Loaded ONNX embedding model '{repo_id}' with providers={providers} (threads={cpu_threads})."
            )
        self._session = session
        self._input_names = {inp.name for inp in self._session.get_inputs()}

    def encode(
        self,
        texts: List[str],
        show_progress_bar: bool = False,
        normalize_embeddings: bool = True,
    ) -> np.ndarray:
        """Encode texts into 384-dim float32 embeddings using mean pooling over attention_mask."""
        if isinstance(texts, str):
            texts = [texts]
        if not texts:
            return np.empty((0, self.EMBEDDING_DIM), dtype=np.float32)

        batches: List[np.ndarray] = []
        for start in range(0, len(texts), self.BATCH_SIZE):
            batch_texts = texts[start : start + self.BATCH_SIZE]
            encoded = self._tokenizer.encode_batch(batch_texts)
            input_ids = np.array([enc.ids for enc in encoded], dtype=np.int64)
            attention_mask = np.array([enc.attention_mask for enc in encoded], dtype=np.int64)

            feed = {}
            if "input_ids" in self._input_names:
                feed["input_ids"] = input_ids
            if "attention_mask" in self._input_names:
                feed["attention_mask"] = attention_mask
            if "token_type_ids" in self._input_names:
                feed["token_type_ids"] = np.array([enc.type_ids for enc in encoded], dtype=np.int64)

            token_embeddings = np.asarray(self._session.run(None, feed)[0], dtype=np.float32)
            mask = attention_mask.astype(np.float32)[..., None]
            summed = np.sum(token_embeddings * mask, axis=1)
            counts = np.clip(np.sum(mask, axis=1), a_min=1e-9, a_max=None)
            pooled = (summed / counts).astype(np.float32)

            if normalize_embeddings:
                norms = np.clip(np.linalg.norm(pooled, axis=1, keepdims=True), a_min=1e-12, a_max=None)
                pooled = (pooled / norms).astype(np.float32)

            batches.append(pooled)

        return np.vstack(batches) if len(batches) > 1 else batches[0]


def get_embedder(model_name: str = "all-MiniLM-L6-v2"):
    """Load or retrieve a cached ONNX MiniLM embedder.

    The ONNX model loads once per process. All TM instances share it.
    """
    if model_name not in _EMBEDDER_CACHE:
        try:
            os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
            os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
            warnings.filterwarnings("ignore", message=".*unauthenticated requests to the HF Hub.*")

            _EMBEDDER_CACHE[model_name] = OnnxMiniLMEmbedder(model_name=model_name)
        except ImportError:
            logger.warning(
                "onnxruntime/tokenizers/huggingface_hub not installed. "
                "TM semantic search will be unavailable. "
                "Install with: pip install onnxruntime tokenizers huggingface_hub"
            )
            return None
    return _EMBEDDER_CACHE[model_name]


def encode_texts_cached(embedder, texts: List[str]) -> np.ndarray:
    """Encode texts into normalized embedding vectors with bounded LRU RAM caching.

    Identical subtitle lines across episodes are served from memory instantly
    with zero CPU/GPU encoding overhead. Uncached lines are encoded in a single batch.
    """
    if not texts:
        return np.array([])

    cached_vectors: Dict[int, np.ndarray] = {}
    uncached_indices_by_hash: Dict[str, List[int]] = {}
    uncached_hashes: List[str] = []
    uncached_texts: List[str] = []

    with _EMBEDDING_CACHE_LOCK:
        for i, t in enumerate(texts):
            h = _text_hash(t)
            if h in _EMBEDDING_VECTOR_CACHE:
                if isinstance(_EMBEDDING_VECTOR_CACHE, OrderedDict):
                    _EMBEDDING_VECTOR_CACHE.move_to_end(h)
                cached_vectors[i] = _EMBEDDING_VECTOR_CACHE[h]
            else:
                if h not in uncached_indices_by_hash:
                    uncached_indices_by_hash[h] = [i]
                    uncached_hashes.append(h)
                    uncached_texts.append(_clean_for_embedding(t))
                else:
                    uncached_indices_by_hash[h].append(i)

    if uncached_texts:
        new_embeddings = embedder.encode(
            uncached_texts,
            show_progress_bar=False,
            normalize_embeddings=True,
        )
        with _EMBEDDING_CACHE_LOCK:
            for h, vec in zip(uncached_hashes, new_embeddings):
                _EMBEDDING_VECTOR_CACHE[h] = vec
                if isinstance(_EMBEDDING_VECTOR_CACHE, OrderedDict):
                    _EMBEDDING_VECTOR_CACHE.move_to_end(h)
                    while len(_EMBEDDING_VECTOR_CACHE) > _EMBEDDING_CACHE_MAX_ENTRIES:
                        _EMBEDDING_VECTOR_CACHE.popitem(last=False)
                for idx in uncached_indices_by_hash[h]:
                    cached_vectors[idx] = vec

    result_list = [cached_vectors[i] for i in range(len(texts))]
    return np.array(result_list)


def _legacy_text_hash(text: str) -> str:
    """Legacy content hash over raw stripped/lowercased text (pre-normalization format)."""
    return hashlib.sha256((text or "").strip().lower().encode("utf-8")).hexdigest()[:16]


def _legacy_pre_markup_text_hash(text: str) -> str:
    """Legacy normalized hash computed before subtitle markup stripping."""
    norm = " ".join("".join(ch if ch.isalnum() else " " for ch in (text or "").casefold()).split())
    key = norm if norm else (text or "").strip().lower()
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def _text_hash(text: str) -> str:
    """Stable content hash for deduplication and normalized exact-match lookup.

    Hashes the normalized form from ``_normalize_line`` when non-empty, falling back
    to ``text.strip().lower()`` for punctuation-only lines so they do not collide.
    """
    norm = _normalize_line(text)
    key = norm if norm else (text or "").strip().lower()
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def _all_text_hashes(text: str) -> Tuple[str, ...]:
    """Return current and legacy content hashes for ``text`` without duplicates."""
    return tuple(dict.fromkeys((
        _text_hash(text),
        _legacy_pre_markup_text_hash(text),
        _legacy_text_hash(text),
    )))


# ---------------------------------------------------------------------------
# TranslationMemory
# ---------------------------------------------------------------------------

class TranslationMemory:
    """Per-project translation memory backed by LanceDB.

    Each project gets its own LanceDB directory under ``translation_memory/``.
    Records contain the source text, target text, an embedding vector,
    and metadata (episode, character, whether it was user-edited, etc.).
    """

    TABLE_NAME = "translations"
    EMBEDDING_DIM = 384  # all-MiniLM-L6-v2 output dimension
    OPTIMIZE_EVERY_WRITES = 10
    _writes_since_optimize: Dict[str, int] = {}

    def __init__(
        self,
        project_name: str,
        embedder_model: str = "all-MiniLM-L6-v2",
        lang_code: Optional[str] = None,
    ):
        self._project = project_name
        self._lang_code = lang_code.lower() if lang_code else None
        self._db_path = _tm_db_path(project_name, self._lang_code)
        self._db_path.mkdir(parents=True, exist_ok=True)
        self._embedder_model = embedder_model
        self._db = None
        self._table = None
        self._source_hash_indexed = False

    # -- lazy init ----------------------------------------------------------

    def _get_db(self):
        if self._db is None:
            import lancedb
            self._db = lancedb.connect(str(self._db_path))
        return self._db

    def _ensure_source_hash_index(self, table) -> None:
        """Best-effort BTREE scalar index on ``source_hash`` (once per table lifecycle)."""
        if table is None or self._source_hash_indexed:
            return
        has_create_index = hasattr(table, "create_index")
        has_create_scalar = hasattr(table, "create_scalar_index")
        if not has_create_index and not has_create_scalar:
            self._source_hash_indexed = True
            return
        try:
            if hasattr(table, "list_indices"):
                for idx in table.list_indices() or ():
                    cols = getattr(idx, "columns", None)
                    if cols is None and isinstance(idx, dict):
                        cols = idx.get("columns")
                    if cols and "source_hash" in cols:
                        self._source_hash_indexed = True
                        return
            if has_create_index:
                from lancedb.index import BTree
                table.create_index("source_hash", config=BTree(), replace=False)
            else:
                table.create_scalar_index("source_hash", index_type="BTREE", replace=False)
            self._source_hash_indexed = True
        except Exception as e:
            logger.debug(f"TM [{self._project}]: source_hash scalar index skipped ({e})")
            self._source_hash_indexed = True

    def _get_table(self):
        """Return the translations table, or None if it doesn't exist yet."""
        if self._table is None:
            db = self._get_db()
            if self.TABLE_NAME in _table_names(db):
                self._table = db.open_table(self.TABLE_NAME)
                self._ensure_source_hash_index(self._table)
        return self._table

    def _reopen_table(self):
        """Force a fresh connection + direct table open.

        Defeats a stale cached table listing: when a *concurrent* writer creates the
        table after this instance connected, our connection's ``list_tables()`` view
        can be stale, so ``_get_table()`` returns None. Reconnecting and opening the
        table directly reads current on-disk state. Returns the table, or None if it
        genuinely does not exist.
        """
        self._db = None
        self._table = None
        self._source_hash_indexed = False
        db = self._get_db()
        try:
            self._table = db.open_table(self.TABLE_NAME)
            self._ensure_source_hash_index(self._table)
        except Exception:
            self._table = None
        return self._table

    def _get_embedder(self):
        return get_embedder(self._embedder_model)

    def _resolve_ancestor_projects(self) -> List[str]:
        """Walk ``parent_project`` links upward while ``inherit_tm`` is not False.

        Returns ancestor project names in closest-first order ``[parent, grandparent, ...]``.
        Uses a visited set to terminate safely on self-parenting or multi-hop cycles.
        """
        if not self._project or self._project == "global_shared":
            return []

        from utils import storage

        ancestors: List[str] = []
        visited: Set[str] = {self._project}
        current = self._project

        while True:
            try:
                meta = storage.load_project_metadata(current)
            except Exception as e:
                logger.debug(f"TM [{self._project}]: metadata lookup failed for {current!r}: {e}")
                break
            if not isinstance(meta, dict):
                break
            settings = meta.get("settings")
            if isinstance(settings, dict) and settings.get("inherit_tm", True) is False:
                break
            parent_name = meta.get("parent_project")
            if not parent_name or not isinstance(parent_name, str):
                break
            if parent_name == "global_shared" or parent_name in visited:
                break
            visited.add(parent_name)
            ancestors.append(parent_name)
            current = parent_name

        return ancestors

    def _get_ancestor_tables(self) -> List[Tuple[str, Any]]:
        """Open existing ancestor TM tables for the same ``lang_code`` in chain order.

        Never creates directories on disk and skips missing, empty, or unreadable tables.
        """
        tables: List[Tuple[str, Any]] = []
        for ancestor_name in self._resolve_ancestor_projects():
            db_path = _tm_db_path(ancestor_name, self._lang_code)
            tbl = _open_existing_table(db_path, self.TABLE_NAME)
            if tbl is not None:
                tables.append((ancestor_name, tbl))
        return tables

    # -- write --------------------------------------------------------------

    def add_translations(
        self,
        source_lines: List[str],
        target_lines: List[str],
        episode_name: str,
        character: str = "",
        is_user_edited: bool = False,
        characters: Optional[List[str]] = None,
        episodes: Optional[List[str]] = None,
        episode_names: Optional[List[str]] = None,
    ) -> int:
        """Store translated pairs with embeddings.

        Deduplicates by normalized source text hash and speaker so distinct
        speakers keep separate entries for the same line. User edits always
        overwrite matching entries for that speaker, while automatic writes
        preserve existing ``is_user_edited = true`` rows.

        Returns the number of records added/updated.
        """
        embedder = self._get_embedder()
        if embedder is None:
            return 0

        from utils.text_normalize import sanitize_translation_text
        # Filter out empty pairs, sanitize target translations, and deduplicate by
        # (normalized source hash, speaker) within the batch so frame-by-frame ASS
        # signs/karaoke don't explode LanceDB size while distinct speakers stay separate.
        dedup_pairs: Dict[Tuple[str, str], Tuple[str, str, str, str]] = {}
        legacy_hashes_by_key: Dict[Tuple[str, str], set] = {}
        default_char = str(character or "").strip()
        default_episode = str(episode_name or "")
        effective_episodes = episode_names if episode_names is not None else episodes
        for idx, (src, tgt) in enumerate(zip(source_lines, target_lines)):
            s_clean = (src or "").strip()
            t_clean = sanitize_translation_text(
                (tgt or "").strip(),
                source_text=s_clean,
                target_lang_code=self._lang_code
            )
            if s_clean and t_clean:
                if characters is not None and idx < len(characters):
                    row_char = str(characters[idx] or "").strip()
                else:
                    row_char = default_char
                if effective_episodes is not None and idx < len(effective_episodes):
                    row_episode = str(effective_episodes[idx] or "").strip() or default_episode
                else:
                    row_episode = default_episode
                norm_h = _text_hash(s_clean)
                speaker_key = _normalize_speaker(row_char)
                dedup_key = (norm_h, speaker_key)
                dedup_pairs[dedup_key] = (s_clean, t_clean, row_char, row_episode)
                legacy_hashes_by_key.setdefault(dedup_key, set()).update((
                    _legacy_pre_markup_text_hash(s_clean),
                    _legacy_text_hash(s_clean),
                ))
        candidates = [
            (norm_h, speaker_key, s_clean, t_clean, row_char, row_episode)
            for (norm_h, speaker_key), (s_clean, t_clean, row_char, row_episode) in dedup_pairs.items()
        ]
        if not candidates:
            return 0

        def _candidate_hashes_for(norm_h: str, speaker_key: str) -> List[str]:
            return list(dict.fromkeys((norm_h, *sorted(legacy_hashes_by_key.get((norm_h, speaker_key), ())))))

        def _build_records(selected_candidates: List[Tuple[str, str, str, str, str, str]]) -> List[Dict]:
            sources = [c[2] for c in selected_candidates]
            embeddings = encode_texts_cached(embedder, sources)
            now = datetime.now().isoformat()
            built = []
            for (norm_h, _sp_key, src, tgt, row_char, row_episode), emb in zip(selected_candidates, embeddings):
                built.append({
                    "source_hash": norm_h,
                    "source": src,
                    "target": tgt,
                    "vector": emb.tolist(),
                    "episode": row_episode,
                    "character": row_char,
                    "is_user_edited": is_user_edited,
                    "timestamp": now,
                })
            return built

        db = self._get_db()
        created = False
        table = None
        records: Optional[List[Dict]] = None

        if self.TABLE_NAME not in _table_names(db):
            records = _build_records(candidates)
            try:
                # create_table writes `records` as the initial data.
                table = db.create_table(self.TABLE_NAME, data=records)
                created = True
                self._ensure_source_hash_index(table)
            except Exception as e:
                if "already exists" not in str(e).lower():
                    raise
                # Lost a concurrent create race (another episode created the table
                # after we connected). Our cached table listing is stale — reopen on
                # a fresh connection and append below.
                table = self._reopen_table()
        else:
            table = self._get_table()

        if table is None:
            # Defensive: a stale table listing on this connection. Force a fresh
            # reopen rather than calling .add on None.
            table = self._reopen_table()
        if table is None:
            raise RuntimeError(
                f"TM [{self._project}]: table '{self.TABLE_NAME}' could not be opened "
                "for write (concurrent-create race did not resolve)."
            )
        self._table = table

        records_to_add: List[Dict] = []
        if created:
            records_to_add = records or []
        else:
            all_hashes = list(dict.fromkeys(
                h
                for norm_h, sp_key, *_ in candidates
                for h in _candidate_hashes_for(norm_h, sp_key)
            ))
            existing_rows = _query_rows_by_hashes(table, all_hashes)

            if is_user_edited:
                # User edits overwrite existing entries for matching (source_hash, speaker)
                # without clobbering other speakers' entries for the same line.
                if records is None:
                    records = _build_records(candidates)
                records_to_add = records
                if existing_rows is not None:
                    existing_chars: Dict[Tuple[str, str], set] = {}
                    for row in existing_rows:
                        h = row.get("source_hash")
                        if h:
                            existing_chars.setdefault(
                                (h, _normalize_speaker(row.get("character"))), set()
                            ).add(row.get("character"))
                    delete_pairs: List[Tuple[str, Optional[str]]] = []
                    for norm_h, sp_key, *_ in candidates:
                        for h in _candidate_hashes_for(norm_h, sp_key):
                            for raw_char in existing_chars.get((h, sp_key), ()):
                                delete_pairs.append((h, raw_char))
                    _delete_matching_rows(table, delete_pairs, auto_only=False)
                else:
                    for start in range(0, len(all_hashes), _HASH_FILTER_CHUNK_SIZE):
                        chunk = all_hashes[start : start + _HASH_FILTER_CHUNK_SIZE]
                        try:
                            hash_list = ", ".join(f"'{h}'" for h in chunk)
                            table.delete(f"source_hash IN ({hash_list})")
                        except Exception:
                            pass  # Table may be empty or filter syntax may vary
                table.add(records_to_add)
            else:
                # Automatic writes deduplicate by (source_hash, speaker) without deleting
                # other speakers, overwriting existing user-edited rows, or re-writing
                # unchanged automatic rows.
                if existing_rows is not None:
                    protected_pairs = {
                        (row.get("source_hash"), _normalize_speaker(row.get("character")))
                        for row in existing_rows
                        if row.get("source_hash") and row.get("is_user_edited")
                    }
                    auto_rows_by_pair: Dict[Tuple[str, str], List[Dict]] = {}
                    for row in existing_rows:
                        h = row.get("source_hash")
                        if h and not row.get("is_user_edited"):
                            auto_rows_by_pair.setdefault(
                                (h, _normalize_speaker(row.get("character"))), []
                            ).append(row)

                    candidates_to_add: List[Tuple[str, str, str, str, str, str]] = []
                    for cand in candidates:
                        norm_h, sp_key, _src, tgt, _row_char, _row_episode = cand
                        cand_hashes = _candidate_hashes_for(norm_h, sp_key)
                        if any((h, sp_key) in protected_pairs for h in cand_hashes):
                            continue
                        matching_auto_rows: List[Dict] = []
                        for h in cand_hashes:
                            matching_auto_rows.extend(auto_rows_by_pair.get((h, sp_key), ()))
                        if matching_auto_rows and all(
                            row.get("source_hash") == norm_h and row.get("target") == tgt
                            for row in matching_auto_rows
                        ):
                            continue
                        candidates_to_add.append(cand)

                    if not candidates_to_add:
                        return 0

                    if records is None:
                        records_to_add = _build_records(candidates_to_add)
                    else:
                        keep_keys = {(c[0], c[1]) for c in candidates_to_add}
                        records_to_add = [
                            r for r in records
                            if (r["source_hash"], _normalize_speaker(r.get("character"))) in keep_keys
                        ]

                    delete_pairs = []
                    for norm_h, sp_key, *_ in candidates_to_add:
                        for h in _candidate_hashes_for(norm_h, sp_key):
                            for row in auto_rows_by_pair.get((h, sp_key), ()):
                                delete_pairs.append((h, row.get("character")))
                    _delete_matching_rows(table, delete_pairs, auto_only=True)
                    table.add(records_to_add)
                else:
                    # Lightweight test double without scalar search support.
                    if records is None:
                        records = _build_records(candidates)
                    records_to_add = records
                    for start in range(0, len(all_hashes), _HASH_FILTER_CHUNK_SIZE):
                        chunk = all_hashes[start : start + _HASH_FILTER_CHUNK_SIZE]
                        try:
                            hash_list = ", ".join(f"'{h}'" for h in chunk)
                            table.delete(f"source_hash IN ({hash_list}) AND is_user_edited = false")
                        except Exception:
                            pass
                    table.add(records_to_add)

        logger.info(
            f"TM [{self._project}]: added {len(records_to_add)} records "
            f"(episode={episode_name}, user_edited={is_user_edited})"
        )

        # Periodically compact LanceDB fragments and prune old versions to prevent unbounded disk bloat.
        if records_to_add:
            key = str(self._db_path)
            writes = self._writes_since_optimize.get(key, 0) + 1
            if writes >= self.OPTIMIZE_EVERY_WRITES:
                self._writes_since_optimize[key] = 0
                self.optimize(older_than_days=0)
            else:
                self._writes_since_optimize[key] = writes

        # Propagate user edits to global shared TM
        if self._project != "global_shared" and is_user_edited:
            try:
                global_tm = _get_global_shared_tm(self._embedder_model, self._lang_code)
                global_kwargs: Dict[str, Any] = {
                    "episode_name": f"{self._project}:{episode_name}",
                    "character": character,
                    "is_user_edited": True,
                    "characters": characters,
                }
                if episode_names is not None:
                    global_kwargs["episode_names"] = [
                        f"{self._project}:{str(ep or '').strip() or default_episode}"
                        for ep in episode_names
                    ]
                elif episodes:
                    global_kwargs["episodes"] = [
                        f"{self._project}:{str(ep or '').strip() or default_episode}"
                        for ep in episodes
                    ]
                global_tm.add_translations(
                    source_lines,
                    target_lines,
                    **global_kwargs,
                )
            except Exception as e:
                logger.error(f"Failed to add translations to global shared TM: {e}")

        return len(records_to_add)

    # -- read ---------------------------------------------------------------

    def search(
        self,
        source_lines: List[str],
        top_k: int = 3,
        similarity_threshold: float = 0.80,
    ) -> Dict[int, List[Dict]]:
        """For each source line, find similar past translations.

        Args:
            source_lines: Lines to search for.
            top_k: Max results per line.
            similarity_threshold: Minimum cosine similarity (0-1).

        Returns:
            ``{line_index: [{source, target, score, episode, is_user_edited}]}``
            Only includes lines with at least one match above threshold.
        """
        if top_k <= 0:
            return {}

        table = self._get_table()
        embedder = self._get_embedder()
        if embedder is None:
            return {}

        # Filter empties/markup-only cues and deduplicate variants by normalized hash before querying.
        unique_groups: Dict[str, List[int]] = {}
        unique_hashes: List[str] = []
        unique_texts: List[str] = []
        for i, line in enumerate(source_lines):
            cleaned = " ".join(strip_subtitle_markup(line or "").split())
            if not cleaned:
                continue
            h = _text_hash(cleaned)
            if h not in unique_groups:
                unique_groups[h] = [i]
                unique_hashes.append(h)
                unique_texts.append(cleaned)
            else:
                unique_groups[h].append(i)
        if not unique_groups:
            return {}

        ancestor_tables = self._get_ancestor_tables()

        global_table = None
        if self._project != "global_shared":
            try:
                global_tm = _get_global_shared_tm(self._embedder_model, self._lang_code)
                global_table = global_tm._get_table()
            except Exception as e:
                logger.debug(f"Global TM database load error: {e}")

        if table is None and not ancestor_tables and global_table is None:
            return {}

        # Batch embed unique lines once with RAM caching and reuse across all scopes
        embeddings = encode_texts_cached(embedder, unique_texts)

        # Ordered scopes: local (0), ancestors in chain order (1..N), global_shared (N+1)
        scoped_tables: List[Tuple[int, str, Any, bool]] = []
        if table is not None:
            scoped_tables.append((0, "Local", table, False))
        for depth, (ancestor_name, ancestor_table) in enumerate(ancestor_tables, start=1):
            scoped_tables.append((depth, f"Ancestor[{ancestor_name}]", ancestor_table, False))
        if global_table is not None:
            scoped_tables.append((len(ancestor_tables) + 1, "Global", global_table, True))

        # Per unique query index: source dedup key -> best match dict (closest-scope precedence)
        merged_by_u_idx: Dict[int, Dict[str, Dict]] = {}
        for scope_rank, label, scoped_table, is_global in scoped_tables:
            try:
                hits_by_idx = _search_table_vectors(scoped_table, embeddings, top_k, label)
            except Exception as e:
                logger.debug(f"{label} TM vector search error: {e}")
                continue
            for u_idx, hits in hits_by_idx.items():
                bucket = merged_by_u_idx.setdefault(u_idx, {})
                for hit in hits:
                    score = _similarity(hit)
                    if score < similarity_threshold:
                        continue
                    src = hit.get("source", "")
                    dedup_key = _normalize_line(src) or src
                    candidate = {
                        "source": src,
                        "target": hit.get("target", ""),
                        "score": round(score, 4),
                        "episode": hit.get("episode", ""),
                        "is_user_edited": hit.get("is_user_edited", False),
                        "character": hit.get("character", ""),
                        "is_global": is_global,
                        "_scope_rank": scope_rank,
                    }
                    existing = bucket.get(dedup_key)
                    if existing is None:
                        bucket[dedup_key] = candidate
                    elif existing["_scope_rank"] == scope_rank:
                        if (candidate["score"], bool(candidate["is_user_edited"])) > (
                            existing["score"],
                            bool(existing["is_user_edited"]),
                        ):
                            bucket[dedup_key] = candidate

        # Post-process: score boosting for user-edited, sort, cap, and map back to all original indices
        results: Dict[int, List[Dict]] = {}
        for u_idx, bucket in merged_by_u_idx.items():
            if not bucket:
                continue
            matches = list(bucket.values())
            for m in matches:
                if m["is_user_edited"]:
                    m["score"] = min(m["score"] * 1.1, 1.0)

            # Re-sort by boosted score descending, breaking ties by closest scope
            matches.sort(key=lambda m: (-m["score"], m["_scope_rank"]))
            capped = [{k: v for k, v in m.items() if k != "_scope_rank"} for m in matches[:top_k]]
            hash_key = unique_hashes[u_idx]
            for orig_idx in unique_groups[hash_key]:
                results[orig_idx] = [dict(m) for m in capped]

        return results

    def _is_search_overridden(self) -> bool:
        """Return True when ``self.search`` has been monkeypatched or overridden."""
        return "search" in self.__dict__ or type(self).search is not _ORIGINAL_TM_SEARCH

    def get_exact_matches(
        self,
        source_lines: List[str],
        threshold: float = 0.95,
        max_words: Optional[int] = None,
        require_same_speaker: bool = False,
        speakers: Optional[List[str]] = None,
    ) -> Dict[int, Dict]:
        """Return near-exact matches that can skip the LLM.

        Args:
            source_lines: Lines to check.
            threshold: Minimum similarity for a match to be considered "exact".
            max_words: Max words allowed for exact match reuse.
            require_same_speaker: If True, exact match must have the same speaker.
            speakers: Speaker names corresponding to source_lines.

        Returns:
            ``{line_index: {"target": target_text, "is_user_edited": bool, "episode": str}}``
        """
        # Filter out empty lines and lines exceeding max_words (visible text) before executing lookups.
        eligible_indices: List[int] = []
        eligible_lines: List[str] = []
        for idx, line in enumerate(source_lines):
            src_clean = (line or "").strip()
            if not src_clean:
                continue
            visible_src = strip_subtitle_markup(src_clean).strip()
            if not visible_src:
                continue
            if max_words is not None and len(visible_src.split()) > max_words:
                continue
            eligible_indices.append(idx)
            eligible_lines.append(line)

        if not eligible_indices:
            return {}

        exact: Dict[int, Dict] = {}

        # Fast path: batched scalar lookup by source_hash when self.search is not monkeypatched.
        if not self._is_search_overridden():
            table = self._get_table()
            ancestor_tables = self._get_ancestor_tables()
            global_table = None
            if self._project != "global_shared":
                try:
                    global_tm = _get_global_shared_tm(self._embedder_model, self._lang_code)
                    global_table = global_tm._get_table()
                except Exception as e:
                    logger.debug(f"Global TM database load error in exact match: {e}")

            if table is None and not ancestor_tables and global_table is None:
                return {}

            line_hash_sets = [_all_text_hashes(line) for line in eligible_lines]
            unique_hashes = list(dict.fromkeys(h for hs in line_hash_sets for h in hs))

            candidates_by_hash: Dict[str, List[Dict]] = {}
            scalar_ok = True

            if table is not None:
                local_rows = _query_rows_by_hashes(table, unique_hashes)
                if local_rows is None:
                    scalar_ok = False
                else:
                    for row in local_rows:
                        h = row.get("source_hash")
                        if h:
                            row_copy = dict(row)
                            row_copy["_scope_rank"] = 0
                            candidates_by_hash.setdefault(h, []).append(row_copy)

            if scalar_ok:
                for depth, (ancestor_name, ancestor_table) in enumerate(ancestor_tables, start=1):
                    ancestor_rows = _query_rows_by_hashes(ancestor_table, unique_hashes)
                    if ancestor_rows is None:
                        logger.debug(f"Ancestor TM [{ancestor_name}] scalar lookup skipped")
                        continue
                    for row in ancestor_rows:
                        h = row.get("source_hash")
                        if h:
                            row_copy = dict(row)
                            row_copy["_scope_rank"] = depth
                            candidates_by_hash.setdefault(h, []).append(row_copy)

            if scalar_ok and global_table is not None:
                global_rows = _query_rows_by_hashes(global_table, unique_hashes)
                if global_rows is None:
                    scalar_ok = False
                else:
                    global_rank = len(ancestor_tables) + 1
                    for row in global_rows:
                        h = row.get("source_hash")
                        if h:
                            row_copy = dict(row)
                            row_copy["_scope_rank"] = global_rank
                            candidates_by_hash.setdefault(h, []).append(row_copy)

            if scalar_ok:
                rank_key = lambda r: (
                    not bool(r.get("is_user_edited", False)),
                    int(r.get("_scope_rank", 0)),
                )
                for h, rows in candidates_by_hash.items():
                    # Prefer user-edited rows, then closer scope (local > parent > grandparent > global)
                    rows.sort(key=rank_key)

                for idx, src_line, hashes in zip(eligible_indices, eligible_lines, line_hash_sets):
                    if len(hashes) == 1:
                        rows = candidates_by_hash.get(hashes[0]) or []
                    else:
                        matched_lists = [candidates_by_hash.get(h) for h in hashes if candidates_by_hash.get(h)]
                        if len(matched_lists) == 1:
                            rows = matched_lists[0]
                        elif matched_lists:
                            rows = sorted(
                                [r for bucket in matched_lists for r in bucket],
                                key=rank_key,
                            )
                        else:
                            rows = []
                    if not rows:
                        continue
                    for cand in rows:
                        if not _same_line(src_line, cand.get("source", "")):
                            continue
                        if require_same_speaker:
                            current_speaker = speakers[idx] if (speakers and idx < len(speakers)) else ""
                            stored_speaker = cand.get("character", "")
                            if current_speaker.strip().lower() != stored_speaker.strip().lower():
                                continue
                        exact[idx] = {
                            "source": cand.get("source", ""),
                            "target": cand["target"],
                            "is_user_edited": bool(cand.get("is_user_edited", False)),
                            "episode": cand.get("episode", ""),
                        }
                        break
                return exact

        # Fallback / monkeypatched path: delegate to self.search
        results = self.search(eligible_lines, top_k=1, similarity_threshold=threshold)
        for local_idx, matches in results.items():
            if not matches or not (0 <= local_idx < len(eligible_indices)):
                continue
            orig_idx = eligible_indices[local_idx]
            best = matches[0]
            src_line = source_lines[orig_idx]
            # A similar line is not the same line ("I'm going home" / "I'm not going home"): only copy
            # the translation of this very line; similar ones serve as examples (build_few_shot_block).
            if not _same_line(src_line, best.get("source", "")):
                continue

            # Check speaker gate
            if require_same_speaker:
                current_speaker = speakers[orig_idx] if (speakers and orig_idx < len(speakers)) else ""
                stored_speaker = best.get("character", "")
                if current_speaker.strip().lower() != stored_speaker.strip().lower():
                    continue

            exact[orig_idx] = {
                "source": best.get("source", ""),
                "target": best["target"],
                "is_user_edited": best["is_user_edited"],
                "episode": best.get("episode", ""),
            }
        return exact

    @staticmethod
    def format_few_shot_block(
        search_results: Dict[int, List[Dict]],
        target_language: str = "Greek",
        max_examples: int = 5,
        exact_threshold: float = 0.95,
        reused_indices: Optional[set] = None,
    ) -> str:
        """Format precomputed TM search results into a few-shot examples block."""
        if max_examples <= 0 or not search_results:
            return ""

        candidates: List[Tuple[Tuple[int, float, int, str, str], str, str, str, bool]] = []

        for idx, matches in search_results.items():
            # If this line was actually reused, we skip its matches in few-shot block
            if reused_indices and idx in reused_indices:
                continue
            for match in matches or ():
                raw_score = match.get("score")
                score = 0.0 if raw_score is None else float(raw_score)
                # Skip near-exact matches if they were reused
                if score >= exact_threshold and (reused_indices is None or idx in reused_indices):
                    continue
                is_user_edited = bool(match.get("is_user_edited"))
                source = match.get("source") or ""
                target = match.get("target") or ""
                norm_key = _normalize_line(source)
                dedup_key = norm_key or source
                sort_key = (-int(is_user_edited), -score, idx, norm_key, source)
                candidates.append((sort_key, dedup_key, source, target, is_user_edited))

        if not candidates:
            return ""

        candidates.sort(key=lambda item: item[0])

        seen: set = set()
        examples: List[str] = []
        lang_code = target_language[:2].upper()

        for _, dedup_key, source, target, is_user_edited in candidates:
            if dedup_key in seen:
                continue
            seen.add(dedup_key)
            edited_tag = " [verified]" if is_user_edited else ""
            examples.append(
                f"  EN: {source}\n"
                f"  {lang_code}: {target}{edited_tag}"
            )
            if len(examples) >= max_examples:
                break

        if not examples:
            return ""

        return "Previous translations for reference:\n" + "\n".join(examples)

    def build_few_shot_block(
        self,
        source_lines: List[str],
        target_language: str = "Greek",
        max_examples: int = 5,
        similarity_threshold: float = 0.80,
        exact_threshold: float = 0.95,
        reused_indices: Optional[set] = None,
    ) -> str:
        """Build a few-shot examples block for prompt injection.

        Searches TM for similar past translations (excluding exact matches
        which are handled separately) and formats them as reference examples.

        Returns an empty string if no suitable examples are found.
        """
        results = self.search(
            source_lines, top_k=2, similarity_threshold=similarity_threshold
        )
        return self.format_few_shot_block(
            results,
            target_language=target_language,
            max_examples=max_examples,
            exact_threshold=exact_threshold,
            reused_indices=reused_indices,
        )

    # -- stats --------------------------------------------------------------

    def get_stats(self) -> Dict:
        """Return record count, unique episodes, user edit count."""
        table = self._get_table()
        if table is None:
            return {
                "total_records": 0,
                "unique_episodes": 0,
                "user_edited_count": 0,
                "project": self._project,
            }

        try:
            import pyarrow.compute as pc

            if hasattr(table, "search"):
                arrow_table = table.search().select(["episode", "is_user_edited"]).limit(None).to_arrow()
            else:
                arrow_table = table.to_arrow()

            total_records = len(arrow_table)
            if total_records == 0:
                return {
                    "total_records": 0,
                    "unique_episodes": 0,
                    "user_edited_count": 0,
                    "project": self._project,
                }

            return {
                "total_records": total_records,
                "unique_episodes": int(pc.count_distinct(arrow_table["episode"], mode="all").as_py() or 0),
                "user_edited_count": int(pc.sum(arrow_table["is_user_edited"]).as_py() or 0),
                "project": self._project,
            }
        except Exception as e:
            logger.debug(f"TM stats error: {e}")
            return {
                "total_records": 0,
                "unique_episodes": 0,
                "user_edited_count": 0,
                "project": self._project,
                "error": str(e),
            }

    def optimize(self, *, older_than_days: int = 0) -> bool:
        """Compact LanceDB data fragments and prune old version snapshots."""
        table = self._get_table()
        if table is None:
            return False
        try:
            older_than = timedelta(days=max(0, int(older_than_days)))
            if hasattr(table, "optimize"):
                table.optimize(cleanup_older_than=older_than, delete_unverified=True)
            else:
                if hasattr(table, "compact_files"):
                    table.compact_files()
                if hasattr(table, "cleanup_old_versions"):
                    table.cleanup_old_versions(older_than=older_than, delete_unverified=True)
            logger.info(f"TM [{self._project}]: compacted fragments and pruned old LanceDB versions")
            return True
        except Exception as e:
            logger.warning(f"TM [{self._project}]: LanceDB optimize skipped ({e})")
            return False

    def clear(self):
        """Delete all records (useful for testing or reset)."""
        db = self._get_db()
        if self.TABLE_NAME in _table_names(db):
            db.drop_table(self.TABLE_NAME)
            self._table = None
            logger.info(f"TM [{self._project}]: cleared all records")
        self._source_hash_indexed = False
        if self._project == "global_shared":
            with _GLOBAL_TM_CACHE_LOCK:
                _GLOBAL_TM_CACHE.pop((self._embedder_model, self._lang_code), None)
        else:
            try:
                from utils import metadata_index
                from utils.storage_modules.atomic_io import _get_resolved_projects_dir
                metadata_index.clear_staged_tm_lines(
                    str(_get_resolved_projects_dir()),
                    self._project,
                    lang_code=self._lang_code,
                )
            except Exception as exc:
                logger.debug(f"TM [{self._project}]: staged TM clear skipped ({exc})")


_ORIGINAL_TM_SEARCH = TranslationMemory.search


# ---------------------------------------------------------------------------
# Glossary-as-RAG: filter glossary by chunk relevance
# ---------------------------------------------------------------------------

def build_glossary_matcher(
    glossary: Optional[Dict],
    vocab: Optional[Set[str]] = None,
) -> Optional[Any]:
    """Build a reusable ``Matcher`` for a glossary and everyday-word vocabulary.

    Returns ``None`` when ``glossary`` has no terms. ``vocab=None`` defaults to
    ``COMMON_WORDS``, while an explicit empty ``set()`` disables disambiguation.
    """
    if not glossary or not glossary.get("terms"):
        return None
    from utils.glossary_judgment import COMMON_WORDS, Matcher
    effective_vocab = COMMON_WORDS if vocab is None else vocab
    return Matcher(glossary["terms"], effective_vocab)


def filter_glossary_for_chunk(
    glossary: Dict,
    source_lines: List[str],
    vocab: Optional[Set[str]] = None,
    matcher: Optional[Any] = None,
) -> Dict:
    """Return only glossary terms that appear in the given source lines.

    This avoids injecting the entire glossary into every prompt when only
    a handful of terms are relevant. The full glossary stays in the agent
    instruction (cached by Gemini); this filtered subset goes into the
    per-scene prompt as a "priority terms" block for emphasis.

    Args:
        glossary: Full project glossary ``{"terms": [...]}``.
        source_lines: The source text lines for the current chunk/scene.
        vocab: Optional everyday-word vocabulary for single-word disambiguation.
            Defaults to ``COMMON_WORDS`` when omitted (``None``). Pass an
            explicit empty set ``set()`` to disable disambiguation.
        matcher: Optional prebuilt ``Matcher`` from ``build_glossary_matcher``.
            When provided, avoids rebuilding the glossary n-gram index per call.

    Returns:
        Filtered glossary dict with the same structure, containing only
        terms whose source text appears in at least one source line.
    """
    if not glossary or not glossary.get("terms") or not source_lines:
        return {"terms": []}

    # Whole words only ("Ren" is not the inside of "current"), plurals and possessives included.
    if matcher is None:
        matcher = build_glossary_matcher(glossary, vocab=vocab)
        if matcher is None:
            return {"terms": []}
    found = {h["term"].lower() for h in matcher.find_all(source_lines)}
    relevant = [t for t in glossary["terms"] if (t.get("term") or "").lower() in found]

    return {"terms": relevant}


def build_priority_glossary_block(
    filtered_glossary: Dict,
) -> str:
    """Format filtered glossary terms as a compact priority block for the prompt.

    Only emits a block if there are relevant terms. Designed to sit near the
    source text in the prompt so the model pays extra attention to these terms.

    Returns empty string if no terms are relevant.
    """
    terms = filtered_glossary.get("terms", [])
    if not terms:
        return ""

    lines = ["Priority glossary for this scene:"]
    for t in terms:
        src = t.get("term", "")
        tgt = t.get("translation", src) if not t.get("keep_original", False) else src
        gender = t.get("gender", "")
        gender_tag = f" ({gender[0]})" if gender and gender != "n/a" else ""
        sense = (t.get("sense") or "").strip()
        lines.append(f"  {src} -> {tgt}{gender_tag}" + (f" — only as {sense}" if sense else ""))

    return "\n".join(lines)


def build_priority_glossary_reminder_block(
    filtered_glossary: Dict,
) -> str:
    """Format filtered glossary terms as a compact list of names only,
    without translations or details. Used when context caching is enabled.
    """
    terms = filtered_glossary.get("terms", [])
    if not terms:
        return ""
    names = [t.get("term", "") for t in terms if t.get("term")]
    if not names:
        return ""
    return f"Glossary terms in this chunk: {', '.join(names)} — use their canonical targets."


def build_batch_glossary_prompt_block(
    matched_terms: Iterable[Tuple[str, str]],
    target_lang_name: str,
    *,
    cached: bool = False,
) -> str:
    """Format matched ``(source, target)`` glossary terms for a repair/recovery batch.

    Deduplicates terms by case-insensitive source name while preserving order.
    When ``cached=True``, emits a single-line compact names-only reminder so the
    model reuses canonical targets already stored in the explicit context cache.
    When ``cached=False``, emits a deduplicated full ``Required glossary terms``
    mapping block suitable for uncached prompts or stale-cache fallback instructions.
    """
    deduped: List[Tuple[str, str]] = []
    seen_keys: Set[str] = set()
    for src, tgt in matched_terms:
        src_clean = (src or "").strip()
        tgt_clean = (tgt or "").strip()
        if not src_clean:
            continue
        key = src_clean.lower()
        if key in seen_keys:
            continue
        seen_keys.add(key)
        deduped.append((src_clean, tgt_clean or src_clean))

    if not deduped:
        return ""

    if cached:
        names = [src for src, _ in deduped]
        return (
            f"Glossary terms in this batch: {', '.join(names)} "
            f"— use their canonical cached targets (inflect naturally for {target_lang_name})."
        )

    term_lines = [f"- '{src}' -> '{tgt}'" for src, tgt in deduped]
    return (
        f"Required glossary terms (inflect naturally for {target_lang_name}):\n"
        + "\n".join(term_lines)
    )
