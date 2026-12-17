"""Translation Memory reads: a fresh connection finds the table (newer LanceDB answers ``list_tables()`` with a
response object, so ``name in db.list_tables()`` was always False), similarity is the real cosine, exact reuse
copies only the translation of the same line, and the project page's stats and Clear reach the per-language
memory translation writes to."""
from collections import OrderedDict
import hashlib

import numpy as np
import pytest
from fastapi.testclient import TestClient

from utils import storage
from utils import translation_memory as tm_module
from utils.translation_memory import (
    TranslationMemory,
    _legacy_text_hash,
    _same_line,
    _similarity,
    _table_names,
    _text_hash,
)


class _Embedder:
    """Deterministic unit vectors: the same text gives the same vector, different texts nearly orthogonal ones."""

    def encode(self, texts, **kwargs):
        out = []
        for t in texts:
            seed = int(hashlib.sha256(t.strip().lower().encode()).hexdigest()[:8], 16)
            v = np.random.default_rng(seed).normal(size=32)
            out.append(v / np.linalg.norm(v))
        return np.array(out, dtype=np.float32)


@pytest.fixture
def tm_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(tm_module, "TM_DIR", tmp_path / "tm")
    monkeypatch.setattr(TranslationMemory, "_get_embedder", lambda self: _Embedder())
    monkeypatch.setattr(tm_module, "_EMBEDDING_VECTOR_CACHE", OrderedDict())   # no vectors of the real model from other tests
    return tmp_path / "tm"


def test_table_names_reads_both_listing_shapes():
    class Paged:
        tables = ["translations"]

    class NewDb:
        def list_tables(self):
            return Paged()

    class OldDb:
        def list_tables(self):
            return ["translations"]

    assert _table_names(NewDb()) == ["translations"]
    assert _table_names(OldDb()) == ["translations"]


def test_a_fresh_instance_finds_what_another_wrote(tm_dir):
    TranslationMemory("Show", lang_code="el").add_translations(["Good morning.", "Where is he?"],
                                                               ["Καλημέρα.", "Πού είναι;"], episode_name="S01E01")
    fresh = TranslationMemory("Show", lang_code="el")
    stats = fresh.get_stats()
    assert stats["total_records"] == 2 and stats["unique_episodes"] == 1
    hits = fresh.search(["Good morning."], top_k=1, similarity_threshold=0.9)
    assert hits[0][0]["target"] == "Καλημέρα." and hits[0][0]["score"] > 0.99


def test_similarity_is_the_cosine_of_normalized_vectors():
    # LanceDB's _distance is the squared L2 distance: 0.3 is a cosine of 0.85, not 0.955.
    assert _similarity({"_distance": 0.0}) == 1.0
    assert _similarity({"_distance": 0.3}) == pytest.approx(0.85)
    assert _similarity({"_distance": 2.0}) == 0.0
    assert _similarity({}) == 0.0


def test_exact_reuse_copies_only_the_same_line(tm_dir, monkeypatch):
    tm = TranslationMemory("Show", lang_code="el")
    monkeypatch.setattr(tm, "search", lambda lines, top_k=1, similarity_threshold=0.95: {
        0: [{"source": "I'm going home.", "target": "Πάω σπίτι.", "is_user_edited": False}],
        1: [{"source": "I'm going home.", "target": "Πάω σπίτι.", "is_user_edited": False}],
    })
    exact = tm.get_exact_matches(["I'm going home", "I'm not going home."], threshold=0.95)
    assert 0 in exact and 1 not in exact
    assert _same_line("Hello, there!", "hello there") and not _same_line("Hello", "Hello again")


def test_project_stats_and_clear_reach_the_language_memory(tm_dir):
    from main import app
    storage.create_project("Harbour", {"show_name": "Harbour", "target_language": "Greek"})
    TranslationMemory("Harbour", lang_code="el").add_translations(["Hello."], ["Γεια."], episode_name="S01E01")
    client = TestClient(app)
    r = client.get("/projects/Harbour/tm/stats")
    assert r.status_code == 200 and r.json()["total_records"] == 1
    assert client.delete("/projects/Harbour/tm").json()["status"] == "cleared"
    assert client.get("/projects/Harbour/tm/stats").json()["total_records"] == 0
    # Reading the stats of a project without a memory creates no folder.
    storage.create_project("Empty", {"show_name": "Empty", "target_language": "Greek"})
    assert client.get("/projects/Empty/tm/stats").json()["total_records"] == 0
    assert not (tm_dir / "Empty_el").exists() and not (tm_dir / "Empty").exists()


