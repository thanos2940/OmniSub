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
