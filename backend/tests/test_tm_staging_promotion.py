"""Tests for SQLite staging of single-occurrence >3-word lines and promotion on recurrence."""

import asyncio
from collections import OrderedDict
import hashlib
import sqlite3

import numpy as np
import pytest

from routers.episodes import _delete_episode_translation
from routers.translation_memory import tm_clear
from services.tm_policy import (
    prefill_exact_matches,
    writeback_batch_translations,
    writeback_filtered_translations,
)
from utils import metadata_index, storage
from utils import translation_memory as tm_module
from utils.storage_modules import stats_and_index
from utils.storage_modules.atomic_io import _get_resolved_projects_dir
from utils.translation_memory import TranslationMemory, _normalize_line


class _CountingDeterministicEmbedder:
    """Deterministic unit-vector embedder that counts encoded texts."""

    def __init__(self):
        self.encoded_texts = []

    def encode(self, texts, **kwargs):
        self.encoded_texts.extend(list(texts))
        out = []
        for t in texts:
            seed = int(hashlib.sha256(t.strip().lower().encode("utf-8")).hexdigest()[:8], 16)
            v = np.random.default_rng(seed).normal(size=32)
            out.append(v / np.linalg.norm(v))
        return np.array(out, dtype=np.float32)


@pytest.fixture
def isolated_staging_env(tmp_path, monkeypatch):
    db_file = tmp_path / "staging_test.db"
    tm_dir = tmp_path / "tm"
    embedder = _CountingDeterministicEmbedder()
    monkeypatch.setattr(metadata_index, "DB_FILE", db_file)
    metadata_index._init()
    monkeypatch.setattr(tm_module, "TM_DIR", tm_dir)
    monkeypatch.setattr(TranslationMemory, "_get_embedder", lambda self: embedder)
    monkeypatch.setattr(tm_module, "_EMBEDDING_VECTOR_CACHE", OrderedDict())
    stats_and_index.invalidate_project_line_frequencies_cache()
    yield tmp_path, db_file, tm_dir, embedder
    stats_and_index.invalidate_project_line_frequencies_cache()


def test_sequential_episode_staging_and_promotion_reuses_recaps_and_plain_srt_lyrics(
    isolated_staging_env,
):
    """Sequential E01->E02 prefills recurring 4-6 word lines and plain SRT lyrics without
    bloating LanceDB or embedding unique dialogue during E01."""
    _tmp, _db, _tm_dir, embedder = isolated_staging_env
    storage.create_project("WeeklyShow", {"target_language": "Greek"})
    projects_root = str(_get_resolved_projects_dir())

    ep1_cues = [
        # Short (<= 3 words) -> goes directly to LanceDB
        {
            "id": "1",
            "original": "Yes, sir.",
            "translated": "Μάλιστα, κύριε.",
            "translations": {"el": "Μάλιστα, κύριε."},
        },
        # 5-word recurring recap -> staged in SQLite only on E01
        {
            "id": "2",
            "original": "Previously on our favorite show.",
            "translated": "Προηγουμένως στην αγαπημένη μας σειρά.",
            "translations": {"el": "Προηγουμένως στην αγαπημένη μας σειρά."},
        },
        # 5-word plain SRT opening lyric (no _ass metadata) -> staged in SQLite only on E01
        {
            "id": "3",
            "original": "Under the starry night sky",
            "translated": "Κάτω από τον έναστρο ουρανό",
            "translations": {"el": "Κάτω από τον έναστρο ουρανό"},
        },
        # 7-word recurring line (> default max_words=6) -> staged on E01, promoted for semantic search on E02
        {
            "id": "4",
            "original": "Next time on the grand hero adventure",
            "translated": "Την επόμενη φορά στη μεγάλη περιπέτεια",
            "translations": {"el": "Την επόμενη φορά στη μεγάλη περιπέτεια"},
        },
        # Unique one-off dialogue -> stays out of LanceDB on both E01 and E02
        {
            "id": "5",
            "original": "I forgot my umbrella on the train yesterday.",
            "translated": "Ξέχασα την ομπρέλα μου στο τρένο χθες.",
            "translations": {"el": "Ξέχασα την ομπρέλα μου στο τρένο χθες."},
        },
    ]

    storage.save_episode("WeeklyShow", "S01E01", ep1_cues, update_stats=False)
    wb1 = writeback_filtered_translations(
        ep1_cues,
        project_name="WeeklyShow",
        episode_name="S01E01",
        target_code="el",
        is_primary=True,
        config={"tm_enabled": True},
    )
    assert wb1.error is None
    assert wb1.stored_count == 1

    # Only the short line was embedded and written to LanceDB during E01
    tm = TranslationMemory("WeeklyShow", lang_code="el")
    assert tm.get_stats()["total_records"] == 1
    assert embedder.encoded_texts == ["Yes, sir."]
    assert metadata_index.count_staged_tm_lines(projects_root, "WeeklyShow", "el") == 4

    # Episode 2 arrives next week with recurring lines (including outer HTML wrapper variant)
    ep2_cues = [
        {"id": "1", "original": "<i>Previously on our favorite show!</i>", "translated": "", "translations": {}},
        {"id": "2", "original": "Under the starry night sky", "translated": "", "translations": {}},
        {"id": "3", "original": "Next time on the grand hero adventure", "translated": "", "translations": {}},
        {"id": "4", "original": "Brand new unique sentence in episode two.", "translated": "", "translations": {}},
    ]
    storage.save_episode("WeeklyShow", "S01E02", ep2_cues, update_stats=False)

    prefill = prefill_exact_matches(
        ep2_cues,
        project_name="WeeklyShow",
        target_code="el",
        is_primary=True,
        config={"tm_enabled": True, "tm_exact_reuse_max_words": 6},
        episode_name="S01E02",
        tm=tm,
    )
    assert prefill.error is None
    # Recap (5 words) and plain SRT lyric (5 words) prefilled; 7-word line blocked by max_words=6
    assert prefill.prefilled_indices == [0, 1]
    assert ep2_cues[0]["translated"] == "<i>Προηγουμένως στην αγαπημένη μας σειρά.</i>"
    assert ep2_cues[0]["from_tm"] is True
    assert ep2_cues[1]["translated"] == "Κάτω από τον έναστρο ουρανό"
    assert ep2_cues[1]["from_tm"] is True
    assert not ep2_cues[2].get("from_tm")
    assert not ep2_cues[2].get("translated")
    assert not ep2_cues[3].get("from_tm")

    # LanceDB now has: 1 short + 3 promoted recurring lines = 4 (unique E01 line never entered LanceDB!)
    assert tm.get_stats()["total_records"] == 4
    # Semantic search on E02 finds the promoted 7-word line, while unique E01 line stayed out of LanceDB
    sem = tm.search(["Next time on the grand hero adventure"], top_k=1, similarity_threshold=0.9)
    assert 0 in sem and sem[0][0]["target"] == "Την επόμενη φορά στη μεγάλη περιπέτεια"
    # Promoted rows were removed from SQLite staging; only the un-recurred E01 unique line remains
    assert metadata_index.count_staged_tm_lines(projects_root, "WeeklyShow", "el") == 1


