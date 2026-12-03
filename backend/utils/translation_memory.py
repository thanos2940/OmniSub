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
import time
import logging
import os
import warnings
from typing import List, Dict, Optional, Tuple
from datetime import datetime, timedelta

import numpy as np

from utils.paths import TRANSLATION_MEMORY_DIR as TM_DIR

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


def _same_line(a: str, b: str) -> bool:
    """The same subtitle line, give or take case, spacing and punctuation: what exact reuse may copy."""
    def norm(text: str) -> str:
        return " ".join("".join(ch if ch.isalnum() else " " for ch in (text or "").casefold()).split())
    return bool(norm(a)) and norm(a) == norm(b)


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
    uncached_indices: List[int] = []
    uncached_texts: List[str] = []

    with _EMBEDDING_CACHE_LOCK:
        for i, t in enumerate(texts):
            h = _text_hash(t)
            if h in _EMBEDDING_VECTOR_CACHE:
                if isinstance(_EMBEDDING_VECTOR_CACHE, OrderedDict):
                    _EMBEDDING_VECTOR_CACHE.move_to_end(h)
                cached_vectors[i] = _EMBEDDING_VECTOR_CACHE[h]
            else:
                uncached_indices.append(i)
                uncached_texts.append(t)

    if uncached_texts:
        new_embeddings = embedder.encode(
            uncached_texts,
            show_progress_bar=False,
            normalize_embeddings=True,
        )
        with _EMBEDDING_CACHE_LOCK:
            for idx, text, vec in zip(uncached_indices, uncached_texts, new_embeddings):
                h = _text_hash(text)
                _EMBEDDING_VECTOR_CACHE[h] = vec
                if isinstance(_EMBEDDING_VECTOR_CACHE, OrderedDict):
                    _EMBEDDING_VECTOR_CACHE.move_to_end(h)
                    while len(_EMBEDDING_VECTOR_CACHE) > _EMBEDDING_CACHE_MAX_ENTRIES:
                        _EMBEDDING_VECTOR_CACHE.popitem(last=False)
                cached_vectors[idx] = vec

    result_list = [cached_vectors[i] for i in range(len(texts))]
    return np.array(result_list)


