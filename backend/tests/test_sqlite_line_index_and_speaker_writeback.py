"""Unit tests for incremental SQLite line-frequency indexing, canonical writeback
normalization, and per-row speaker preservation in Translation Memory."""

from collections import OrderedDict
import hashlib
import json

import numpy as np
import pytest

from services.tm_policy import (
    filter_writeback_pairs,
    prefill_exact_matches,
    writeback_filtered_translations,
)
from utils import metadata_index, storage
from utils import translation_memory as tm_module
from utils.storage_modules import stats_and_index
from utils.translation_memory import TranslationMemory, _normalize_line


class _DeterministicEmbedder:
    """Fast deterministic unit-vector embedder for LanceDB tests."""

    def encode(self, texts, **kwargs):
        out = []
        for t in texts:
            seed = int(hashlib.sha256(t.strip().lower().encode("utf-8")).hexdigest()[:8], 16)
            v = np.random.default_rng(seed).normal(size=32)
            out.append(v / np.linalg.norm(v))
        return np.array(out, dtype=np.float32)


@pytest.fixture
def isolated_tm_and_index(tmp_path, monkeypatch):
    db_file = tmp_path / "line_index_test.db"
    tm_dir = tmp_path / "tm"
    monkeypatch.setattr(metadata_index, "DB_FILE", db_file)
    metadata_index._init()
    monkeypatch.setattr(tm_module, "TM_DIR", tm_dir)
    monkeypatch.setattr(TranslationMemory, "_get_embedder", lambda self: _DeterministicEmbedder())
    monkeypatch.setattr(tm_module, "_EMBEDDING_VECTOR_CACHE", OrderedDict())
    stats_and_index.invalidate_project_line_frequencies_cache()
    yield tmp_path, db_file, tm_dir
    stats_and_index.invalidate_project_line_frequencies_cache()


def test_normalized_recurrence_matches_punctuation_dash_and_newline_variants(isolated_tm_and_index):
    """All five recurring >3-word subtitle variant pairs reach frequency >= 2 and pass writeback."""
    storage.create_project("VariantSeries", {"target_language": "Greek"})

    ep1_variants = [
        "Previously on our favorite show.",
        "- We need to leave right now!",
        "I told you\nnot to open that door.",
        "Wait a second... what is going on?",
        "Don't worry, we will find a way out!",
    ]
    ep2_variants = [
        "Previously on our favorite show...",
        "We need to leave right now.",
        "I told you not to open that door!",
        "- Wait a second, what is going on?!",
        "DON'T WORRY\nwe will find a way out.",
    ]

    ep1_cues = [
        {
            "id": str(i + 1),
            "original": line,
            "translated": f"Μετάφραση {i + 1}",
            "translations": {"el": f"Μετάφραση {i + 1}"},
        }
        for i, line in enumerate(ep1_variants)
    ]
    ep1_cues.append(
        {
            "id": "99",
            "original": "This is a completely unique single-episode line.",
            "translated": "Αυτή είναι μια μοναδική γραμμή.",
            "translations": {"el": "Αυτή είναι μια μοναδική γραμμή."},
        }
    )
    ep2_cues = [
        {
            "id": str(i + 1),
            "original": line,
            "translated": "",
            "translations": {},
        }
        for i, line in enumerate(ep2_variants)
    ]

    storage.save_episode("VariantSeries", "S01E01", ep1_cues)
    storage.save_episode("VariantSeries", "S01E02", ep2_cues)

    freqs = storage.get_project_line_frequencies("VariantSeries")
    for line in ep1_variants:
        norm = _normalize_line(line)
        assert freqs.get(norm, 0) >= 2, f"Expected normalized frequency >= 2 for {line!r} ({norm!r})"
    assert freqs.get(_normalize_line("This is a completely unique single-episode line.")) == 1

    sources, targets = filter_writeback_pairs(
        ep1_cues,
        project_name="VariantSeries",
        target_code="el",
        is_primary=True,
    )
    assert sources == ep1_variants
    assert len(targets) == 5