def test_staging_excludes_dirty_cues_and_respects_tm_disabled(isolated_staging_env):
    """from_tm, passthrough, needs_review, empty, untranslated cues and disabled TM are never staged."""
    storage.create_project("FilterShow", {"target_language": "Greek"})
    projects_root = str(_get_resolved_projects_dir())

    cues = [
        {"original": "Clean recurring candidate over three words.", "translated": "Καθαρή υποψήφια πρόταση πάνω από τρεις λέξεις.", "translations": {"el": "Καθαρή υποψήφια πρόταση πάνω από τρεις λέξεις."}},
        {"original": "Prefilled line over three words here.", "translated": "Προσυμπληρωμένη γραμμή.", "translations": {"el": "Προσυμπληρωμένη γραμμή."}, "from_tm": True},
        {"original": "Passthrough line over three words here.", "translated": "Γραμμή πασθρού.", "translations": {"el": "Γραμμή πασθρού."}, "_ass": {"translatable": False}},
        {"original": "Review flagged line over three words.", "translated": "Γραμμή για έλεγχο.", "translations": {"el": "Γραμμή για έλεγχο."}, "needs_review": True},
        {"original": "Empty translation line over three words.", "translated": "", "translations": {}},
        {"original": "Still English line over three words.", "translated": "Still English line over three words.", "translations": {"el": "Still English line over three words."}},
    ]
    storage.save_episode("FilterShow", "S01E01", cues, update_stats=False)

    # Disabled TM must not stage anything
    res_off = writeback_filtered_translations(
        cues,
        project_name="FilterShow",
        episode_name="S01E01",
        target_code="el",
        is_primary=True,
        config={"tm_enabled": False},
    )
    assert res_off.enabled is False
    assert metadata_index.count_staged_tm_lines(projects_root, "FilterShow", "el") == 0

    # Enabled TM stages ONLY the one clean single-occurrence line (and writes 0 rows to LanceDB)
    res_on = writeback_filtered_translations(
        cues,
        project_name="FilterShow",
        episode_name="S01E01",
        target_code="el",
        is_primary=True,
        config={"tm_enabled": True},
    )
    assert res_on.error is None
    assert res_on.stored_count == 0
    assert metadata_index.count_staged_tm_lines(projects_root, "FilterShow", "el") == 1
    found = metadata_index.find_staged_tm_lines(
        projects_root,
        "FilterShow",
        "el",
        [_normalize_line(c["original"]) for c in cues],
    )
    assert len(found) == 1
    assert found[0]["source"] == "Clean recurring candidate over three words."


