"""Unit and regression tests for batched feedback persistence across SQLite and Translation Memory."""

import sqlite3
from contextlib import contextmanager
from unittest.mock import MagicMock

import pytest

from services.translation.helpers import _record_user_edits
from utils import blacklist, review_feedback, storage
from utils.review_pipeline import ReviewResult, apply_review_results


class _CountingConnection:
    """Thin proxy around sqlite3.Connection that counts commit() calls."""

    def __init__(self, real_conn: sqlite3.Connection, counter: dict):
        self._conn = real_conn
        self._counter = counter

    def commit(self):
        self._counter["commits"] += 1
        return self._conn.commit()

    def __getattr__(self, name):
        return getattr(self._conn, name)


def _setup_temp_dbs(monkeypatch, tmp_path):
    """Point review_feedback and blacklist at a fresh temporary SQLite DB with commit counting."""
    db_path = str(tmp_path / "feedback_batch.db")
    monkeypatch.setattr(review_feedback, "DB_FILE", db_path)
    monkeypatch.setattr(blacklist, "DB_FILE", db_path)
    review_feedback._init()
    blacklist._init()

    counts = {"commits": 0, "connections": 0}

    @contextmanager
    def counted_conn():
        counts["connections"] += 1
        real = sqlite3.connect(db_path, timeout=30.0)
        real.row_factory = sqlite3.Row
        try:
            real.execute("PRAGMA busy_timeout=30000")
            yield _CountingConnection(real, counts)
        finally:
            real.close()

    monkeypatch.setattr(review_feedback, "_conn", counted_conn)
    monkeypatch.setattr(blacklist, "_conn", counted_conn)
    return db_path, counts


def _fetch_all(db_path: str, query: str):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(query).fetchall()]
    finally:
        conn.close()


def test_record_user_edits_100_lines_batches_sqlite_config_and_tm(monkeypatch, tmp_path):
    """100 changed lines must use 1 SQLite commit, 1 config load, 1 TM instance, and 1 add_translations call."""
    db_path, counts = _setup_temp_dbs(monkeypatch, tmp_path)

    config_calls = {"n": 0}

    def fake_load_global_config():
        config_calls["n"] += 1
        return {"tm_enabled": True}

    monkeypatch.setattr(review_feedback.storage, "load_global_config", fake_load_global_config)
    monkeypatch.setattr(storage, "load_project_metadata", lambda p: {"target_language": "Greek"})

    mock_tm_instance = MagicMock()
    mock_tm_cls = MagicMock(return_value=mock_tm_instance)
    monkeypatch.setattr(review_feedback, "TranslationMemory", mock_tm_cls)

    old_data = []
    new_data = []
    for i in range(100):
        old_data.append({
            "index": i,
            "original": f"Source line {i}",
            "translated": f"Old translation {i}",
            "translations": {"el": f"Old translation {i}"},
        })
        new_data.append({
            "index": i,
            "original": f"Source line {i}",
            "translated": f"New translation {i}",
            "translations": {"el": f"New translation {i}"},
            "needs_review": True,
            "review_issues": "some issue",
            "review_scores": {"accuracy": 0.5},
        })
    # Add an unchanged line whose review flags must remain intact
    old_data.append({
        "index": 100,
        "original": "Unchanged source",
        "translated": "Same text",
        "translations": {"el": "Same text"},
    })
    new_data.append({
        "index": 100,
        "original": "Unchanged source",
        "translated": "Same text",
        "translations": {"el": "Same text"},
        "needs_review": True,
    })

    _record_user_edits("projA", "S01E01", old_data, new_data, lang="el")

    # Regression assertions on call counts
    assert counts["connections"] == 1
    assert counts["commits"] == 1
    assert config_calls["n"] == 1
    mock_tm_cls.assert_called_once_with("projA", lang_code="el")
    mock_tm_instance.add_translations.assert_called_once_with(
        source_lines=[f"Source line {i}" for i in range(100)],
        target_lines=[f"New translation {i}" for i in range(100)],
        episode_name="S01E01",
        is_user_edited=True,
    )

    # Exact matching rows in SQLite tables
    fb_rows = _fetch_all(db_path, "SELECT * FROM reviewer_feedback ORDER BY line_index")
    bl_rows = _fetch_all(db_path, "SELECT * FROM translation_blacklist ORDER BY line_index")
    assert len(fb_rows) == 100
    assert len(bl_rows) == 100
    for i in range(100):
        assert fb_rows[i]["project"] == "projA"
        assert fb_rows[i]["episode"] == "S01E01"
        assert fb_rows[i]["line_index"] == i
        assert fb_rows[i]["source"] == f"Source line {i}"
        assert fb_rows[i]["bad_target"] == f"Old translation {i}"
        assert fb_rows[i]["corrected_target"] == f"New translation {i}"
        assert fb_rows[i]["lang_code"] == "el"

        assert bl_rows[i]["project"] == "projA"
        assert bl_rows[i]["episode"] == "S01E01"
        assert bl_rows[i]["line_index"] == i
        assert bl_rows[i]["source_text"] == f"Source line {i}"
        assert bl_rows[i]["bad_target"] == f"Old translation {i}"
        assert bl_rows[i]["reason"] == "Feedback: User edit in editor"

    # Review flags cleared on changed lines, preserved on unchanged line
    for i in range(100):
        assert "needs_review" not in new_data[i]
        assert "review_issues" not in new_data[i]
        assert "review_scores" not in new_data[i]
    assert new_data[100]["needs_review"] is True


