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
from utils.translation_memory import TranslationMemory, _same_line, _similarity, _table_names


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

    # Pass duplicates and empties: only 2 unique non-empty source lines
    res1 = tm.search(["Good morning.", "", "Good morning.", "See you.", "Good morning."], top_k=1, similarity_threshold=0.9)
    assert len(search_calls) == 2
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