def test_100_episodes_zero_redundant_disk_reads_after_initial_indexing(isolated_tm_and_index, monkeypatch):
    """Completing 100 episodes performs zero redundant data.json reads after initial indexing."""
    storage.create_project("LongSeason", {"target_language": "Greek"})

    total_eps = 100
    for idx in range(1, total_eps + 1):
        ep_name = f"S01E{idx:03d}"
        cues = [
            {"id": "1", "original": "Previously on our favorite show...", "translated": "", "translations": {}},
            {"id": "2", "original": f"Unique dialogue line for episode {idx} only.", "translated": "", "translations": {}},
        ]
        storage.save_episode("LongSeason", ep_name, cues, update_stats=False)

    disk_reads = []
    orig_scan = stats_and_index._scan_episode_line_counts_from_disk

    def spy_scan(project_name, episode_name):
        disk_reads.append((project_name, episode_name))
        return orig_scan(project_name, episode_name)

    monkeypatch.setattr(stats_and_index, "_scan_episode_line_counts_from_disk", spy_scan)

    recorded_writes = []

    class FakeTM:
        def add_translations(self, sources, targets, episode_name, characters=None):
            recorded_writes.append((episode_name, list(sources), list(characters or [])))
            return len(sources)

    tm = FakeTM()
    for idx in range(1, total_eps + 1):
        ep_name = f"S01E{idx:03d}"
        completed_cues = [
            {
                "id": "1",
                "original": "Previously on our favorite show!",
                "translated": "Προηγουμένως στη σειρά μας!",
                "translations": {"el": "Προηγουμένως στη σειρά μας!"},
                "character": "Narrator",
            },
            {
                "id": "2",
                "original": f"Unique dialogue line for episode {idx} only.",
                "translated": f"Μοναδική γραμμή για επεισόδιο {idx}.",
                "translations": {"el": f"Μοναδική γραμμή για επεισόδιο {idx}."},
            },
        ]
        storage.save_episode("LongSeason", ep_name, completed_cues, update_stats=False)
        res = writeback_filtered_translations(
            completed_cues,
            project_name="LongSeason",
            episode_name=ep_name,
            target_code="el",
            is_primary=True,
            config={"tm_enabled": True},
            tm=tm,
        )
        assert res.error is None
        assert res.stored_count == 1

    # Zero disk scans across all 100 completions because save_episode maintains the SQLite index
    assert disk_reads == []
    assert len(recorded_writes) == total_eps
    assert recorded_writes[0] == ("S01E001", ["Previously on our favorite show!"], ["Narrator"])


def test_on_demand_seeding_reads_each_preexisting_episode_at_most_once(isolated_tm_and_index, monkeypatch):
    """Existing projects on disk with an empty SQLite index seed once per episode, never rescanning."""
    storage.create_project("LegacySeason", {"target_language": "Greek"})
    total_eps = 100

    # Write data.json directly to disk bypassing save_episode (simulates pre-existing project)
    for idx in range(1, total_eps + 1):
        ep_name = f"S01E{idx:03d}"
        ep_dir = storage.episode_dir("LegacySeason", ep_name)
        ep_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "data": [
                {"id": "1", "original": "Next time on our grand adventure!", "translated": ""},
                {"id": "2", "original": f"Completely unique sentence number {idx} here.", "translated": ""},
            ]
        }
        (ep_dir / "data.json").write_text(json.dumps(payload), encoding="utf-8")

    storage._invalidate_episodes_list_cache("LegacySeason")

    disk_reads = []
    orig_scan = stats_and_index._scan_episode_line_counts_from_disk

    def spy_scan(project_name, episode_name):
        disk_reads.append(episode_name)
        return orig_scan(project_name, episode_name)

    monkeypatch.setattr(stats_and_index, "_scan_episode_line_counts_from_disk", spy_scan)

    class FakeTM:
        def add_translations(self, sources, targets, episode_name, characters=None):
            return len(sources)

    tm = FakeTM()
    for idx in range(1, total_eps + 1):
        ep_name = f"S01E{idx:03d}"
        completed_cues = [
            {
                "id": "1",
                "original": "Next time on our grand adventure...",
                "translated": "Την επόμενη φορά στην περιπέτειά μας...",
                "translations": {"el": "Την επόμενη φορά στην περιπέτειά μας..."},
            },
            {
                "id": "2",
                "original": f"Completely unique sentence number {idx} here.",
                "translated": f"Μοναδική πρόταση {idx}.",
                "translations": {"el": f"Μοναδική πρόταση {idx}."},
            },
        ]
        storage.save_episode("LegacySeason", ep_name, completed_cues, update_stats=False)
        res = writeback_filtered_translations(
            completed_cues,
            project_name="LegacySeason",
            episode_name=ep_name,
            target_code="el",
            is_primary=True,
            config={"tm_enabled": True},
            tm=tm,
        )
        assert res.error is None
        assert res.stored_count == 1

    # Episode 1 was saved via save_episode before the first query; episodes 2..100 were seeded once.
    assert len(disk_reads) == total_eps - 1
    assert len(set(disk_reads)) == total_eps - 1