def test_apply_review_results_batches_feedback_in_single_commit(monkeypatch, tmp_path):
    """apply_review_results with multiple corrections executes 1 SQLite commit and returns exact stats."""
    db_path, counts = _setup_temp_dbs(monkeypatch, tmp_path)

    mock_tm_cls = MagicMock()
    monkeypatch.setattr(review_feedback, "TranslationMemory", mock_tm_cls)
    monkeypatch.setattr(review_feedback.storage, "load_global_config", lambda: {"tm_enabled": True})

    n_retranslate = 15
    rows = []
    results = []
    for i in range(n_retranslate):
        rows.append({
            "original": f"Good evening {i}",
            "translated": f"Καλημέρα {i}",
            "translations": {"el": f"Καλημέρα {i}"},
        })
        results.append(ReviewResult(
            line_index=i,
            scores={"accuracy": 0.4},
            avg_score=0.4,
            issues=f"issue {i}",
            suggestion=f"Καλησπέρα {i}",
            needs_retranslation=True,
        ))
    # Add one flagged-only line (above retranslation threshold, below flag threshold)
    rows.append({
        "original": "Hello friend",
        "translated": "Γεια σου φίλε",
        "translations": {"el": "Γεια σου φίλε"},
    })
    results.append(ReviewResult(
        line_index=n_retranslate,
        scores={"accuracy": 0.8},
        avg_score=0.8,
        issues="minor tone",
        suggestion="",
        needs_retranslation=False,
    ))

    stats = apply_review_results(
        rows,
        results,
        flag_threshold=0.85,
        project="projR",
        episode="S01E02",
        lang_code="el",
        primary_code="el",
        requested_indices=list(range(n_retranslate + 1)),
    )

    assert stats == {
        "retranslated": n_retranslate,
        "flagged": 1,
        "rejected": 0,
        "total_issues": n_retranslate + 1,
    }
    assert counts["connections"] == 1
    assert counts["commits"] == 1

    fb_rows = _fetch_all(db_path, "SELECT * FROM reviewer_feedback ORDER BY line_index")
    bl_rows = _fetch_all(db_path, "SELECT * FROM translation_blacklist")
    assert len(fb_rows) == n_retranslate
    assert len(bl_rows) == 0  # Automated LLM corrections do not blacklist
    assert not mock_tm_cls.called  # Automated LLM corrections do not write gold TM

    for i in range(n_retranslate):
        assert rows[i]["translated"] == f"Καλησπέρα {i}"
        assert fb_rows[i]["corrected_target"] == f"Καλησπέρα {i}"
        assert fb_rows[i]["bad_target"] == f"Καλημέρα {i}"