def test_automatic_writes_deduplicate_in_place(tm_dir):
    tm = TranslationMemory("DedupShow", lang_code="el")
    tm.add_translations(["Good morning.", "Where is he?"], ["Καλημέρα.", "Πού είναι;"], episode_name="S01E01")
    tm.add_translations(["Good morning.", "Where is he?"], ["Καλημέρα!", "Πού βρίσκεται;"], episode_name="S01E02")

    stats = tm.get_stats()
    assert stats["total_records"] == 2
    exact = tm.get_exact_matches(["Good morning.", "Where is he?"])
    assert exact[0]["target"] == "Καλημέρα!"
    assert exact[1]["target"] == "Πού βρίσκεται;"


def test_automatic_write_preserves_user_edited_rows_and_user_edit_overwrites_auto(tm_dir):
    tm = TranslationMemory("ProtectShow", lang_code="el")
    # Initial automatic write
    tm.add_translations(["Hold on."], ["Περίμενε."], episode_name="S01E01", is_user_edited=False)
    assert tm.get_stats()["total_records"] == 1

    # User edit replaces automatic row
    tm.add_translations(["Hold on."], ["Κρατήσου."], episode_name="S01E01", is_user_edited=True)
    stats = tm.get_stats()
    assert stats["total_records"] == 1
    assert stats["user_edited_count"] == 1

    # Subsequent automatic write must NOT overwrite or duplicate the user-edited row,
    # while still inserting new automatic rows.
    added = tm.add_translations(
        ["Hold on.", "Let's go."],
        ["Περίμενε λίγο.", "Πάμε."],
        episode_name="S01E02",
        is_user_edited=False,
    )
    assert added == 1
    stats = tm.get_stats()
    assert stats["total_records"] == 2
    assert stats["user_edited_count"] == 1

    exact = tm.get_exact_matches(["Hold on.", "Let's go."])
    assert exact[0]["target"] == "Κρατήσου."
    assert exact[0]["is_user_edited"] is True
    assert exact[1]["target"] == "Πάμε."
    assert exact[1]["is_user_edited"] is False


def test_search_deduplicates_identical_lines_and_caches_global_shared(tm_dir, monkeypatch):
    tm = TranslationMemory("SearchDedupShow", lang_code="el")
    tm.add_translations(["Good morning.", "See you."], ["Καλημέρα.", "Τα λέμε."], episode_name="S01E01")

    table = tm._get_table()
    search_calls = []
    real_search = table.search

    def counting_search(*args, **kwargs):
        search_calls.append(args)
        return real_search(*args, **kwargs)

    monkeypatch.setattr(table, "search", counting_search)

    # Track global_shared handle creation
    global_inits = []
    orig_init = TranslationMemory.__init__

    def tracking_init(self, project_name, *args, **kwargs):
        if project_name == "global_shared":
            global_inits.append((project_name, kwargs.get("lang_code")))
        return orig_init(self, project_name, *args, **kwargs)

    monkeypatch.setattr(TranslationMemory, "__init__", tracking_init)
    tm_module._GLOBAL_TM_CACHE.clear()

    # Pass duplicates and empties: only 2 unique non-empty source lines in 1 batched search call
    res1 = tm.search(["Good morning.", "", "Good morning.", "See you.", "Good morning."], top_k=1, similarity_threshold=0.9)
    assert len(search_calls) == 1
    assert len(search_calls[0][0]) == 2
    assert set(res1.keys()) == {0, 2, 3, 4}
    assert res1[0][0]["target"] == "Καλημέρα."
    assert res1[2][0]["target"] == "Καλημέρα."
    assert res1[4][0]["target"] == "Καλημέρα."
    assert res1[3][0]["target"] == "Τα λέμε."

    # Second search reuses cached global_shared handle
    tm.search(["Good morning."], top_k=1, similarity_threshold=0.9)
    assert len(global_inits) == 1


