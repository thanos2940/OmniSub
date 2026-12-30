"""LLM usage telemetry (v2 D8) — record/summary/budget round-trip on a temp DB."""

import sqlite3
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import utils.telemetry as tel


@pytest.fixture(autouse=True)
def temp_db(monkeypatch):
    db = Path(tempfile.mkdtemp()) / "telem.db"
    monkeypatch.setattr(tel, "DB_FILE", db)
    monkeypatch.setattr(tel, "_schema_ready_for_db", None)
    yield


def _insert_usage_rows(rows):
    """Bulk-insert raw llm_usage rows: (ts, project, episode, role, cost_usd)."""
    conn = sqlite3.connect(tel.DB_FILE)
    try:
        tel._ensure_schema(conn)
        conn.executemany(
            """INSERT INTO llm_usage
               (ts, project, episode, role, model, lane,
                prompt_tokens, output_tokens, thoughts_tokens, cached_tokens, cost_usd)
               VALUES (?, ?, ?, ?, 'gemini-2.5-flash', 'live', 1000, 500, 0, 200, ?)""",
            rows,
        )
        conn.commit()
    finally:
        conn.close()


def _capture_summary_query_plans(monkeypatch, days: int = 30):
    """Run tel.summary(days) and return (result, [(sql, [plan_detail, ...]), ...])."""
    sqls = []
    orig_conn = tel._conn

    def traced_conn():
        conn = orig_conn()
        conn.set_trace_callback(sqls.append)
        return conn

    monkeypatch.setattr(tel, "_conn", traced_conn)
    result = tel.summary(days)
    monkeypatch.setattr(tel, "_conn", orig_conn)

    conn = sqlite3.connect(tel.DB_FILE)
    try:
        plans = []
        for sql in sqls:
            upper = sql.strip().upper()
            if upper.startswith(("PRAGMA", "CREATE ", "ALTER ")):
                continue
            detail = [r[3] for r in conn.execute(f"EXPLAIN QUERY PLAN {sql}").fetchall()]
            plans.append((sql, detail))
        return result, plans
    finally:
        conn.close()


def test_record_and_summary():
    tel.usage_ctx.set({"project": "P", "episode": "E1", "lane": "live"})
    tel.record_usage("gemini-2.5-flash", "translation",
                     {"prompt_tokens": 5000, "output_tokens": 7000, "thoughts_tokens": 0, "cached_tokens": 0})
    tel.record_usage("gemini-2.5-flash", "translation",
                     {"prompt_tokens": 4000, "output_tokens": 6000, "thoughts_tokens": 0, "cached_tokens": 2000})
    s = tel.summary(30)
    assert s["calls"] == 2
    assert s["cost_usd"] > 0
    # Both calls were one episode -> avg calls/episode = 2.
    assert s["avg_translation_calls_per_episode"] == 2.0
    assert tel.cost_today() > 0


def test_cached_tokens_discount():
    tel.usage_ctx.set({"project": "P", "episode": "E2", "lane": "live"})
    tel.record_usage("gemini-2.5-flash", "translation",
                     {"prompt_tokens": 1_000_000, "output_tokens": 0, "thoughts_tokens": 0, "cached_tokens": 1_000_000})
    s = tel.summary(30)
    assert s["calls"] == 1
    # 1M cached prompt tokens discounted at 25% of input price ($0.30 * 0.25 = $0.075)
    assert s["cost_usd"] == pytest.approx(0.075, rel=0.01)


def test_thinking_tokens_count_as_output_cost():
    tel.usage_ctx.set({"project": "P", "episode": "E3", "lane": "live"})
    tel.record_usage("gemini-2.5-flash", "translation",
                     {"prompt_tokens": 0, "output_tokens": 0, "thoughts_tokens": 1_000_000, "cached_tokens": 0})
    s = tel.summary(30)
    # 1M thinking tokens billed at the flash output rate (~$2.50).
    assert s["thoughts_tokens"] == 1_000_000
    assert s["cost_usd"] == pytest.approx(2.50, rel=0.01)


def test_prune_removes_nothing_recent():
    tel.usage_ctx.set({"project": "P", "episode": "E4", "lane": "live"})
    tel.record_usage("gemini-2.5-flash", "translation",
                     {"prompt_tokens": 10, "output_tokens": 10, "thoughts_tokens": 0, "cached_tokens": 0})
    assert tel.prune(max_age_days=90) == 0
    assert tel.summary(30)["calls"] == 1


def test_batch_lane_50_percent_discount():
    tel.usage_ctx.set({"project": "P", "episode": "E5", "lane": "batch"})
    tel.record_usage("gemini-2.5-flash", "translation",
                     {"prompt_tokens": 1_000_000, "output_tokens": 1_000_000, "thoughts_tokens": 0, "cached_tokens": 0})
    s = tel.summary(30)
    # Full flash cost = $0.30 + $2.50 = $2.80; batch lane = 50% = $1.40
    assert s["cost_usd"] == pytest.approx(1.40, rel=0.01)


@pytest.mark.parametrize("model", ["local/qwen2.5:14b", "gemma-4-31b-it", "models/gemma-3-27b-it", "agent_runner/claude"])
def test_free_models_have_zero_cost(model):
    tel.usage_ctx.set({"project": "P", "episode": "E6", "lane": "live"})
    tel.record_usage(model, "translation",
                     {"prompt_tokens": 500_000, "output_tokens": 500_000, "thoughts_tokens": 0, "cached_tokens": 0})
    s = tel.summary(30)
    assert s["cost_usd"] == 0.0


