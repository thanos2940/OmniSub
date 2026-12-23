#!/usr/bin/env python3
"""
Compare OmniSub translation quota, cost, efficiency, and quality across releases and engines
(Gemini API vs. Antigravity / Agent Runner `agy`).

Examples:
    .venv/Scripts/python.exe scripts/compare_releases.py
    .venv/Scripts/python.exe scripts/compare_releases.py --days 14
    .venv/Scripts/python.exe scripts/compare_releases.py --json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from utils import telemetry  # noqa: E402


def _fmt_pct(val) -> str:
    return "n/a" if val is None else f"{val:.1f}%"


def main() -> int:
    parser = argparse.ArgumentParser(description="Compare OmniSub release & engine telemetry.")
    parser.add_argument("--days", type=int, default=30, help="Lookback window in days (default: 30).")
    parser.add_argument("--json", action="store_true", help="Output raw JSON.")
    args = parser.parse_args()

    data = telemetry.release_metrics(days=max(1, args.days))
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
        return 0

    print(
        f"=== OmniSub Release & Engine Metrics (last {data.get('window_days')}d | "
        f"current: v{data.get('current_version')}@{data.get('current_commit') or 'local'}) ==="
    )

    runs = data.get("episode_runs_by_version") or []
    if runs:
        print("\n-- Completed Episode Runs (Quality + Efficiency + Cost) --")
        print(
            f"{'Version':12} {'Engine':13} {'Eps':>4} {'Lines':>7} {'TM%':>6} "
            f"{'Calls/Ep':>8} {'InTok/Ln':>8} {'Cache%':>7} {'$/Ep':>8} {'Sec/Ep':>7} "
            f"{'Fix/Ep':>6} {'Rev%':>6} {'Edit%':>6}"
        )
        for r in runs:
            print(
                f"{r['app_version']:12} {r['engine']:13} {r['episodes']:4d} {r['lines']:7,d} "
                f"{r['tm_prefill_pct']:5.1f}% {r['calls_per_episode']:8.2f} "
                f"{r['prompt_tokens_per_line']:8.1f} {r['cache_hit_pct']:6.1f}% "
                f"${r['cost_per_episode']:7.4f} {r['avg_duration_sec']:7.1f} "
                f"{r['fix_rounds_per_episode']:6.2f} {r['needs_review_pct']:5.2f}% "
                f"{r['user_edit_rate_pct']:5.2f}%"
            )
    else:
        print("\n-- Completed Episode Runs: none recorded yet (new episodes will populate this table) --")

    calls = data.get("llm_calls_by_version") or []
    if calls:
        print("\n-- LLM Call Rollups by Version & Engine --")
        print(
            f"{'Version':14} {'Engine':13} {'Calls':>6} {'Eps':>4} {'Calls/Ep':>8} "
            f"{'Uncach/Ep':>10} {'Cache%':>7} {'Cost$':>8} {'$/Ep':>8} {'AvgMs':>7}"
        )
        for r in calls:
            print(
                f"{r['app_version']:14} {r['engine']:13} {r['calls']:6d} {r['episodes']:4d} "
                f"{r['calls_per_episode']:8.2f} {r['uncached_prompt_per_episode']:10,.0f} "
                f"{r['cache_hit_pct']:6.1f}% ${r['cost_usd']:7.4f} ${r['cost_per_episode']:7.4f} "
                f"{r['avg_duration_ms']:7.0f}"
            )

    agy_roles = data.get("agy_by_role") or []
    if agy_roles:
        print("\n-- Antigravity (agy) Breakdown by Role --")
        print(
            f"{'Role':18} {'Model':34} {'Calls':>5} {'Fail':>4} {'AvgIn':>8} "
            f"{'Sent':>6} {'Ret':>6} {'Yield':>7} {'AvgMs':>7}"
        )
        for r in agy_roles:
            print(
                f"{r['role']:18} {r['model'][:34]:34} {r['calls']:5d} {r['failed_calls']:4d} "
                f"{r['avg_prompt_per_call']:8,.0f} {r['lines_sent']:6d} {r['lines_returned']:6d} "
                f"{_fmt_pct(r['yield_pct']):>7} {r['avg_duration_ms']:7.0f}"
            )

    aq = data.get("agy_quota") or {}
    print(
        f"\n-- Antigravity Quota Events: {aq.get('pause_count', 0)} pause(s), "
        f"{aq.get('total_pause_minutes', 0.0)} min paused --"
    )
    for ev in (aq.get("recent_events") or [])[:8]:
        pct = f"{ev['quota_pct']}%" if ev.get("quota_pct") is not None else "-"
        print(
            f"  {str(ev['ts'])[:19]} [{ev['event_type']:7}] {ev.get('model') or ev.get('group_name') or '-':26} "
            f"quota={pct:6} pause={ev.get('pause_seconds', 0):.0f}s {ev.get('reason') or ''}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
