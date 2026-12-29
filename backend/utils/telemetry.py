"""
LLM usage & quality telemetry (v2 plan, D8) — token, cost, efficiency, and quality accounting.

Every LLM response's usage metadata is recorded into SQLite tables in ``omnisub.db``:
- ``llm_usage``: per-call tokens, cost, latency, line counts, status, and release version/commit.
- ``episode_runs``: one rollup row per completed episode (API or Agent Runner / agy) combining
  efficiency (tokens/line, cache %, duration, calls) with quality signals (repairs, fix rounds,
  reconciliation, review flags, conformance %, and post-translation manual user edits).
- ``agy_quota_events``: Antigravity / CLI quota probes, pauses, and fallbacks.

Call sites don't pass project/episode explicitly — the worker / batch lane set a
context variable (``usage_ctx``) once per item, and ``record_usage`` reads it, so
the capture point can live inside the low-level generate functions.
"""

import contextvars
import json
import logging
import sqlite3
import subprocess
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from utils.paths import DB_FILE

logger = logging.getLogger(__name__)

# Set by the worker / batch lane: {"project": ..., "episode": ..., "lane": "live"|"batch"}
usage_ctx: contextvars.ContextVar[Optional[Dict]] = contextvars.ContextVar("usage_ctx", default=None)

# Indicative $/1M-token prices per model family (input, output). Output price covers
# thinking tokens too (billed as output). Estimates for cost *display* — keep loose.
_PRICES = [
    ("flash-lite", (0.10, 0.40)),
    ("flash", (0.30, 2.50)),
    ("pro", (1.25, 10.00)),
]

_release_info_cache: Optional[Tuple[str, str]] = None
_release_info_lock = threading.Lock()
_last_quota_probe: Dict[str, Optional[float]] = {}
_last_quota_lock = threading.Lock()


def current_release_info() -> Tuple[str, str]:
    """Return ``(app_version, short_commit_sha)`` cached once per process."""
    global _release_info_cache
    if _release_info_cache is not None:
        return _release_info_cache
    with _release_info_lock:
        if _release_info_cache is not None:
            return _release_info_cache
        app_ver = ""
        try:
            from version import __version__
            app_ver = str(__version__ or "")
        except Exception:
            pass
        sha = ""
        try:
            repo_root = Path(__file__).resolve().parent.parent.parent
            proc = subprocess.run(
                ["git", "rev-parse", "--short", "HEAD"],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                timeout=2,
            )
            if proc.returncode == 0:
                sha = (proc.stdout or "").strip()
        except Exception:
            pass
        _release_info_cache = (app_ver, sha)
        return _release_info_cache


def _price_for(model: str):
    m = (model or "").strip().lower()
    if m.startswith("local/") or "gemma" in m or "agent_runner" in m or m.startswith("antigravity:") or m.startswith("claude:") or m.startswith("codex:"):
        return (0.0, 0.0)
    for marker, p in _PRICES:
        if marker in m:
            return p
    return (0.30, 2.50)  # default to flash pricing


_schema_ready_for_db: Optional[str] = None


