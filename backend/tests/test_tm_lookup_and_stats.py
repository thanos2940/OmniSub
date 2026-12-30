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

    # Pass duplicates and empties: only 2 unique non-empty source lines -> 1 batched vector query of size 2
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


def test_search_batches_with_projection_and_matches_sequential_parity(tm_dir, monkeypatch):
    """Multi-line search issues 1 batched query per table, omits vector, and matches sequential ranking."""
    tm = TranslationMemory("BatchParityShow", lang_code="el")
    tm.add_translations(
        ["Good morning.", "Hold on.", "See you soon."],
        ["Καλημέρα (local).", "Περίμενε (local).", "Τα λέμε σύντομα."],
        episode_name="S01E01",
        is_user_edited=False,
    )

    global_tm = tm_module._get_global_shared_tm(tm._embedder_model, tm._lang_code)
    # Overlapping source ("Good morning.") with same score -> local must win.
    # Distinct source ("Run away!") with user edit -> 1.1x boost applies.
    global_tm.add_translations(
        ["Good morning.", "Run away!"],
        ["Καλημέρα (global).", "Τρέχα μακριά!"],
        episode_name="OtherShow:S01E01",
        is_user_edited=True,
    )

    local_table = tm._get_table()
    global_table = global_tm._get_table()
    observed = {"local": [], "global": []}

    def _wrap_table(table, bucket):
        real_search = table.search

        def wrapped_search(*args, **kwargs):
            q = real_search(*args, **kwargs)
            record = {"args": args, "selected": None, "rows": None}
            bucket.append(record)
            real_select = q.select

            def wrapped_select(cols, *sa, **skw):
                record["selected"] = list(cols)
                q2 = real_select(cols, *sa, **skw)
                real_limit = q2.limit

                def wrapped_limit(*la, **lkw):
                    q3 = real_limit(*la, **lkw)
                    real_to_list = q3.to_list

                    def wrapped_to_list(*ta, **tkw):
                        rows = real_to_list(*ta, **tkw)
                        record["rows"] = rows
                        return rows

                    q3.to_list = wrapped_to_list
                    return q3

                q2.limit = wrapped_limit
                return q2

            q.select = wrapped_select
            return q

        monkeypatch.setattr(table, "search", wrapped_search)

    _wrap_table(local_table, observed["local"])
    _wrap_table(global_table, observed["global"])

    queries = ["Good morning.", "Run away!", "Hold on."]
    results = tm.search(queries, top_k=2, similarity_threshold=0.80)

    # Exactly 1 batched search call per table
    assert len(observed["local"]) == 1
    assert len(observed["global"]) == 1

    for bucket_name in ("local", "global"):
        rec = observed[bucket_name][0]
        assert rec["selected"] is not None
        assert "vector" not in rec["selected"]
        assert set(rec["selected"]) == {
            "source", "target", "episode", "is_user_edited", "character", "_distance", "query_index",
        }
        assert rec["rows"]
        for row in rec["rows"]:
            assert "vector" not in row

    # Local-over-global precedence for identical source with equal similarity score
    assert results[0][0]["source"] == "Good morning."
    assert results[0][0]["target"] == "Καλημέρα (local)."
    assert results[0][0]["is_global"] is False

    # Global user-edited match is returned with boosted score capped at 1.0
    assert results[1][0]["source"] == "Run away!"
    assert results[1][0]["target"] == "Τρέχα μακριά!"
    assert results[1][0]["is_global"] is True
    assert results[1][0]["is_user_edited"] is True
    assert results[1][0]["score"] == 1.0

    # Local-only match
    assert results[2][0]["source"] == "Hold on."
    assert results[2][0]["target"] == "Περίμενε (local)."
    assert results[2][0]["is_global"] is False


def test_search_chunks_large_batches_and_preserves_index_mapping(tm_dir, monkeypatch):
    tm = TranslationMemory("ChunkedBatchShow", lang_code="el")
    sources = [f"Unique cue {i}." for i in range(5)]
    targets = [f"Ατάκα {i}." for i in range(5)]
    tm.add_translations(sources, targets, episode_name="S01E01")

    monkeypatch.setattr(tm_module, "_VECTOR_SEARCH_BATCH_SIZE", 2)
    table = tm._get_table()
    batch_sizes = []
    real_search = table.search

    def tracking_search(query_vec, *args, **kwargs):
        arr = np.asarray(query_vec)
        batch_sizes.append(1 if arr.ndim == 1 else len(arr))
        return real_search(query_vec, *args, **kwargs)

    monkeypatch.setattr(table, "search", tracking_search)

    res = tm.search(sources, top_k=1, similarity_threshold=0.90)
    assert batch_sizes == [2, 2, 1]
    assert set(res.keys()) == {0, 1, 2, 3, 4}
    for i, expected_target in enumerate(targets):
        assert res[i][0]["target"] == expected_target


