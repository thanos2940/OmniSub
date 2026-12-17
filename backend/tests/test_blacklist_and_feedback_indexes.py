"""
Regression tests for composite SQLite indexes on translation_blacklist and reviewer_feedback.

Verifies:
1. Idempotent creation of idx_tb_proj_ep_line, idx_tb_proj_created, and idx_rf_proj_src_corr
   on both fresh and pre-populated existing databases without altering existing rows.
2. Exact query results, sort orders, delete counts, and glossary suggestion filtering for
   for_lines, for_project, clear, and get_glossary_suggestions.
3. EXPLAIN QUERY PLAN uses SEARCH with the expected indexes (including COVERING INDEX
   idx_rf_proj_src_corr) without full-table SCAN or temporary B-tree GROUP BY / ORDER BY
   where avoided by the indexes.
"""
import re
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from utils import blacklist, review_feedback


def _index_names(conn: sqlite3.Connection, table: str) -> set:
    rows = conn.execute(f"PRAGMA index_list({table})").fetchall()
    return {row["name"] for row in rows}


def _explain(conn: sqlite3.Connection, sql: str, params=()) -> list[str]:
    return [row["detail"] for row in conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()]


def _assert_no_full_scan(plan: list[str], table: str, label: str) -> None:
    assert plan, f"Empty query plan for {label}"
    for line in plan:
        if re.search(rf"\bSCAN\s+{re.escape(table)}\b", line):
            pytest.fail(f"Full-table SCAN detected for {label}: {plan}")


@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
    db_path = tmp_path / "blacklist_feedback_indexes.db"
    monkeypatch.setattr(blacklist, "DB_FILE", db_path)
    monkeypatch.setattr(review_feedback, "DB_FILE", db_path)
    return db_path


