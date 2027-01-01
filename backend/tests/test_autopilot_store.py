"""Autopilot item store (services/autopilot/store.py) and settings (config.py)."""

from datetime import datetime, timedelta, timezone

import pytest

from services.autopilot.config import AutopilotSettings
from services.autopilot.store import ACTIVE_STATES, TERMINAL_STATES, AutopilotStore, iso_utc, parse_iso

T0 = datetime(2026, 10, 14, 12, 0, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self, now=T0):
        self.t = now

    def __call__(self):
        return self.t

    def advance(self, **kw):
        self.t += timedelta(**kw)


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def store(tmp_path, clock):
    return AutopilotStore(tmp_path / "autopilot.db", clock=clock)


def detect(store, file_id=1, item_id=10, **kw):
    args = dict(source="sonarr", kind="episode", arr_item_id=item_id, arr_parent_id=5, arr_file_id=file_id,
                media_path=f"/tv/Show/S01E01.{file_id}.mkv", project_name="Show", episode_name="S01E01",
                title="Show", season=1, episode=1, detected_at=T0, grace_seconds=300)
    args.update(kw)
    return store.upsert_detection(**args)


def test_default_path_follows_data_dir_at_construction(isolate_test_data_dir):
    s = AutopilotStore()
    assert s.db_path == isolate_test_data_dir / "autopilot.db"
    assert s.db_path.exists()


def test_new_item_waits_for_the_grace_period(store, clock):
    item, created = detect(store)
    assert created and item["state"] == "waiting"
    assert item["due_at"] == iso_utc(T0 + timedelta(seconds=300))
    assert item["outputs"] == [] and item["events"][0]["message"] == "detected"
    assert store.due_items(clock()) == []
    clock.advance(seconds=299)
    assert store.due_items(clock()) == []
    clock.advance(seconds=1)
    assert [i["id"] for i in store.due_items(clock())] == [item["id"]]


def test_detected_before_a_long_outage_is_due_at_once(store, clock):
    clock.advance(hours=3)
    item, _ = detect(store, detected_at=T0)
    assert [i["id"] for i in store.due_items(clock())] == [item["id"]]


def test_same_file_is_deduplicated(store):
    first, created = detect(store)
    again, created2 = detect(store)
    assert created and not created2 and again["id"] == first["id"]
    assert store.counts()["waiting"] == 1


def test_unknown_file_id_is_deduplicated_by_path(store):
    first, _ = detect(store, file_id=None)
    again, created = detect(store, file_id=None)
    assert not created and again["id"] == first["id"]
    other, created = detect(store, file_id=None, media_path="/tv/Show/other.mkv")
    assert created and other["id"] != first["id"]


def test_unique_per_source(store):
    sonarr, _ = detect(store, file_id=7, item_id=1)
    radarr, created = detect(store, source="radarr", kind="movie", file_id=7, item_id=1, arr_parent_id=None)
    assert created and radarr["id"] != sonarr["id"]


def test_upgrade_supersedes_the_older_item(store, clock):
    old, _ = detect(store, file_id=1)
    store.transition(old["id"], "done", outputs=["/tv/a.el.srt"])
    clock.advance(minutes=1)
    new, created = detect(store, file_id=2)
    assert created and new["state"] == "waiting"
    old = store.get(old["id"])
    assert old["state"] == "superseded" and old["reason"] == "newer_file"
    assert old["events"][-1]["state"] == "superseded"
    assert [i["id"] for i in store.find_for_media("sonarr", 10)] == [new["id"], old["id"]]
    # other episodes are untouched
    other, _ = detect(store, file_id=3, item_id=11)
    assert store.get(other["id"])["state"] == "waiting"


def test_due_items_order_and_limit(store, clock):
    a, _ = detect(store, file_id=1, item_id=1, detected_at=T0 + timedelta(minutes=2))
    b, _ = detect(store, file_id=2, item_id=2, detected_at=T0)
    c, _ = detect(store, file_id=3, item_id=3, detected_at=T0 + timedelta(minutes=1))
    clock.advance(hours=1)
    assert [i["id"] for i in store.due_items(clock())] == [b["id"], c["id"], a["id"]]
    assert [i["id"] for i in store.due_items(clock(), limit=2)] == [b["id"], c["id"]]


def test_failed_item_with_a_retry_time_is_due(store, clock):
    item, _ = detect(store)
    store.transition(item["id"], "failed", reason="media_missing", next_attempt_at=T0 + timedelta(minutes=10))
    assert store.due_items(T0 + timedelta(minutes=9)) == []
    assert [i["id"] for i in store.due_items(T0 + timedelta(minutes=10))] == [item["id"]]
    parked = store.transition(item["id"], "failed", next_attempt_at=None)
    assert store.due_items(T0 + timedelta(days=1)) == [] and parked["state"] == "failed"