def test_search_falls_back_when_table_double_lacks_batch_or_select(tm_dir, monkeypatch):
    class _SingleVectorQuery:
        def __init__(self, rows, fail_select=False):
            self._rows = rows
            self._fail_select = fail_select

        def select(self, cols):
            if self._fail_select:
                raise RuntimeError("select not supported")
            return self

        def limit(self, n):
            self._rows = self._rows[:n]
            return self

        def to_list(self):
            return list(self._rows)

    class _LegacyMockTable:
        def __init__(self, fail_select=False):
            self.calls = []
            self.fail_select = fail_select

        def search(self, vec):
            self.calls.append(vec)
            if isinstance(vec, np.ndarray) and vec.ndim > 1:
                raise TypeError("batch search not supported")
            return _SingleVectorQuery(
                [{
                    "source": "Hello.",
                    "target": "Γεια.",
                    "episode": "S01E01",
                    "is_user_edited": False,
                    "character": "",
                    "_distance": 0.1,
                }],
                fail_select=self.fail_select,
            )

    tm = TranslationMemory("FallbackShow", lang_code="el")
    mock_table = _LegacyMockTable(fail_select=True)
    monkeypatch.setattr(tm, "_get_table", lambda: mock_table)
    monkeypatch.setattr(tm_module, "_get_global_shared_tm", lambda *a, **k: type("_Empty", (), {"_get_table": lambda self: None})())

    res = tm.search(["Hello.", "World."], top_k=1, similarity_threshold=0.80)
    assert set(res.keys()) == {0, 1}
    assert res[0][0]["target"] == "Γεια."
    assert res[1][0]["target"] == "Γεια."
    # First call attempted batch (failed), followed by 2 per-line fallback calls
    assert len(mock_table.calls) == 3


def test_sample_lines_for_few_shot_is_deterministic_and_bounded():
    from utils.translation_memory import sample_lines_for_few_shot, WHOLE_EPISODE_TM_SEARCH_CAP

    small = list(range(10))
    assert sample_lines_for_few_shot(small, max_lines=64) == small
    assert sample_lines_for_few_shot([], max_lines=64) == []
    assert sample_lines_for_few_shot([5, 10, 15], max_lines=1) == [5]

    large = list(range(1200))
    sampled_a = sample_lines_for_few_shot(large)
    sampled_b = sample_lines_for_few_shot(large)
    assert sampled_a == sampled_b
    assert len(sampled_a) == WHOLE_EPISODE_TM_SEARCH_CAP
    assert sampled_a[0] == 0
    assert sampled_a[-1] == 1199
    assert sampled_a == sorted(set(sampled_a))
def test_get_stats_projects_columns_and_never_calls_full_to_arrow(tm_dir, monkeypatch):
    tm = TranslationMemory("ProjectedStatsShow", lang_code="el")
    # Insert >10 rows across multiple episodes with a mix of auto and user-edited rows
    tm.add_translations(
        [f"Episode 1 line {i}" for i in range(6)],
        [f"Επεισόδιο 1 γραμμή {i}" for i in range(6)],
        episode_name="S01E01",
        is_user_edited=False,
    )
    tm.add_translations(
        [f"Episode 2 line {i}" for i in range(5)],
        [f"Επεισόδιο 2 γραμμή {i}" for i in range(5)],
        episode_name="S01E02",
        is_user_edited=False,
    )
    tm.add_translations(
        [f"Episode 3 edited {i}" for i in range(4)],
        [f"Επεισόδιο 3 διορθωμένο {i}" for i in range(4)],
        episode_name="S01E03",
        is_user_edited=True,
    )

    table = tm._get_table()
    real_search = table.search
    observed = {"search_calls": 0, "selected": None, "limit": "unset"}

    class _QuerySpy:
        def __init__(self, inner):
            self._inner = inner

        def select(self, columns):
            observed["selected"] = list(columns)
            self._inner = self._inner.select(columns)
            return self

        def limit(self, value):
            observed["limit"] = value
            self._inner = self._inner.limit(value)
            return self

        def to_arrow(self):
            return self._inner.to_arrow()

    def spy_search(*args, **kwargs):
        observed["search_calls"] += 1
        return _QuerySpy(real_search(*args, **kwargs))

    monkeypatch.setattr(table, "search", spy_search)
    monkeypatch.setattr(
        table,
        "to_arrow",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("table.to_arrow() must not be called")),
    )

    stats = tm.get_stats()
    assert observed["search_calls"] == 1
    assert observed["selected"] == ["episode", "is_user_edited"]
    assert observed["limit"] is None
    assert stats == {
        "total_records": 15,
        "unique_episodes": 3,
        "user_edited_count": 4,
        "project": "ProjectedStatsShow",
    }