def test_user_edited_row_protected_when_staged_line_promotes(isolated_staging_env):
    """Promoting a staged automatic translation never overwrites an existing is_user_edited row."""
    storage.create_project("UserEditShow", {"target_language": "Greek"})
    line = "We must protect the northern gate!"

    ep1_cues = [
        {
            "id": "1",
            "original": line,
            "translated": "Αυτόματη μετάφραση πύλης.",
            "translations": {"el": "Αυτόματη μετάφραση πύλης."},
            "character": "Alice",
        }
    ]
    storage.save_episode("UserEditShow", "S01E01", ep1_cues, update_stats=False)
    writeback_filtered_translations(
        ep1_cues,
        project_name="UserEditShow",
        episode_name="S01E01",
        target_code="el",
        is_primary=True,
        config={"tm_enabled": True},
    )

    # User manually edits the same line & speaker in LanceDB
    tm = TranslationMemory("UserEditShow", lang_code="el")
    tm.add_translations(
        [line],
        ["Χειροκίνητη μετάφραση χρήστη."],
        episode_name="S01E01",
        character="Alice",
        is_user_edited=True,
    )
    assert tm.get_stats()["user_edited_count"] == 1

    # Episode 2 triggers promotion for the same line & speaker
    ep2_cues = [{"id": "1", "original": line, "character": "Alice"}]
    prefill = prefill_exact_matches(
        ep2_cues,
        project_name="UserEditShow",
        target_code="el",
        is_primary=True,
        config={"tm_enabled": True, "tm_exact_reuse_require_same_speaker": True},
        episode_name="S01E02",
        tm=tm,
    )
    assert prefill.error is None
    assert prefill.prefilled_indices == [0]
    assert ep2_cues[0]["translated"] == "Χειροκίνητη μετάφραση χρήστη."
    assert tm.get_stats()["total_records"] == 1
    assert tm.get_stats()["user_edited_count"] == 1


def test_speaker_gate_and_project_language_and_same_episode_isolation(isolated_staging_env):
    """Staged lines respect same-speaker gating, never self-promote, and never leak across projects/languages."""
    storage.create_project("IsoShowA", {"target_language": "Greek"})
    storage.create_project("IsoShowB", {"target_language": "Greek"})
    line = "Do not open that secret door."

    ep1_cues = [
        {
            "id": "1",
            "original": line,
            "translated": "Μην ανοίξεις εκείνη τη μυστική πόρτα.",
            "translations": {"el": "Μην ανοίξεις εκείνη τη μυστική πόρτα."},
            "character": "Alice",
        }
    ]
    storage.save_episode("IsoShowA", "S01E01", ep1_cues, update_stats=False)
    writeback_filtered_translations(
        ep1_cues,
        project_name="IsoShowA",
        episode_name="S01E01",
        target_code="el",
        is_primary=True,
        config={"tm_enabled": True},
    )

    # Same episode must NOT self-promote
    same_ep = [{"id": "1", "original": line, "character": "Alice"}]
    res_same = prefill_exact_matches(
        same_ep,
        project_name="IsoShowA",
        target_code="el",
        is_primary=True,
        config={"tm_enabled": True},
        episode_name="S01E01",
    )
    assert res_same.count == 0
    assert TranslationMemory("IsoShowA", lang_code="el").get_stats()["total_records"] == 0

    # Different project must NOT see IsoShowA's staged rows
    other_proj = [{"id": "1", "original": line, "character": "Alice"}]
    res_proj = prefill_exact_matches(
        other_proj,
        project_name="IsoShowB",
        target_code="el",
        is_primary=True,
        config={"tm_enabled": True},
        episode_name="S01E02",
    )
    assert res_proj.count == 0

    # Different language must NOT see Greek staged rows
    other_lang = [{"id": "1", "original": line, "character": "Alice"}]
    res_lang = prefill_exact_matches(
        other_lang,
        project_name="IsoShowA",
        target_code="fr",
        is_primary=True,
        config={"tm_enabled": True},
        episode_name="S01E02",
    )
    assert res_lang.count == 0

    # Same project & language on E02 with require_same_speaker=True matches Alice but NOT Bob
    ep2_cues = [
        {"id": "1", "original": line, "character": "Bob"},
        {"id": "2", "original": line, "character": "Alice"},
    ]
    res_ep2 = prefill_exact_matches(
        ep2_cues,
        project_name="IsoShowA",
        target_code="el",
        is_primary=True,
        config={"tm_enabled": True, "tm_exact_reuse_require_same_speaker": True},
        episode_name="S01E02",
    )
    assert res_ep2.prefilled_indices == [1]
    assert not ep2_cues[0].get("from_tm")
    assert ep2_cues[1]["translated"] == "Μην ανοίξεις εκείνη τη μυστική πόρτα."


