"""
Tests for mtime-validated episode metadata caching (episode_store.py) and
lightweight fast weak ETag handling on GET /api/queue (routers/queue.py).
"""
import builtins
import json
import os
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from main import app
from utils import http_etag, storage
from utils.jobs_manager import jobs
from utils.storage_modules import episode_store
from utils.translation_queue import KIND_TRANSLATION, PRIORITY_MANUAL, TranslationQueue


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture
def queue(tmp_path, monkeypatch):
    db = tmp_path / "queue_cache_etag.db"
    monkeypatch.setattr("utils.translation_queue.DB_FILE", db)
    return TranslationQueue(db_path=db)


@pytest.fixture(autouse=True)
def clean_caches():
    jobs.clear()
    with episode_store._episode_metadata_cache_lock:
        episode_store._episode_metadata_cache.clear()
    yield
    jobs.clear()
    with episode_store._episode_metadata_cache_lock:
        episode_store._episode_metadata_cache.clear()


def _track_metadata_opens(monkeypatch):
    """Wrap builtins.open and return a list that records every metadata.json open."""
    real_open = builtins.open
    opened = []

    def counting_open(file, *args, **kwargs):
        path_str = os.fspath(file) if isinstance(file, (str, bytes, os.PathLike)) else ""
        if isinstance(path_str, bytes):
            path_str = path_str.decode("utf-8", errors="ignore")
        if path_str.endswith("metadata.json"):
            opened.append(path_str)
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", counting_open)
    return opened