def test_get_stats_handles_empty_table_nulls_and_test_double_fallback(tm_dir, monkeypatch):
    import pyarrow as pa

    # 1. Real LanceDB table with 0 rows (all rows deleted)
    tm = TranslationMemory("EmptyTableShow", lang_code="el")
    tm.add_translations(["Hello."], ["Γεια."], episode_name="S01E01")
    table = tm._get_table()
    table.delete("episode = 'S01E01'")
    assert tm.get_stats() == {
        "total_records": 0,
        "unique_episodes": 0,
        "user_edited_count": 0,
        "project": "EmptyTableShow",
    }

    # 2. Table with null episode and null is_user_edited values (matches prior len(set(episodes)) / truthy sum)
    embedder = tm._get_embedder()
    vecs = embedder.encode(["Line A", "Line B", "Line C"])
    null_tm = TranslationMemory("NullValuesShow", lang_code="el")
    db = null_tm._get_db()
    arrow_tbl = pa.table(
        {
            "source_hash": pa.array(["h1", "h2", "h3"], type=pa.string()),
            "source": pa.array(["Line A", "Line B", "Line C"], type=pa.string()),
            "target": pa.array(["Α", "Β", "Γ"], type=pa.string()),
            "vector": pa.FixedSizeListArray.from_arrays(
                pa.array(vecs.ravel(), type=pa.float32()), vecs.shape[1]
            ),
            "episode": pa.array(["S01E01", None, None], type=pa.string()),
            "character": pa.array(["", "", ""], type=pa.string()),
            "is_user_edited": pa.array([True, False, None], type=pa.bool_()),
            "timestamp": pa.array(["2026-01-01T00:00:00"] * 3, type=pa.string()),
        }
    )
    db.create_table(null_tm.TABLE_NAME, data=arrow_tbl)
    assert null_tm.get_stats() == {
        "total_records": 3,
        "unique_episodes": 2,
        "user_edited_count": 1,
        "project": "NullValuesShow",
    }

    # 3. Minimal test double without search() falls back to to_arrow()
    class _MinimalTable:
        def to_arrow(self):
            return pa.table(
                {
                    "episode": pa.array(["E1", "E1", "E2"], type=pa.string()),
                    "is_user_edited": pa.array([True, False, True], type=pa.bool_()),
                }
            )

    monkeypatch.setattr(null_tm, "_get_table", lambda: _MinimalTable())
    assert null_tm.get_stats() == {
        "total_records": 3,
        "unique_episodes": 2,
        "user_edited_count": 2,
        "project": "NullValuesShow",
    }


def test_tm_stats_and_edit_stats_endpoints_contract(tm_dir):
    from main import app

    storage.create_project("StatsEndpointShow", {"show_name": "StatsEndpointShow", "target_language": "Greek"})
    tm = TranslationMemory("StatsEndpointShow", lang_code="el")
    tm.add_translations(
        [f"Auto line {i}" for i in range(9)],
        [f"Αυτόματη γραμμή {i}" for i in range(9)],
        episode_name="S01E01",
        is_user_edited=False,
    )
    tm.add_translations(
        [f"Edited line {i}" for i in range(3)],
        [f"Διορθωμένη γραμμή {i}" for i in range(3)],
        episode_name="S01E02",
        is_user_edited=True,
    )

    client = TestClient(app)

    tm_resp = client.get("/projects/StatsEndpointShow/tm/stats")
    assert tm_resp.status_code == 200
    assert tm_resp.json() == {
        "total_records": 12,
        "unique_episodes": 2,
        "user_edited_count": 3,
        "project": "StatsEndpointShow",
    }

    edit_resp = client.get("/projects/StatsEndpointShow/edit-stats")
    assert edit_resp.status_code == 200
    edit_payload = edit_resp.json()
    assert set(edit_payload.keys()) == {"total_records", "user_edited_records", "edit_ratio"}
    assert edit_payload["total_records"] == 12
    assert edit_payload["user_edited_records"] == 3
    assert edit_payload["edit_ratio"] == pytest.approx(0.25)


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
def test_build_few_shot_block_ranks_verified_and_deduplicates_normalized_variants(tm_dir, monkeypatch):
    tm = TranslationMemory("FewShotRankShow", lang_code="el")
    monkeypatch.setattr(
        tm,
        "search",
        lambda lines, top_k=2, similarity_threshold=0.80: {
            0: [
                {"source": "Hold on!", "target": "Περίμενε!", "score": 0.82, "is_user_edited": False},
                {"source": "hold on...", "target": "περίμενε...", "score": 0.83, "is_user_edited": False},
            ],
            1: [
                {"source": "Where are you?", "target": "Πού είσαι;", "score": 0.91, "is_user_edited": True},
            ],
            2: [
                {"source": "- Hold on", "target": "Κρατήσου.", "score": 0.81, "is_user_edited": True},
            ],
        },
    )

    block = tm.build_few_shot_block(
        ["Wait a second.", "Where are you going?", "Hold tight."],
        target_language="Greek",
        max_examples=2,
    )
    assert block == (
        "Previous translations for reference:\n"
        "  EN: Where are you?\n"
        "  GR: Πού είσαι; [verified]\n"
        "  EN: - Hold on\n"
        "  GR: Κρατήσου. [verified]"
    )


def test_normalize_line_strips_html_ass_and_escapes_for_parity():
    from utils.translation_memory import _normalize_line, _text_hash

    variants = [
        "Hello world!",
        "<i>Hello world!</i>",
        '<font color="#FFFFFF" size="20">Hello world!</font>',
        "{\\an8}Hello world!",
        "{\\an8\\pos(320,40)}Hello\\Nworld!",
        "<i>Hello\\nworld!</i>",
    ]
    norms = {_normalize_line(v) for v in variants}
    hashes = {_text_hash(v) for v in variants}
    assert norms == {"hello world"}
    assert len(hashes) == 1


def test_punctuation_only_tagged_cues_do_not_collide_or_reuse(tm_dir, monkeypatch):
    from utils.translation_memory import _normalize_line, _text_hash

    assert _normalize_line("<i>...</i>") == ""
    assert _normalize_line("<i>?!</i>") == ""
    assert _normalize_line("{\\an8}...") == ""
    assert _same_line("<i>...</i>", "<i>?!</i>") is False
    assert _same_line("<i>...</i>", "<i>...</i>") is False
    assert _text_hash("<i>...</i>") != _text_hash("<i>?!</i>")

    tm = TranslationMemory("TaggedPunctShow", lang_code="el")
    added = tm.add_translations(["<i>...</i>", "<i>?!</i>"], ["<i>...</i>", "<i>?!</i>"], episode_name="S01E01")
    assert added == 2

    monkeypatch.setattr(
        tm,
        "_get_embedder",
        lambda: (_ for _ in ()).throw(AssertionError("embedder should not be called")),
    )
    assert tm.get_exact_matches(["<i>...</i>", "<i>?!</i>"]) == {}