def test_index_updates_on_save_delete_rename_and_falls_back_when_sqlite_unavailable(
    isolated_tm_and_index, monkeypatch
):
    """save_episode, delete_episode, rename_episode keep index & cache in sync; SQLite failure falls back."""
    storage.create_project("LifecycleShow", {"target_language": "Greek"})
    line = "We must protect the northern gate!"
    norm = _normalize_line(line)

    storage.save_episode("LifecycleShow", "E01", [{"id": "1", "original": line}], update_stats=False)
    assert storage.get_project_line_frequencies("LifecycleShow")[norm] == 1

    # Saving E02 invalidates cache and increments count to 2
    storage.save_episode("LifecycleShow", "E02", [{"id": "1", "original": "- We must protect\nthe northern gate."}], update_stats=False)
    assert storage.get_project_line_frequencies("LifecycleShow")[norm] == 2

    # Renaming E02 -> E02_renamed preserves count without double-counting
    assert storage.rename_episode("LifecycleShow", "E02", "E02_renamed") is True
    assert storage.get_project_line_frequencies("LifecycleShow")[norm] == 2

    # Deleting E02_renamed invalidates cache and drops count back to 1
    assert storage.delete_episode("LifecycleShow", "E02_renamed") is True
    assert storage.get_project_line_frequencies("LifecycleShow")[norm] == 1

    # SQLite unavailable -> falls back to normalized on-disk scan without error
    stats_and_index.invalidate_project_line_frequencies_cache("LifecycleShow")
    monkeypatch.setattr(metadata_index, "list_indexed_line_episodes", lambda *a, **k: None)
    fallback_freqs = storage.get_project_line_frequencies("LifecycleShow")
    assert fallback_freqs[norm] == 1