def _ensure_schema(conn) -> None:
    global _schema_ready_for_db
    db_key = str(DB_FILE)
    if _schema_ready_for_db == db_key:
        return
    conn.execute("""
        CREATE TABLE IF NOT EXISTS llm_usage (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            project TEXT, episode TEXT,
            role TEXT, model TEXT, lane TEXT,
            prompt_tokens INTEGER DEFAULT 0,
            output_tokens INTEGER DEFAULT 0,
            thoughts_tokens INTEGER DEFAULT 0,
            cached_tokens INTEGER DEFAULT 0,
            cost_usd REAL DEFAULT 0.0,
            app_version TEXT,
            commit_sha TEXT,
            duration_ms INTEGER DEFAULT 0,
            lines_sent INTEGER DEFAULT 0,
            lines_returned INTEGER DEFAULT 0,
            status TEXT DEFAULT 'ok'
        )
    """)
    # Additive migration for existing DBs
    existing_cols = {r[1] for r in conn.execute("PRAGMA table_info(llm_usage)")}
    for col, col_def in (
        ("app_version", "TEXT"),
        ("commit_sha", "TEXT"),
        ("duration_ms", "INTEGER DEFAULT 0"),
        ("lines_sent", "INTEGER DEFAULT 0"),
        ("lines_returned", "INTEGER DEFAULT 0"),
        ("status", "TEXT DEFAULT 'ok'"),
    ):
        if col not in existing_cols:
            conn.execute(f"ALTER TABLE llm_usage ADD COLUMN {col} {col_def}")

    conn.execute("CREATE INDEX IF NOT EXISTS idx_llm_usage_ts ON llm_usage(ts)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_llm_usage_proj ON llm_usage(project, episode)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_llm_usage_ver ON llm_usage(app_version, commit_sha, ts)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_llm_usage_trans_ts "
        "ON llm_usage(ts, project, episode, cost_usd) "
        "WHERE role = 'translation' AND episode IS NOT NULL"
    )

    conn.execute("""
        CREATE TABLE IF NOT EXISTS episode_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            app_version TEXT,
            commit_sha TEXT,
            project TEXT NOT NULL,
            episode TEXT NOT NULL,
            engine TEXT NOT NULL,
            model TEXT,
            line_count INTEGER DEFAULT 0,
            translated_lines INTEGER DEFAULT 0,
            tm_prefilled_lines INTEGER DEFAULT 0,
            duration_sec REAL DEFAULT 0.0,
            llm_calls INTEGER DEFAULT 0,
            prompt_tokens INTEGER DEFAULT 0,
            cached_tokens INTEGER DEFAULT 0,
            output_tokens INTEGER DEFAULT 0,
            thoughts_tokens INTEGER DEFAULT 0,
            cost_usd REAL DEFAULT 0.0,
            fix_rounds INTEGER DEFAULT 0,
            repair_attempted INTEGER DEFAULT 0,
            repair_fixed INTEGER DEFAULT 0,
            drift_terms INTEGER DEFAULT 0,
            lines_reconciled INTEGER DEFAULT 0,
            review_candidates INTEGER DEFAULT 0,
            review_corrected INTEGER DEFAULT 0,
            review_flagged INTEGER DEFAULT 0,
            needs_review_final INTEGER DEFAULT 0,
            conformance_pass_pct REAL,
            user_edited_lines INTEGER DEFAULT 0,
            qc_summary TEXT
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_episode_runs_ts ON episode_runs(ts)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_episode_runs_proj ON episode_runs(project, episode, ts)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_episode_runs_ver ON episode_runs(app_version, engine, ts)")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS agy_quota_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            app_version TEXT,
            commit_sha TEXT,
            event_type TEXT NOT NULL,
            model TEXT,
            group_name TEXT,
            quota_pct REAL,
            pause_seconds REAL DEFAULT 0.0,
            reason TEXT
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_agy_quota_ts ON agy_quota_events(ts)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_agy_quota_type ON agy_quota_events(event_type, ts)")

    _schema_ready_for_db = db_key


def extract_usage(resp: Any) -> Dict[str, int]:
    """Pull token counts from a google-genai response (usage_metadata). Missing fields default to 0."""
    out = {"prompt_tokens": 0, "output_tokens": 0, "thoughts_tokens": 0, "cached_tokens": 0}
    um = getattr(resp, "usage_metadata", None)
    if um is not None:
        out["prompt_tokens"] = int(getattr(um, "prompt_token_count", 0) or 0)
        out["output_tokens"] = int(getattr(um, "candidates_token_count", 0) or 0)
        out["thoughts_tokens"] = int(getattr(um, "thoughts_token_count", 0) or 0)
        out["cached_tokens"] = int(getattr(um, "cached_content_token_count", 0) or 0)
        return out
    u = getattr(resp, "usage", None)
    if u is not None:
        out["prompt_tokens"] = int(getattr(u, "prompt_tokens", 0) or 0)
        out["output_tokens"] = int(getattr(u, "completion_tokens", 0) or 0)
    return out


def _conn():
    conn = sqlite3.connect(DB_FILE, timeout=30.0)
    try:
        conn.execute("PRAGMA busy_timeout=30000")
    except Exception:
        pass
    return conn


def record_usage(
    model: str,
    role: str,
    usage: Dict[str, int],
    lane: Optional[str] = None,
    cost_usd: Optional[float] = None,
    *,
    duration_ms: int = 0,
    lines_sent: int = 0,
    lines_returned: int = 0,
    status: str = "ok",
) -> None:
    """Persist one call's usage. Never raises — telemetry must not break translation.
    ``cost_usd`` overrides the estimate (0 for agent CLIs that run on a subscription)."""
    try:
        ctx = usage_ctx.get() or {}
        effective_lane = lane or ctx.get("lane")
        pin, pout = _price_for(model)
        billable_out = usage.get("output_tokens", 0) + usage.get("thoughts_tokens", 0)
        # Cached input is discounted ~75%; approximate.
        cached = usage.get("cached_tokens", 0)
        uncached_in = max(0, usage.get("prompt_tokens", 0) - cached)
        cost = (uncached_in * pin + cached * pin * 0.25 + billable_out * pout) / 1_000_000.0
        if effective_lane == "batch":
            cost *= 0.5
        if cost_usd is not None:
            cost = float(cost_usd)
        app_ver, sha = current_release_info()
        conn = _conn()
        try:
            _ensure_schema(conn)
            conn.execute(
                """INSERT INTO llm_usage
                   (ts, project, episode, role, model, lane,
                    prompt_tokens, output_tokens, thoughts_tokens, cached_tokens, cost_usd,
                    app_version, commit_sha, duration_ms, lines_sent, lines_returned, status)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    datetime.now(timezone.utc).isoformat(),
                    ctx.get("project"),
                    ctx.get("episode"),
                    role,
                    model,
                    effective_lane,
                    int(usage.get("prompt_tokens", 0) or 0),
                    int(usage.get("output_tokens", 0) or 0),
                    int(usage.get("thoughts_tokens", 0) or 0),
                    int(usage.get("cached_tokens", 0) or 0),
                    round(cost, 8),
                    app_ver,
                    sha,
                    max(0, int(duration_ms or 0)),
                    max(0, int(lines_sent or 0)),
                    max(0, int(lines_returned or 0)),
                    str(status or "ok")[:40],
                ),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        logger.debug(f"telemetry record_usage skipped: {e}")