def test_get_exact_matches_counts_visible_words_after_stripping_markup(tm_dir, monkeypatch):
    tm = TranslationMemory("VisibleWordShow", lang_code="el")
    tm.add_translations(
        ["Hello world.", "One two three."],
        ["Γεια κόσμε.", "Ένα δύο τρία."],
        episode_name="S01E01",
    )

    monkeypatch.setattr(
        tm,
        "_get_embedder",
        lambda: (_ for _ in ()).throw(AssertionError("embedder should not be called")),
    )
    exact = tm.get_exact_matches(
        [
            '<font color="#ff0000" size="20">Hello world.</font>',
            "{\\an8\\pos(320,40)}Hello\\Nworld!",
            "<i>One two three.</i>",
            "<i></i>",
        ],
        max_words=2,
    )
    assert 0 in exact and exact[0]["target"] == "Γεια κόσμε." and exact[0]["source"] == "Hello world."
    assert 1 in exact and exact[1]["target"] == "Γεια κόσμε."
    assert 2 not in exact  # 3 visible words > max_words=2
    assert 3 not in exact  # 0 visible words


def test_legacy_pre_markup_strip_hash_rows_remain_readable_protected_and_converge(tm_dir, monkeypatch):
    from utils.translation_memory import _legacy_pre_markup_text_hash, _text_hash

    tm = TranslationMemory("LegacyMarkupShow", lang_code="el")
    embedder = tm._get_embedder()
    vectors = embedder.encode(["<i>Hold on.</i>", "{\\an8}Good morning."])

    legacy_h1 = _legacy_pre_markup_text_hash("<i>Hold on.</i>")
    legacy_h2 = _legacy_pre_markup_text_hash("{\\an8}Good morning.")
    assert legacy_h1 != _text_hash("<i>Hold on.</i>")
    assert legacy_h2 != _text_hash("{\\an8}Good morning.")

    db = tm._get_db()
    db.create_table(
        tm.TABLE_NAME,
        data=[
            {
                "source_hash": legacy_h1,
                "source": "<i>Hold on.</i>",
                "target": "<i>Κρατήσου.</i>",
                "vector": vectors[0].tolist(),
                "episode": "S01E01",
                "character": "",
                "is_user_edited": True,
                "timestamp": "2026-01-01T00:00:00",
            },
            {
                "source_hash": legacy_h2,
                "source": "{\\an8}Good morning.",
                "target": "{\\an8}Καλημέρα (παλιό).",
                "vector": vectors[1].tolist(),
                "episode": "S01E01",
                "character": "",
                "is_user_edited": False,
                "timestamp": "2026-01-01T00:00:00",
            },
        ],
    )

    # Scalar fast path reads both legacy pre-markup-strip rows without calling _get_embedder
    with monkeypatch.context() as m:
        m.setattr(
            tm,
            "_get_embedder",
            lambda: (_ for _ in ()).throw(AssertionError("embedder should not be called")),
        )
        exact = tm.get_exact_matches(["<i>Hold on.</i>", "{\\an8}Good morning."])
        assert exact[0]["target"] == "<i>Κρατήσου.</i>"
        assert exact[0]["source"] == "<i>Hold on.</i>"
        assert exact[0]["is_user_edited"] is True
        assert exact[1]["target"] == "{\\an8}Καλημέρα (παλιό)."
        assert exact[1]["is_user_edited"] is False

    # Automatic write preserves legacy user-edited row and converges legacy auto row
    added = tm.add_translations(
        ["<i>Hold on.</i>", "{\\an8}Good morning."],
        ["<i>Περίμενε.</i>", "{\\an8}Καλημέρα (νέο)."],
        episode_name="S01E02",
        is_user_edited=False,
    )
    assert added == 1
    stats = tm.get_stats()
    assert stats["total_records"] == 2
    assert stats["user_edited_count"] == 1

    exact_after_auto = tm.get_exact_matches(["<i>Hold on.</i>", "Good morning!"])
    assert exact_after_auto[0]["target"] == "<i>Κρατήσου.</i>"
    assert exact_after_auto[0]["is_user_edited"] is True
    assert exact_after_auto[1]["target"] == "{\\an8}Καλημέρα (νέο)."
    assert exact_after_auto[1]["is_user_edited"] is False

    # User edit replaces legacy user-edited row cleanly with a single normalized-hash row
    tm.add_translations(["<i>Hold on.</i>"], ["<i>Στάσου.</i>"], episode_name="S01E03", is_user_edited=True)
    stats_after_edit = tm.get_stats()
    assert stats_after_edit["total_records"] == 2
    assert stats_after_edit["user_edited_count"] == 1

    exact_after_edit = tm.get_exact_matches(["Hold on.", "<i>Hold on!</i>"])
    assert exact_after_edit[0]["target"] == "<i>Στάσου.</i>"
    assert exact_after_edit[1]["target"] == "<i>Στάσου.</i>"