def test_record_feedback_batch_filters_invalid_and_groups_tm(monkeypatch, tmp_path):
    """Empty/unchanged items are skipped; valid items group TM calls by (project, episode, lang_code)."""
    db_path, counts = _setup_temp_dbs(monkeypatch, tmp_path)

    config_calls = {"n": 0}
    monkeypatch.setattr(
        review_feedback.storage,
        "load_global_config",
        lambda: (config_calls.__setitem__("n", config_calls["n"] + 1) or {"tm_enabled": True}),
    )

    tm_instances = {}

    def fake_tm_factory(project, lang_code=None):
        key = (project, lang_code)
        inst = MagicMock()
        tm_instances.setdefault(key, []).append(inst)
        return inst

    monkeypatch.setattr(review_feedback, "TranslationMemory", fake_tm_factory)

    items = [
        # Valid group 1: (p1, ep1, el)
        {"project": "p1", "episode": "ep1", "line_index": 0, "source": "  Hi  ", "bad_target": "Old1", "corrected_target": "New1", "reason": "r1", "lang_code": "el"},
        # Empty bad_target -> feedback + TM, but NOT blacklist
        {"project": "p1", "episode": "ep1", "line_index": 1, "source": "Bye", "bad_target": "   ", "corrected_target": "New2", "reason": "r2", "lang_code": "el"},
        # Valid group 2: (p1, ep1, fr)
        {"project": "p1", "episode": "ep1", "line_index": 2, "source": "Yes", "bad_target": "OldFr", "corrected_target": "Oui", "reason": "r3", "lang_code": "fr"},
        # Skipped: empty source
        {"project": "p1", "episode": "ep1", "line_index": 3, "source": "  ", "bad_target": "Old", "corrected_target": "New", "lang_code": "el"},
        # Skipped: empty corrected_target
        {"project": "p1", "episode": "ep1", "line_index": 4, "source": "Src", "bad_target": "Old", "corrected_target": "", "lang_code": "el"},
        # Skipped: bad_target == corrected_target after strip
        {"project": "p1", "episode": "ep1", "line_index": 5, "source": "Src", "bad_target": " Same ", "corrected_target": "Same", "lang_code": "el"},
    ]

    review_feedback.record_feedback_batch(items)

    assert counts["commits"] == 1
    assert config_calls["n"] == 1

    fb_rows = _fetch_all(db_path, "SELECT * FROM reviewer_feedback ORDER BY line_index")
    bl_rows = _fetch_all(db_path, "SELECT * FROM translation_blacklist ORDER BY line_index")
    assert [r["line_index"] for r in fb_rows] == [0, 1, 2]
    assert [r["line_index"] for r in bl_rows] == [0, 2]

    assert len(tm_instances[("p1", "el")]) == 1
    assert len(tm_instances[("p1", "fr")]) == 1
    tm_instances[("p1", "el")][0].add_translations.assert_called_once_with(
        source_lines=["Hi", "Bye"],
        target_lines=["New1", "New2"],
        episode_name="ep1",
        is_user_edited=True,
    )
    tm_instances[("p1", "fr")][0].add_translations.assert_called_once_with(
        source_lines=["Yes"],
        target_lines=["Oui"],
        episode_name="ep1",
        is_user_edited=True,
    )


def test_record_feedback_batch_empty_or_all_invalid_is_noop(monkeypatch, tmp_path):
    """Empty or all-invalid batches must not open SQLite connections or load config."""
    _, counts = _setup_temp_dbs(monkeypatch, tmp_path)
    mock_cfg = MagicMock()
    monkeypatch.setattr(review_feedback.storage, "load_global_config", mock_cfg)

    review_feedback.record_feedback_batch([])
    review_feedback.record_feedback_batch([
        {"project": "p", "episode": "e", "line_index": 0, "source": "", "bad_target": "a", "corrected_target": "b"},
        {"project": "p", "episode": "e", "line_index": 1, "source": "s", "bad_target": "same", "corrected_target": "same"},
    ])

    assert counts["connections"] == 0
    assert counts["commits"] == 0
    assert not mock_cfg.called


