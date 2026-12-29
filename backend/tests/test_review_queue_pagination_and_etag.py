"""Tests for index-windowed review queue pagination, drift recovery, stat-validated caching,
weak ETags / HTTP 304, cache invalidation, and off-loop project metadata reads.
"""

import threading
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from main import app
from routers import review as review_router
from utils import metadata_index, storage
from utils import project_scan_cache as psc


@pytest.fixture(autouse=True)
def _clean_caches():
    psc.clear_project_scan_cache()
    review_router._invalidate_global_review_cache()
    yield
    psc.clear_project_scan_cache()
    review_router._invalidate_global_review_cache()


@pytest.fixture
def client():
    return TestClient(app)


def _seed_episode(
    project: str,
    episode: str,
    *,
    flagged_count: int,
    total_lines: int = 40,
    target_language: str = "Greek",
):
    if not storage.load_project_metadata(project):
        storage.create_project(project, {"show_name": project, "target_language": target_language})
    lines = []
    for i in range(total_lines):
        line = {
            "index": i,
            "timecode": f"00:00:{i % 60:02d},000 --> 00:00:{(i % 60) + 1:02d},000",
            "original": f"{project} {episode} original line {i}",
            "translated": f"{project} {episode} translated line {i}",
        }
        if i < flagged_count:
            line["needs_review"] = True
            line["review_issues"] = "CPS too high"
            line["review_scores"] = {"overall": 6.5}
        lines.append(line)
    storage.save_episode(project, episode, lines, {"translated": True})


def _seed_50_episode_benchmark():
    """Create 5 projects x 10 episodes = 50 flagged episodes, 20 flagged lines each (1,000 total)."""
    for p_idx in range(1, 6):
        proj = f"Show{p_idx:02d}"
        storage.create_project(proj, {"show_name": proj, "target_language": "Greek"})
        for e_idx in range(1, 11):
            ep = f"S01E{e_idx:02d}"
            _seed_episode(proj, ep, flagged_count=20, total_lines=60)


class TestMetadataIndexReviewCounts:
    def test_list_with_review_counts_deterministic_order_and_counts(self):
        _seed_episode("ShowB", "S01E02", flagged_count=5)
        _seed_episode("ShowA", "S01E03", flagged_count=3)
        _seed_episode("ShowA", "S01E01", flagged_count=7)
        _seed_episode("ShowB", "S01E01", flagged_count=0)

        rows = metadata_index.list_with_review_counts()
        assert rows == [
            ("ShowA", "S01E01", 7),
            ("ShowA", "S01E03", 3),
            ("ShowB", "S01E02", 5),
        ]

        proj_rows = metadata_index.list_with_review_counts("ShowA")
        assert proj_rows == [
            ("ShowA", "S01E01", 7),
            ("ShowA", "S01E03", 3),
        ]


