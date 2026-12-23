"""Tests for upgraded LLM, Agent Runner (agy), episode_runs, and user-edit telemetry."""

from datetime import datetime, timezone
import pytest

from utils import telemetry


@pytest.fixture
def isolated_telemetry_db(tmp_path, monkeypatch):
    db_path = tmp_path / "telemetry_test.db"
    monkeypatch.setattr(telemetry, "DB_FILE", db_path)
    monkeypatch.setattr(telemetry, "_schema_ready_for_db", None)
    monkeypatch.setattr(telemetry, "_release_info_cache", ("1.8.0", "abc1234"))
    with telemetry._last_quota_lock:
        telemetry._last_quota_probe.clear()
    yield db_path
    with telemetry._last_quota_lock:
        telemetry._last_quota_probe.clear()


def test_record_usage_and_episode_run_aggregation(isolated_telemetry_db):
    started_iso = datetime.now(timezone.utc).isoformat()
    tok = telemetry.usage_ctx.set({"project": "TestShow", "episode": "S01E01", "lane": "live"})
    try:
        telemetry.record_usage(
            "gemini-flash-latest",
            "translation",
            {"prompt_tokens": 8000, "cached_tokens": 3500, "output_tokens": 2000, "thoughts_tokens": 0},
            duration_ms=4200,
            lines_sent=250,
            lines_returned=250,
            status="ok",
        )
        telemetry.record_usage(
            "gemini-flash-lite-latest",
            "review",
            {"prompt_tokens": 1500, "cached_tokens": 0, "output_tokens": 200, "thoughts_tokens": 0},
            duration_ms=1100,
            lines_sent=15,
            lines_returned=15,
            status="ok",
        )
    finally:
        telemetry.usage_ctx.reset(tok)

    telemetry.record_episode_run(
        project="TestShow",
        episode="S01E01",
        engine="api",
        model="gemini-flash-latest",
        line_count=250,
        translated_lines=250,
        tm_prefilled_lines=25,
        duration_sec=12.4,
        started_iso=started_iso,
        repair_attempted=2,
        repair_fixed=2,
        review_flagged=3,
        needs_review_final=3,
    )

    # Simulate user manually editing 2 lines later in EditorView
    telemetry.record_user_edit("TestShow", "S01E01", delta=2)

    metrics = telemetry.release_metrics(days=7)
    assert metrics["current_version"] == "1.8.0"
    assert metrics["current_commit"] == "abc1234"
    assert len(metrics["episode_runs_by_version"]) == 1

    run = metrics["episode_runs_by_version"][0]
    assert run["app_version"] == "1.8.0"
    assert run["engine"] == "api"
    assert run["episodes"] == 1
    assert run["lines"] == 250
    assert run["tm_prefill_pct"] == 10.0
    assert run["calls_per_episode"] == 2.0
    assert run["cache_hit_pct"] == pytest.approx(36.8, abs=0.1)
    assert run["repair_fix_rate_pct"] == 100.0
    assert run["needs_review_pct"] == 1.2
    assert run["user_edit_rate_pct"] == 0.8


def test_agy_granular_roles_and_quota_events(isolated_telemetry_db):
    tok = telemetry.usage_ctx.set({"project": "AnimeShow", "episode": "S01E02"})
    try:
        telemetry.record_usage(
            "antigravity:gemini-4-hydrogen-low",
            "agent_translate",
            {"prompt_tokens": 25000, "output_tokens": 6000},
            lane="runner-1",
            cost_usd=0.0,
            duration_ms=26000,
            lines_sent=300,
            lines_returned=298,
            status="ok",
        )
        telemetry.record_usage(
            "antigravity:gemini-4-hydrogen-low",
            "agent_fix_round",
            {"prompt_tokens": 21000, "output_tokens": 400},
            lane="runner-1",
            cost_usd=0.0,
            duration_ms=7000,
            lines_sent=2,
            lines_returned=2,
            status="ok",
        )
    finally:
        telemetry.usage_ctx.reset(tok)

    # Consecutive identical probes deduplicate; changed probe and pause are both recorded
    telemetry.record_agy_quota_event("probe", group_name="Gemini Models", quota_pct=82.0)
    telemetry.record_agy_quota_event("probe", group_name="Gemini Models", quota_pct=82.0)
    telemetry.record_agy_quota_event("probe", group_name="Gemini Models", quota_pct=79.5)
    telemetry.record_agy_quota_event(
        "pause",
        model="gemini-4-hydrogen-low",
        pause_seconds=1800.0,
        reason="quota used up",
    )

    metrics = telemetry.release_metrics(days=7)
    by_role = {r["role"]: r for r in metrics["agy_by_role"]}
    assert set(by_role) == {"agent_translate", "agent_fix_round"}
    assert by_role["agent_translate"]["yield_pct"] == pytest.approx(99.3, abs=0.1)
    assert by_role["agent_fix_round"]["avg_prompt_per_call"] == 21000
    assert by_role["agent_fix_round"]["lines_sent"] == 2

    aq = metrics["agy_quota"]
    assert aq["pause_count"] == 1
    assert aq["total_pause_minutes"] == 30.0
    # 2 distinct probes + 1 pause = 3 events
    assert len(aq["recent_events"]) == 3


@pytest.mark.asyncio
async def test_system_metrics_endpoint(isolated_telemetry_db):
    from routers.system import get_release_metrics
    res = await get_release_metrics(days=14)
    assert res["window_days"] == 14
    assert "episode_runs_by_version" in res
    assert "llm_calls_by_version" in res
    assert "agy_by_role" in res
    assert "agy_quota" in res