def record_episode_run(
    *,
    project: str,
    episode: str,
    engine: str,
    model: str = "",
    line_count: int = 0,
    translated_lines: int = 0,
    tm_prefilled_lines: int = 0,
    duration_sec: float = 0.0,
    started_iso: Optional[str] = None,
    llm_calls: Optional[int] = None,
    prompt_tokens: Optional[int] = None,
    cached_tokens: Optional[int] = None,
    output_tokens: Optional[int] = None,
    thoughts_tokens: Optional[int] = None,
    cost_usd: Optional[float] = None,
    fix_rounds: int = 0,
    repair_attempted: int = 0,
    repair_fixed: int = 0,
    drift_terms: int = 0,
    lines_reconciled: int = 0,
    review_candidates: int = 0,
    review_corrected: int = 0,
    review_flagged: int = 0,
    needs_review_final: int = 0,
    conformance_pass_pct: Optional[float] = None,
    qc_summary: Optional[Dict[str, Any]] = None,
) -> None:
    """Persist one completed episode's rolled-up efficiency + quality metrics. Never raises."""
    try:
        app_ver, sha = current_release_info()
        now_iso = datetime.now(timezone.utc).isoformat()
        conn = _conn()
        try:
            _ensure_schema(conn)
            # If token/call totals were not passed explicitly, aggregate from llm_usage since started_iso.
            if started_iso and (llm_calls is None or prompt_tokens is None):
                agg = conn.execute(
                    """SELECT COUNT(*) AS calls,
                              COALESCE(SUM(prompt_tokens), 0) AS p,
                              COALESCE(SUM(cached_tokens), 0) AS c,
                              COALESCE(SUM(output_tokens), 0) AS o,
                              COALESCE(SUM(thoughts_tokens), 0) AS th,
                              COALESCE(SUM(cost_usd), 0.0) AS cost
                       FROM llm_usage
                       WHERE project = ? AND episode = ? AND ts >= ?""",
                    (project, episode, started_iso),
                ).fetchone()
                if agg:
                    if llm_calls is None:
                        llm_calls = int(agg[0] or 0)
                    if prompt_tokens is None:
                        prompt_tokens = int(agg[1] or 0)
                    if cached_tokens is None:
                        cached_tokens = int(agg[2] or 0)
                    if output_tokens is None:
                        output_tokens = int(agg[3] or 0)
                    if thoughts_tokens is None:
                        thoughts_tokens = int(agg[4] or 0)
                    if cost_usd is None:
                        cost_usd = float(agg[5] or 0.0)

            qc_json = json.dumps(qc_summary, ensure_ascii=False) if qc_summary else None
            conn.execute(
                """INSERT INTO episode_runs (
                       ts, app_version, commit_sha, project, episode, engine, model,
                       line_count, translated_lines, tm_prefilled_lines, duration_sec,
                       llm_calls, prompt_tokens, cached_tokens, output_tokens, thoughts_tokens, cost_usd,
                       fix_rounds, repair_attempted, repair_fixed,
                       drift_terms, lines_reconciled,
                       review_candidates, review_corrected, review_flagged, needs_review_final,
                       conformance_pass_pct, user_edited_lines, qc_summary
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    now_iso,
                    app_ver,
                    sha,
                    str(project),
                    str(episode),
                    str(engine),
                    str(model or ""),
                    max(0, int(line_count or 0)),
                    max(0, int(translated_lines or 0)),
                    max(0, int(tm_prefilled_lines or 0)),
                    round(max(0.0, float(duration_sec or 0.0)), 2),
                    max(0, int(llm_calls or 0)),
                    max(0, int(prompt_tokens or 0)),
                    max(0, int(cached_tokens or 0)),
                    max(0, int(output_tokens or 0)),
                    max(0, int(thoughts_tokens or 0)),
                    round(float(cost_usd or 0.0), 6),
                    max(0, int(fix_rounds or 0)),
                    max(0, int(repair_attempted or 0)),
                    max(0, int(repair_fixed or 0)),
                    max(0, int(drift_terms or 0)),
                    max(0, int(lines_reconciled or 0)),
                    max(0, int(review_candidates or 0)),
                    max(0, int(review_corrected or 0)),
                    max(0, int(review_flagged or 0)),
                    max(0, int(needs_review_final or 0)),
                    round(float(conformance_pass_pct), 2) if conformance_pass_pct is not None else None,
                    0,
                    qc_json,
                ),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        logger.debug(f"telemetry record_episode_run skipped: {e}")


def record_user_edit(project: str, episode: str, delta: int = 1) -> None:
    """Increment ``user_edited_lines`` on the latest ``episode_runs`` row for ``(project, episode)``."""
    if not project or not episode or delta <= 0:
        return
    try:
        conn = _conn()
        try:
            _ensure_schema(conn)
            row = conn.execute(
                "SELECT id FROM episode_runs WHERE project = ? AND episode = ? ORDER BY id DESC LIMIT 1",
                (project, episode),
            ).fetchone()
            if row:
                conn.execute(
                    "UPDATE episode_runs SET user_edited_lines = COALESCE(user_edited_lines, 0) + ? WHERE id = ?",
                    (int(delta), row[0]),
                )
                conn.commit()
        finally:
            conn.close()
    except Exception as e:
        logger.debug(f"telemetry record_user_edit skipped: {e}")


def record_agy_quota_event(
    event_type: str,
    *,
    model: str = "",
    group_name: str = "",
    quota_pct: Optional[float] = None,
    pause_seconds: float = 0.0,
    reason: str = "",
) -> None:
    """Record an Antigravity / agent-runner quota probe, pause, fallback, or recovery. Never raises."""
    try:
        # Dedupe consecutive identical probe readings per group to avoid bloating the table.
        if event_type == "probe":
            probe_key = group_name or model or "default"
            rounded = round(float(quota_pct), 1) if quota_pct is not None else None
            with _last_quota_lock:
                if probe_key in _last_quota_probe and _last_quota_probe[probe_key] == rounded:
                    return
                _last_quota_probe[probe_key] = rounded
        app_ver, sha = current_release_info()
        conn = _conn()
        try:
            _ensure_schema(conn)
            conn.execute(
                """INSERT INTO agy_quota_events
                   (ts, app_version, commit_sha, event_type, model, group_name, quota_pct, pause_seconds, reason)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    datetime.now(timezone.utc).isoformat(),
                    app_ver,
                    sha,
                    str(event_type)[:32],
                    str(model or "")[:120],
                    str(group_name or "")[:120],
                    round(float(quota_pct), 2) if quota_pct is not None else None,
                    round(max(0.0, float(pause_seconds or 0.0)), 1),
                    str(reason or "")[:240],
                ),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        logger.debug(f"telemetry record_agy_quota_event skipped: {e}")