def test_get_exact_matches_uses_batched_scalar_lookup_and_respects_gates(tm_dir, monkeypatch):
    tm = TranslationMemory("ScalarExactShow", lang_code="el")
    tm.add_translations(
        ["Hello", "This sentence has way too many words"],
        ["Γεια", "Αυτή η πρόταση έχει πάρα πολλές λέξεις"],
        episode_name="S01E01",
        character="Frieren",
    )

    table = tm._get_table()
    search_args = []
    real_search = table.search

    def recording_search(*args, **kwargs):
        search_args.append(args)
        return real_search(*args, **kwargs)

    monkeypatch.setattr(table, "search", recording_search)

    # Also ensure embedder is NOT called for unpatched exact matches
    monkeypatch.setattr(tm, "_get_embedder", lambda: (_ for _ in ()).throw(AssertionError("embedder should not be called")))

    exact = tm.get_exact_matches(
        ["Hello", "Hello", "This sentence has way too many words", "   "],
        max_words=3,
        require_same_speaker=True,
        speakers=["Frieren", "Fern", "Frieren", ""],
    )
    # Scalar lookup invokes table.search() with NO vector argument (one batched query)
    assert len(search_args) == 1
    assert search_args[0] == ()

    # Index 0 matches ("Hello", speaker Frieren); index 1 fails speaker gate; index 2 fails max_words
    assert 0 in exact and exact[0]["target"] == "Γεια"
    assert 1 not in exact
    assert 2 not in exact
    assert 3 not in exact


def test_scalar_exact_matches_reuses_punctuation_spacing_and_speaker_dash_variants(tm_dir, monkeypatch):
    tm = TranslationMemory("VariantShow", lang_code="el")
    stored_sources = [
        "I'm going home.",
        "Wait!",
        "Thank you.",
        "What?",
        "Hello, there!",
        "Good morning.",
        "Stop!",
    ]
    stored_targets = [
        "Πάω σπίτι.",
        "Περίμενε!",
        "Ευχαριστώ.",
        "Τι;",
        "Γεια σου!",
        "Καλημέρα.",
        "Σταμάτα!",
    ]
    tm.add_translations(stored_sources, stored_targets, episode_name="S01E01")

    table = tm._get_table()
    search_args = []
    real_search = table.search

    def recording_search(*args, **kwargs):
        search_args.append(args)
        return real_search(*args, **kwargs)

    monkeypatch.setattr(table, "search", recording_search)
    monkeypatch.setattr(
        tm,
        "_get_embedder",
        lambda: (_ for _ in ()).throw(AssertionError("embedder should not be called")),
    )

    query_variants = [
        "I'm going home",
        "Wait...",
        "Thank you!",
        "- What?",
        "hello   there",
        "  Good morning!  ",
        "- Stop...",
        "I'm not going home.",
    ]
    exact = tm.get_exact_matches(query_variants)

    assert len(search_args) == 1
    assert search_args[0] == ()
    for idx, expected_target in enumerate(stored_targets):
        assert idx in exact, f"Expected variant {query_variants[idx]!r} to match"
        assert exact[idx]["target"] == expected_target
    assert 7 not in exact


def test_add_translations_deduplicates_punctuation_variants_to_one_row(tm_dir):
    tm = TranslationMemory("VariantDedupShow", lang_code="el")

    # Within a single batch
    added_first = tm.add_translations(
        ["Wait!", "Wait...", "- Wait?"],
        ["Περίμενε!", "Περίμενε...", "Περίμενε;"],
        episode_name="S01E01",
    )
    assert added_first == 1
    assert tm.get_stats()["total_records"] == 1

    # Across subsequent writes with different punctuation
    added_second = tm.add_translations(
        ["WAIT!!!"],
        ["Στάσου!"],
        episode_name="S01E02",
    )
    assert added_second == 1
    assert tm.get_stats()["total_records"] == 1

    exact = tm.get_exact_matches(["- Wait?"])
    assert exact[0]["target"] == "Στάσου!"