def test_transition_records_events_and_fields(store, clock):
    item, _ = detect(store)
    clock.advance(seconds=5)
    out = store.transition(item["id"], "translating", message="queued", source_kind="embedded_ass",
                           routed_at=clock(), outputs=["a", "b"])
    assert out["state"] == "translating" and out["source_kind"] == "embedded_ass"
    assert out["routed_at"] == iso_utc(clock()) and out["outputs"] == ["a", "b"]
    assert out["events"][-1] == {"t": iso_utc(clock()), "state": "translating", "message": "queued"}
    assert out["updated_at"] == iso_utc(clock())
    assert [i["id"] for i in store.active_items()] == [item["id"]]


def test_reason_is_replaced_on_a_state_change_but_kept_on_a_noop_update(store):
    item, _ = detect(store)
    done = store.transition(item["id"], "skipped", reason="skip_tag", detail="x")
    assert (done["reason"], done["detail"]) == ("skip_tag", "x")
    same = store.transition(item["id"], "skipped", message="media renamed", media_path="/new.mkv")
    assert (same["reason"], same["detail"], same["media_path"]) == ("skip_tag", "x", "/new.mkv")
    moved = store.transition(item["id"], "waiting")
    assert (moved["reason"], moved["detail"]) == (None, None)


def test_transition_rejects_bad_input(store):
    item, _ = detect(store)
    with pytest.raises(ValueError):
        store.transition(item["id"], "nonsense")
    with pytest.raises(ValueError):
        store.transition(item["id"], "done", bogus=1)
    with pytest.raises(KeyError):
        store.transition("missing", "done")


def test_events_are_capped_at_fifty(store):
    item, _ = detect(store)
    for n in range(80):
        store.transition(item["id"], "waiting", message=f"m{n}")
    events = store.get(item["id"])["events"]
    assert len(events) == 50 and events[-1]["message"] == "m79" and events[0]["message"] == "m30"


def test_schedule_retry_backs_off_then_fails(store, clock):
    item, _ = detect(store)
    first = store.schedule_retry(item["id"], "boom", 300, 4)
    assert first["state"] == "waiting" and first["attempts"] == 1 and first["detail"] == "boom"
    assert first["due_at"] == iso_utc(clock() + timedelta(seconds=300))
    assert store.due_items(clock()) == []
    clock.advance(seconds=300)
    assert [i["id"] for i in store.due_items(clock())] == [item["id"]]
    store.schedule_retry(item["id"], "boom", 1800, 4)
    store.schedule_retry(item["id"], "boom", 7200, 4)
    last = store.schedule_retry(item["id"], "final", 7200, 4)
    assert last["state"] == "failed" and last["attempts"] == 4 and last["detail"] == "final"
    assert last["next_attempt_at"] is None and last["reason"] == "max_attempts"
    clock.advance(days=1)
    assert store.due_items(clock()) == []


def test_recover_returns_checking_items_to_waiting_due_now(store, clock):
    a, _ = detect(store, file_id=1, item_id=1)
    b, _ = detect(store, file_id=2, item_id=2)
    c, _ = detect(store, file_id=3, item_id=3)
    store.transition(a["id"], "checking")
    store.transition(b["id"], "translating")
    assert store.recover() == 1
    assert store.get(a["id"])["state"] == "waiting"
    assert a["id"] in [i["id"] for i in store.due_items(clock())]
    assert store.get(b["id"])["state"] == "translating"  # re-tracked from the queue, not reset
    assert store.get(c["id"])["state"] == "waiting"


def test_state_survives_a_restart(tmp_path, clock):
    db = tmp_path / "x.db"
    first = AutopilotStore(db, clock=clock)
    item, _ = detect(first)
    first.transition(item["id"], "extracting", routed_at=clock())
    first.set_cursor("sonarr", {"date": "2026-10-14T12:00:00Z", "ids": [1]})
    first.close()
    second = AutopilotStore(db, clock=clock)
    assert second.get(item["id"])["state"] == "extracting"
    assert second.get_cursor("sonarr") == {"date": "2026-10-14T12:00:00Z", "ids": [1]}


def test_list_filters_counts_and_search(store):
    a, _ = detect(store, file_id=1, item_id=1, project_name="Alpha Show", title="Alpha")
    b, _ = detect(store, file_id=2, item_id=2, project_name="Beta Show", title="Beta")
    store.transition(b["id"], "done")
    items, total = store.list()
    assert total == 2 and len(items) == 2
    items, total = store.list(state="done")
    assert total == 1 and items[0]["id"] == b["id"]
    items, total = store.list(state="done,waiting")
    assert total == 2
    items, total = store.list(q="alpha")
    assert total == 1 and items[0]["id"] == a["id"]
    items, total = store.list(limit=1, offset=1)
    assert total == 2 and len(items) == 1
    counts = store.counts()
    assert counts["done"] == 1 and counts["waiting"] == 1 and counts["failed"] == 0


def test_cursors_roundtrip_and_overwrite(store):
    assert store.get_cursor("sonarr") is None
    store.set_cursor("sonarr", {"date": "a", "ids": [1]})
    store.set_cursor("sonarr", {"date": "b", "ids": [2]})
    assert store.get_cursor("sonarr") == {"date": "b", "ids": [2]}
    assert store.get_cursor("radarr") is None