def test_speaker_writeback_dedup_user_edit_protection_and_speaker_gated_prefill(isolated_tm_and_index):
    """Automatic writeback stores per-row speakers, preserves distinct speakers & user edits,
    and enables speaker-gated prefill_exact_matches."""
    storage.create_project("SpeakerShow", {"target_language": "Greek"})

    ep1_cues = [
        # Same normalized line spoken by Alice (via character) and Bob (via _ass.name)
        {
            "id": "1",
            "original": "I will never give up on you!",
            "translated": "Δεν θα σε εγκαταλείψω ποτέ (Αλίκη).",
            "translations": {"el": "Δεν θα σε εγκαταλείψω ποτέ (Αλίκη)."},
            "character": "Alice",
        },
        {
            "id": "2",
            "original": "I will never give up on you.",
            "translated": "Δεν θα σε παρατήσω ποτέ (Μπομπ).",
            "translations": {"el": "Δεν θα σε παρατήσω ποτέ (Μπομπ)."},
            "_ass": {"name": "Bob", "translatable": True},
        },
        # Speaker with apostrophe (verifies SQL escaping in LanceDB delete predicates)
        {
            "id": "3",
            "original": "Hold on!",
            "translated": "Κράτα γερά!",
            "translations": {"el": "Κράτα γερά!"},
            "character": "O'Brien",
        },
    ]
    storage.save_episode("SpeakerShow", "S01E01", ep1_cues, update_stats=False)

    # Verify filter_writeback_pairs extracts speakers identically to prefill_exact_matches
    srcs, tgts, spks = filter_writeback_pairs(
        ep1_cues,
        project_name="SpeakerShow",
        target_code="el",
        is_primary=True,
        include_speakers=True,
    )
    assert len(srcs) == 3
    assert spks == ["Alice", "Bob", "O'Brien"]

    # Automatic writeback into real LanceDB TranslationMemory
    wb = writeback_filtered_translations(
        ep1_cues,
        project_name="SpeakerShow",
        episode_name="S01E01",
        target_code="el",
        is_primary=True,
        config={"tm_enabled": True},
    )
    assert wb.error is None
    assert wb.stored_count == 3

    tm = TranslationMemory("SpeakerShow", lang_code="el")
    assert tm.get_stats()["total_records"] == 3

    # Protect Alice's row with a user edit; Bob's row must remain intact
    tm.add_translations(
        ["I will never give up on you!"],
        ["Ποτέ δεν θα σε αφήσω (Χρήστης-Αλίκη)."],
        episode_name="S01E01",
        character="Alice",
        is_user_edited=True,
    )
    assert tm.get_stats()["total_records"] == 3
    assert tm.get_stats()["user_edited_count"] == 1

    # Subsequent automatic write for Alice (must be skipped/protected), Bob (must update Bob only),
    # and O'Brien (must update O'Brien cleanly despite apostrophe in name).
    added = tm.add_translations(
        ["I will never give up on you...", "I will never give up on you!", "Hold on..."],
        ["ΑΥΤΟΜΑΤΟ-ΑΛΙΚΗ", "Δεν θα σε παρατήσω ποτέ (Μπομπ ν2).", "Περίμενε λίγο!"],
        episode_name="S01E02",
        characters=["Alice", "Bob", "O'Brien"],
        is_user_edited=False,
    )
    assert added == 2
    assert tm.get_stats()["total_records"] == 3
    assert tm.get_stats()["user_edited_count"] == 1

    # Speaker-gated prefill_exact_matches on Episode 2
    ep2_cues = [
        # Alice with punctuation/newline variant -> matches Alice's user-edited translation
        {"id": "1", "original": "- I will never\ngive up on you?", "character": "Alice"},
        # Bob with ASS speaker -> matches Bob's updated automatic translation
        {"id": "2", "original": "I will never give up on you!", "_ass": {"name": "Bob", "translatable": True}},
        # Charlie (different speaker) -> MUST NOT match
        {"id": "3", "original": "I will never give up on you!", "character": "Charlie"},
        # O'Brien -> matches O'Brien's updated translation
        {"id": "4", "original": "Hold on!", "character": "O'Brien"},
    ]
    prefill = prefill_exact_matches(
        ep2_cues,
        project_name="SpeakerShow",
        target_code="el",
        is_primary=True,
        config={"tm_enabled": True, "tm_exact_reuse_require_same_speaker": True},
        tm=tm,
    )
    assert prefill.error is None
    assert prefill.prefilled_indices == [0, 1, 3]
    assert ep2_cues[0]["translated"] == "Ποτέ δεν θα σε αφήσω (Χρήστης-Αλίκη)."
    assert ep2_cues[0]["from_tm"] is True
    assert ep2_cues[1]["translated"] == "Δεν θα σε παρατήσω ποτέ (Μπομπ ν2)."
    assert ep2_cues[1]["from_tm"] is True
    assert not ep2_cues[2].get("from_tm")
    assert not ep2_cues[2].get("translated")
    assert ep2_cues[3]["translated"] == "Περίμενε λίγο!"
    assert ep2_cues[3]["from_tm"] is True