def test_legacy_raw_hash_rows_remain_readable_protected_and_replaceable(tm_dir, monkeypatch):
    tm = TranslationMemory("LegacyShow", lang_code="el")
    embedder = tm._get_embedder()
    vectors = embedder.encode(["Hold on.", "Good morning."])

    # Pre-populate LanceDB with legacy raw-hashed rows
    db = tm._get_db()
    legacy_records = [
        {
            "source_hash": _legacy_text_hash("Hold on."),
            "source": "Hold on.",
            "target": "Κρατήσου.",
            "vector": vectors[0].tolist(),
            "episode": "S01E01",
            "character": "",
            "is_user_edited": True,
            "timestamp": "2026-01-01T00:00:00",
        },
        {
            "source_hash": _legacy_text_hash("Good morning."),
            "source": "Good morning.",
            "target": "Καλημέρα (παλιό).",
            "vector": vectors[1].tolist(),
            "episode": "S01E01",
            "character": "",
            "is_user_edited": False,
            "timestamp": "2026-01-01T00:00:00",
        },
    ]
    assert legacy_records[0]["source_hash"] != _text_hash("Hold on.")
    assert legacy_records[1]["source_hash"] != _text_hash("Good morning.")
    db.create_table(tm.TABLE_NAME, data=legacy_records)

    # Scalar fast path reads both legacy rows without calling _get_embedder
    with monkeypatch.context() as m:
        m.setattr(
            tm,
            "_get_embedder",
            lambda: (_ for _ in ()).throw(AssertionError("embedder should not be called")),
        )
        exact = tm.get_exact_matches(["Hold on.", "Good morning."])
        assert exact[0]["target"] == "Κρατήσου."
        assert exact[0]["is_user_edited"] is True
        assert exact[1]["target"] == "Καλημέρα (παλιό)."
        assert exact[1]["is_user_edited"] is False

    # Automatic write preserves legacy is_user_edited=True row and converges legacy auto row
    added = tm.add_translations(
        ["Hold on.", "Good morning."],
        ["Περίμενε.", "Καλημέρα (νέο)."],
        episode_name="S01E02",
        is_user_edited=False,
    )
    assert added == 1
    stats = tm.get_stats()
    assert stats["total_records"] == 2
    assert stats["user_edited_count"] == 1

    exact_after_auto = tm.get_exact_matches(["Hold on.", "Good morning!"])
    assert exact_after_auto[0]["target"] == "Κρατήσου."
    assert exact_after_auto[0]["is_user_edited"] is True
    assert exact_after_auto[1]["target"] == "Καλημέρα (νέο)."
    assert exact_after_auto[1]["is_user_edited"] is False

    # User edit replaces legacy user-edited row cleanly with a single normalized-hash row
    tm.add_translations(["Hold on."], ["Στάσου."], episode_name="S01E03", is_user_edited=True)
    stats_after_edit = tm.get_stats()
    assert stats_after_edit["total_records"] == 2
    assert stats_after_edit["user_edited_count"] == 1

    exact_after_edit = tm.get_exact_matches(["Hold on!", "Hold on."])
    assert exact_after_edit[0]["target"] == "Στάσου."
    assert exact_after_edit[0]["is_user_edited"] is True
    assert exact_after_edit[1]["target"] == "Στάσου."
    assert exact_after_edit[1]["is_user_edited"] is True


def test_punctuation_only_lines_have_distinct_hashes_and_are_rejected_for_exact_reuse(tm_dir, monkeypatch):
    assert _text_hash("...") != _text_hash("?!")
    assert not _same_line("...", "...")
    assert not _same_line("?!", "?!")

    tm = TranslationMemory("PunctOnlyShow", lang_code="el")
    added = tm.add_translations(["...", "?!"], ["...", "?!"], episode_name="S01E01")
    assert added == 2
    assert tm.get_stats()["total_records"] == 2

    monkeypatch.setattr(
        tm,
        "_get_embedder",
        lambda: (_ for _ in ()).throw(AssertionError("embedder should not be called")),
    )
    assert tm.get_exact_matches(["...", "?!"]) == {}