def test_prune_only_removes_old_terminal_items(store, clock):
    old_done, _ = detect(store, file_id=1, item_id=1)
    old_wait, _ = detect(store, file_id=2, item_id=2)
    store.transition(old_done["id"], "done")
    clock.advance(days=100)
    fresh_done, _ = detect(store, file_id=3, item_id=3, detected_at=clock())
    store.transition(fresh_done["id"], "done")
    assert store.prune(older_than_days=90) == 1
    assert store.get(old_done["id"]) is None
    assert store.get(old_wait["id"]) is not None  # active items are never pruned
    assert store.get(fresh_done["id"]) is not None


def test_time_helpers():
    assert iso_utc(T0) == "2026-10-14T12:00:00Z"
    assert parse_iso("2026-10-14T12:00:00.1234567Z") == T0 + timedelta(microseconds=123456)
    assert parse_iso("2026-10-14T14:00:00+02:00") == T0
    assert parse_iso("garbage") is None and parse_iso(None) is None


# --- settings ---------------------------------------------------------------

def test_settings_defaults_match_the_plan():
    s = AutopilotSettings.from_config({})
    assert (s.enabled, s.grace_minutes, s.poll_seconds, s.reconcile_hours) == (False, 5, 60, 6)
    assert s.backlog_mode == "off" and s.backlog_daily_limit == 20 and s.digest_hour == 9
    assert s.skip_tags == ["omnisub-skip", "no-greek", "ombisub-skip"] and s.plex_url == "http://localhost:32400"
    assert s.count_embedded_greek and s.skip_original_greek and s.monitored_only
    assert s.protect_foreign_subs and s.repair_foreign_encoding and not s.notify_success
    assert s.grace_seconds == 300


def test_settings_coercion_and_bounds():
    s = AutopilotSettings.from_config({
        "autopilot_enabled": "true", "autopilot_grace_minutes": -3, "autopilot_poll_seconds": "5",
        "autopilot_reconcile_hours": 0.1, "autopilot_backlog_mode": "NEWEST", "autopilot_backlog_daily_limit": "7",
        "autopilot_skip_tags": " A , b,,", "autopilot_digest_hour": 99, "autopilot_enabled_at": "2026-01-01T00:00:00Z",
        "plex_url": "  ", "autopilot_monitored_only": "no",
    })
    assert s.enabled is True and s.grace_minutes == 0 and s.poll_seconds == 15 and s.reconcile_hours == 1
    assert s.backlog_mode == "newest" and s.backlog_daily_limit == 7 and s.skip_tags == ["a", "b"]
    assert s.digest_hour == 23 and s.enabled_at == "2026-01-01T00:00:00Z"
    assert s.plex_url == "http://localhost:32400" and s.monitored_only is False


def test_settings_invalid_values_fall_back():
    s = AutopilotSettings.from_config({"autopilot_backlog_mode": "sideways", "autopilot_poll_seconds": "abc",
                                        "autopilot_grace_minutes": None, "autopilot_digest_hour": -1})
    assert s.backlog_mode == "off" and s.poll_seconds == 60 and s.grace_minutes == 5 and s.digest_hour == -1


def test_settings_hide_the_plex_token():
    s = AutopilotSettings.from_config({"plex_token": "secret"})
    assert s.to_dict()["plex_token"] == "***" and s.to_dict(hide_secrets=False)["plex_token"] == "secret"


# --- indexes & direct file lookup ------------------------------------------

def test_items_source_item_index_is_created_and_used_by_query_plans(tmp_path, clock):
    db = tmp_path / "idx.db"
    s = AutopilotStore(db, clock=clock)
    detect(s, file_id=10, item_id=100)
    s.close()

    # Reopening an existing database is idempotent and keeps the composite index.
    s = AutopilotStore(db, clock=clock)
    try:
        indexes = {
            row["name"]
            for row in s._conn.execute("SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'items'")
        }
        assert "items_source_item" in indexes

        find_plan = [
            row["detail"]
            for row in s._conn.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM items WHERE source = ? AND arr_item_id = ? "
                "ORDER BY detected_at DESC, rowid DESC",
                ("sonarr", 100),
            )
        ]
        assert any("USING INDEX items_source_item" in d for d in find_plan), find_plan
        assert not any("SCAN items" in d for d in find_plan), find_plan

        upsert_plan = [
            row["detail"]
            for row in s._conn.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM items WHERE source = ? AND arr_item_id = ? "
                "AND state NOT IN ('superseded', 'gone')",
                ("sonarr", 100),
            )
        ]
        assert any("USING INDEX items_source_item" in d for d in upsert_plan), upsert_plan
        assert not any("SCAN items" in d for d in upsert_plan), upsert_plan

        by_file_plan = [
            row["detail"]
            for row in s._conn.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM items WHERE source = ? AND arr_file_id = ?",
                ("sonarr", 10),
            )
        ]
        assert any("USING INDEX" in d for d in by_file_plan), by_file_plan
        assert not any("SCAN items" in d for d in by_file_plan), by_file_plan
    finally:
        s.close()