def test_add_translations_embeds_clean_text_while_storing_raw_source(tm_dir, monkeypatch):
    encode_calls = []

    class _RecordingEmbedder:
        def encode(self, texts, **kwargs):
            encode_calls.append(list(texts))
            return np.array([[1.0, 0.0, 0.0, 0.0] for _ in texts], dtype=np.float32)

    monkeypatch.setattr(tm_module, "_EMBEDDING_VECTOR_CACHE", OrderedDict())
    tm = TranslationMemory("CleanEmbedShow", lang_code="el")
    monkeypatch.setattr(tm, "_get_embedder", lambda: _RecordingEmbedder())

    added = tm.add_translations(
        ["<i>Hello world!</i>", "{\\an8\\pos(320,40)}Stay\\Nback!"],
        ["<i>Γεια κόσμε!</i>", "{\\an8\\pos(320,40)}Μείνε\\Nπίσω!"],
        episode_name="S01E01",
    )
    assert added == 2
    assert encode_calls == [["Hello world!", "Stay back!"]]

    rows = tm._get_table().to_arrow().to_pylist()
    assert {r["source"] for r in rows} == {
        "<i>Hello world!</i>",
        "{\\an8\\pos(320,40)}Stay\\Nback!",
    }


def test_search_deduplicates_markup_variants_and_skips_tag_only_cues(tm_dir, monkeypatch):
    encode_calls = []
    vectors = {
        "Hello world!": np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32),
        "...": np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float32),
        "?!": np.array([0.0, 0.0, 1.0, 0.0], dtype=np.float32),
    }

    class _ControlledEmbedder:
        def encode(self, texts, **kwargs):
            encode_calls.append(list(texts))
            return np.stack([vectors[t] for t in texts]).astype(np.float32)

    monkeypatch.setattr(TranslationMemory, "_get_embedder", lambda self: _ControlledEmbedder())
    monkeypatch.setattr(tm_module, "_EMBEDDING_VECTOR_CACHE", OrderedDict())
    tm_module._GLOBAL_TM_CACHE.clear()

    tm = TranslationMemory("MarkupSearchShow", lang_code="el")
    tm.add_translations(
        ["<i>Hello world!</i>", "...", "?!"],
        ["Γεια κόσμε!", "...", ";!"],
        episode_name="S01E01",
    )

    search_batch_sizes = []
    orig_search_table_vectors = tm_module._search_table_vectors

    def _spy_search_table_vectors(table, embeddings, top_k, label):
        search_batch_sizes.append(len(np.asarray(embeddings)))
        return orig_search_table_vectors(table, embeddings, top_k, label)

    monkeypatch.setattr(tm_module, "_search_table_vectors", _spy_search_table_vectors)

    # Markup variants collapse into 1 embedding + 1 LanceDB vector query; tag-only cues are skipped.
    tm_module._EMBEDDING_VECTOR_CACHE.clear()
    encode_calls.clear()
    search_batch_sizes.clear()

    results = tm.search(
        [
            "<i>Hello world!</i>",
            "{\\an8\\pos(320,40)}Hello\\Nworld!",
            "<i></i>",
            "{\\an8}",
            "Hello world!",
            "   ",
        ],
        top_k=2,
        similarity_threshold=0.80,
    )
    assert encode_calls == [["Hello world!"]]
    assert search_batch_sizes == [1]
    assert set(results.keys()) == {0, 1, 4}
    for idx in (0, 1, 4):
        assert results[idx][0]["target"] == "Γεια κόσμε!"
    # Fanned-out results must be independent copies
    results[0][0]["target"] = "mutated"
    assert results[1][0]["target"] == "Γεια κόσμε!"

    # Punctuation-only tagged cues remain distinct via _text_hash fallback
    tm_module._EMBEDDING_VECTOR_CACHE.clear()
    encode_calls.clear()
    search_batch_sizes.clear()

    punct_results = tm.search(
        ["<i>...</i>", "<i>?!</i>", "..."],
        top_k=1,
        similarity_threshold=0.80,
    )
    assert encode_calls == [["...", "?!"]]
    assert search_batch_sizes == [2]
    assert punct_results[0][0]["target"] == "..."
    assert punct_results[1][0]["target"] == ";!"
    assert punct_results[2][0]["target"] == "..."

    # Purely tag-only input returns empty without embedding or querying LanceDB
    encode_calls.clear()
    search_batch_sizes.clear()
    assert tm.search(["<i></i>", "{\\an8}", ""], top_k=2, similarity_threshold=0.80) == {}
    assert encode_calls == []
    assert search_batch_sizes == []