def test_lifecycle_cleanup_delete_rename_clear_and_project_delete(isolated_staging_env):
    """Deleting/renaming episodes, clearing project TM, or deleting project cleans staged rows."""
    storage.create_project("LifeShow", {"target_language": "Greek"})
    projects_root = str(_get_resolved_projects_dir())
    line = "Previously on our favorite show."

    def _stage_ep(ep_name):
        cues = [
            {
                "id": "1",
                "original": line,
                "translated": "Προηγουμένως στην αγαπημένη μας σειρά.",
                "translations": {"el": "Προηγουμένως στην αγαπημένη μας σειρά."},
            }
        ]
        storage.save_episode("LifeShow", ep_name, cues, update_stats=False)
        writeback_filtered_translations(
            cues,
            project_name="LifeShow",
            episode_name=ep_name,
            target_code="el",
            is_primary=True,
            config={"tm_enabled": True},
        )

    # 1. Episode delete prevents promotion on E02
    _stage_ep("S01E01")
    assert metadata_index.count_staged_tm_lines(projects_root, "LifeShow", "el") == 1
    assert storage.delete_episode("LifeShow", "S01E01") is True
    assert metadata_index.count_staged_tm_lines(projects_root, "LifeShow", "el") == 0
    ep2 = [{"id": "1", "original": line}]
    assert prefill_exact_matches(
        ep2, project_name="LifeShow", target_code="el", config={"tm_enabled": True}, episode_name="S01E02"
    ).count == 0

    # 2. _delete_episode_translation also clears staged rows
    _stage_ep("S01E01")
    assert metadata_index.count_staged_tm_lines(projects_root, "LifeShow", "el") == 1
    assert _delete_episode_translation("LifeShow", "S01E01") is True
    assert metadata_index.count_staged_tm_lines(projects_root, "LifeShow", "el") == 0

    # 3. Episode rename updates episode attribution (no self-promotion under new name, cleaned on delete)
    _stage_ep("S01E01")
    assert storage.rename_episode("LifeShow", "S01E01", "S01E01_ass") is True
    assert prefill_exact_matches(
        [{"id": "1", "original": line}],
        project_name="LifeShow",
        target_code="el",
        config={"tm_enabled": True},
        episode_name="S01E01_ass",
    ).count == 0
    assert storage.delete_episode("LifeShow", "S01E01_ass") is True
    assert metadata_index.count_staged_tm_lines(projects_root, "LifeShow", "el") == 0

    # 4. Project TM clear endpoint removes staged rows even when LanceDB has 0 records/no folder
    _stage_ep("S01E01")
    assert metadata_index.count_staged_tm_lines(projects_root, "LifeShow", "el") == 1
    assert asyncio.run(tm_clear("LifeShow")) == {"status": "cleared"}
    assert metadata_index.count_staged_tm_lines(projects_root, "LifeShow", "el") == 0
    assert prefill_exact_matches(
        [{"id": "1", "original": line}],
        project_name="LifeShow",
        target_code="el",
        config={"tm_enabled": True},
        episode_name="S01E02",
    ).count == 0

    # 5. Project delete removes staged rows
    _stage_ep("S01E01")
    assert metadata_index.count_staged_tm_lines(projects_root, "LifeShow", "el") == 1
    assert storage.delete_project("LifeShow") is True
    assert metadata_index.count_staged_tm_lines(projects_root, "LifeShow", "el") == 0


def test_per_project_staging_cap_evicts_oldest_episodes(isolated_staging_env):
    """Per-project staging cap evicts oldest episodes first and bounds single-episode overflow."""
    projects_root = str(_get_resolved_projects_dir())

    def _rows(ep_idx, count):
        return [
            (
                f"line {ep_idx} item {i}",
                "",
                f"Line {ep_idx} item {i} here.",
                f"Γραμμή {ep_idx} στοιχείο {i}.",
                "",
            )
            for i in range(count)
        ]

    # Cap = 6; stage 3 rows each for E01, E02, E03 -> E01 (oldest) evicted, E02 & E03 retained
    metadata_index.upsert_staged_tm_lines(projects_root, "CapShow", "el", "E01", _rows(1, 3), max_rows_per_project=6)
    metadata_index.upsert_staged_tm_lines(projects_root, "CapShow", "el", "E02", _rows(2, 3), max_rows_per_project=6)
    metadata_index.upsert_staged_tm_lines(projects_root, "CapShow", "el", "E03", _rows(3, 3), max_rows_per_project=6)

    assert metadata_index.count_staged_tm_lines(projects_root, "CapShow", "el") == 6
    assert metadata_index.find_staged_tm_lines(projects_root, "CapShow", "el", ["line 1 item 0"]) == []
    assert len(metadata_index.find_staged_tm_lines(projects_root, "CapShow", "el", ["line 2 item 0"])) == 1
    assert len(metadata_index.find_staged_tm_lines(projects_root, "CapShow", "el", ["line 3 item 0"])) == 1

    # Single episode exceeding cap is trimmed to the cap
    metadata_index.upsert_staged_tm_lines(projects_root, "CapShow", "el", "E04", _rows(4, 9), max_rows_per_project=5)
    assert metadata_index.count_staged_tm_lines(projects_root, "CapShow", "el") == 5