def _capture_query_plans(store, fn):
    sqls = []
    store._conn.set_trace_callback(sqls.append)
    try:
        fn()
    finally:
        store._conn.set_trace_callback(None)
    plans = []
    for sql in sqls:
        if sql.strip().upper().startswith("PRAGMA"):
            continue
        detail = [row["detail"] for row in store._conn.execute(f"EXPLAIN QUERY PLAN {sql}")]
        plans.append((sql, detail))
    return plans


def test_composite_indexes_created_and_idempotent_on_reopen(tmp_path, clock):
    db = tmp_path / "composite_idx.db"
    s = AutopilotStore(db, clock=clock)
    detect(s, file_id=10, item_id=100)
    s.close()

    # Reopening an existing database is idempotent and keeps all composite indexes without running ANALYZE.
    s = AutopilotStore(db, clock=clock)
    try:
        indexes = {
            row["name"]
            for row in s._conn.execute("SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'items'")
        }
        assert {
            "items_updated_detected",
            "items_state_updated_detected",
            "items_state_next_attempt",
        }.issubset(indexes)
        stat1 = s._conn.execute("SELECT name FROM sqlite_master WHERE name = 'sqlite_stat1'").fetchone()
        assert stat1 is None
    finally:
        s.close()


def test_query_plans_use_composite_indexes_and_guards(tmp_path, clock):
    db = tmp_path / "plans.db"
    s = AutopilotStore(db, clock=clock)
    try:
        for i in range(50):
            clock.advance(seconds=10)
            item, _ = detect(s, file_id=i + 1, item_id=i + 1, detected_at=clock())
            if i < 48:
                s.transition(item["id"], TERMINAL_STATES[i % len(TERMINAL_STATES)])
            elif i == 48:
                s.transition(item["id"], "extracting")

        # 1. list() unfiltered: walks items_updated_detected without a temporary B-tree sort.
        plans = _capture_query_plans(s, lambda: s.list(limit=20, offset=0))
        assert len(plans) == 2
        rows_plan = plans[1][1]
        assert any("USING INDEX items_updated_detected" in d for d in rows_plan), rows_plan
        assert not any("USE TEMP B-TREE" in d for d in rows_plan), rows_plan

        # 2. list() single-state: uses covering index for COUNT(*) and items_state_updated_detected for rows.
        plans = _capture_query_plans(s, lambda: s.list(state="done", limit=20, offset=0))
        assert len(plans) == 2
        count_plan, rows_plan = plans[0][1], plans[1][1]
        assert any("USING COVERING INDEX" in d for d in count_plan), count_plan
        assert any("USING INDEX items_state_updated_detected" in d for d in rows_plan), rows_plan
        assert not any("USE TEMP B-TREE" in d for d in rows_plan), rows_plan

        # 3. list() ACTIVE_STATES: seeks by state index instead of scanning items_updated_detected.
        plans = _capture_query_plans(s, lambda: s.list(state=",".join(ACTIVE_STATES), limit=20, offset=0))
        assert len(plans) == 2
        rows_plan = plans[1][1]
        assert any("SEARCH items USING INDEX" in d and "state=?" in d for d in rows_plan), rows_plan
        assert not any("items_updated_detected" in d for d in rows_plan), rows_plan

        # 4. list() TERMINAL_STATES: covering index for COUNT(*), +state walks items_updated_detected without sort.
        plans = _capture_query_plans(s, lambda: s.list(state=",".join(TERMINAL_STATES), limit=20, offset=0))
        assert len(plans) == 2
        count_plan, rows_plan = plans[0][1], plans[1][1]
        assert any("USING COVERING INDEX" in d for d in count_plan), count_plan
        assert any("USING INDEX items_updated_detected" in d for d in rows_plan), rows_plan
        assert not any("USE TEMP B-TREE" in d for d in rows_plan), rows_plan

        # 5. due_items(): multi-index OR using items_state_due and items_state_next_attempt.
        plans = _capture_query_plans(s, lambda: s.due_items(clock() + timedelta(hours=1)))
        assert len(plans) == 1
        due_plan = plans[0][1]
        assert any("USING INDEX items_state_due" in d for d in due_plan), due_plan
        assert any("USING INDEX items_state_next_attempt" in d for d in due_plan), due_plan
        assert not any("SCAN items" in d for d in due_plan), due_plan

        # 6. active_items() without ANALYZE: seeks by state index.
        plans = _capture_query_plans(s, s.active_items)
        assert len(plans) == 1
        active_plan = plans[0][1]
        assert any("SEARCH items USING INDEX" in d and "state=?" in d for d in active_plan), active_plan
        assert not any("items_updated_detected" in d for d in active_plan), active_plan

        # 7. prune(): seeks items_state_updated_detected without a table scan.
        plans = _capture_query_plans(s, lambda: s.prune(older_than_days=90))
        assert len(plans) == 1
        prune_plan = plans[0][1]
        assert any("SEARCH items USING INDEX items_state_updated_detected" in d for d in prune_plan), prune_plan
        assert not any("SCAN items" in d for d in prune_plan), prune_plan

        # 8. active_items() after ANALYZE: +updated_at guard keeps state-index seek on terminal-heavy tables.
        s._conn.execute("ANALYZE")
        plans = _capture_query_plans(s, s.active_items)
        assert len(plans) == 1
        active_analyzed_plan = plans[0][1]
        assert any(
            "SEARCH items USING INDEX" in d and "state=?" in d for d in active_analyzed_plan
        ), active_analyzed_plan
        assert not any("items_updated_detected" in d for d in active_analyzed_plan), active_analyzed_plan
    finally:
        s.close()