def _text_hash(text: str) -> str:
    """Stable content hash for deduplication."""
    return hashlib.sha256(text.strip().lower().encode("utf-8")).hexdigest()[:16]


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
        
        if self._lang_code:
            self._db_path = TM_DIR / f"{project_name}_{self._lang_code}"
        else:
            self._db_path = TM_DIR / project_name
            
        self._db_path.mkdir(parents=True, exist_ok=True)
        self._embedder_model = embedder_model
        self._db = None
        self._table = None

    # -- lazy init ----------------------------------------------------------

    def _get_db(self):
        if self._db is None:
            import lancedb
            self._db = lancedb.connect(str(self._db_path))
        return self._db

    def _get_table(self):
        """Return the translations table, or None if it doesn't exist yet."""
        if self._table is None:
            db = self._get_db()
            if self.TABLE_NAME in _table_names(db):
                self._table = db.open_table(self.TABLE_NAME)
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
        db = self._get_db()
        try:
            self._table = db.open_table(self.TABLE_NAME)
        except Exception:
            self._table = None
        return self._table

    def _get_embedder(self):
        return get_embedder(self._embedder_model)

    # -- write --------------------------------------------------------------

    def add_translations(
        self,
        source_lines: List[str],
        target_lines: List[str],
        episode_name: str,
        character: str = "",
        is_user_edited: bool = False,
    ) -> int:
        """Store translated pairs with embeddings.

        Deduplicates by source text hash. If a record already exists for the
        same source text, it is updated (user edits always overwrite).

        Returns the number of records added/updated.
        """
        embedder = self._get_embedder()
        if embedder is None:
            return 0

        from utils.text_normalize import sanitize_translation_text
        # Filter out empty pairs, sanitize target translations, and deduplicate by source hash
        # within the batch so frame-by-frame ASS signs/karaoke don't explode LanceDB size.
        dedup_pairs: Dict[str, Tuple[str, str]] = {}
        for src, tgt in zip(source_lines, target_lines):
            s_clean = (src or "").strip()
            t_clean = sanitize_translation_text(
                (tgt or "").strip(),
                source_text=s_clean,
                target_lang_code=self._lang_code
            )
            if s_clean and t_clean:
                dedup_pairs[_text_hash(s_clean)] = (s_clean, t_clean)
        pairs = list(dedup_pairs.values())
        if not pairs:
            return 0

        sources = [p[0] for p in pairs]
        targets = [p[1] for p in pairs]

        # Batch embed all source lines with RAM caching
        embeddings = encode_texts_cached(embedder, sources)

        now = datetime.now().isoformat()
        records = []
        for src, tgt, emb in zip(sources, targets, embeddings):
            records.append({
                "source_hash": _text_hash(src),
                "source": src,
                "target": tgt,
                "vector": emb.tolist(),
                "episode": episode_name,
                "character": character,
                "is_user_edited": is_user_edited,
                "timestamp": now,
            })

        db = self._get_db()
        created = False
        table = None

        if self.TABLE_NAME not in _table_names(db):
            try:
                # create_table writes `records` as the initial data.
                table = db.create_table(self.TABLE_NAME, data=records)
                created = True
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

        if not created:
            # For user edits, overwrite existing entries (LanceDB has no native
            # upsert), so delete matching hashes first. Skipped when we just created
            # the table — there is nothing pre-existing to replace.
            if is_user_edited:
                hashes = [r["source_hash"] for r in records]
                try:
                    hash_list = ", ".join(f"'{h}'" for h in hashes)
                    table.delete(f"source_hash IN ({hash_list})")
                except Exception:
                    pass  # Table may be empty or filter syntax may vary
            table.add(records)

        logger.info(
            f"TM [{self._project}]: added {len(records)} records "
            f"(episode={episode_name}, user_edited={is_user_edited})"
        )

        # Periodically compact LanceDB fragments and prune old versions to prevent unbounded disk bloat.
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
                global_tm = TranslationMemory("global_shared", self._embedder_model, lang_code=self._lang_code)
                global_tm.add_translations(
                    source_lines,
                    target_lines,
                    episode_name=f"{self._project}:{episode_name}",
                    character=character,
                    is_user_edited=True
                )
            except Exception as e:
                logger.error(f"Failed to add translations to global shared TM: {e}")

        return len(records)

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
        table = self._get_table()
        embedder = self._get_embedder()
        if embedder is None:
            return {}

        # Filter empties
        indexed_lines = [
            (i, line.strip())
            for i, line in enumerate(source_lines)
            if line.strip()
        ]
        if not indexed_lines:
            return {}

        indices = [il[0] for il in indexed_lines]
        texts = [il[1] for il in indexed_lines]

        # Batch embed with RAM caching
        embeddings = encode_texts_cached(embedder, texts)

        results: Dict[int, List[Dict]] = {}

        # 1. Search local project table if it exists
        if table is not None:
            for idx, emb in zip(indices, embeddings):
                try:
                    hits = (
                        table.search(emb.tolist())
                        .limit(top_k)
                        .to_list()
                    )
                    matches = []
                    for hit in hits:
                        score = _similarity(hit)

                        if score >= similarity_threshold:
                            matches.append({
                                "source": hit.get("source", ""),
                                "target": hit.get("target", ""),
                                "score": round(score, 4),
                                "episode": hit.get("episode", ""),
                                "is_user_edited": hit.get("is_user_edited", False),
                                "character": hit.get("character", ""),
                                "is_global": False,
                            })
                    if matches:
                        results[idx] = matches
                except Exception as e:
                    logger.debug(f"Local TM search error for line {idx}: {e}")

        # 2. Search global shared TM if not self
        if self._project != "global_shared":
            try:
                global_tm = TranslationMemory("global_shared", self._embedder_model, lang_code=self._lang_code)
                global_table = global_tm._get_table()
                if global_table is not None:
                    for idx, emb in zip(indices, embeddings):
                        try:
                            hits = (
                                global_table.search(emb.tolist())
                                .limit(top_k)
                                .to_list()
                            )
                            global_matches = []
                            for hit in hits:
                                score = _similarity(hit)

                                if score >= similarity_threshold:
                                    global_matches.append({
                                        "source": hit.get("source", ""),
                                        "target": hit.get("target", ""),
                                        "score": round(score, 4),
                                        "episode": hit.get("episode", ""),
                                        "is_user_edited": hit.get("is_user_edited", False),
                                        "character": hit.get("character", ""),
                                        "is_global": True,
                                    })
                            if global_matches:
                                # Merge local and global
                                local_matches = results.get(idx, [])
                                merged = {m["source"]: m for m in local_matches}
                                for gm in global_matches:
                                    src = gm["source"]
                                    if src not in merged or gm["score"] > merged[src]["score"]:
                                        merged[src] = gm
                                results[idx] = list(merged.values())
                        except Exception as e:
                            logger.debug(f"Global TM search error for line {idx}: {e}")
            except Exception as e:
                logger.debug(f"Global TM database load error: {e}")

        # Post-process: score boosting for user-edited, sort and cap
        for idx in list(results.keys()):
            matches = results[idx]
            for m in matches:
                if m["is_user_edited"]:
                    m["score"] = min(m["score"] * 1.1, 1.0)
            
            # Re-sort by boosted score descending
            matches.sort(key=lambda m: -m["score"])
            results[idx] = matches[:top_k]

        return results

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
        results = self.search(source_lines, top_k=1, similarity_threshold=threshold)
        exact = {}
        for idx, matches in results.items():
            if matches:
                best = matches[0]
                src_line = source_lines[idx]
                # A similar line is not the same line ("I'm going home" / "I'm not going home"): only copy
                # the translation of this very line; similar ones serve as examples (build_few_shot_block).
                if not _same_line(src_line, best.get("source", "")):
                    continue
                
                # Check word count gate
                if max_words is not None:
                    word_count = len(src_line.split())
                    if word_count > max_words:
                        continue
                        
                # Check speaker gate
                if require_same_speaker:
                    current_speaker = speakers[idx] if (speakers and idx < len(speakers)) else ""
                    stored_speaker = best.get("character", "")
                    if current_speaker.strip().lower() != stored_speaker.strip().lower():
                        continue
                
                exact[idx] = {
                    "target": best["target"],
                    "is_user_edited": best["is_user_edited"],
                    "episode": best.get("episode", "")
                }
        return exact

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

        seen: set = set()
        examples: List[str] = []

        for idx, matches in results.items():
            # If this line was actually reused, we skip its matches in few-shot block
            if reused_indices and idx in reused_indices:
                continue
            for match in matches:
                # Skip near-exact matches if they were reused
                if match["score"] >= exact_threshold and (reused_indices is None or idx in reused_indices):
                    continue
                key = match["source"]
                if key not in seen and len(examples) < max_examples:
                    seen.add(key)
                    edited_tag = " [verified]" if match["is_user_edited"] else ""
                    examples.append(
                        f"  EN: {match['source']}\n"
                        f"  {target_language[:2].upper()}: {match['target']}{edited_tag}"
                    )

        if not examples:
            return ""

        return "Previous translations for reference:\n" + "\n".join(examples)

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
            arrow_table = table.to_arrow()
            episodes = arrow_table["episode"].to_pylist()
            is_user_edited = arrow_table["is_user_edited"].to_pylist()
            return {
                "total_records": len(arrow_table),
                "unique_episodes": len(set(episodes)),
                "user_edited_count": sum(1 for x in is_user_edited if x),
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


# ---------------------------------------------------------------------------
# Glossary-as-RAG: filter glossary by chunk relevance
# ---------------------------------------------------------------------------

def filter_glossary_for_chunk(
    glossary: Dict,
    source_lines: List[str],
) -> Dict:
    """Return only glossary terms that appear in the given source lines.

    This avoids injecting the entire glossary into every prompt when only
    a handful of terms are relevant. The full glossary stays in the agent
    instruction (cached by Gemini); this filtered subset goes into the
    per-scene prompt as a "priority terms" block for emphasis.

    Args:
        glossary: Full project glossary ``{"terms": [...]}``.
        source_lines: The source text lines for the current chunk/scene.

    Returns:
        Filtered glossary dict with the same structure, containing only
        terms whose source text appears in at least one source line.
    """
    if not glossary or not glossary.get("terms"):
        return {"terms": []}

    # Whole words only ("Ren" is not the inside of "current"), plurals and possessives included.
    from utils.glossary_judgment import Matcher
    found = {h["term"].lower() for h in Matcher(glossary["terms"]).find_all(source_lines)}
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