def test_batch_writeback_stages_single_occurrence_lines_and_promotes_next_episode(isolated_staging_env):
    """writeback_batch_translations stages single-occurrence lines even when LanceDB batch is empty."""
    storage.create_project("BatchShow", {"target_language": "Greek"})
    projects_root = str(_get_resolved_projects_dir())
    line = "Previously on our weekly batch show."

    ep1_cues = [
        {
            "id": "1",
            "original": line,
            "translated": "Προηγουμένως στην εβδομαδιαία σειρά μας.",
            "translations": {"el": "Προηγουμένως στην εβδομαδιαία σειρά μας."},
        }
    ]
    storage.save_episode("BatchShow", "S01E01", ep1_cues, update_stats=False)
    wb = writeback_batch_translations(
        [("S01E01", ep1_cues, True)],
        project_name="BatchShow",
        target_code="el",
        config={"tm_enabled": True},
    )
    assert wb.error is None
    assert wb.stored_count == 0
    assert metadata_index.count_staged_tm_lines(projects_root, "BatchShow", "el") == 1

    ep2_cues = [{"id": "1", "original": line}]
    prefill = prefill_exact_matches(
        ep2_cues,
        project_name="BatchShow",
        target_code="el",
        is_primary=True,
        config={"tm_enabled": True},
        episode_name="S01E02",
    )
    assert prefill.error is None
    assert prefill.prefilled_indices == [0]
    assert ep2_cues[0]["translated"] == "Προηγουμένως στην εβδομαδιαία σειρά μας."