def test_ancestor_chain_exact_matches_and_precedence(tm_dir):
    tm_module._GLOBAL_TM_CACHE.clear()
    storage.create_project("TM_Grandparent", {"target_language": "Greek"})
    storage.create_project("TM_Parent", {"target_language": "Greek", "parent_project": "TM_Grandparent"})
    storage.create_project("TM_Child", {"target_language": "Greek", "parent_project": "TM_Parent"})

    gp_tm = TranslationMemory("TM_Grandparent", lang_code="el")
    parent_tm = TranslationMemory("TM_Parent", lang_code="el")
    global_tm = tm_module._get_global_shared_tm("all-MiniLM-L6-v2", "el")

    gp_tm.add_translations(
        ["Only in grandparent.", "Shared gp and parent.", "Shared all auto."],
        ["Μόνο παππούς.", "Παππούς νικάει global.", "Παππούς auto."],
        episode_name="GP_E01",
        is_user_edited=False,
    )
    parent_tm.add_translations(
        ["Parent auto catchphrase.", "Shared gp and parent.", "Shared all auto."],
        ["Ατάκα γονέα.", "Γονέας νικάει παππού.", "Γονέας auto."],
        episode_name="P_E01",
        is_user_edited=False,
    )
    parent_tm.add_translations(
        ["Parent edited line.", "Edited beats local auto."],
        ["Επεξεργασμένο γονέα.", "Γονέας edited."],
        episode_name="P_E02",
        is_user_edited=True,
    )
    # Global automatic row for a line also present in grandparent (grandparent must beat global)
    global_tm.add_translations(
        ["Only in grandparent."],
        ["Global fallback."],
        episode_name="Other:E01",
        is_user_edited=False,
    )

    # First episode of child (no local table yet): inherits parent auto & edited + grandparent
    child_tm = TranslationMemory("TM_Child", lang_code="el")
    first_ep_exact = child_tm.get_exact_matches([
        "Parent auto catchphrase.",
        "Parent edited line.",
        "Only in grandparent.",
        "Shared gp and parent.",
    ])
    assert first_ep_exact[0]["target"] == "Ατάκα γονέα."
    assert first_ep_exact[0]["is_user_edited"] is False
    assert first_ep_exact[1]["target"] == "Επεξεργασμένο γονέα."
    assert first_ep_exact[1]["is_user_edited"] is True
    assert first_ep_exact[2]["target"] == "Μόνο παππούς."
    assert first_ep_exact[3]["target"] == "Γονέας νικάει παππού."

    # Add local child rows: local beats parent at same edit tier; user-edited beats automatic across scopes
    child_tm.add_translations(
        ["Shared all auto.", "Edited beats local auto."],
        ["Παιδί auto.", "Παιδί auto lose."],
        episode_name="C_E01",
        is_user_edited=False,
    )
    child_tm.add_translations(
        ["Parent edited line."],
        ["Επεξεργασμένο παιδιού."],
        episode_name="C_E01",
        is_user_edited=True,
    )

    exact = child_tm.get_exact_matches([
        "Shared all auto.",
        "Parent edited line.",
        "Edited beats local auto.",
    ])
    assert exact[0]["target"] == "Παιδί auto."
    assert exact[1]["target"] == "Επεξεργασμένο παιδιού."
    assert exact[1]["is_user_edited"] is True
    assert exact[2]["target"] == "Γονέας edited."
    assert exact[2]["is_user_edited"] is True


def test_ancestor_chain_search_reuses_single_embedding_batch_and_scope_precedence(tm_dir, monkeypatch):
    encode_calls = []
    base_embedder = _Embedder()

    class _CountingEmbedder:
        def encode(self, texts, **kwargs):
            encode_calls.append(list(texts))
            return base_embedder.encode(texts, **kwargs)

    monkeypatch.setattr(TranslationMemory, "_get_embedder", lambda self: _CountingEmbedder())
    monkeypatch.setattr(tm_module, "_EMBEDDING_VECTOR_CACHE", OrderedDict())
    tm_module._GLOBAL_TM_CACHE.clear()

    storage.create_project("Search_GP", {"target_language": "Greek"})
    storage.create_project("Search_Parent", {"target_language": "Greek", "parent_project": "Search_GP"})
    storage.create_project("Search_Child", {"target_language": "Greek", "parent_project": "Search_Parent"})

    gp_tm = TranslationMemory("Search_GP", lang_code="el")
    parent_tm = TranslationMemory("Search_Parent", lang_code="el")
    child_tm = TranslationMemory("Search_Child", lang_code="el")

    gp_tm.add_translations(
        ["Grandparent unique.", "Shared line."],
        ["Παππούς μόνο.", "Κοινή παππού."],
        episode_name="GP_E01",
    )
    parent_tm.add_translations(
        ["Parent unique.", "Shared line.", "Child vs parent."],
        ["Γονέας μόνο.", "Κοινή γονέα.", "Από γονέα."],
        episode_name="P_E01",
    )
    child_tm.add_translations(
        ["Child vs parent."],
        ["Από παιδί."],
        episode_name="C_E01",
    )

    tm_module._EMBEDDING_VECTOR_CACHE.clear()
    encode_calls.clear()

    results = child_tm.search(
        ["Child vs parent.", "Shared line.", "Parent unique.", "Grandparent unique."],
        top_k=2,
        similarity_threshold=0.80,
    )

    # Embeddings computed exactly once for the whole search across local + parent + grandparent
    assert len(encode_calls) == 1
    assert len(encode_calls[0]) == 4

    # Closest-scope precedence on duplicate source lines
    assert results[0][0]["target"] == "Από παιδί."
    assert results[0][0]["is_global"] is False
    assert results[1][0]["target"] == "Κοινή γονέα."
    assert results[1][0]["is_global"] is False
    assert results[2][0]["target"] == "Γονέας μόνο."
    assert results[3][0]["target"] == "Παππούς μόνο."
    for hits in results.values():
        for h in hits:
            assert "_scope_rank" not in h