def test_list_terminal_states_and_active_items_preserve_ordering_and_pagination(store, clock):
    done_old, _ = detect(store, file_id=1, item_id=1, detected_at=clock())
    store.transition(done_old["id"], "done")
    clock.advance(minutes=1)
    active_first, _ = detect(store, file_id=2, item_id=2, detected_at=clock())
    store.transition(active_first["id"], "translating")
    clock.advance(minutes=1)
    failed_mid, _ = detect(store, file_id=3, item_id=3, detected_at=clock())
    store.transition(failed_mid["id"], "failed")
    clock.advance(minutes=1)
    active_second, _ = detect(store, file_id=4, item_id=4, detected_at=clock())
    store.transition(active_second["id"], "extracting")
    clock.advance(minutes=1)
    skipped_new, _ = detect(store, file_id=5, item_id=5, detected_at=clock())
    store.transition(skipped_new["id"], "skipped")

    items, total = store.list(state=",".join(TERMINAL_STATES), limit=2, offset=0)
    assert total == 3
    assert [i["id"] for i in items] == [skipped_new["id"], failed_mid["id"]]

    page2, total2 = store.list(state=",".join(reversed(TERMINAL_STATES)), limit=2, offset=2)
    assert total2 == 3
    assert [i["id"] for i in page2] == [done_old["id"]]

    # active_items() preserves ascending updated_at ordering with the +updated_at guard.
    assert [i["id"] for i in store.active_items()] == [active_first["id"], active_second["id"]]


def test_find_by_file_returns_matching_item_or_none(store):
    item, _ = detect(store, source="sonarr", file_id=42, item_id=100)
    assert store.find_by_file("sonarr", 42)["id"] == item["id"]
    assert store.find_by_file("radarr", 42) is None
    assert store.find_by_file("sonarr", 999) is None
    assert store.find_by_file("sonarr", None) is None


def test_list_lookup_keys_projects_lightweight_columns_and_orders_newest_first(store, clock):
    older_no_file, _ = detect(
        store, source="radarr", kind="movie", file_id=None, item_id=50, arr_parent_id=None,
        media_path="/movies/Old.mkv", detected_at=T0,
    )
    store.transition(older_no_file["id"], "done", outputs=["/movies/Old.el.srt"])

    clock.advance(minutes=5)
    newer_no_file, _ = detect(
        store, source="radarr", kind="movie", file_id=None, item_id=50, arr_parent_id=None,
        media_path="/movies/New.mkv", detected_at=clock(),
    )

    clock.advance(minutes=5)
    ep, _ = detect(store, source="sonarr", file_id=201, item_id=101, detected_at=clock())
    store.transition(ep["id"], "no_source", reason="no_subtitles")

    rows = store.list_lookup_keys()
    assert [r["id"] for r in rows] == [ep["id"], newer_no_file["id"], older_no_file["id"]]
    for row in rows:
        assert set(row.keys()) == {"id", "source", "arr_item_id", "arr_file_id", "state"}
    assert rows[0] == {
        "id": ep["id"],
        "source": "sonarr",
        "arr_item_id": 101,
        "arr_file_id": 201,
        "state": "no_source",
    }
    assert rows[1]["arr_file_id"] is None and rows[1]["state"] == "waiting"
    assert rows[2]["arr_file_id"] is None and rows[2]["state"] == "superseded"


def test_find_by_files_and_media_paths_batch_and_chunking(store):
    from services.autopilot.store import _SQLITE_IN_CHUNK_SIZE

    total = _SQLITE_IN_CHUNK_SIZE + 25
    file_ids = []
    media_paths = []
    for i in range(1, total + 1):
        path = f"/tv/Show/Season 1/S01E{i:03d}.mkv"
        detect(store, source="sonarr", file_id=i, item_id=1000 + i, arr_parent_id=7, media_path=path)
        file_ids.append(i)
        media_paths.append(path)
    # Different source with overlapping file_id and media_path must not leak
    detect(store, source="radarr", kind="movie", file_id=1, item_id=9999, arr_parent_id=None, media_path=media_paths[0])

    assert store.find_by_files("sonarr", []) == []
    assert store.find_by_files("sonarr", [None]) == []
    assert store.find_by_media_paths("sonarr", []) == []
    assert store.find_by_media_paths("sonarr", [None, ""]) == []

    by_files = store.find_by_files("sonarr", [None, *file_ids, file_ids[0], 999999])
    assert len(by_files) == total
    assert {item["arr_file_id"] for item in by_files} == set(file_ids)
    assert all(item["source"] == "sonarr" for item in by_files)

    by_paths = store.find_by_media_paths("sonarr", [None, "", *media_paths, media_paths[0], "/tv/missing.mkv"])
    assert len(by_paths) == total
    assert {item["media_path"] for item in by_paths} == set(media_paths)
    assert all(item["source"] == "sonarr" for item in by_paths)