def test_init_creates_indexes_idempotently_on_fresh_and_existing_db(isolated_db):
    # Pre-seed an existing DB with pre-index schemas and existing rows
    conn = sqlite3.connect(isolated_db)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE translation_blacklist (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project TEXT NOT NULL,
            episode TEXT NOT NULL,
            line_index INTEGER NOT NULL,
            source_text TEXT,
            bad_target TEXT NOT NULL,
            reason TEXT,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE reviewer_feedback (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project TEXT NOT NULL,
            episode TEXT NOT NULL,
            line_index INTEGER NOT NULL,
            source TEXT NOT NULL,
            bad_target TEXT NOT NULL,
            corrected_target TEXT NOT NULL,
            reason TEXT,
            created_at TEXT NOT NULL
        )
        """
    )
    now_iso = datetime.now(timezone.utc).isoformat()
    conn.execute(
        "INSERT INTO translation_blacklist "
        "(project, episode, line_index, source_text, bad_target, reason, created_at) "
        "VALUES ('ShowA', 'S01E01', 1, 'hello', 'bad', 'test', ?)",
        (now_iso,),
    )
    conn.execute(
        "INSERT INTO reviewer_feedback "
        "(project, episode, line_index, source, bad_target, corrected_target, reason, created_at) "
        "VALUES ('ShowA', 'S01E01', 1, 'hello', 'bad', 'good', 'test', ?)",
        (now_iso,),
    )
    conn.commit()
    assert not _index_names(conn, "translation_blacklist")
    assert not _index_names(conn, "reviewer_feedback")
    conn.close()

    # Run _init() twice on both modules to verify backfill and idempotency
    blacklist._init()
    blacklist._init()
    review_feedback._init()
    review_feedback._init()

    with blacklist._conn() as c:
        tb_indexes = _index_names(c, "translation_blacklist")
        assert {"idx_tb_proj_ep_line", "idx_tb_proj_created"}.issubset(tb_indexes)
        assert c.execute("SELECT COUNT(*) FROM translation_blacklist").fetchone()[0] == 1

    with review_feedback._conn() as c:
        rf_indexes = _index_names(c, "reviewer_feedback")
        assert "idx_rf_proj_src_corr" in rf_indexes
        assert c.execute("SELECT COUNT(*) FROM reviewer_feedback").fetchone()[0] == 1


def test_blacklist_and_feedback_query_outputs(isolated_db, monkeypatch):
    blacklist._init()
    review_feedback._init()

    base = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    with blacklist._conn() as c:
        rows = [
            ("ShowA", "S01E01", 1, "s1", "bad1a", "r1", (base + timedelta(seconds=1)).isoformat()),
            ("ShowA", "S01E01", 1, "s1", "bad1b", "r2", (base + timedelta(seconds=3)).isoformat()),
            ("ShowA", "S01E01", 2, "s2", "bad2", "r3", (base + timedelta(seconds=2)).isoformat()),
            ("ShowA", "S01E02", 1, "s3", "bad3", "r4", (base + timedelta(seconds=4)).isoformat()),
            ("ShowB", "S01E01", 1, "s4", "badB", "r5", (base + timedelta(seconds=5)).isoformat()),
        ]
        c.executemany(
            "INSERT INTO translation_blacklist "
            "(project, episode, line_index, source_text, bad_target, reason, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        c.commit()

    # for_lines
    assert blacklist.for_lines("ShowA", "S01E01", []) == {}
    got_lines = blacklist.for_lines("ShowA", "S01E01", [1, 2, 99])
    assert set(got_lines.keys()) == {1, 2}
    assert set(got_lines[1]) == {"bad1a", "bad1b"}
    assert got_lines[2] == ["bad2"]

    # for_project ordered by created_at DESC
    proj_rows = blacklist.for_project("ShowA")
    assert [r["bad_target"] for r in proj_rows] == ["bad3", "bad1b", "bad2", "bad1a"]

    # clear: line-level, episode-level, project-level
    assert blacklist.clear("ShowA", "S01E01", 1) == 2
    assert blacklist.for_lines("ShowA", "S01E01", [1, 2]) == {2: ["bad2"]}
    assert blacklist.clear("ShowA", "S01E01") == 1
    assert [r["bad_target"] for r in blacklist.for_project("ShowA")] == ["bad3"]
    assert blacklist.clear("ShowA") == 1
    assert blacklist.for_project("ShowA") == []
    # ShowB remains untouched
    assert [r["bad_target"] for r in blacklist.for_project("ShowB")] == ["badB"]

    # get_glossary_suggestions
    monkeypatch.setattr(
        review_feedback.storage,
        "load_project_metadata",
        lambda project: {"glossary": {"terms": [{"term": "ExistingTerm"}]}},
    )
    with review_feedback._conn() as c:
        fb_rows = []
        for i in range(4):
            fb_rows.append(("ShowA", "S01E01", i, "TermHigh", "wrong", "RightHigh", "", base.isoformat(), "el"))
        for i in range(3):
            fb_rows.append(("ShowA", "S01E01", 10 + i, "TermMid", "wrong", "RightMid", "", base.isoformat(), "el"))
        for i in range(5):
            fb_rows.append(("ShowA", "S01E01", 20 + i, "existingterm", "wrong", "FilteredOut", "", base.isoformat(), "el"))
        for i in range(2):
            fb_rows.append(("ShowA", "S01E01", 30 + i, "TermLow", "wrong", "BelowMin", "", base.isoformat(), "el"))
        for i in range(4):
            fb_rows.append(("ShowB", "S01E01", i, "OtherProject", "wrong", "RightOther", "", base.isoformat(), "el"))
        c.executemany(
            "INSERT INTO reviewer_feedback "
            "(project, episode, line_index, source, bad_target, corrected_target, reason, created_at, lang_code) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            fb_rows,
        )
        c.commit()

    suggestions = review_feedback.get_glossary_suggestions("ShowA", min_freq=3)
    assert suggestions == [
        {"term": "TermHigh", "translation": "RightHigh", "occurrences": 4},
        {"term": "TermMid", "translation": "RightMid", "occurrences": 3},
    ]


def test_explain_query_plan_uses_composite_and_covering_indexes(isolated_db):
    blacklist._init()
    review_feedback._init()

    base = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    with blacklist._conn() as c:
        tb_rows = [
            (
                f"Show{i % 5}",
                f"S01E{(i % 10):02d}",
                i % 50,
                f"src-{i}",
                f"bad-{i}",
                "reason",
                (base + timedelta(seconds=i)).isoformat(),
            )
            for i in range(200)
        ]
        c.executemany(
            "INSERT INTO translation_blacklist "
            "(project, episode, line_index, source_text, bad_target, reason, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            tb_rows,
        )
        rf_rows = [
            (
                f"Show{i % 5}",
                f"S01E{(i % 10):02d}",
                i % 50,
                f"term-{i % 15}",
                f"bad-{i}",
                f"corr-{i % 15}",
                "reason",
                (base + timedelta(seconds=i)).isoformat(),
                "el",
            )
            for i in range(200)
        ]
        c.executemany(
            "INSERT INTO reviewer_feedback "
            "(project, episode, line_index, source, bad_target, corrected_target, reason, created_at, lang_code) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rf_rows,
        )
        c.commit()

        # 1. blacklist.for_lines
        plan_for_lines = _explain(
            c,
            "SELECT line_index, bad_target FROM translation_blacklist "
            "WHERE project = ? AND episode = ? AND line_index IN (?, ?, ?)",
            ("Show0", "S01E00", 0, 5, 10),
        )
        _assert_no_full_scan(plan_for_lines, "translation_blacklist", "for_lines")
        assert any(
            "SEARCH" in line and "idx_tb_proj_ep_line" in line
            for line in plan_for_lines
        ), f"Expected SEARCH with idx_tb_proj_ep_line: {plan_for_lines}"

        # 2. blacklist.for_project (no temp B-tree sort)
        plan_for_project = _explain(
            c,
            "SELECT * FROM translation_blacklist WHERE project = ? ORDER BY created_at DESC",
            ("Show0",),
        )
        _assert_no_full_scan(plan_for_project, "translation_blacklist", "for_project")
        assert any(
            "SEARCH" in line and "idx_tb_proj_created" in line
            for line in plan_for_project
        ), f"Expected SEARCH with idx_tb_proj_created: {plan_for_project}"
        assert not any(
            "USE TEMP B-TREE FOR ORDER BY" in line
            for line in plan_for_project
        ), f"Unexpected temp B-tree sort for for_project: {plan_for_project}"

        # 3. blacklist.clear (line, episode, and project scopes)
        plan_clear_line = _explain(
            c,
            "DELETE FROM translation_blacklist WHERE project = ? AND episode = ? AND line_index = ?",
            ("Show0", "S01E00", 0),
        )
        _assert_no_full_scan(plan_clear_line, "translation_blacklist", "clear(project, episode, line_index)")
        assert any(
            "SEARCH" in line and "idx_tb_proj_ep_line" in line
            for line in plan_clear_line
        ), f"Expected SEARCH with idx_tb_proj_ep_line: {plan_clear_line}"

        plan_clear_ep = _explain(
            c,
            "DELETE FROM translation_blacklist WHERE project = ? AND episode = ?",
            ("Show0", "S01E00"),
        )
        _assert_no_full_scan(plan_clear_ep, "translation_blacklist", "clear(project, episode)")
        assert any(
            "SEARCH" in line and "idx_tb_proj_ep_line" in line
            for line in plan_clear_ep
        ), f"Expected SEARCH with idx_tb_proj_ep_line: {plan_clear_ep}"

        plan_clear_proj = _explain(
            c,
            "DELETE FROM translation_blacklist WHERE project = ?",
            ("Show0",),
        )
        _assert_no_full_scan(plan_clear_proj, "translation_blacklist", "clear(project)")
        assert any(
            "SEARCH" in line and ("idx_tb_proj_ep_line" in line or "idx_tb_proj_created" in line)
            for line in plan_clear_proj
        ), f"Expected SEARCH with project index for clear(project): {plan_clear_proj}"

        # 4. review_feedback.get_glossary_suggestions
        plan_suggestions = _explain(
            c,
            "SELECT source, corrected_target, COUNT(*) as freq "
            "FROM reviewer_feedback "
            "WHERE project = ? "
            "GROUP BY source, corrected_target "
            "HAVING freq >= ? "
            "ORDER BY freq DESC",
            ("Show0", 3),
        )
        _assert_no_full_scan(plan_suggestions, "reviewer_feedback", "get_glossary_suggestions")
        assert any(
            "SEARCH" in line and "COVERING INDEX idx_rf_proj_src_corr" in line
            for line in plan_suggestions
        ), f"Expected SEARCH with COVERING INDEX idx_rf_proj_src_corr: {plan_suggestions}"
        assert not any(
            "USE TEMP B-TREE FOR GROUP BY" in line
            for line in plan_suggestions
        ), f"Unexpected temp B-tree GROUP BY for get_glossary_suggestions: {plan_suggestions}"