def test_inherit_tm_false_blocks_ancestor_lookups(tm_dir):
    tm_module._GLOBAL_TM_CACHE.clear()
    storage.create_project("Flag_GP", {"target_language": "Greek"})
    storage.create_project("Flag_Parent", {"target_language": "Greek", "parent_project": "Flag_GP"})
    storage.create_project(
        "Flag_Child",
        {"target_language": "Greek", "parent_project": "Flag_Parent", "settings": {"inherit_tm": False}},
    )

    TranslationMemory("Flag_GP", lang_code="el").add_translations(
        ["Grandparent line."], ["Γραμμή παππού."], episode_name="GP_E01"
    )
    TranslationMemory("Flag_Parent", lang_code="el").add_translations(
        ["Parent line."], ["Γραμμή γονέα."], episode_name="P_E01"
    )

    child_tm = TranslationMemory("Flag_Child", lang_code="el")
    assert child_tm.get_exact_matches(["Parent line.", "Grandparent line."]) == {}
    assert child_tm.search(["Parent line.", "Grandparent line."], top_k=2, similarity_threshold=0.80) == {}

    # Re-enable on child, disable on parent: child inherits parent, stops before grandparent
    storage.update_project_metadata("Flag_Child", {"settings": {"inherit_tm": True}})
    storage.update_project_metadata("Flag_Parent", {"settings": {"inherit_tm": False}})

    exact = child_tm.get_exact_matches(["Parent line.", "Grandparent line."])
    assert 0 in exact and exact[0]["target"] == "Γραμμή γονέα."
    assert 1 not in exact

    search_res = child_tm.search(["Parent line.", "Grandparent line."], top_k=2, similarity_threshold=0.80)
    assert 0 in search_res and search_res[0][0]["target"] == "Γραμμή γονέα."
    assert 1 not in search_res


def test_ancestor_chain_cycle_guard_and_no_duplicate_queries(tm_dir, monkeypatch):
    tm_module._GLOBAL_TM_CACHE.clear()
    storage.create_project("Cycle_Self", {"target_language": "Greek", "parent_project": "Cycle_Self"})
    storage.create_project("Cycle_A", {"target_language": "Greek", "parent_project": "Cycle_B"})
    storage.create_project("Cycle_B", {"target_language": "Greek", "parent_project": "Cycle_A"})

    TranslationMemory("Cycle_Self", lang_code="el").add_translations(["Self line."], ["Εαυτός."], episode_name="E01")
    TranslationMemory("Cycle_B", lang_code="el").add_translations(["From B."], ["Από Β."], episode_name="E01")

    self_tm = TranslationMemory("Cycle_Self", lang_code="el")
    assert self_tm._resolve_ancestor_projects() == []
    assert self_tm.get_exact_matches(["Self line."])[0]["target"] == "Εαυτός."

    a_tm = TranslationMemory("Cycle_A", lang_code="el")
    assert a_tm._resolve_ancestor_projects() == ["Cycle_B"]

    queried_labels = []
    orig_search_table_vectors = tm_module._search_table_vectors

    def _spy_search(table, embeddings, top_k, label):
        queried_labels.append(label)
        return orig_search_table_vectors(table, embeddings, top_k, label)

    monkeypatch.setattr(tm_module, "_search_table_vectors", _spy_search)
    res = a_tm.search(["From B."], top_k=1, similarity_threshold=0.80)
    assert res[0][0]["target"] == "Από Β."
    assert queried_labels == ["Ancestor[Cycle_B]"]


def test_missing_or_unreadable_ancestor_tables_do_not_create_dirs_and_fall_back(tm_dir):
    tm_module._GLOBAL_TM_CACHE.clear()
    storage.create_project("Missing_GP", {"target_language": "Greek"})
    storage.create_project("Missing_Parent", {"target_language": "Greek", "parent_project": "Missing_GP"})
    storage.create_project("Missing_Child", {"target_language": "Greek", "parent_project": "Missing_Parent"})

    TranslationMemory("Missing_GP", lang_code="el").add_translations(
        ["From grandparent."], ["Από παππού."], episode_name="GP_E01"
    )
    parent_dir = tm_dir / "Missing_Parent_el"
    assert not parent_dir.exists()

    child_tm = TranslationMemory("Missing_Child", lang_code="el")
    exact = child_tm.get_exact_matches(["From grandparent."])
    search_res = child_tm.search(["From grandparent."], top_k=1, similarity_threshold=0.80)

    assert exact[0]["target"] == "Από παππού."
    assert search_res[0][0]["target"] == "Από παππού."
    # Read-only lookup must never create a directory for a parent without a TM
    assert not parent_dir.exists()

    # Corrupt/unreadable parent directory is non-fatal and falls back to grandparent
    parent_dir.mkdir(parents=True, exist_ok=True)
    (parent_dir / "translations.lance").write_text("not a valid lance table", encoding="utf-8")
    assert child_tm.get_exact_matches(["From grandparent."])[0]["target"] == "Από παππού."
    assert child_tm.search(["From grandparent."], top_k=1, similarity_threshold=0.80)[0][0]["target"] == "Από παππού."