def test_translation_rollup_index_created_and_idempotent():
    tel.summary(30)
    # Re-running schema init on an existing DB is idempotent and keeps all indexes.
    tel._schema_ready_for_db = None
    tel.summary(30)

    conn = sqlite3.connect(tel.DB_FILE)
    try:
        indexes = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'llm_usage'"
            )
        }
        assert {
            "idx_llm_usage_ts",
            "idx_llm_usage_proj",
            "idx_llm_usage_ver",
            "idx_llm_usage_trans_ts",
        }.issubset(indexes)
        stat1 = conn.execute("SELECT name FROM sqlite_master WHERE name = 'sqlite_stat1'").fetchone()
        assert stat1 is None
    finally:
        conn.close()


def test_summary_per_episode_query_plan_uses_covering_partial_index(monkeypatch):
    now = datetime.now(timezone.utc)
    roles = ("translation", "translation", "review", "repair", "agent_runner")
    rows = []
    for i in range(300):
        ts = (now - timedelta(hours=i * 7)).isoformat()
        proj = f"Show_{i % 10}"
        ep = None if i % 9 == 0 else f"E{(i % 12) + 1:02d}"
        role = roles[i % len(roles)]
        rows.append((ts, proj, ep, role, 0.01))
    _insert_usage_rows(rows)

    def assert_covering_plan(plans):
        per_ep_plans = [detail for sql, detail in plans if "GROUP BY" in sql.upper()]
        assert len(per_ep_plans) == 1, plans
        detail = per_ep_plans[0]
        assert any(
            "SEARCH llm_usage USING COVERING INDEX idx_llm_usage_trans_ts" in line
            for line in detail
        ), detail
        assert not any("idx_llm_usage_proj" in line for line in detail), detail
        assert not any("SCAN llm_usage" in line for line in detail), detail

    # 1. Without ANALYZE statistics.
    before_res, plans_before = _capture_summary_query_plans(monkeypatch, days=30)
    assert_covering_plan(plans_before)

    # 2. After ANALYZE statistics are populated (planner guard prevents fallback to idx_llm_usage_proj).
    conn = sqlite3.connect(tel.DB_FILE)
    try:
        conn.execute("ANALYZE")
        conn.commit()
    finally:
        conn.close()

    after_res, plans_after = _capture_summary_query_plans(monkeypatch, days=30)
    assert_covering_plan(plans_after)
    assert after_res == before_res


def test_summary_equivalence_across_mixed_roles_and_null_episodes():
    now = datetime.now(timezone.utc)
    recent = (now - timedelta(days=5)).isoformat()
    recent_2 = (now - timedelta(days=2)).isoformat()
    stale = (now - timedelta(days=45)).isoformat()

    rows = [
        # Episode (ShowA, E01): 2 translation calls, total cost 0.30
        (recent, "ShowA", "E01", "translation", 0.10),
        (recent_2, "ShowA", "E01", "translation", 0.20),
        # Episode (ShowA, E02): 1 translation call, total cost 0.60
        (recent, "ShowA", "E02", "translation", 0.60),
        # Episode (None, E03): 3 translation calls, total cost 0.30 (tests NULL project with +project)
        (recent, None, "E03", "translation", 0.10),
        (recent, None, "E03", "translation", 0.10),
        (recent_2, None, "E03", "translation", 0.10),
        # Excluded from per-episode rollup: NULL episode
        (recent, "ShowA", None, "translation", 0.50),
        # Excluded from per-episode rollup: non-translation roles
        (recent, "ShowA", "E01", "review", 0.40),
        (recent, "ShowB", "E01", "repair", 0.25),
        (recent, "ShowB", "E02", "agent_runner", 0.00),
        # Excluded from 30-day window entirely
        (stale, "ShowOld", "E99", "translation", 9.99),
    ]
    _insert_usage_rows(rows)

    res_before = tel.summary(30)

    # Compare against an unguarded reference query without unary +
    conn = sqlite3.connect(tel.DB_FILE)
    try:
        cutoff_iso = datetime.fromtimestamp(
            now.timestamp() - 30 * 86400, timezone.utc
        ).isoformat()
        ref_cost, ref_calls = conn.execute(
            """SELECT COALESCE(AVG(ep_cost), 0), COALESCE(AVG(ep_calls), 0) FROM (
                   SELECT project, episode, SUM(cost_usd) AS ep_cost, COUNT(*) AS ep_calls
                   FROM llm_usage
                   WHERE ts >= ? AND episode IS NOT NULL AND role = 'translation'
                   GROUP BY project, episode)""",
            (cutoff_iso,),
        ).fetchone()
        conn.execute("ANALYZE")
        conn.commit()
    finally:
        conn.close()

    res_after = tel.summary(30)

    assert res_before == res_after
    # 3 qualifying episodes: costs (0.30, 0.60, 0.30) -> avg 0.40; calls (2, 1, 3) -> avg 2.0
    assert res_before["avg_cost_per_episode"] == round(ref_cost, 5) == pytest.approx(0.40)
    assert res_before["avg_translation_calls_per_episode"] == round(ref_calls, 1) == pytest.approx(2.0)
    # Total calls in 30d window = 10 (all except stale row)
    assert res_before["calls"] == 10
    assert res_before["cost_usd"] == pytest.approx(2.35, rel=1e-4)