def test_batch_lookup_query_plans_use_indexes_without_table_scans(tmp_path, clock):
    s = AutopilotStore(tmp_path / "batch_plan.db", clock=clock)
    try:
        for i in range(1, 51):
            detect(
                s, source="sonarr", file_id=i, item_id=100 + i, arr_parent_id=7,
                media_path=f"/tv/Show/Season 1/S01E{i:02d}.mkv",
            )

        indexes = {
            r[0] for r in s._conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'items'"
            ).fetchall()
        }
        assert "items_source_parent" in indexes
        assert "items_source_media_path" in indexes

        file_plans = _capture_query_plans(s, lambda: s.find_by_files("sonarr", [1, 2, 3]))
        assert len(file_plans) == 1
        assert any("SEARCH items USING INDEX" in d for d in file_plans[0][1]), file_plans[0][1]
        assert not any("SCAN items" in d for d in file_plans[0][1]), file_plans[0][1]

        path_plans = _capture_query_plans(
            s,
            lambda: s.find_by_media_paths(
                "sonarr",
                ["/tv/Show/Season 1/S01E01.mkv", "/tv/Show/Season 1/S01E02.mkv"],
            ),
        )
        assert len(path_plans) == 1
        assert any(
            "SEARCH items USING INDEX items_source_media_path" in d for d in path_plans[0][1]
        ), path_plans[0][1]
        assert not any("SCAN items" in d for d in path_plans[0][1]), path_plans[0][1]
    finally:
        s.close()


# --- pushdown queries: next_due, digest_summary, list_prioritized -----------


def test_pushdown_query_plans_use_indexes_and_avoid_table_scans(tmp_path, clock):
    s = AutopilotStore(tmp_path / "pushdown_plans.db", clock=clock)
    try:
        for i in range(60):
            clock.advance(seconds=10)
            item, _ = detect(s, file_id=i + 1, item_id=i + 1, detected_at=clock())
            if i < 40:
                s.transition(item["id"], TERMINAL_STATES[i % len(TERMINAL_STATES)])
            elif i < 50:
                s.transition(item["id"], "extracting")
            # Remaining 10 stay in 'waiting'

        def _assert_plans():
            # 1. next_due(): uses items_state_due without temp B-tree or table scan.
            plans = _capture_query_plans(s, lambda: s.next_due(limit=5))
            assert len(plans) == 1
            nd_plan = plans[0][1]
            assert any("USING INDEX items_state_due" in d for d in nd_plan), nd_plan
            assert not any("USE TEMP B-TREE" in d for d in nd_plan), nd_plan
            assert not any("SCAN items" in d for d in nd_plan), nd_plan

            # 2. digest_summary(): covering index for counts; items_state_updated_detected for attention rows.
            cutoff = clock() - timedelta(hours=24)
            plans = _capture_query_plans(s, lambda: s.digest_summary(cutoff))
            assert len(plans) == 3
            counts_plan, failed_plan, no_source_plan = plans[0][1], plans[1][1], plans[2][1]
            assert any("USING COVERING INDEX items_state_updated_detected" in d for d in counts_plan), counts_plan
            assert not any("USE TEMP B-TREE" in d for d in counts_plan), counts_plan
            assert any("USING INDEX items_state_updated_detected" in d for d in failed_plan), failed_plan
            assert not any("USE TEMP B-TREE" in d for d in failed_plan), failed_plan
            assert any("USING INDEX items_state_updated_detected" in d for d in no_source_plan), no_source_plan
            assert not any("USE TEMP B-TREE" in d for d in no_source_plan), no_source_plan

            # 3. list_prioritized() active fills limit: skips terminal fetch completely.
            plans = _capture_query_plans(s, lambda: s.list_prioritized(limit=5, offset=0))
            assert len(plans) == 3  # active count, terminal count, active rows (no terminal rows query)
            assert any("USING COVERING INDEX" in d for d in plans[0][1]), plans[0][1]
            assert any("USING COVERING INDEX" in d for d in plans[1][1]), plans[1][1]
            assert any("SEARCH items USING INDEX" in d and "state=?" in d for d in plans[2][1]), plans[2][1]

            # 4. list_prioritized() straddling boundary: active seeks state index, terminal walks items_updated_detected.
            plans = _capture_query_plans(s, lambda: s.list_prioritized(limit=30, offset=0))
            assert len(plans) == 4
            assert any("SEARCH items USING INDEX" in d and "state=?" in d for d in plans[2][1]), plans[2][1]
            term_plan = plans[3][1]
            assert any("USING INDEX items_updated_detected" in d for d in term_plan), term_plan
            assert not any("USE TEMP B-TREE" in d for d in term_plan), term_plan

            # 5. list_prioritized() terminal-only offset: skips active rows query completely.
            plans = _capture_query_plans(s, lambda: s.list_prioritized(limit=10, offset=25))
            assert len(plans) == 3  # active count, terminal count, terminal rows
            term_plan = plans[2][1]
            assert any("USING INDEX items_updated_detected" in d for d in term_plan), term_plan
            assert not any("USE TEMP B-TREE" in d for d in term_plan), term_plan

        _assert_plans()
        s._conn.execute("ANALYZE")
        _assert_plans()
    finally:
        s.close()