def test_sqlite_line_index_merges_plain_and_tagged_and_reindexes_stale_v1_rows(
    isolated_tm_and_index, monkeypatch
):
    """Plain and tagged copies merge under one normalized key, and stale v1 index rows re-index automatically."""
    import sqlite3

    _tmp_path, db_file, _tm_dir = isolated_tm_and_index
    storage.create_project("MarkupFreqShow", {"target_language": "Greek"})

    ep1_cues = [
        {
            "id": "1",
            "original": "Previously on our favorite show.",
            "translated": "Προηγουμένως στη σειρά μας.",
            "translations": {"el": "Προηγουμένως στη σειρά μας."},
        }
    ]
    ep2_cues = [
        {
            "id": "1",
            "original": "<i>Previously on our favorite show.</i>",
            "translated": "<i>Προηγουμένως στη σειρά μας.</i>",
            "translations": {"el": "<i>Προηγουμένως στη σειρά μας.</i>"},
        }
    ]
    ep3_cues = [
        {
            "id": "1",
            "original": "{\\an8}Previously on\\Nour favorite show!",
            "translated": "{\\an8}Προηγουμένως\\Nστη σειρά μας!",
            "translations": {"el": "{\\an8}Προηγουμένως\\Nστη σειρά μας!"},
        }
    ]

    storage.save_episode("MarkupFreqShow", "S01E01", ep1_cues, update_stats=False)
    storage.save_episode("MarkupFreqShow", "S01E02", ep2_cues, update_stats=False)
    storage.save_episode("MarkupFreqShow", "S01E03", ep3_cues, update_stats=False)

    norm = _normalize_line("Previously on our favorite show.")
    assert norm == "previously on our favorite show"
    freqs = storage.get_project_line_frequencies("MarkupFreqShow")
    assert freqs[norm] == 3

    sources, _targets = filter_writeback_pairs(
        ep1_cues, project_name="MarkupFreqShow", target_code="el", is_primary=True
    )
    assert sources == ["Previously on our favorite show."]

    # Simulate a pre-fix v1 SQLite database (no norm_version column, tagged keys split across rows)
    metadata_index._close_thread_connection()
    projects_root = str(stats_and_index._get_resolved_projects_dir())
    with sqlite3.connect(db_file) as conn:
        conn.execute("DROP TABLE episode_line_index_state")
        conn.execute(
            """
            CREATE TABLE episode_line_index_state (
                projects_root TEXT NOT NULL,
                project TEXT NOT NULL,
                episode TEXT NOT NULL,
                PRIMARY KEY (projects_root, project, episode)
            )
            """
        )
        conn.execute("DELETE FROM episode_line_counts")
        conn.executemany(
            "INSERT INTO episode_line_counts (projects_root, project, episode, norm_line, cnt) VALUES (?, ?, ?, ?, ?)",
            [
                (projects_root, "MarkupFreqShow", "S01E01", "previously on our favorite show", 1),
                (projects_root, "MarkupFreqShow", "S01E02", "i previously on our favorite show i", 1),
                (projects_root, "MarkupFreqShow", "S01E03", "an8 previously on n our favorite show", 1),
            ],
        )
        conn.executemany(
            "INSERT INTO episode_line_index_state (projects_root, project, episode) VALUES (?, ?, ?)",
            [
                (projects_root, "MarkupFreqShow", "S01E01"),
                (projects_root, "MarkupFreqShow", "S01E02"),
                (projects_root, "MarkupFreqShow", "S01E03"),
            ],
        )
        conn.commit()

    # Re-run _init() to migrate the v1 schema (adds norm_version DEFAULT 1)
    metadata_index._init()
    stats_and_index.invalidate_project_line_frequencies_cache("MarkupFreqShow")

    disk_reads = []
    orig_scan = stats_and_index._scan_episode_line_counts_from_disk

    def spy_scan(project_name, episode_name):
        disk_reads.append(episode_name)
        return orig_scan(project_name, episode_name)

    monkeypatch.setattr(stats_and_index, "_scan_episode_line_counts_from_disk", spy_scan)

    # First lookup after upgrade automatically re-indexes all 3 stale v1 episodes
    reindexed_freqs = storage.get_project_line_frequencies("MarkupFreqShow")
    assert set(disk_reads) == {"S01E01", "S01E02", "S01E03"}
    assert reindexed_freqs == {norm: 3}
    assert "i previously on our favorite show i" not in reindexed_freqs

    # Subsequent lookup (even with in-memory cache cleared) requires zero disk reads
    disk_reads.clear()
    stats_and_index.invalidate_project_line_frequencies_cache("MarkupFreqShow")
    assert storage.get_project_line_frequencies("MarkupFreqShow") == {norm: 3}
    assert disk_reads == []