def test_search_threshold_top_k_user_edited_boost_and_local_global_tiebreak(tm_dir, monkeypatch):
    """Verify similarity_threshold, top_k capping, is_user_edited 1.1x boost, and local-over-global tie-breaking."""
    # Custom embedder with controlled cosine similarities to query "Q"
    vec_q = np.zeros(32, dtype=np.float32)
    vec_q[0] = 1.0

    def vec_with_cos(cos_sim: float, axis: int) -> np.ndarray:
        v = np.zeros(32, dtype=np.float32)
        v[0] = cos_sim
        v[axis] = float(np.sqrt(max(0.0, 1.0 - cos_sim * cos_sim)))
        return v

    vectors = {
        "Q": vec_q,
        "exact_tie": vec_with_cos(0.95, 1),
        "auto_high": vec_with_cos(0.92, 2),
        "edited_mid": vec_with_cos(0.86, 3),  # 0.86 * 1.1 = 0.946 > 0.92
        "below_thresh": vec_with_cos(0.75, 4),
        "global_only": vec_with_cos(0.91, 5),
    }

    class ControlledEmbedder:
        def encode(self, texts, **kwargs):
            return np.stack([vectors[t] for t in texts]).astype(np.float32)

    monkeypatch.setattr(TranslationMemory, "_get_embedder", lambda self: ControlledEmbedder())
    monkeypatch.setattr(tm_module, "_EMBEDDING_VECTOR_CACHE", OrderedDict())
    tm_module._GLOBAL_TM_CACHE.clear()

    tm = TranslationMemory("ScoreShow", lang_code="el")
    tm.add_translations(
        ["exact_tie", "auto_high", "below_thresh"],
        ["local_tie_tgt", "auto_high_tgt", "below_thresh_tgt"],
        episode_name="S01E01",
        is_user_edited=False,
    )
    tm.add_translations(
        ["edited_mid"],
        ["edited_mid_tgt"],
        episode_name="S01E01",
        is_user_edited=True,
    )

    # Also populate global_shared with a same-source tie ("exact_tie") and a distinct global match
    global_tm = tm_module._get_global_shared_tm(tm._embedder_model, "el")
    global_tm.add_translations(
        ["exact_tie", "global_only"],
        ["global_tie_tgt", "global_only_tgt"],
        episode_name="Other:S01E01",
        is_user_edited=False,
    )

    # top_k=3, threshold=0.80: below_thresh (0.75) excluded; top 3 after boost are exact_tie (0.95 local),
    # edited_mid (0.86 * 1.1 = 0.946), auto_high (0.92); global_only (0.91) capped out by top_k=3.
    res = tm.search(["Q"], top_k=3, similarity_threshold=0.80)
    assert 0 in res
    hits = res[0]
    assert len(hits) == 3
    assert [h["source"] for h in hits] == ["exact_tie", "edited_mid", "auto_high"]
    # Local wins equal-score tie on "exact_tie"
    assert hits[0]["target"] == "local_tie_tgt"
    assert hits[0]["is_global"] is False
    # Boosted user-edited match outranks higher raw-score automatic match
    assert hits[1]["is_user_edited"] is True
    assert hits[1]["score"] == pytest.approx(round(0.86, 4) * 1.1, abs=1e-3)
    # top_k <= 0 returns empty without error
    assert tm.search(["Q"], top_k=0, similarity_threshold=0.80) == {}


def test_search_single_line_and_multi_chunk_batches(tm_dir, monkeypatch):
    """Verify U=1 (missing query_index) and U=257 (multi-chunk with 1-element tail chunk)."""
    tm = TranslationMemory("ChunkShow", lang_code="el")
    total_lines = tm_module._VECTOR_SEARCH_BATCH_SIZE + 1  # 257 -> 2 chunks (256 + 1)
    sources = [f"Line number {i}" for i in range(total_lines)]
    targets = [f"Γραμμή {i}" for i in range(total_lines)]
    tm.add_translations(sources, targets, episode_name="S01E01")

    table = tm._get_table()
    batch_sizes = []
    real_search = table.search

    def recording_search(query=None, *args, **kwargs):
        if query is not None:
            batch_sizes.append(len(query))
        return real_search(query, *args, **kwargs)

    monkeypatch.setattr(table, "search", recording_search)

    # 1. Single-line query (U = 1, LanceDB omits query_index)
    single_res = tm.search([sources[42]], top_k=1, similarity_threshold=0.95)
    assert batch_sizes == [1]
    assert single_res[0][0]["target"] == targets[42]

    # 2. Multi-chunk query (U = 257 -> chunks of 256 and 1)
    batch_sizes.clear()
    multi_res = tm.search(sources, top_k=1, similarity_threshold=0.95)
    assert batch_sizes == [tm_module._VECTOR_SEARCH_BATCH_SIZE, 1]
    assert len(multi_res) == total_lines
    assert multi_res[0][0]["target"] == targets[0]
    assert multi_res[255][0]["target"] == targets[255]
    assert multi_res[256][0]["target"] == targets[256]