def test_next_due_handles_more_than_1000_waiting_rows_without_truncation(store, clock):
    # Insert 1,050 waiting rows where the oldest-updated rows have the earliest due_at.
    rows = []
    for i in range(1050):
        # Higher i = more recently updated, later due_at.
        t_upd = iso_utc(T0 + timedelta(seconds=i))
        t_due = iso_utc(T0 + timedelta(hours=1, seconds=i * 10))
        rows.append((
            f"wait-{i:04d}", "sonarr", "episode", i, 1, i, f"/tv/Show/S01E{i:04d}.mkv",
            "Show", f"S01E{i:04d}", "Show", 1, i, "waiting", None, None,
            t_upd, t_due, t_upd, 0, None, None, None, "[]", "[]",
        ))
    store._conn.executemany(
        "INSERT INTO items VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        rows,
    )

    due = store.next_due(limit=5)
    assert [r["id"] for r in due] == ["wait-0000", "wait-0001", "wait-0002", "wait-0003", "wait-0004"]
    assert store.next_due(limit=0) == []


def test_digest_summary_window_semantics_and_zero_json_decodes(store, clock, monkeypatch):
    cutoff = T0 - timedelta(hours=24)

    # Recent items (within 24h)
    detect(store, file_id=1, item_id=1)  # waiting: excluded from digest
    done_recent, _ = detect(store, file_id=2, item_id=2)
    store.transition(done_recent["id"], "done")
    greek_recent, _ = detect(store, file_id=3, item_id=3)
    store.transition(greek_recent["id"], "has_greek")
    skip_recent, _ = detect(store, file_id=4, item_id=4)
    store.transition(skip_recent["id"], "skipped")
    fail_recent, _ = detect(store, file_id=5, item_id=5, title="RecentFail", episode=5)
    store.transition(fail_recent["id"], "failed", detail="boom_recent")
    nosrc_recent, _ = detect(store, file_id=6, item_id=6, title="RecentNoSrc", episode=6)
    store.transition(nosrc_recent["id"], "no_source", reason="image_only")

    # Old items (older than 24h)
    done_old, _ = detect(store, file_id=7, item_id=7)
    store.transition(done_old["id"], "done")
    fail_old, _ = detect(store, file_id=8, item_id=8, title="OldFail", episode=8)
    store.transition(fail_old["id"], "failed", detail="boom_old")
    nosrc_old, _ = detect(store, file_id=9, item_id=9, title="OldNoSrc", episode=9)
    store.transition(nosrc_old["id"], "no_source", reason="no_subtitles")

    old_stamp = iso_utc(T0 - timedelta(hours=30))
    for item_id in (done_old["id"], fail_old["id"], nosrc_old["id"]):
        store._conn.execute("UPDATE items SET updated_at = ? WHERE id = ?", (old_stamp, item_id))

    decode_calls = []
    monkeypatch.setattr(store, "_decode", lambda r: decode_calls.append(r))

    summary = store.digest_summary(cutoff)
    assert decode_calls == []
    assert summary["counts"] == {
        "done": 1,
        "has_greek": 1,
        "skipped": 1,
        "failed": 1,
        "no_source": 1,
    }
    # All failed items included regardless of cutoff, newest updated first.
    assert [r["title"] for r in summary["failed"]] == ["RecentFail", "OldFail"]
    # Only recent no_source items included.
    assert [r["title"] for r in summary["no_source"]] == ["RecentNoSrc"]
    for row in summary["failed"] + summary["no_source"]:
        assert "outputs" not in row and "events" not in row