class TestEpisodeMetadataCache:

    def test_cache_hit_and_copy_isolation(self, monkeypatch):
        storage.save_episode_metadata(
            "CacheShow",
            "S01E01",
            {"line_count": 42, "auto_repaired_count": 3, "needs_review_count": 1},
            update_stats=False,
        )

        # Clear cache to test cold load -> warm hit.
        with episode_store._episode_metadata_cache_lock:
            episode_store._episode_metadata_cache.clear()

        opened = _track_metadata_opens(monkeypatch)
        first = storage.load_episode_metadata("CacheShow", "S01E01")
        assert first["auto_repaired_count"] == 3
        assert first["needs_review_count"] == 1
        assert len(opened) == 1

        # Mutate returned dict; cached state must remain unaffected.
        first["auto_repaired_count"] = 999
        first["injected_key"] = "bad"

        second = storage.load_episode_metadata("CacheShow", "S01E01")
        assert len(opened) == 1  # Zero disk opens on cache hit.
        assert second["auto_repaired_count"] == 3
        assert "injected_key" not in second

    def test_nested_mutation_does_not_leak_into_cache(self):
        meta = {"line_count": 5, "arr_targets": {"el": {"has_target": False}}}
        storage.save_episode_metadata("NestedShow", "S01E01", meta, update_stats=False)

        # Mutating the caller's dict after the save must not reach the cache.
        meta["arr_targets"]["el"]["has_target"] = True

        loaded = storage.load_episode_metadata("NestedShow", "S01E01")
        assert loaded["arr_targets"]["el"]["has_target"] is False

        # Nested edits on a loaded copy (e.g. setdefault("arr_targets", {})[code] = ...)
        # without a save must not reach the cache either.
        loaded.setdefault("arr_targets", {})["fr"] = {"has_target": True}
        loaded["arr_targets"]["el"]["has_target"] = True

        again = storage.load_episode_metadata("NestedShow", "S01E01")
        assert again["arr_targets"] == {"el": {"has_target": False}}

    def test_out_of_band_disk_edit_invalidates_cache(self):
        storage.save_episode_metadata(
            "ExternalShow",
            "S01E01",
            {"line_count": 10, "auto_repaired_count": 1, "needs_review_count": 0},
            update_stats=False,
        )
        initial = storage.load_episode_metadata("ExternalShow", "S01E01")
        assert initial["auto_repaired_count"] == 1
        assert initial["needs_review_count"] == 0

        # Modify metadata.json directly on disk (bypassing storage helpers).
        meta_path = storage.episode_dir("ExternalShow", "S01E01") / "metadata.json"
        old_stat = os.stat(meta_path)
        updated_payload = {
            "line_count": 10,
            "auto_repaired_count": 7,
            "needs_review_count": 4,
            "external_note": "restored-from-backup",
        }
        meta_path.write_text(json.dumps(updated_payload), encoding="utf-8")
        # Guarantee st_mtime_ns advances even on coarse-granularity filesystems.
        new_mtime_ns = old_stat.st_mtime_ns + 1_000_000_000
        os.utime(meta_path, ns=(new_mtime_ns, new_mtime_ns))

        reloaded = storage.load_episode_metadata("ExternalShow", "S01E01")
        assert reloaded["auto_repaired_count"] == 7
        assert reloaded["needs_review_count"] == 4
        assert reloaded["external_note"] == "restored-from-backup"

    def test_cache_consistency_across_mutations(self, monkeypatch):
        # 1. save_episode populates cache with computed review/repaired counts.
        storage.save_episode(
            "MutShow",
            "S01E01",
            [
                {"id": "1", "original": "a", "translated": "b", "needs_review": True},
                {"id": "2", "original": "c", "translated": "d", "auto_repaired": True},
            ],
            metadata={"line_count": 2},
            update_stats=False,
        )
        opened = _track_metadata_opens(monkeypatch)
        m1 = storage.load_episode_metadata("MutShow", "S01E01")
        assert m1["needs_review_count"] == 1
        assert m1["auto_repaired_count"] == 1
        assert len(opened) == 0  # Served directly from cache populated by save_episode.

        # 2. save_episode_metadata updates cache in place.
        storage.save_episode_metadata(
            "MutShow",
            "S01E01",
            {"line_count": 2, "needs_review_count": 5, "auto_repaired_count": 6},
            update_stats=False,
        )
        m2 = storage.load_episode_metadata("MutShow", "S01E01")
        assert m2["needs_review_count"] == 5
        assert m2["auto_repaired_count"] == 6
        assert len(opened) == 0

        # 3. rename_episode evicts old_name and serves new_name accurately.
        assert storage.rename_episode("MutShow", "S01E01", "S01E01_ass") is True
        assert storage.load_episode_metadata("MutShow", "S01E01") is None
        m3 = storage.load_episode_metadata("MutShow", "S01E01_ass")
        assert m3["needs_review_count"] == 5
        assert m3["auto_repaired_count"] == 6

        # 4. delete_episode evicts cache entry.
        assert storage.delete_episode("MutShow", "S01E01_ass") is True
        assert storage.load_episode_metadata("MutShow", "S01E01_ass") is None
        assert ("MutShow", "S01E01_ass") not in episode_store._episode_metadata_cache

        # 5. delete_project evicts all entries for the project.
        storage.save_episode_metadata("DelProj", "S01E01", {"line_count": 5}, update_stats=False)
        assert ("DelProj", "S01E01") in episode_store._episode_metadata_cache
        assert storage.delete_project("DelProj") is True
        assert ("DelProj", "S01E01") not in episode_store._episode_metadata_cache

    def test_lru_cache_is_bounded(self, monkeypatch):
        monkeypatch.setattr(episode_store, "_EPISODE_METADATA_CACHE_MAX", 3)
        for i in range(5):
            storage.save_episode_metadata(
                "BoundShow",
                f"S01E{i:02d}",
                {"line_count": i + 1},
                update_stats=False,
            )
        with episode_store._episode_metadata_cache_lock:
            assert len(episode_store._episode_metadata_cache) == 3
            assert ("BoundShow", "S01E00") not in episode_store._episode_metadata_cache
            assert ("BoundShow", "S01E04") in episode_store._episode_metadata_cache