def test_ancestor_lookup_respects_lang_code_isolation(tm_dir):
    tm_module._GLOBAL_TM_CACHE.clear()
    storage.create_project("Lang_Parent", {"target_language": "Greek"})
    storage.create_project("Lang_Child", {"target_language": "Greek", "parent_project": "Lang_Parent"})

    TranslationMemory("Lang_Parent", lang_code="es").add_translations(
        ["Hello."], ["Hola."], episode_name="P_E01"
    )
    TranslationMemory("Lang_Parent", lang_code="el").add_translations(
        ["Hello."], ["Γεια."], episode_name="P_E01"
    )

    child_el = TranslationMemory("Lang_Child", lang_code="el")
    child_fr = TranslationMemory("Lang_Child", lang_code="fr")

    assert child_el.get_exact_matches(["Hello."])[0]["target"] == "Γεια."
    assert child_fr.get_exact_matches(["Hello."]) == {}
    assert child_fr.search(["Hello."], top_k=1, similarity_threshold=0.80) == {}
    assert not (tm_dir / "Lang_Parent_fr").exists()


def test_child_tm_write_stats_and_clear_do_not_affect_parent(tm_dir):
    tm_module._GLOBAL_TM_CACHE.clear()
    storage.create_project("Scope_Parent", {"target_language": "Greek"})
    storage.create_project("Scope_Child", {"target_language": "Greek", "parent_project": "Scope_Parent"})

    parent_tm = TranslationMemory("Scope_Parent", lang_code="el")
    child_tm = TranslationMemory("Scope_Child", lang_code="el")

    parent_tm.add_translations(["Parent line."], ["Γονέας."], episode_name="P_E01")
    child_tm.add_translations(["Child line."], ["Παιδί."], episode_name="C_E01")

    # Stats remain strictly scoped to each project's own table
    assert parent_tm.get_stats()["total_records"] == 1
    assert child_tm.get_stats()["total_records"] == 1

    # Clearing child TM must not modify or delete parent rows
    child_tm.clear()
    assert child_tm.get_stats()["total_records"] == 0
    assert parent_tm.get_stats()["total_records"] == 1
    assert parent_tm.get_exact_matches(["Parent line."])[0]["target"] == "Γονέας."
    # Child still inherits parent line after clearing its own table
    assert child_tm.get_exact_matches(["Parent line."])[0]["target"] == "Γονέας."


def test_source_hash_scalar_index_created_once_and_reset_on_clear(tm_dir, monkeypatch):
    tm = TranslationMemory("ScalarIndexShow", lang_code="el")
    tm.add_translations(["Hello world."], ["Γεια κόσμε."], episode_name="S01E01")

    table = tm._get_table()
    indices = table.list_indices()
    assert any("source_hash" in (getattr(idx, "columns", None) or ()) for idx in indices)
    assert tm._source_hash_indexed is True

    # Opening the already-indexed table on a fresh TM detects the existing index and skips recreation
    fresh = TranslationMemory("ScalarIndexShow", lang_code="el")
    create_calls = []
    db = fresh._get_db()
    real_open = db.open_table

    def spy_open(name):
        tbl = real_open(name)
        real_create_scalar = tbl.create_scalar_index
        real_create_index = tbl.create_index

        def spy_create_scalar(*args, **kwargs):
            create_calls.append(("create_scalar_index", args, kwargs))
            return real_create_scalar(*args, **kwargs)

        def spy_create_index(*args, **kwargs):
            create_calls.append(("create_index", args, kwargs))
            return real_create_index(*args, **kwargs)

        monkeypatch.setattr(tbl, "create_scalar_index", spy_create_scalar)
        monkeypatch.setattr(tbl, "create_index", spy_create_index)
        return tbl

    monkeypatch.setattr(db, "open_table", spy_open)
    opened_table = fresh._get_table()
    assert opened_table is not None
    assert create_calls == []
    assert fresh._source_hash_indexed is True

    # clear() resets _source_hash_indexed so the recreated table gets indexed again
    tm.clear()
    assert tm._source_hash_indexed is False
    tm.add_translations(["Good morning."], ["Καλημέρα."], episode_name="S01E02")
    assert tm._source_hash_indexed is True
    assert any("source_hash" in (getattr(idx, "columns", None) or ()) for idx in tm._get_table().list_indices())

    # Lightweight test double without create_scalar_index / list_indices stays unaffected
    tm._source_hash_indexed = False
    tm._ensure_source_hash_index(object())
    assert tm._source_hash_indexed is True


def test_add_translations_per_row_episodes_and_global_shared_propagation(tm_dir):
    tm_module._GLOBAL_TM_CACHE.clear()
    tm = TranslationMemory("EpAttrShow", lang_code="el")
    added = tm.add_translations(
        ["Line one.", "Line two.", "Line three."],
        ["Γραμμή ένα.", "Γραμμή δύο.", "Γραμμή τρία."],
        episode_name="S01E02",
        is_user_edited=True,
        episodes=["S01E01", "", "S01E03"],
    )
    assert added == 3
    assert tm.get_stats()["unique_episodes"] == 3

    local_rows = {r["source"]: r["episode"] for r in tm._get_table().to_arrow().to_pylist()}
    assert local_rows == {
        "Line one.": "S01E01",
        "Line two.": "S01E02",
        "Line three.": "S01E03",
    }

    global_tm = tm_module._get_global_shared_tm(tm._embedder_model, "el")
    global_rows = {r["source"]: r["episode"] for r in global_tm._get_table().to_arrow().to_pylist()}
    assert global_rows == {
        "Line one.": "EpAttrShow:S01E01",
        "Line two.": "EpAttrShow:S01E02",
        "Line three.": "EpAttrShow:S01E03",
    }