def test_search_batches_queries_and_projects_columns_regression(tm_dir, monkeypatch):
    """Regression test: fail if table.search runs once per unique line or omits .select(_VECTOR_SEARCH_COLS)."""
    tm = TranslationMemory("RegressionBatchShow", lang_code="el")
    sources = [f"Subtitle line {i}" for i in range(10)]
    targets = [f"Υπότιτλος {i}" for i in range(10)]
    tm.add_translations(sources, targets, episode_name="S01E01")

    table = tm._get_table()
    search_call_count = 0
    selected_columns = []
    returned_hit_keys = []
    real_search = table.search

    class SpyQuery:
        def __init__(self, inner):
            self._inner = inner

        def select(self, cols):
            selected_columns.append(list(cols))
            self._inner = self._inner.select(cols)
            return self

        def limit(self, k):
            self._inner = self._inner.limit(k)
            return self

        def to_list(self):
            rows = self._inner.to_list()
            for r in rows:
                returned_hit_keys.append(set(r.keys()))
            return rows

    def spy_search(*args, **kwargs):
        nonlocal search_call_count
        search_call_count += 1
        return SpyQuery(real_search(*args, **kwargs))

    monkeypatch.setattr(table, "search", spy_search)

    res = tm.search(sources, top_k=2, similarity_threshold=0.9)
    assert len(res) == 10
    # Must NOT execute 10 per-line queries; must execute 1 batched query
    assert search_call_count == 1
    # Must project only _VECTOR_SEARCH_COLS and drop heavy vector/metadata columns
    assert selected_columns == [tm_module._VECTOR_SEARCH_COLS]
    assert returned_hit_keys
    for keys in returned_hit_keys:
        assert "vector" not in keys
        assert "source_hash" not in keys
        assert "timestamp" not in keys


def test_batch_vector_search_1d_test_double_fallback_and_error_resilience():
    """Verify fallback for 1D-only test doubles and graceful continuation on chunk errors."""
    class OneDOnlyQuery:
        def __init__(self, vec):
            self._vec = vec
            self.selected = None

        def select(self, cols):
            self.selected = list(cols)
            return self

        def limit(self, k):
            return self

        def to_list(self):
            return [{"source": f"s{int(self._vec[0])}", "target": "t", "_distance": 0.0}]

    class OneDOnlyTable:
        def __init__(self):
            self.queries = []

        def search(self, query):
            arr = np.asarray(query)
            if arr.ndim > 1:
                raise TypeError("1D vectors only")
            q = OneDOnlyQuery(arr)
            self.queries.append(q)
            return q

    vecs = np.array([[1.0, 0.0], [2.0, 0.0]], dtype=np.float32)
    tbl = OneDOnlyTable()
    grouped = tm_module._batch_vector_search(tbl, vecs, top_k=1)
    assert set(grouped.keys()) == {0, 1}
    assert grouped[0][0]["source"] == "s1"
    assert grouped[1][0]["source"] == "s2"
    assert all(q.selected == tm_module._VECTOR_SEARCH_COLS for q in tbl.queries)

    # Broken table: should not raise and should not retry every vector in the chunk
    calls = 0

    class BrokenTable:
        def search(self, query):
            nonlocal calls
            calls += 1
            raise RuntimeError("disk error")

    assert tm_module._batch_vector_search(BrokenTable(), vecs, top_k=1) == {}
    assert calls == 2  # 1 batch attempt + 1 first-vector probe, then abort chunk