def test_sqlite_errors_are_non_fatal_during_staging_and_prefill(isolated_staging_env, monkeypatch):
    """SQLite failures during staging or promotion never break writeback or prefill."""
    storage.create_project("ResilientShow", {"target_language": "Greek"})

    def _boom(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(metadata_index, "upsert_staged_tm_lines", _boom)
    monkeypatch.setattr(metadata_index, "find_staged_tm_lines", _boom)

    ep1_cues = [
        {"id": "1", "original": "Yes, sir.", "translated": "Μάλιστα, κύριε.", "translations": {"el": "Μάλιστα, κύριε."}},
        {"id": "2", "original": "A unique sentence over three words.", "translated": "Μια μοναδική πρόταση.", "translations": {"el": "Μια μοναδική πρόταση."}},
    ]
    storage.save_episode("ResilientShow", "S01E01", ep1_cues, update_stats=False)

    wb = writeback_filtered_translations(
        ep1_cues,
        project_name="ResilientShow",
        episode_name="S01E01",
        target_code="el",
        is_primary=True,
        config={"tm_enabled": True},
    )
    assert wb.error is None
    assert wb.stored_count == 1

    ep2_cues = [{"id": "1", "original": "Yes, sir."}]
    prefill = prefill_exact_matches(
        ep2_cues,
        project_name="ResilientShow",
        target_code="el",
        is_primary=True,
        config={"tm_enabled": True},
        episode_name="S01E02",
    )
    assert prefill.error is None
    assert prefill.prefilled_indices == [0]
    assert ep2_cues[0]["translated"] == "Μάλιστα, κύριε."


def test_multi_episode_staged_promotion_batches_into_single_tm_and_sqlite_call(
    isolated_staging_env, monkeypatch
):
    """Matched staged lines from multiple source episodes promote in one add_translations and one SQLite delete."""
    storage.create_project("MultiEpShow", {"target_language": "Greek"})
    projects_root = str(_get_resolved_projects_dir())

    staged_inputs = [
        ("S01E01", "Previously on our weekly drama.", "Προηγουμένως στο εβδομαδιαίο μας δράμα.", "Narrator"),
        ("S01E02", "Under the crimson evening sky.", "Κάτω από τον πορφυρό βραδινό ουρανό.", "Alice"),
        ("S01E03", "Do not cross the northern bridge.", "Μην περάσεις τη βόρεια γέφυρα.", "Bob"),
    ]
    for ep_name, src, tgt, speaker in staged_inputs:
        cues = [
            {
                "id": "1",
                "original": src,
                "translated": tgt,
                "translations": {"el": tgt},
                "character": speaker,
            }
        ]
        storage.save_episode("MultiEpShow", ep_name, cues, update_stats=False)
        wb = writeback_filtered_translations(
            cues,
            project_name="MultiEpShow",
            episode_name=ep_name,
            target_code="el",
            is_primary=True,
            config={"tm_enabled": True},
        )
        assert wb.error is None
        assert wb.stored_count == 0

    assert metadata_index.count_staged_tm_lines(projects_root, "MultiEpShow", "el") == 3

    tm = TranslationMemory("MultiEpShow", lang_code="el")
    add_calls = []
    real_add = tm.add_translations

    def spy_add(*args, **kwargs):
        add_calls.append((args, kwargs))
        return real_add(*args, **kwargs)

    remove_calls = []
    real_remove = metadata_index.remove_staged_tm_lines

    def spy_remove(*args, **kwargs):
        remove_calls.append((args, kwargs))
        return real_remove(*args, **kwargs)

    monkeypatch.setattr(tm, "add_translations", spy_add)
    monkeypatch.setattr(metadata_index, "remove_staged_tm_lines", spy_remove)

    ep4_cues = [
        {"id": "1", "original": "Previously on our weekly drama.", "character": "Narrator"},
        {"id": "2", "original": "Under the crimson evening sky.", "character": "Alice"},
        {"id": "3", "original": "Do not cross the northern bridge.", "character": "Bob"},
    ]
    prefill = prefill_exact_matches(
        ep4_cues,
        project_name="MultiEpShow",
        target_code="el",
        is_primary=True,
        config={"tm_enabled": True, "tm_exact_reuse_max_words": 8},
        episode_name="S01E04",
        tm=tm,
    )
    assert prefill.error is None
    assert prefill.prefilled_indices == [0, 1, 2]
    assert len(add_calls) == 1
    assert len(remove_calls) == 1
    assert sorted(add_calls[0][1]["episodes"]) == ["S01E01", "S01E02", "S01E03"]
    assert metadata_index.count_staged_tm_lines(projects_root, "MultiEpShow", "el") == 0

    stats = tm.get_stats()
    assert stats["total_records"] == 3
    assert stats["unique_episodes"] == 3
    rows = {r["source"]: r["episode"] for r in tm._get_table().to_arrow().to_pylist()}
    assert rows == {
        "Previously on our weekly drama.": "S01E01",
        "Under the crimson evening sky.": "S01E02",
        "Do not cross the northern bridge.": "S01E03",
    }


def test_staged_promotion_fallback_without_episodes_kwarg_and_preserves_when_embedder_none(
    isolated_staging_env, monkeypatch
):
    """Test doubles lacking episodes kwarg fall back per episode, and embedder=None keeps staged rows."""
    storage.create_project("FallbackStageShow", {"target_language": "Greek"})
    projects_root = str(_get_resolved_projects_dir())

    for ep_name, src, tgt in (
        ("S01E01", "First recurring line over three words.", "Πρώτη γραμμή."),
        ("S01E02", "Second recurring line over three words.", "Δεύτερη γραμμή."),
    ):
        cues = [{"id": "1", "original": src, "translated": tgt, "translations": {"el": tgt}}]
        storage.save_episode("FallbackStageShow", ep_name, cues, update_stats=False)
        writeback_filtered_translations(
            cues,
            project_name="FallbackStageShow",
            episode_name=ep_name,
            target_code="el",
            is_primary=True,
            config={"tm_enabled": True},
        )

    # 1. Embedder unavailable -> add_translations returns 0, staged rows preserved in SQLite
    tm_no_embed = TranslationMemory("FallbackStageShow", lang_code="el")
    monkeypatch.setattr(tm_no_embed, "_get_embedder", lambda: None)
    prefill_no_embed = prefill_exact_matches(
        [
            {"id": "1", "original": "First recurring line over three words."},
            {"id": "2", "original": "Second recurring line over three words."},
        ],
        project_name="FallbackStageShow",
        target_code="el",
        is_primary=True,
        config={"tm_enabled": True},
        episode_name="S01E03",
        tm=tm_no_embed,
    )
    assert prefill_no_embed.error is None
    assert metadata_index.count_staged_tm_lines(projects_root, "FallbackStageShow", "el") == 2

    # 2. Legacy test double without `episodes` kwarg falls back to per-episode promotion
    legacy_calls = []

    class _LegacyDoubleTM:
        def add_translations(self, sources, targets, episode_name):
            legacy_calls.append((list(sources), list(targets), episode_name))
            return len(sources)

        def get_exact_matches(self, source_lines, **kwargs):
            return {}

    prefill_legacy = prefill_exact_matches(
        [
            {"id": "1", "original": "First recurring line over three words."},
            {"id": "2", "original": "Second recurring line over three words."},
        ],
        project_name="FallbackStageShow",
        target_code="el",
        is_primary=True,
        config={"tm_enabled": True},
        episode_name="S01E03",
        tm=_LegacyDoubleTM(),
    )
    assert prefill_legacy.error is None
    assert len(legacy_calls) == 2
    assert {c[2] for c in legacy_calls} == {"S01E01", "S01E02"}
    assert metadata_index.count_staged_tm_lines(projects_root, "FallbackStageShow", "el") == 0


def test_multi_episode_staged_promotion_batches_lancedb_and_sqlite_writes(
    isolated_staging_env, monkeypatch
):
    """Promoting staged lines across 50 prior episodes runs 1 add_translations, 1 encode,
    1 remove_staged_tm_lines, increments LanceDB version by 1, and preserves per-row episode."""
    _tmp, _db, _tm_dir, embedder = isolated_staging_env
    storage.create_project("LongSeries", {"target_language": "Greek"})
    projects_root = str(_get_resolved_projects_dir())

    tm = TranslationMemory("LongSeries", lang_code="el")
    # Seed the table with 1 existing record so we can measure version delta cleanly
    tm.add_translations(["Yes, sir."], ["Μάλιστα, κύριε."], "S01E00")
    v_before = tm._get_table().version
    tm_module._EMBEDDING_VECTOR_CACHE.clear()
    embedder.encoded_texts.clear()

    ep51_cues = []
    expected_episodes = {}
    for ep_idx in range(1, 51):
        ep_name = f"S01E{ep_idx:02d}"
        src = f"Recurring recap line from episode {ep_idx}."
        tgt = f"Επαναλαμβανόμενη γραμμή από επεισόδιο {ep_idx}."
        unrecurred_src = f"Unique unrecurred dialogue line in episode {ep_idx}."
        unrecurred_tgt = f"Μοναδικός διάλογος στο επεισόδιο {ep_idx}."
        speaker = f"Char{ep_idx % 5}"
        metadata_index.upsert_staged_tm_lines(
            projects_root,
            "LongSeries",
            "el",
            ep_name,
            [
                (_normalize_line(src), speaker.lower(), src, tgt, speaker),
                (_normalize_line(unrecurred_src), "", unrecurred_src, unrecurred_tgt, ""),
            ],
        )
        ep51_cues.append({"id": str(ep_idx), "original": src, "character": speaker})
        expected_episodes[src] = ep_name

    # Also include a staged row with an empty episode field to verify fallback to episode_name
    empty_ep_src = "Staged line with missing episode attribution."
    empty_ep_tgt = "Γραμμή χωρίς όνομα επεισοδίου."
    with sqlite3.connect(_db) as conn:
        conn.execute(
            """
            INSERT INTO tm_staged_lines
                (projects_root, project, lang_code, norm_line, norm_speaker, episode, source, target, character, staged_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                projects_root,
                "LongSeries",
                "el",
                _normalize_line(empty_ep_src),
                "",
                "",
                empty_ep_src,
                empty_ep_tgt,
                "",
                1.0,
            ),
        )
        conn.commit()
    ep51_cues.append({"id": "51", "original": empty_ep_src, "character": ""})
    expected_episodes[empty_ep_src] = "S01E51"

    add_calls = 0
    orig_add = tm.add_translations

    def _spy_add(*args, **kwargs):
        nonlocal add_calls
        add_calls += 1
        return orig_add(*args, **kwargs)

    encode_calls = 0
    orig_encode_cached = tm_module.encode_texts_cached

    def _spy_encode_cached(*args, **kwargs):
        nonlocal encode_calls
        encode_calls += 1
        return orig_encode_cached(*args, **kwargs)

    remove_calls = 0
    orig_remove = metadata_index.remove_staged_tm_lines

    def _spy_remove(*args, **kwargs):
        nonlocal remove_calls
        remove_calls += 1
        return orig_remove(*args, **kwargs)

    monkeypatch.setattr(tm, "add_translations", _spy_add)
    monkeypatch.setattr(tm_module, "encode_texts_cached", _spy_encode_cached)
    monkeypatch.setattr(metadata_index, "remove_staged_tm_lines", _spy_remove)

    res = prefill_exact_matches(
        ep51_cues,
        project_name="LongSeries",
        target_code="el",
        is_primary=True,
        config={"tm_enabled": True, "tm_exact_reuse_max_words": 20},
        episode_name="S01E51",
        tm=tm,
    )

    assert res.error is None
    assert res.count == 51
    assert add_calls == 1
    assert encode_calls == 1
    assert remove_calls == 1

    table = tm._reopen_table()
    assert table.version - v_before == 1

    lance_rows = {r["source"]: r for r in table.to_arrow().to_pylist()}
    for src, expected_ep in expected_episodes.items():
        assert src in lance_rows
        assert lance_rows[src]["episode"] == expected_ep

    # Only the 50 unrecurred lines remain staged in SQLite
    assert metadata_index.count_staged_tm_lines(projects_root, "LongSeries", "el") == 50


def test_staged_promotion_preserves_sqlite_rows_when_embedder_unavailable(
    isolated_staging_env, monkeypatch
):
    """When _get_embedder() returns None, promotion returns 0 and does not delete staged rows."""
    storage.create_project("NoEmbedShow", {"target_language": "Greek"})
    projects_root = str(_get_resolved_projects_dir())
    line = "Previously on our weekly drama series."
    metadata_index.upsert_staged_tm_lines(
        projects_root,
        "NoEmbedShow",
        "el",
        "S01E01",
        [(_normalize_line(line), "", line, "Προηγουμένως στη σειρά.", "")],
    )

    tm = TranslationMemory("NoEmbedShow", lang_code="el")
    monkeypatch.setattr(tm, "_get_embedder", lambda: None)

    remove_called = False
    orig_remove = metadata_index.remove_staged_tm_lines

    def _spy_remove(*args, **kwargs):
        nonlocal remove_called
        remove_called = True
        return orig_remove(*args, **kwargs)

    monkeypatch.setattr(metadata_index, "remove_staged_tm_lines", _spy_remove)

    cues = [{"id": "1", "original": line}]
    res = prefill_exact_matches(
        cues,
        project_name="NoEmbedShow",
        target_code="el",
        is_primary=True,
        config={"tm_enabled": True},
        episode_name="S01E02",
        tm=tm,
    )
    assert res.error is None
    assert res.count == 0
    assert remove_called is False
    assert metadata_index.count_staged_tm_lines(projects_root, "NoEmbedShow", "el") == 1


def test_staged_promotion_falls_back_to_per_episode_loop_for_legacy_test_double(
    isolated_staging_env,
):
    """Custom TM doubles without episode_names kwarg fall back cleanly to the per-episode loop."""
    storage.create_project("LegacyDoubleShow", {"target_language": "Greek"})
    projects_root = str(_get_resolved_projects_dir())

    line1 = "First recurring sentence from episode one."
    line2 = "Second recurring sentence from episode two."
    metadata_index.upsert_staged_tm_lines(
        projects_root,
        "LegacyDoubleShow",
        "el",
        "S01E01",
        [(_normalize_line(line1), "", line1, "Πρώτη πρόταση.", "")],
    )
    metadata_index.upsert_staged_tm_lines(
        projects_root,
        "LegacyDoubleShow",
        "el",
        "S01E02",
        [(_normalize_line(line2), "", line2, "Δεύτερη πρόταση.", "")],
    )

    calls = []

    class _LegacyTM:
        def add_translations(self, source_lines, target_lines, episode_name, characters=None):
            calls.append((list(source_lines), list(target_lines), episode_name, list(characters or [])))
            return len(source_lines)

        def get_exact_matches(self, source_lines, **kwargs):
            return {}

    cues = [
        {"id": "1", "original": line1},
        {"id": "2", "original": line2},
    ]
    res = prefill_exact_matches(
        cues,
        project_name="LegacyDoubleShow",
        target_code="el",
        is_primary=True,
        config={"tm_enabled": True},
        episode_name="S01E03",
        tm=_LegacyTM(),
    )
    assert res.error is None
    assert len(calls) == 2
    assert {c[2] for c in calls} == {"S01E01", "S01E02"}
    assert metadata_index.count_staged_tm_lines(projects_root, "LegacyDoubleShow", "el") == 0


def test_staged_promotion_newest_row_wins_when_duplicate_keys_returned_in_staged_at_order(
    isolated_staging_env, monkeypatch
):
    """If duplicate (norm_line, norm_speaker) entries appear in staged_at ASC order,
    the newest staged row wins both target translation and episode attribution."""
    storage.create_project("DupOrderShow", {"target_language": "Greek"})
    line = "We must defend the eastern fortress."
    norm = _normalize_line(line)

    monkeypatch.setattr(
        metadata_index,
        "find_staged_tm_lines",
        lambda *args, **kwargs: [
            {
                "norm_line": norm,
                "norm_speaker": "alice",
                "episode": "S01E01",
                "source": line,
                "target": "Παλαιότερη μετάφραση.",
                "character": "Alice",
                "staged_at": 100.0,
            },
            {
                "norm_line": norm,
                "norm_speaker": "alice",
                "episode": "S01E04",
                "source": line,
                "target": "Νεότερη μετάφραση.",
                "character": "Alice",
                "staged_at": 200.0,
            },
        ],
    )
    monkeypatch.setattr(metadata_index, "remove_staged_tm_lines", lambda *args, **kwargs: 1)

    tm = TranslationMemory("DupOrderShow", lang_code="el")
    cues = [{"id": "1", "original": line, "character": "Alice"}]
    res = prefill_exact_matches(
        cues,
        project_name="DupOrderShow",
        target_code="el",
        is_primary=True,
        config={"tm_enabled": True, "tm_exact_reuse_require_same_speaker": True},
        episode_name="S01E05",
        tm=tm,
    )
    assert res.error is None
    assert res.count == 1
    assert cues[0]["translated"] == "Νεότερη μετάφραση."
    rows = tm._get_table().to_arrow().to_pylist()
    assert len(rows) == 1
    assert rows[0]["episode"] == "S01E04"
    assert rows[0]["target"] == "Νεότερη μετάφραση."