class TestReviewQueuePaginationAndBenchmark:
    def test_50_episode_benchmark_windowed_page_matches_full_scan_and_limits_io(self, client):
        _seed_50_episode_benchmark()

        # First, fetch the unpaginated full scan as ground truth.
        full_resp = client.get("/projects/review-queue")
        assert full_resp.status_code == 200
        full_body = full_resp.json()
        assert full_body["count"] == 1000
        assert len(full_body["items"]) == 1000
        assert "total" not in full_body
        assert "has_more" not in full_body

        # Clear cache and fetch only the first 40-item page while counting load_episode calls.
        psc.clear_project_scan_cache()
        orig_load = storage.load_episode
        load_calls = []

        def tracked_load(proj, ep):
            load_calls.append((proj, ep))
            return orig_load(proj, ep)

        with patch.object(storage, "load_episode", side_effect=tracked_load):
            page_resp = client.get("/projects/review-queue?limit=40&offset=0")

        assert page_resp.status_code == 200
        assert len(page_resp.content) < 30 * 1024
        assert len(load_calls) <= 2

        page_body = page_resp.json()
        assert page_body["count"] == 40
        assert page_body["total"] == 1000
        assert page_body["limit"] == 40
        assert page_body["offset"] == 0
        assert page_body["has_more"] is True
        assert page_body["items"] == full_body["items"][:40]

        # Fetch a middle window (offset=500, limit=40) and verify earlier episodes are skipped.
        psc.clear_project_scan_cache()
        load_calls.clear()
        with patch.object(storage, "load_episode", side_effect=tracked_load):
            mid_resp = client.get("/projects/review-queue?limit=40&offset=500")

        assert mid_resp.status_code == 200
        assert len(load_calls) <= 2
        mid_body = mid_resp.json()
        assert mid_body["count"] == 40
        assert mid_body["total"] == 1000
        assert mid_body["offset"] == 500
        assert mid_body["has_more"] is True
        assert mid_body["items"] == full_body["items"][500:540]

        # Fetch the final partial page (offset=980, limit=40).
        psc.clear_project_scan_cache()
        load_calls.clear()
        with patch.object(storage, "load_episode", side_effect=tracked_load):
            end_resp = client.get("/projects/review-queue?limit=40&offset=980")

        assert end_resp.status_code == 200
        assert len(load_calls) == 1
        end_body = end_resp.json()
        assert end_body["count"] == 20
        assert end_body["total"] == 1000
        assert end_body["has_more"] is False
        assert end_body["items"] == full_body["items"][980:]

    def test_per_project_unpaginated_and_paginated_backward_compat(self, client):
        _seed_episode("ShowA", "S01E01", flagged_count=15)
        _seed_episode("ShowA", "S01E02", flagged_count=15)

        unpaginated = client.get("/projects/ShowA/review-queue")
        assert unpaginated.status_code == 200
        body = unpaginated.json()
        assert body["count"] == 30
        assert len(body["items"]) == 30
        assert "project_name" not in body["items"][0]

        paginated = client.get("/projects/ShowA/review-queue?limit=10&offset=12")
        assert paginated.status_code == 200
        pbody = paginated.json()
        assert pbody["count"] == 10
        assert pbody["total"] == 30
        assert pbody["limit"] == 10
        assert pbody["offset"] == 12
        assert pbody["has_more"] is True
        assert pbody["items"] == body["items"][12:22]

    def test_index_count_drift_recovery_and_repair(self, client):
        _seed_episode("ShowDrift", "S01E01", flagged_count=5)
        _seed_episode("ShowDrift", "S01E02", flagged_count=10)
        _seed_episode("ShowDrift", "S01E03", flagged_count=10)

        # Simulate stale index count: S01E01 indexed as 12 instead of actual 5.
        metadata_index.set_review_count("ShowDrift", "S01E01", 12)
        psc.clear_project_scan_cache()

        resp = client.get("/projects/ShowDrift/review-queue?limit=10&offset=0")
        assert resp.status_code == 200
        body = resp.json()
        # Should read S01E01 (5 items) + S01E02 (5 items) to fulfill limit=10.
        assert body["count"] == 10
        assert body["total"] == 25
        assert body["has_more"] is True
        assert [it["episode"] for it in body["items"][:5]] == ["S01E01"] * 5
        assert [it["episode"] for it in body["items"][5:10]] == ["S01E02"] * 5

        # Stale count in metadata_index should now be repaired to 5.
        assert dict((ep, cnt) for _, ep, cnt in metadata_index.list_with_review_counts("ShowDrift"))["S01E01"] == 5


class TestReviewQueueCachingAndEtag:
    def test_etag_304_with_zero_episode_reads_on_global_filtered_and_project_endpoints(self, client):
        _seed_episode("Show01", "S01E01", flagged_count=10)
        _seed_episode("Show01", "S01E02", flagged_count=10)
        _seed_episode("Show02", "S01E01", flagged_count=10)

        urls = [
            "/projects/review-queue?limit=40&offset=0",
            "/projects/review-queue?project=Show01&limit=40&offset=0",
            "/projects/review-queue?project=Show01&episode=S01E01&limit=40&offset=0",
            "/projects/Show01/review-queue?limit=40&offset=0",
            "/projects/Show01/review-queue?episode=S01E01",
        ]

        for url in urls:
            first = client.get(url)
            assert first.status_code == 200
            etag = first.headers.get("etag")
            assert etag and etag.startswith('W/"')

            with patch.object(storage, "load_episode", side_effect=AssertionError("should not read episode on 304")):
                second = client.get(url, headers={"If-None-Match": etag})
            assert second.status_code == 304
            assert second.headers.get("etag") == etag
            assert not second.content

    def test_repeated_filtered_request_hits_stat_cache_without_rereading_disk(self, client):
        _seed_episode("Show01", "S01E01", flagged_count=8)
        _seed_episode("Show02", "S01E01", flagged_count=8)

        first = client.get("/projects/review-queue?project=Show01")
        assert first.status_code == 200
        assert first.json()["count"] == 8

        with patch.object(storage, "load_episode", side_effect=AssertionError("should hit stat cache")):
            second = client.get("/projects/review-queue?project=Show01")
        assert second.status_code == 200
        assert second.json() == first.json()

    def test_cache_and_etag_invalidate_on_resolve_save_line_and_resolve_all(self, client):
        _seed_episode("ShowInv", "S01E01", flagged_count=3)

        r1 = client.get("/projects/review-queue?limit=40&offset=0")
        assert r1.status_code == 200
        etag1 = r1.headers["etag"]
        assert r1.json()["total"] == 3

        # 1. save_review_line updates line 0 -> ETag and cached payload must invalidate
        save_resp = client.post(
            "/projects/ShowInv/review-queue/save-line",
            params={"episode_name": "S01E01", "line_index": 0, "translated_text": "Edited translation"},
        )
        assert save_resp.status_code == 200

        r2 = client.get("/projects/review-queue?limit=40&offset=0", headers={"If-None-Match": etag1})
        assert r2.status_code == 200
        etag2 = r2.headers["etag"]
        assert etag2 != etag1
        assert r2.json() != r1.json()
        remaining_after_save = r2.json()["total"]
        next_line_idx = r2.json()["items"][0]["index"]

        # 2. resolve_review_item clears a line -> ETag and total must update
        res_resp = client.post(
            "/projects/ShowInv/review-queue/resolve",
            params={"episode_name": "S01E01", "line_index": next_line_idx},
        )
        assert res_resp.status_code == 200

        r3 = client.get("/projects/review-queue?limit=40&offset=0", headers={"If-None-Match": etag2})
        assert r3.status_code == 200
        etag3 = r3.headers["etag"]
        assert etag3 != etag2
        assert r3.json()["total"] == remaining_after_save - 1

        # 3. resolve_all_review_items clears all remaining lines -> ETag and total must update
        res_all = client.post("/projects/ShowInv/review-queue/resolve-all")
        assert res_all.status_code == 200

        r4 = client.get("/projects/review-queue?limit=40&offset=0", headers={"If-None-Match": etag3})
        assert r4.status_code == 200
        assert r4.headers["etag"] != etag3
        assert r4.json()["total"] == 0
        assert r4.json()["items"] == []