def test_blacklist_failure_rolls_back_savepoint_and_preserves_feedback_and_tm(monkeypatch, tmp_path):
    """A blacklist failure inside SAVEPOINT must not abort reviewer_feedback or TM writes."""
    db_path, counts = _setup_temp_dbs(monkeypatch, tmp_path)

    monkeypatch.setattr(review_feedback.storage, "load_global_config", lambda: {"tm_enabled": True})
    mock_tm_instance = MagicMock()
    monkeypatch.setattr(review_feedback, "TranslationMemory", MagicMock(return_value=mock_tm_instance))

    def failing_add_batch(items, conn=None):
        # Simulate a partial insert followed by an error to prove SAVEPOINT rollback works
        if conn is not None:
            conn.execute(
                "INSERT INTO translation_blacklist "
                "(project, episode, line_index, source_text, bad_target, reason, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("p", "ep", 0, "s0", "bad0", "r", "2026-01-01T00:00:00Z"),
            )
        raise sqlite3.OperationalError("simulated blacklist error")

    monkeypatch.setattr(review_feedback.blacklist, "add_batch", failing_add_batch)

    review_feedback.record_feedback_batch([
        {"project": "p", "episode": "ep", "line_index": 0, "source": "s0", "bad_target": "bad0", "corrected_target": "good0", "lang_code": "el"},
        {"project": "p", "episode": "ep", "line_index": 1, "source": "s1", "bad_target": "bad1", "corrected_target": "good1", "lang_code": "el"},
    ])

    assert counts["commits"] == 1
    fb_rows = _fetch_all(db_path, "SELECT * FROM reviewer_feedback ORDER BY line_index")
    bl_rows = _fetch_all(db_path, "SELECT * FROM translation_blacklist")
    assert len(fb_rows) == 2
    assert len(bl_rows) == 0  # Rolled back by SAVEPOINT
    mock_tm_instance.add_translations.assert_called_once_with(
        source_lines=["s0", "s1"],
        target_lines=["good0", "good1"],
        episode_name="ep",
        is_user_edited=True,
    )


def test_tm_failure_preserves_feedback_and_blacklist(monkeypatch, tmp_path):
    """A TranslationMemory error must log without raising or losing SQLite rows."""
    db_path, counts = _setup_temp_dbs(monkeypatch, tmp_path)

    monkeypatch.setattr(review_feedback.storage, "load_global_config", lambda: {"tm_enabled": True})
    mock_tm_instance = MagicMock()
    mock_tm_instance.add_translations.side_effect = RuntimeError("TM disk error")
    monkeypatch.setattr(review_feedback, "TranslationMemory", MagicMock(return_value=mock_tm_instance))

    review_feedback.record_feedback_batch([
        {"project": "p", "episode": "ep", "line_index": 0, "source": "s0", "bad_target": "bad0", "corrected_target": "good0", "lang_code": "el"},
    ])

    assert counts["commits"] == 1
    assert len(_fetch_all(db_path, "SELECT * FROM reviewer_feedback")) == 1
    assert len(_fetch_all(db_path, "SELECT * FROM translation_blacklist")) == 1


def test_record_feedback_wrapper_and_blacklist_add_batch_standalone(monkeypatch, tmp_path):
    """record_feedback delegates to record_feedback_batch, and blacklist.add_batch works standalone."""
    db_path, counts = _setup_temp_dbs(monkeypatch, tmp_path)

    monkeypatch.setattr(review_feedback.storage, "load_global_config", lambda: {"tm_enabled": False})

    review_feedback.record_feedback(
        project="p",
        episode="ep",
        line_index=7,
        source="Hello",
        bad_target="Old",
        corrected_target="New",
        reason="manual",
        lang_code="el",
    )
    assert counts["commits"] == 1
    assert len(_fetch_all(db_path, "SELECT * FROM reviewer_feedback")) == 1
    assert len(_fetch_all(db_path, "SELECT * FROM translation_blacklist")) == 1

    # Standalone blacklist.add_batch
    inserted = blacklist.add_batch([
        {"project": "p", "episode": "ep", "line_index": 8, "source_text": "A", "bad_target": "B1", "reason": "r"},
        {"project": "p", "episode": "ep", "line_index": 9, "source_text": "B", "bad_target": "   ", "reason": "r"},
        {"project": "p", "episode": "ep", "line_index": 10, "source_text": "C", "bad_target": "B2", "reason": "r"},
    ])
    assert inserted == 2
    assert counts["commits"] == 2
    bl_rows = _fetch_all(db_path, "SELECT * FROM translation_blacklist ORDER BY line_index")
    assert [r["line_index"] for r in bl_rows] == [7, 8, 10]