def summary(days: int = 30) -> Dict:
    """Aggregate cost/token stats for the dashboard."""
    try:
        conn = _conn()
        conn.row_factory = sqlite3.Row
        try:
            _ensure_schema(conn)
            cutoff = datetime.now(timezone.utc).timestamp() - days * 86400
            cutoff_iso = datetime.fromtimestamp(cutoff, timezone.utc).isoformat()
            row = conn.execute(
                """SELECT COUNT(*) AS calls,
                          COALESCE(SUM(prompt_tokens),0) AS p,
                          COALESCE(SUM(output_tokens),0) AS o,
                          COALESCE(SUM(thoughts_tokens),0) AS t,
                          COALESCE(SUM(cached_tokens),0) AS c,
                          COALESCE(SUM(cost_usd),0) AS cost
                   FROM llm_usage WHERE ts >= ?""",
                (cutoff_iso,),
            ).fetchone()
            today = datetime.now(timezone.utc).date().isoformat()
            day_row = conn.execute(
                "SELECT COALESCE(SUM(cost_usd),0) AS cost FROM llm_usage WHERE ts >= ?",
                (today,),
            ).fetchone()
            per_ep = conn.execute(
                """SELECT COALESCE(AVG(ep_cost),0) AS avg_cost, COALESCE(AVG(ep_calls),0) AS avg_calls FROM (
                       SELECT project, episode, SUM(cost_usd) AS ep_cost, COUNT(*) AS ep_calls
                       FROM llm_usage
                       WHERE ts >= ? AND episode IS NOT NULL AND role = 'translation'
                       GROUP BY +project, +episode)""",
                (cutoff_iso,),
            ).fetchone()
            p_tot = int(row["p"] or 0)
            c_tot = int(row["c"] or 0)
            return {
                "window_days": days,
                "calls": row["calls"],
                "prompt_tokens": p_tot,
                "output_tokens": row["o"],
                "thoughts_tokens": row["t"],
                "cached_tokens": c_tot,
                "cache_hit_pct": round(100.0 * c_tot / p_tot, 1) if p_tot else 0.0,
                "cost_usd": round(row["cost"], 4),
                "cost_today_usd": round(day_row["cost"], 4),
                "avg_cost_per_episode": round(per_ep["avg_cost"], 5),
                "avg_translation_calls_per_episode": round(per_ep["avg_calls"], 1),
            }
        finally:
            conn.close()
    except Exception as e:
        logger.debug(f"telemetry summary failed: {e}")
        return {"window_days": days, "calls": 0, "cost_usd": 0.0, "cost_today_usd": 0.0}