class TestReviewQueueOffLoop:
    @pytest.mark.asyncio
    async def test_get_review_queue_loads_project_metadata_on_worker_thread(self, monkeypatch):
        _seed_episode("ShowThread", "S01E01", flagged_count=2)

        loop_thread_id = threading.get_ident()
        observed_threads = []
        orig_load_meta = storage.load_project_metadata

        def spy_load_project_metadata(project_name):
            observed_threads.append(threading.get_ident())
            return orig_load_meta(project_name)

        monkeypatch.setattr(storage, "load_project_metadata", spy_load_project_metadata)

        result = await review_router.get_review_queue("ShowThread", limit=40, offset=0)
        assert result["count"] == 2
        assert result["total"] == 2
        assert observed_threads, "Expected load_project_metadata to be called"
        assert all(tid != loop_thread_id for tid in observed_threads), (
            f"load_project_metadata ran on event loop thread {loop_thread_id}"
        )


class TestResolveAllEpisodeScopeAndEvents:
    def test_resolve_all_with_episode_only_resolves_target_episode_and_broadcasts_review_updated(self, client, monkeypatch):
        from utils import event_broadcaster

        _seed_episode("ShowScope", "S01E01", flagged_count=2)
        _seed_episode("ShowScope", "S01E02", flagged_count=3)

        events = []
        monkeypatch.setattr(
            event_broadcaster,
            "broadcast_event",
            lambda kind, data=None: events.append((kind, dict(data or {}))),
        )

        # Resolve only S01E01
        res = client.post("/projects/ShowScope/review-queue/resolve-all", params={"episode": "S01E01"})
        assert res.status_code == 200
        body = res.json()
        assert body["count"] == 2
        assert body["episode"] == "S01E01"

        # S01E01 has 0 review items left, S01E02 still has all 3 untouched
        ep1 = client.get("/projects/ShowScope/review-queue?episode=S01E01&limit=40&offset=0")
        assert ep1.status_code == 200
        assert ep1.json()["total"] == 0

        ep2 = client.get("/projects/ShowScope/review-queue?episode=S01E02&limit=40&offset=0")
        assert ep2.status_code == 200
        assert ep2.json()["total"] == 3

        # review_updated event emitted with episode scope
        assert any(
            kind == "review_updated"
            and data.get("project_name") == "ShowScope"
            and data.get("episode") == "S01E01"
            and data.get("action") == "resolve_all"
            for kind, data in events
        )

        # Single resolve also emits review_updated
        events.clear()
        single = client.post(
            "/projects/ShowScope/review-queue/resolve",
            params={"episode_name": "S01E02", "line_index": 0},
        )
        assert single.status_code == 200
        assert any(
            kind == "review_updated"
            and data.get("project_name") == "ShowScope"
            and data.get("episode") == "S01E02"
            and data.get("action") == "resolve"
            for kind, data in events
        )