def test_list_prioritized_pagination_boundaries_and_search(store, clock):
    # Create active items across all 4 active states + terminal items
    w_late, _ = detect(store, file_id=1, item_id=1, title="Alpha", detected_at=T0, grace_seconds=900)
    clock.advance(minutes=1)
    w_soon, _ = detect(store, file_id=2, item_id=2, title="Alpha", detected_at=T0, grace_seconds=60)
    clock.advance(minutes=1)
    chk_old, _ = detect(store, file_id=3, item_id=3, title="Alpha", detected_at=clock())
    store.transition(chk_old["id"], "checking")
    clock.advance(minutes=1)
    chk_new, _ = detect(store, file_id=4, item_id=4, title="Beta", detected_at=clock())
    store.transition(chk_new["id"], "checking")
    clock.advance(minutes=1)
    ext, _ = detect(store, file_id=5, item_id=5, title="Alpha", detected_at=clock())
    store.transition(ext["id"], "extracting")
    clock.advance(minutes=1)
    trn, _ = detect(store, file_id=6, item_id=6, title="Beta", detected_at=clock())
    store.transition(trn["id"], "translating")
    clock.advance(minutes=1)
    term_old, _ = detect(store, file_id=7, item_id=7, title="Alpha", detected_at=clock())
    store.transition(term_old["id"], "done")
    clock.advance(minutes=1)
    term_mid, _ = detect(store, file_id=8, item_id=8, title="Beta", detected_at=clock())
    store.transition(term_mid["id"], "failed", detail="err")
    clock.advance(minutes=1)
    term_new, _ = detect(store, file_id=9, item_id=9, title="Alpha", detected_at=clock())
    store.transition(term_new["id"], "skipped")

    expected_all = [
        w_soon["id"], w_late["id"], chk_new["id"], chk_old["id"], ext["id"], trn["id"],
        term_new["id"], term_mid["id"], term_old["id"],
    ]

    # Full fetch
    items, total = store.list_prioritized(limit=50, offset=0)
    assert total == 9
    assert [i["id"] for i in items] == expected_all

    # Active-only page, straddling page, terminal-only page, past-end page
    for limit in (2, 3, 4, 5):
        reconstructed = []
        for offset in range(0, 12, limit):
            page, page_total = store.list_prioritized(limit=limit, offset=offset)
            assert page_total == 9
            reconstructed.extend(i["id"] for i in page)
        assert reconstructed == expected_all

    # Search filter preserves prioritized ordering across active & terminal
    alpha_items, alpha_total = store.list_prioritized(q="Alpha", limit=3, offset=2)
    assert alpha_total == 6
    assert [i["id"] for i in alpha_items] == [chk_old["id"], ext["id"], term_new["id"]]

    # limit=0 returns empty slice with accurate total
    empty, total_zero = store.list_prioritized(limit=0, offset=0)
    assert empty == [] and total_zero == 9


# --- compare-and-swap (CAS) expected_states guard (P1-3) --------------------


def test_transition_expected_states_cas_guard(store):
    item, _ = detect(store, file_id=1, item_id=1)

    # Mismatched expected_states is a strict no-op returning None.
    assert store.transition(item["id"], "translating", expected_states=("checking",)) is None
    unchanged = store.get(item["id"])
    assert unchanged["state"] == "waiting"
    assert len(unchanged["events"]) == 1

    # Matching expected_states transitions atomically (tuple or single string).
    moved = store.transition(item["id"], "checking", message="checking", expected_states=("waiting", "failed"))
    assert moved is not None and moved["state"] == "checking"

    # Concurrent terminal transition blocks stale checking -> translating.
    store.transition(item["id"], "superseded", reason="newer_file")
    assert store.transition(item["id"], "translating", expected_states=("checking",)) is None
    assert store.transition(item["id"], "done", expected_states="checking") is None
    assert store.get(item["id"])["state"] == "superseded"


def test_schedule_retry_expected_states_cas_guard(store):
    item, _ = detect(store, file_id=1, item_id=1)
    store.transition(item["id"], "checking")
    store.transition(item["id"], "gone", reason="deleted")

    assert store.schedule_retry(item["id"], "boom", 60, 4, expected_states=("checking",)) is None
    current = store.get(item["id"])
    assert current["state"] == "gone" and current["attempts"] == 0






# --- autopilot_updated events (#628) ---------------------------------------------------------

@pytest.fixture
def notified(monkeypatch):
    from utils import event_broadcaster
    calls = []
    monkeypatch.setattr(event_broadcaster, "autopilot_changed", lambda reason, item_id=None: calls.append((reason, item_id)))
    return calls


def test_item_mutations_are_announced(store, clock, notified):
    item, _ = detect(store)
    detect(store)   # known already: nothing changed
    assert notified == [("detected", item["id"])]
    store.transition(item["id"], "checking")
    assert store.transition(item["id"], "done", expected_states=("waiting",)) is None   # refused: nothing changed
    store.schedule_retry(item["id"], "boom", 60, 3)
    assert notified[1:] == [("checking", item["id"]), ("waiting", item["id"])]


def test_an_upgrade_is_about_more_than_one_item(store, notified):
    detect(store, file_id=1)
    notified.clear()
    detect(store, file_id=2)
    assert notified == [("detected", None)]


def test_prune_is_announced_only_when_something_went(store, clock, notified):
    item, _ = detect(store)
    store.transition(item["id"], "done")
    notified.clear()
    assert store.prune(90) == 0 and notified == []
    clock.advance(days=91)
    assert store.prune(90) == 1 and notified == [("pruned", None)]


def test_a_failing_broadcast_does_not_stop_the_write(store, monkeypatch):
    from utils import event_broadcaster

    def boom(*_args, **_kwargs):
        raise RuntimeError("no broadcaster")

    monkeypatch.setattr(event_broadcaster, "autopilot_changed", boom)
    item, created = detect(store)
    assert created
    assert store.transition(item["id"], "done")["state"] == "done"