def release_metrics(days: int = 30) -> Dict[str, Any]:
    """Comprehensive release-by-release, engine-by-engine efficiency, cost, quality, and agy metrics."""
    try:
        conn = _conn()
        conn.row_factory = sqlite3.Row
        try:
            _ensure_schema(conn)
            cutoff = datetime.now(timezone.utc).timestamp() - days * 86400
            cutoff_iso = datetime.fromtimestamp(cutoff, timezone.utc).isoformat()

            # 1. Per-version + engine rollups from episode_runs
            run_groups = []
            for r in conn.execute(
                """SELECT COALESCE(NULLIF(app_version, ''), 'untagged') AS app_version,
                          engine,
                          COUNT(*) AS episodes,
                          COALESCE(SUM(line_count), 0) AS lines,
                          COALESCE(SUM(tm_prefilled_lines), 0) AS tm_prefilled,
                          COALESCE(SUM(llm_calls), 0) AS calls,
                          COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                          COALESCE(SUM(cached_tokens), 0) AS cached_tokens,
                          COALESCE(SUM(output_tokens), 0) AS output_tokens,
                          COALESCE(SUM(thoughts_tokens), 0) AS thoughts_tokens,
                          COALESCE(SUM(cost_usd), 0.0) AS cost_usd,
                          COALESCE(AVG(duration_sec), 0.0) AS avg_duration_sec,
                          COALESCE(SUM(fix_rounds), 0) AS fix_rounds,
                          COALESCE(SUM(repair_attempted), 0) AS repair_attempted,
                          COALESCE(SUM(repair_fixed), 0) AS repair_fixed,
                          COALESCE(SUM(drift_terms), 0) AS drift_terms,
                          COALESCE(SUM(lines_reconciled), 0) AS lines_reconciled,
                          COALESCE(SUM(review_flagged), 0) AS review_flagged,
                          COALESCE(SUM(needs_review_final), 0) AS needs_review_final,
                          COALESCE(SUM(user_edited_lines), 0) AS user_edited_lines,
                          AVG(conformance_pass_pct) AS avg_conformance_pass_pct
                   FROM episode_runs
                   WHERE ts >= ?
                   GROUP BY COALESCE(NULLIF(app_version, ''), 'untagged'), engine
                   ORDER BY app_version DESC, engine ASC""",
                (cutoff_iso,),
            ).fetchall():
                eps = max(1, int(r["episodes"]))
                lines = max(1, int(r["lines"]))
                p_tok = int(r["prompt_tokens"])
                c_tok = int(r["cached_tokens"])
                run_groups.append({
                    "app_version": r["app_version"],
                    "engine": r["engine"],
                    "episodes": int(r["episodes"]),
                    "lines": int(r["lines"]),
                    "tm_prefill_pct": round(100.0 * r["tm_prefilled"] / lines, 1) if r["lines"] else 0.0,
                    "calls_per_episode": round(r["calls"] / eps, 2),
                    "prompt_tokens_per_line": round(p_tok / lines, 1) if r["lines"] else 0.0,
                    "uncached_prompt_per_episode": round((p_tok - c_tok) / eps, 0),
                    "cache_hit_pct": round(100.0 * c_tok / p_tok, 1) if p_tok else 0.0,
                    "cost_usd": round(float(r["cost_usd"]), 4),
                    "cost_per_episode": round(float(r["cost_usd"]) / eps, 5),
                    "avg_duration_sec": round(float(r["avg_duration_sec"]), 1),
                    "fix_rounds_per_episode": round(r["fix_rounds"] / eps, 2),
                    "repair_fix_rate_pct": round(100.0 * r["repair_fixed"] / r["repair_attempted"], 1) if r["repair_attempted"] else None,
                    "lines_reconciled": int(r["lines_reconciled"]),
                    "needs_review_pct": round(100.0 * r["needs_review_final"] / lines, 2) if r["lines"] else 0.0,
                    "user_edit_rate_pct": round(100.0 * r["user_edited_lines"] / lines, 2) if r["lines"] else 0.0,
                    "avg_conformance_pass_pct": round(float(r["avg_conformance_pass_pct"]), 1) if r["avg_conformance_pass_pct"] is not None else None,
                })

            # 2. Per-version call-level breakdown from llm_usage (works even for pre-episode_runs history)
            calls_by_version = []
            for r in conn.execute(
                """SELECT COALESCE(NULLIF(app_version, ''), 'pre-telemetry') AS app_version,
                          CASE WHEN role LIKE 'agent%' THEN 'agent_runner' ELSE 'api' END AS engine,
                          COUNT(*) AS calls,
                          COUNT(DISTINCT CASE WHEN episode IS NOT NULL AND episode != 'bootstrap' THEN project || '|' || episode END) AS episodes,
                          COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                          COALESCE(SUM(cached_tokens), 0) AS cached_tokens,
                          COALESCE(SUM(output_tokens), 0) AS output_tokens,
                          COALESCE(SUM(thoughts_tokens), 0) AS thoughts_tokens,
                          COALESCE(SUM(cost_usd), 0.0) AS cost_usd,
                          COALESCE(AVG(NULLIF(duration_ms, 0)), 0.0) AS avg_duration_ms
                   FROM llm_usage
                   WHERE ts >= ?
                   GROUP BY COALESCE(NULLIF(app_version, ''), 'pre-telemetry'),
                            CASE WHEN role LIKE 'agent%' THEN 'agent_runner' ELSE 'api' END
                   ORDER BY app_version DESC, engine ASC""",
                (cutoff_iso,),
            ).fetchall():
                eps = max(1, int(r["episodes"] or 0))
                p_tok = int(r["prompt_tokens"])
                c_tok = int(r["cached_tokens"])
                calls_by_version.append({
                    "app_version": r["app_version"],
                    "engine": r["engine"],
                    "calls": int(r["calls"]),
                    "episodes": int(r["episodes"] or 0),
                    "calls_per_episode": round(r["calls"] / eps, 2) if r["episodes"] else 0.0,
                    "prompt_tokens": p_tok,
                    "cached_tokens": c_tok,
                    "cache_hit_pct": round(100.0 * c_tok / p_tok, 1) if p_tok else 0.0,
                    "uncached_prompt_per_episode": round((p_tok - c_tok) / eps, 0) if r["episodes"] else 0,
                    "output_tokens": int(r["output_tokens"]),
                    "thoughts_tokens": int(r["thoughts_tokens"]),
                    "cost_usd": round(float(r["cost_usd"]), 4),
                    "cost_per_episode": round(float(r["cost_usd"]) / eps, 5) if r["episodes"] else 0.0,
                    "avg_duration_ms": round(float(r["avg_duration_ms"]), 0),
                })

            # 3. Antigravity (agy) granular role breakdown
            agy_by_role = []
            for r in conn.execute(
                """SELECT COALESCE(role, 'agent_runner') AS role,
                          COALESCE(model, 'unknown') AS model,
                          COUNT(*) AS calls,
                          COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                          COALESCE(SUM(output_tokens), 0) AS output_tokens,
                          COALESCE(SUM(lines_sent), 0) AS lines_sent,
                          COALESCE(SUM(lines_returned), 0) AS lines_returned,
                          COALESCE(AVG(NULLIF(duration_ms, 0)), 0.0) AS avg_duration_ms,
                          SUM(CASE WHEN COALESCE(status, 'ok') != 'ok' THEN 1 ELSE 0 END) AS failed_calls
                   FROM llm_usage
                   WHERE ts >= ? AND role LIKE 'agent%'
                   GROUP BY role, model
                   ORDER BY calls DESC""",
                (cutoff_iso,),
            ).fetchall():
                sent = int(r["lines_sent"])
                ret = int(r["lines_returned"])
                agy_by_role.append({
                    "role": r["role"],
                    "model": r["model"],
                    "calls": int(r["calls"]),
                    "failed_calls": int(r["failed_calls"]),
                    "prompt_tokens": int(r["prompt_tokens"]),
                    "output_tokens": int(r["output_tokens"]),
                    "avg_prompt_per_call": round(r["prompt_tokens"] / max(1, r["calls"]), 0),
                    "lines_sent": sent,
                    "lines_returned": ret,
                    "yield_pct": round(100.0 * ret / sent, 1) if sent else None,
                    "avg_duration_ms": round(float(r["avg_duration_ms"]), 0),
                })

            # 4. Antigravity quota events summary
            quota_pauses = [
                dict(r)
                for r in conn.execute(
                    """SELECT ts, app_version, event_type, model, group_name, quota_pct, pause_seconds, reason
                       FROM agy_quota_events
                       WHERE ts >= ?
                       ORDER BY id DESC
                       LIMIT 25""",
                    (cutoff_iso,),
                ).fetchall()
            ]
            pause_stats = conn.execute(
                """SELECT COUNT(*) AS pauses, COALESCE(SUM(pause_seconds), 0.0) AS total_pause_sec
                   FROM agy_quota_events
                   WHERE ts >= ? AND event_type = 'pause'""",
                (cutoff_iso,),
            ).fetchone()

            app_ver, sha = current_release_info()
            return {
                "window_days": days,
                "current_version": app_ver,
                "current_commit": sha,
                "episode_runs_by_version": run_groups,
                "llm_calls_by_version": calls_by_version,
                "agy_by_role": agy_by_role,
                "agy_quota": {
                    "pause_count": int(pause_stats["pauses"] or 0),
                    "total_pause_minutes": round(float(pause_stats["total_pause_sec"] or 0.0) / 60.0, 1),
                    "recent_events": quota_pauses,
                },
            }
        finally:
            conn.close()
    except Exception as e:
        logger.debug(f"telemetry release_metrics failed: {e}")
        return {"window_days": days, "error": str(e)}


def cost_today() -> float:
    """Total recorded cost for the current UTC day (for the daily budget cap)."""
    try:
        conn = _conn()
        try:
            _ensure_schema(conn)
            today = datetime.now(timezone.utc).date().isoformat()
            row = conn.execute(
                "SELECT COALESCE(SUM(cost_usd),0) FROM llm_usage WHERE ts >= ?", (today,)
            ).fetchone()
            return float(row[0] or 0.0)
        finally:
            conn.close()
    except Exception:
        return 0.0


def prune(max_age_days: int = 90) -> int:
    """Drop raw rows older than the window (called from the maintenance loop)."""
    try:
        conn = _conn()
        try:
            _ensure_schema(conn)
            cutoff = datetime.fromtimestamp(
                datetime.now(timezone.utc).timestamp() - max_age_days * 86400, timezone.utc
            ).isoformat()
            cur = conn.execute("DELETE FROM llm_usage WHERE ts < ?", (cutoff,))
            conn.execute("DELETE FROM agy_quota_events WHERE ts < ?", (cutoff,))
            conn.commit()
            return cur.rowcount
        finally:
            conn.close()
    except Exception:
        return 0