class TestFastQueueEtag:

    def _seed_completed_queue(self, queue: TranslationQueue, count: int, project: str = "BenchShow"):
        for i in range(count):
            ep = f"S01E{i:03d}"
            item_id = queue.enqueue(project, ep, priority=PRIORITY_MANUAL, kind=KIND_TRANSLATION)
            with queue._conn() as conn:
                conn.execute("UPDATE translation_queue SET status = 'completed' WHERE id = ?", (item_id,))
            storage.save_episode_metadata(
                project,
                ep,
                {"line_count": 100, "auto_repaired_count": i % 3, "needs_review_count": i % 2},
                update_stats=False,
            )

    def test_100_completed_items_zero_disk_reads_on_repeat_200_and_304(self, queue, client, monkeypatch):
        self._seed_completed_queue(queue, 100)
        # Clear cache to simulate cold start before first poll.
        with episode_store._episode_metadata_cache_lock:
            episode_store._episode_metadata_cache.clear()

        opened = _track_metadata_opens(monkeypatch)

        # Cold-cache poll (HTTP 200): served from SQLite episodes_index with zero metadata.json opens.
        first = client.get("/api/queue")
        assert first.status_code == 200
        etag = first.headers.get("etag")
        assert etag and etag.startswith('W/"')
        body = first.json()
        assert len(body["items"]) == 100
        assert len(opened) == 0

        # Repeat HTTP 200 poll (no If-None-Match): zero metadata.json opens.
        opened.clear()
        second = client.get("/api/queue")
        assert second.status_code == 200
        assert second.headers.get("etag") == etag
        assert len(opened) == 0

        # Conditional GET (HTTP 304): zero metadata.json opens AND zero jsonable_encoder calls.
        encode_calls = []
        real_encoder = http_etag.jsonable_encoder

        def spy_encoder(obj, *args, **kwargs):
            encode_calls.append(True)
            return real_encoder(obj, *args, **kwargs)

        monkeypatch.setattr(http_etag, "jsonable_encoder", spy_encoder)

        third = client.get("/api/queue", headers={"If-None-Match": etag})
        assert third.status_code == 304
        assert not third.content
        assert third.headers.get("etag") == etag
        assert len(opened) == 0
        assert encode_calls == []

    def test_fast_etag_updates_on_out_of_band_metadata_edit(self, queue, client):
        self._seed_completed_queue(queue, 3, project="OutOfBandShow")

        first = client.get("/api/queue")
        assert first.status_code == 200
        etag1 = first.headers["etag"]

        # Matching poll returns 304.
        not_modified = client.get("/api/queue", headers={"If-None-Match": etag1})
        assert not_modified.status_code == 304

        # Modify metadata.json directly on disk (bypassing storage helpers).
        meta_path = storage.episode_dir("OutOfBandShow", "S01E000") / "metadata.json"
        old_stat = os.stat(meta_path)
        meta_path.write_text(
            json.dumps({"line_count": 100, "auto_repaired_count": 11, "needs_review_count": 9}),
            encoding="utf-8",
        )
        new_mtime_ns = old_stat.st_mtime_ns + 1_000_000_000
        os.utime(meta_path, ns=(new_mtime_ns, new_mtime_ns))

        # Normal poll stays O(1) without per-episode os.stat (returns 304).
        steady = client.get("/api/queue", headers={"If-None-Match": etag1})
        assert steady.status_code == 304

        # Explicit reconcile=true refreshes indexed counts from disk and invalidates ETag.
        refreshed = client.get("/api/queue", params={"reconcile": "true"}, headers={"If-None-Match": etag1})
        assert refreshed.status_code == 200
        assert refreshed.headers["etag"] != etag1
        item = next(it for it in refreshed.json()["items"] if it["episode_name"] == "S01E000")
        assert item["auto_repaired_count"] == 11
        assert item["review_count"] == 9

    @pytest.mark.parametrize("count", [100, 1000])
    def test_batched_sqlite_counts_and_zero_per_episode_stats_on_304(self, queue, client, monkeypatch, count):
        from utils import metadata_index

        proj = f"ScaleShow_{count}"
        self._seed_completed_queue(queue, count, project=proj)

        with episode_store._episode_metadata_cache_lock:
            episode_store._episode_metadata_cache.clear()

        opened = _track_metadata_opens(monkeypatch)
        batch_calls = []
        real_batch = metadata_index.get_episode_counts_batch

        def spy_batch(*args, **kwargs):
            batch_calls.append((args, kwargs))
            return real_batch(*args, **kwargs)

        monkeypatch.setattr(metadata_index, "get_episode_counts_batch", spy_batch)

        resp = client.get("/api/queue", params={"project": proj})
        assert resp.status_code == 200
        body = resp.json()
        assert len(body["items"]) == count
        assert len(batch_calls) == 1
        assert len(opened) == 0

        items_by_ep = {it["episode_name"]: it for it in body["items"]}
        assert items_by_ep["S01E000"]["auto_repaired_count"] == 0
        assert items_by_ep["S01E000"]["review_count"] == 0
        assert items_by_ep["S01E002"]["auto_repaired_count"] == 2
        assert items_by_ep["S01E001"]["review_count"] == 1

        etag = resp.headers["etag"]

        # Track os.stat calls during conditional 304 poll: zero per-episode stats allowed.
        real_stat = os.stat
        episode_stats = []
        projects_prefix = str(storage.PROJECTS_DIR.resolve())

        def spy_stat(path, *args, **kwargs):
            path_str = os.fspath(path) if isinstance(path, (str, bytes, os.PathLike)) else ""
            if isinstance(path_str, bytes):
                path_str = path_str.decode("utf-8", errors="ignore")
            if path_str.endswith("metadata.json") or path_str.startswith(projects_prefix):
                episode_stats.append(path_str)
            return real_stat(path, *args, **kwargs)

        monkeypatch.setattr(os, "stat", spy_stat)
        batch_calls.clear()

        resp_304 = client.get("/api/queue", params={"project": proj}, headers={"If-None-Match": etag})
        assert resp_304.status_code == 304
        assert episode_stats == []
        assert batch_calls == []
        assert opened == []

    def test_save_episode_and_save_episode_metadata_invalidate_etag_and_update_counts(self, queue, client):
        self._seed_completed_queue(queue, 2, project="SaveUpdateShow")

        r1 = client.get("/api/queue", params={"project": "SaveUpdateShow"})
        assert r1.status_code == 200
        etag1 = r1.headers["etag"]
        ep0 = next(it for it in r1.json()["items"] if it["episode_name"] == "S01E000")
        assert ep0["auto_repaired_count"] == 0
        assert ep0["review_count"] == 0

        # 1. save_episode_metadata updates both counts and invalidates fast ETag.
        storage.save_episode_metadata(
            "SaveUpdateShow",
            "S01E000",
            {"line_count": 100, "auto_repaired_count": 4, "needs_review_count": 7},
            update_stats=False,
        )
        r2 = client.get("/api/queue", params={"project": "SaveUpdateShow"}, headers={"If-None-Match": etag1})
        assert r2.status_code == 200
        etag2 = r2.headers["etag"]
        assert etag2 != etag1
        ep0_v2 = next(it for it in r2.json()["items"] if it["episode_name"] == "S01E000")
        assert ep0_v2["auto_repaired_count"] == 4
        assert ep0_v2["review_count"] == 7

        # 2. save_episode updates counts and invalidates fast ETag.
        storage.save_episode(
            "SaveUpdateShow",
            "S01E001",
            [
                {"id": "1", "original": "a", "translated": "b", "needs_review": True, "auto_repaired": True},
                {"id": "2", "original": "c", "translated": "d", "needs_review": True, "repaired": True},
                {"id": "3", "original": "e", "translated": "f", "auto_repaired": True},
            ],
            metadata={"line_count": 3},
            update_stats=False,
        )
        r3 = client.get("/api/queue", params={"project": "SaveUpdateShow"}, headers={"If-None-Match": etag2})
        assert r3.status_code == 200
        assert r3.headers["etag"] != etag2
        ep1_v3 = next(it for it in r3.json()["items"] if it["episode_name"] == "S01E001")
        assert ep1_v3["auto_repaired_count"] == 3
        assert ep1_v3["review_count"] == 2

    def test_unindexed_and_legacy_null_rows_fallback_and_preserve_review_count_precedence(self, queue, client, monkeypatch):
        from utils import metadata_index

        proj = "FallbackShow"
        self._seed_completed_queue(queue, 3, project=proj)

        # S01E000: indexed cleanly, with non-zero review_count on the queue row itself (must not be overwritten).
        with queue._conn() as conn:
            conn.execute(
                "UPDATE translation_queue SET review_count = 42 WHERE project_name = ? AND episode_name = ?",
                (proj, "S01E000"),
            )
            conn.commit()
        storage.save_episode_metadata(
            proj, "S01E000", {"line_count": 100, "auto_repaired_count": 5, "needs_review_count": 9}, update_stats=False
        )

        # S01E001: legacy row with NULL auto_repaired_count in episodes_index -> must fall back to disk.
        storage.save_episode_metadata(
            proj, "S01E001", {"line_count": 100, "auto_repaired_count": 8, "needs_review_count": 6}, update_stats=False
        )
        with metadata_index._conn() as c:
            c.execute(
                "UPDATE episodes_index SET auto_repaired_count = NULL WHERE project = ? AND episode = ?",
                (proj, "S01E001"),
            )
            c.commit()

        # S01E002: missing from episodes_index completely -> must fall back to disk.
        storage.save_episode_metadata(
            proj, "S01E002", {"line_count": 100, "auto_repaired_count": 12, "needs_review_count": 3}, update_stats=False
        )
        metadata_index.remove(proj, "S01E002")

        with episode_store._episode_metadata_cache_lock:
            episode_store._episode_metadata_cache.clear()
        opened = _track_metadata_opens(monkeypatch)

        resp = client.get("/api/queue", params={"project": proj})
        assert resp.status_code == 200
        items_by_ep = {it["episode_name"]: it for it in resp.json()["items"]}

        # Indexed row did not open metadata.json and preserved non-zero queue review_count.
        assert items_by_ep["S01E000"]["auto_repaired_count"] == 5
        assert items_by_ep["S01E000"]["review_count"] == 42

        # Legacy NULL and unindexed rows fell back cleanly to metadata.json.
        assert items_by_ep["S01E001"]["auto_repaired_count"] == 8
        assert items_by_ep["S01E001"]["review_count"] == 6
        assert items_by_ep["S01E002"]["auto_repaired_count"] == 12
        assert items_by_ep["S01E002"]["review_count"] == 3
        assert len(opened) == 2

    def test_backfill_populates_auto_repaired_count_and_needs_review(self):
        from utils import metadata_index

        storage.save_project_metadata("BackfillShow", {"show_name": "BackfillShow"})
        storage.save_episode_metadata(
            "BackfillShow",
            "S01E01",
            {"line_count": 50, "auto_repaired_count": 6, "needs_review_count": 4},
            update_stats=False,
        )
        storage.save_episode_metadata(
            "BackfillShow",
            "S01E02",
            {"line_count": 50},
            update_stats=False,
        )
        # Simulate legacy/stale index rows before backfill.
        with metadata_index._conn() as c:
            c.execute(
                "UPDATE episodes_index SET auto_repaired_count = NULL, needs_review = 0 "
                "WHERE project = 'BackfillShow' AND episode = 'S01E01'"
            )
            c.execute(
                "UPDATE episodes_index SET auto_repaired_count = NULL, needs_review = 3 "
                "WHERE project = 'BackfillShow' AND episode = 'S01E02'"
            )
            c.commit()

        assert metadata_index.backfill() >= 2

        counts = metadata_index.get_episode_counts_batch(
            [("BackfillShow", "S01E01"), ("BackfillShow", "S01E02")]
        )
        assert counts[("BackfillShow", "S01E01")] == (6, 4)
        # S01E02 had no needs_review_count key in metadata.json, so existing needs_review=3 is preserved
        # while auto_repaired_count is backfilled to 0.
        assert counts[("BackfillShow", "S01E02")] == (0, 3)

    def test_fast_etag_updates_on_config_and_running_job_progress(self, queue, client, monkeypatch):
        item_id = queue.enqueue("LiveShow", "S01E01", priority=PRIORITY_MANUAL, kind=KIND_TRANSLATION)
        with queue._conn() as conn:
            conn.execute("UPDATE translation_queue SET status = 'running' WHERE id = ?", (item_id,))

        job = SimpleNamespace(
            progress=10.0,
            scene_status={"0": "running", "1": "pending"},
            cues_translated=10,
            cues_total=100,
            eta_seconds=60,
        )
        monkeypatch.setitem(jobs, f"bg_{item_id}", job)

        r1 = client.get("/api/queue")
        assert r1.status_code == 200
        etag1 = r1.headers["etag"]
        assert r1.json()["items"][0]["progress"] == 10.0

        # Unchanged running progress -> 304.
        r2 = client.get("/api/queue", headers={"If-None-Match": etag1})
        assert r2.status_code == 304

        # Running progress advances -> 200 with new ETag and updated progress.
        job.progress = 55.0
        job.cues_translated = 55
        job.scene_status["0"] = "completed"
        r3 = client.get("/api/queue", headers={"If-None-Match": etag1})
        assert r3.status_code == 200
        etag3 = r3.headers["etag"]
        assert etag3 != etag1
        assert r3.json()["items"][0]["progress"] == 55.0
        assert r3.json()["items"][0]["scenes_done"] == 1

        # Global config toggle -> 200 with new ETag.
        storage.save_global_config({"queue_worker_paused": True})
        r4 = client.get("/api/queue", headers={"If-None-Match": etag3})
        assert r4.status_code == 200
        assert r4.headers["etag"] != etag3
        assert r4.json()["paused"] is True


def test_translation_queue_bounds_thread_local_connections(tmp_path):
    """Opening queues across many DB paths on one thread must evict and close old connections."""
    TranslationQueue._close_thread_connections()
    first_conn = None
    for i in range(6):
        q = TranslationQueue(db_path=tmp_path / f"queue_{i}.db")
        conn = q._get_connection()
        if i == 0:
            first_conn = conn
        conns = getattr(TranslationQueue._thread_local, "conns", {})
        assert len(conns) <= TranslationQueue._MAX_CACHED_CONNS_PER_THREAD

    # The earliest connection was evicted and closed so file descriptors do not accumulate.
    assert first_conn is not None
    with pytest.raises(Exception):
        first_conn.execute("SELECT 1")

