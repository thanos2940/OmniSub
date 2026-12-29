"""Unit and integration tests for stat-validated project scan caching and weak ETags.

Covers:
- backend/utils/project_scan_cache.py (LRU bounds, deep-copy isolation, cross-root isolation, thread safety)
- GET /projects/{project}/consistency
- GET /projects/{project_name}/check-missing (full-project and single-episode)
- GET /projects/{project_name}/script-guard/scan (compact summary cache; collect_project_issues stays mutable)
- POST /projects/{project_name}/batch-translate/estimate (per-episode counts cached; quota/pricing live)
- Cache eviction hooks in episode_store and project_store + out-of-band data.json changes
- Legacy data.json self-healing post-load re-stat behavior
"""

import json
import os
import threading
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from main import app
from services import script_repair_service
from utils import project_scan_cache as psc
from utils import storage
from utils.rate_limiter import translation_rate_limiter


@pytest.fixture(autouse=True)
def _clean_scan_cache():
    psc.clear_project_scan_cache()
    yield
    psc.clear_project_scan_cache()


@pytest.fixture
def client():
    return TestClient(app)


def _touch_out_of_band(data_file: Path, new_rows: list[dict]) -> None:
    """Rewrite data.json directly on disk without going through storage.save_episode."""
    payload = {"data": new_rows}
    data_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    st = os.stat(data_file)
    # Bump mtime by 1s to guarantee a distinct mtime_ns even on coarse filesystems.
    os.utime(data_file, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))


# ---------------------------------------------------------------------------
# 1. Unit tests for backend/utils/project_scan_cache.py
# ---------------------------------------------------------------------------


class TestProjectScanCacheUnit:
    def test_deep_copy_isolation_on_write_and_read(self):
        original = {"terms": [{"term": "Hero", "drift": [{"line_index": 0}]}], "count": 1}
        psc.put_scan_cache_entry("/rootA", "Show", "consistency", (), "fp1", 'W/"etag1"', original)

        # Mutate caller's input after put
        original["terms"].append({"term": "Mutated"})

        hit1 = psc.get_scan_cache_entry("/rootA", "Show", "consistency", (), "fp1")
        assert hit1 is not None
        payload1, etag1 = hit1
        assert etag1 == 'W/"etag1"'
        assert len(payload1["terms"]) == 1

        # Mutate returned payload
        payload1["terms"][0]["drift"].append({"line_index": 99})

        hit2 = psc.get_scan_cache_entry("/rootA", "Show", "consistency", (), "fp1")
        assert hit2 is not None
        payload2, _ = hit2
        assert len(payload2["terms"][0]["drift"]) == 1

    def test_lru_bound_evicts_least_recently_used(self, monkeypatch):
        monkeypatch.setattr(psc, "_SCAN_CACHE_MAX", 3)
        for i in range(3):
            psc.put_scan_cache_entry("/root", f"P{i}", "check_missing", (), f"fp{i}", f'W/"e{i}"', {"i": i})

        # Touch P0 so P1 becomes the LRU entry
        assert psc.get_scan_cache_entry("/root", "P0", "check_missing", (), "fp0") is not None

        # Insert P3 -> should evict P1
        psc.put_scan_cache_entry("/root", "P3", "check_missing", (), "fp3", 'W/"e3"', {"i": 3})

        assert psc.get_scan_cache_entry("/root", "P1", "check_missing", (), "fp1") is None
        assert psc.get_scan_cache_entry("/root", "P0", "check_missing", (), "fp0") is not None
        assert psc.get_scan_cache_entry("/root", "P2", "check_missing", (), "fp2") is not None
        assert psc.get_scan_cache_entry("/root", "P3", "check_missing", (), "fp3") is not None

    def test_episode_estimate_lru_bound(self, monkeypatch):
        monkeypatch.setattr(psc, "_EPISODE_ESTIMATE_CACHE_MAX", 2)
        psc.put_episode_estimate("/root", "P", "E1", 200, (1, 10, 1), 10, 100, 1)
        psc.put_episode_estimate("/root", "P", "E2", 200, (1, 10, 2), 20, 200, 2)
        assert psc.get_episode_estimate("/root", "P", "E1", 200, (1, 10, 1)) is not None
        psc.put_episode_estimate("/root", "P", "E3", 200, (1, 10, 3), 30, 300, 3)

        assert psc.get_episode_estimate("/root", "P", "E2", 200, (1, 10, 2)) is None
        assert psc.get_episode_estimate("/root", "P", "E1", 200, (1, 10, 1)) is not None
        assert psc.get_episode_estimate("/root", "P", "E3", 200, (1, 10, 3)) is not None

    def test_cross_root_isolation_and_scoped_invalidation(self):
        psc.put_scan_cache_entry("/rootA", "Show", "consistency", (), "fp", 'W/"a"', {"v": "A"})
        psc.put_scan_cache_entry("/rootB", "Show", "consistency", (), "fp", 'W/"b"', {"v": "B"})
        psc.put_episode_estimate("/rootA", "Show", "S01E01", 200, (1, 2, 3), 5, 50, 1)
        psc.put_episode_estimate("/rootB", "Show", "S01E01", 200, (1, 2, 3), 6, 60, 1)

        psc.invalidate_project_scan_cache("Show", projects_root="/rootA")

        assert psc.get_scan_cache_entry("/rootA", "Show", "consistency", (), "fp") is None
        assert psc.get_episode_estimate("/rootA", "Show", "S01E01", 200, (1, 2, 3)) is None
        assert psc.get_scan_cache_entry("/rootB", "Show", "consistency", (), "fp")[0] == {"v": "B"}
        assert psc.get_episode_estimate("/rootB", "Show", "S01E01", 200, (1, 2, 3)).n_lines == 6

    def test_thread_safety_under_concurrent_access(self):
        errors = []

        def worker(idx: int):
            try:
                for step in range(40):
                    proj = f"Show_{idx % 4}"
                    fp = f"fp_{step % 5}"
                    psc.put_scan_cache_entry("/root", proj, "consistency", (), fp, f'W/"{fp}"', {"step": step})
                    psc.get_scan_cache_entry("/root", proj, "consistency", (), fp)
                    psc.put_episode_estimate("/root", proj, f"E{step}", 200, (step, 10, idx), step, step * 10, 1)
                    psc.get_episode_estimate("/root", proj, f"E{step}", 200, (step, 10, idx))
                    if step % 10 == 0:
                        psc.invalidate_project_scan_cache(proj, projects_root="/root")
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert not errors


# ---------------------------------------------------------------------------
# 2. GET /projects/{project}/consistency
# ---------------------------------------------------------------------------


class TestConsistencyScanCacheAndEtag:
    def _seed_project(self, name: str = "ConsShow"):
        storage.create_project(
            name,
            {
                "show_name": name,
                "target_language": "Greek",
                "glossary": {
                    "terms": [
                        {"term": "Peter", "translation": "Πέτρος"},
                    ]
                },
            },
        )
        storage.save_episode(
            name,
            "S01E01",
            [
                {
                    "id": "1",
                    "timecode": "00:00:01,000 --> 00:00:02,000",
                    "original": "Peter spoke loudly.",
                    "translated": "Ο Peter μίλησε δυνατά.",
                    "translations": {"el": "Ο Peter μίλησε δυνατά."},
                },
                {
                    "id": "2",
                    "timecode": "00:00:03,000 --> 00:00:04,000",
                    "original": "I saw Peter yesterday.",
                    "translated": "Είδα τον Πέτρο χθες.",
                    "translations": {"el": "Είδα τον Πέτρο χθες."},
                },
            ],
            {"translated": True, "line_count": 2},
        )
        return name

    def test_repeat_hit_zero_load_episode_and_304_etag(self, client):
        proj = self._seed_project()

        with patch("utils.storage.load_episode", wraps=storage.load_episode) as spy_load:
            r1 = client.get(f"/projects/{proj}/consistency")
            assert r1.status_code == 200
            etag = r1.headers.get("etag")
            assert etag and etag.startswith('W/"')
            body1 = r1.json()
            assert body1["count"] == 1
            assert body1["terms"][0]["term"] == "Peter"
            assert spy_load.call_count == 1

            spy_load.reset_mock()
            r2 = client.get(f"/projects/{proj}/consistency")
            assert r2.status_code == 200
            assert r2.headers.get("etag") == etag
            assert r2.json() == body1
            assert spy_load.call_count == 0

            # Conditional GET -> 304 without loading or serializing
            r3 = client.get(f"/projects/{proj}/consistency", headers={"If-None-Match": etag})
            assert r3.status_code == 304
            assert r3.headers.get("etag") == etag
            assert r3.content == b""
            assert spy_load.call_count == 0

    def test_invalidation_on_episode_glossary_morphology_and_out_of_band(self, client):
        proj = self._seed_project()

        r1 = client.get(f"/projects/{proj}/consistency")
        etag1 = r1.headers["etag"]
        assert r1.json()["count"] == 1

        # 1) Save episode fixing drift -> invalidates cache and changes ETag
        storage.save_episode(
            proj,
            "S01E01",
            [
                {
                    "id": "1",
                    "timecode": "00:00:01,000 --> 00:00:02,000",
                    "original": "Peter spoke loudly.",
                    "translated": "Ο Πέτρος μίλησε δυνατά.",
                    "translations": {"el": "Ο Πέτρος μίλησε δυνατά."},
                },
                {
                    "id": "2",
                    "timecode": "00:00:03,000 --> 00:00:04,000",
                    "original": "I saw Peter yesterday.",
                    "translated": "Είδα τον Πέτρο χθες.",
                    "translations": {"el": "Είδα τον Πέτρο χθες."},
                },
            ],
            {"translated": True, "line_count": 2},
        )
        r2 = client.get(f"/projects/{proj}/consistency", headers={"If-None-Match": etag1})
        assert r2.status_code == 200
        etag2 = r2.headers["etag"]
        assert etag2 != etag1
        assert r2.json()["count"] == 0

        # 2) Toggle morphology_stemming -> "Πέτρο" no longer stems to "Πέτρος" -> drift appears!
        storage.save_global_config({"morphology_stemming": False, "morphology_normalization": True})
        r3 = client.get(f"/projects/{proj}/consistency", headers={"If-None-Match": etag2})
        assert r3.status_code == 200
        etag3 = r3.headers["etag"]
        assert etag3 != etag2
        assert r3.json()["count"] == 1

        # Restore stemming
        storage.save_global_config({"morphology_stemming": True, "morphology_normalization": True})
        r4 = client.get(f"/projects/{proj}/consistency")
        etag4 = r4.headers["etag"]
        assert r4.json()["count"] == 0

        # 3) Edit glossary term via update_project_metadata -> invalidates cache
        storage.update_project_metadata(
            proj,
            {"glossary": {"terms": [{"term": "Peter", "translation": "Πετράκης"}]}},
        )
        r5 = client.get(f"/projects/{proj}/consistency", headers={"If-None-Match": etag4})
        assert r5.status_code == 200
        etag5 = r5.headers["etag"]
        assert etag5 != etag4
        assert r5.json()["count"] == 1
        assert r5.json()["terms"][0]["canonical"] == "Πετράκης"

        # 4) Out-of-band data.json edit on disk -> stat fingerprint catches it
        data_file = storage.episode_dir(proj, "S01E01") / "data.json"
        _touch_out_of_band(
            data_file,
            [
                {
                    "id": "1",
                    "timecode": "00:00:01,000 --> 00:00:02,000",
                    "original": "Peter spoke loudly.",
                    "translated": "Ο Πετράκης μίλησε δυνατά.",
                    "translations": {"el": "Ο Πετράκης μίλησε δυνατά."},
                    "src_hash": "abcd1234abcd1234",
                },
            ],
        )
        r6 = client.get(f"/projects/{proj}/consistency", headers={"If-None-Match": etag5})
        assert r6.status_code == 200
        assert r6.headers["etag"] != etag5
        assert r6.json()["count"] == 0

    def test_invalidation_on_toggling_glossary_flags(self, client):
        proj = "ConsFlagsShow"
        storage.create_project(
            proj,
            {
                "show_name": proj,
                "target_language": "Greek",
                "glossary": {
                    "terms": [
                        {"term": "Guild", "translation": "Συντεχνία", "case_sensitive": False},
                    ]
                },
            },
        )
        storage.save_episode(
            proj,
            "S01E01",
            [
                {
                    "id": "1",
                    "timecode": "00:00:01,000 --> 00:00:02,000",
                    "original": "We left the guild.",
                    "translated": "Φύγαμε από την ομάδα.",
                    "translations": {"el": "Φύγαμε από την ομάδα."},
                },
                {
                    "id": "2",
                    "timecode": "00:00:03,000 --> 00:00:04,000",
                    "original": "The Guild is closed.",
                    "translated": "Η ομάδα είναι κλειστή.",
                    "translations": {"el": "Η ομάδα είναι κλειστή."},
                },
            ],
            {"translated": True, "line_count": 2},
        )

        # Baseline: case_sensitive=False matches both "guild" and "Guild" (2 drifts)
        r1 = client.get(f"/projects/{proj}/consistency")
        assert r1.status_code == 200
        etag1 = r1.headers["etag"]
        assert r1.json()["count"] == 1
        assert r1.json()["terms"][0]["drift_count"] == 2

        # 1) Toggle case_sensitive -> True: only "Guild" matches (1 drift)
        storage.update_project_metadata(
            proj,
            {"glossary": {"terms": [{"term": "Guild", "translation": "Συντεχνία", "case_sensitive": True}]}},
        )
        r2 = client.get(f"/projects/{proj}/consistency", headers={"If-None-Match": etag1})
        assert r2.status_code == 200
        etag2 = r2.headers["etag"]
        assert etag2 != etag1
        assert r2.json()["count"] == 1
        assert r2.json()["terms"][0]["drift_count"] == 1

        # 2) Toggle keep_original -> True: term excluded (0 drifts)
        storage.update_project_metadata(
            proj,
            {
                "glossary": {
                    "terms": [
                        {"term": "Guild", "translation": "Συντεχνία", "case_sensitive": True, "keep_original": True}
                    ]
                }
            },
        )
        r3 = client.get(f"/projects/{proj}/consistency", headers={"If-None-Match": etag2})
        assert r3.status_code == 200
        etag3 = r3.headers["etag"]
        assert etag3 != etag2
        assert r3.json()["count"] == 0

        # 3) Reset keep_original -> False and set sense -> "trade guild": excluded, distinct ETag
        storage.update_project_metadata(
            proj,
            {
                "glossary": {
                    "terms": [
                        {
                            "term": "Guild",
                            "translation": "Συντεχνία",
                            "case_sensitive": True,
                            "keep_original": False,
                            "sense": "trade guild",
                        }
                    ]
                }
            },
        )
        r4 = client.get(f"/projects/{proj}/consistency", headers={"If-None-Match": etag3})
        assert r4.status_code == 200
        etag4 = r4.headers["etag"]
        assert etag4 != etag3
        assert r4.json()["count"] == 0

        # 4) Clear sense -> "": term re-enters report (1 drift)
        storage.update_project_metadata(
            proj,
            {
                "glossary": {
                    "terms": [
                        {
                            "term": "Guild",
                            "translation": "Συντεχνία",
                            "case_sensitive": True,
                            "keep_original": False,
                            "sense": "",
                        }
                    ]
                }
            },
        )
        r5 = client.get(f"/projects/{proj}/consistency", headers={"If-None-Match": etag4})
        assert r5.status_code == 200
        etag5 = r5.headers["etag"]
        assert etag5 != etag4
        assert r5.json()["count"] == 1
        assert r5.json()["terms"][0]["drift_count"] == 1

    def test_everyday_word_enters_the_report_when_marked_case_sensitive(self, client):
        """A name that is also an everyday word ("May") is only checked once it is marked case-sensitive: "We may go
        now" is no drift from the name. The flag changes the report, so the cached one must not be served."""
        proj = "ConsEverydayShow"
        storage.create_project(
            proj,
            {
                "show_name": proj,
                "target_language": "Greek",
                "glossary": {"terms": [{"term": "May", "translation": "Μέι", "case_sensitive": False}]},
            },
        )
        storage.save_episode(
            proj,
            "S01E01",
            [
                {"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "We may go now.",
                 "translated": "Ίσως πάμε τώρα.", "translations": {"el": "Ίσως πάμε τώρα."}},
                {"id": "2", "timecode": "00:00:03,000 --> 00:00:04,000", "original": "May arrived late.",
                 "translated": "Η Μάγια έφτασε αργά.", "translations": {"el": "Η Μάγια έφτασε αργά."}},
            ],
            {"translated": True, "line_count": 2},
        )
        r1 = client.get(f"/projects/{proj}/consistency")
        assert r1.status_code == 200
        assert r1.json() == {"terms": [], "count": 0}

        storage.update_project_metadata(
            proj,
            {"glossary": {"terms": [{"term": "May", "translation": "Μέι", "case_sensitive": True}]}},
        )
        r2 = client.get(f"/projects/{proj}/consistency", headers={"If-None-Match": r1.headers["etag"]})
        assert r2.status_code == 200
        assert r2.json()["count"] == 1
        assert [d["source"] for d in r2.json()["terms"][0]["drift"]] == ["May arrived late."]

    def test_consistency_fingerprint_changes_when_only_glossary_flags_change(self):
        from routers import consistency as consistency_router

        with (
            patch("routers.consistency.project_json_stat", return_value=(1, 100, 1)),
            patch("routers.consistency.storage.get_metadata_cache_version", return_value=1),
            patch("routers.consistency.collect_episode_data_stats", return_value=[]),
        ):
            fp_base = consistency_router._build_consistency_fingerprint(
                "Show", [], [("May", "Μέι", False, False, "")], "Greek", True, True
            )
            fp_cs = consistency_router._build_consistency_fingerprint(
                "Show", [], [("May", "Μέι", True, False, "")], "Greek", True, True
            )
            fp_ko = consistency_router._build_consistency_fingerprint(
                "Show", [], [("May", "Μέι", False, True, "")], "Greek", True, True
            )
            fp_sense = consistency_router._build_consistency_fingerprint(
                "Show", [], [("May", "Μέι", False, False, "month")], "Greek", True, True
            )

        assert len({fp_base, fp_cs, fp_ko, fp_sense}) == 4


# ---------------------------------------------------------------------------
# 3. GET /projects/{project_name}/check-missing
# ---------------------------------------------------------------------------


class TestCheckMissingScanCacheAndEtag:
    def _seed_project(self, name: str = "MissingShow"):
        storage.create_project(name, {"show_name": name, "target_language": "Greek"})
        storage.save_episode(
            name,
            "S01E01",
            [
                {"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hello", "translated": "Γεια", "translations": {"el": "Γεια"}},
                {"id": "2", "timecode": "00:00:03,000 --> 00:00:04,000", "original": "Bye", "translated": "", "translations": {}},
            ],
        )
        storage.save_episode(
            name,
            "S01E02",
            [
                {"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hi", "translated": "Γεια", "translations": {"el": "Γεια"}},
            ],
        )
        return name

    def test_full_and_single_episode_cache_hit_and_304(self, client):
        proj = self._seed_project()

        with patch("utils.storage.load_episode", wraps=storage.load_episode) as spy_load:
            r1 = client.get(f"/projects/{proj}/check-missing")
            assert r1.status_code == 200
            etag_full = r1.headers.get("etag")
            assert etag_full and etag_full.startswith('W/"')
            assert r1.json()["total_missing"] == 1
            assert spy_load.call_count == 2

            spy_load.reset_mock()
            r2 = client.get(f"/projects/{proj}/check-missing")
            assert r2.status_code == 200
            assert r2.headers.get("etag") == etag_full
            assert r2.json() == r1.json()
            assert spy_load.call_count == 0

            r3 = client.get(f"/projects/{proj}/check-missing", headers={"If-None-Match": etag_full})
            assert r3.status_code == 304
            assert r3.headers.get("etag") == etag_full
            assert r3.content == b""
            assert spy_load.call_count == 0

            # Single-episode query caches separately and preserves complete-episode contract
            r_ep1 = client.get(f"/projects/{proj}/check-missing", params={"episode": "S01E02"})
            assert r_ep1.status_code == 200
            etag_ep = r_ep1.headers["etag"]
            assert etag_ep != etag_full
            assert r_ep1.json()["results"] == [
                {"episode_name": "S01E02", "missing_count": 0, "total_lines": 1, "lines": []}
            ]
            assert spy_load.call_count == 1

            spy_load.reset_mock()
            r_ep2 = client.get(
                f"/projects/{proj}/check-missing",
                params={"episode": "S01E02"},
                headers={"If-None-Match": etag_ep},
            )
            assert r_ep2.status_code == 304
            assert spy_load.call_count == 0

    def test_invalidation_on_save_rename_delete_metadata_and_out_of_band(self, client):
        proj = self._seed_project()
        r1 = client.get(f"/projects/{proj}/check-missing")
        etag1 = r1.headers["etag"]
        assert r1.json()["total_missing"] == 1

        # Out-of-band edit fills missing translation
        data_file = storage.episode_dir(proj, "S01E01") / "data.json"
        _touch_out_of_band(
            data_file,
            [
                {"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hello", "translated": "Γεια", "translations": {"el": "Γεια"}, "src_hash": "1111111111111111"},
                {"id": "2", "timecode": "00:00:03,000 --> 00:00:04,000", "original": "Bye", "translated": "Αντίο", "translations": {"el": "Αντίο"}, "src_hash": "2222222222222222"},
            ],
        )
        r2 = client.get(f"/projects/{proj}/check-missing", headers={"If-None-Match": etag1})
        assert r2.status_code == 200
        etag2 = r2.headers["etag"]
        assert etag2 != etag1
        assert r2.json()["total_missing"] == 0

        # Add a second target language via update_project_metadata -> now French is missing on all lines
        storage.update_project_metadata(proj, {"target_languages": ["Greek", "French"]})
        r3 = client.get(f"/projects/{proj}/check-missing", headers={"If-None-Match": etag2})
        assert r3.status_code == 200
        etag3 = r3.headers["etag"]
        assert etag3 != etag2
        assert r3.json()["total_missing"] == 3

        # Rename episode -> invalidates cache
        assert storage.rename_episode(proj, "S01E02", "S01E02_renamed") is True
        r4 = client.get(f"/projects/{proj}/check-missing", headers={"If-None-Match": etag3})
        assert r4.status_code == 200
        etag4 = r4.headers["etag"]
        assert etag4 != etag3
        assert "S01E02_renamed" in [r["episode_name"] for r in r4.json()["results"]]

        # Delete episode -> invalidates cache
        assert storage.delete_episode(proj, "S01E02_renamed") is True
        r5 = client.get(f"/projects/{proj}/check-missing", headers={"If-None-Match": etag4})
        assert r5.status_code == 200
        assert r5.headers["etag"] != etag4
        assert r5.json()["total_missing"] == 2


# ---------------------------------------------------------------------------
# 4. GET /projects/{project_name}/script-guard/scan
# ---------------------------------------------------------------------------


class TestScriptGuardScanCacheAndEtag:
    def _seed_project(self, name: str = "GuardShow"):
        storage.create_project(name, {"show_name": name, "target_language": "Greek"})
        storage.save_episode(
            name,
            "S01E01",
            [
                {"original": "I don't know.", "translated": "Δεv ξέρω.", "translations": {"el": "Δεv ξέρω."}},
                {"original": "Major!", "translated": "Ταγματάρχה!", "translations": {"el": "Ταγματάρχה!"}},
            ],
            {"translated": True},
        )
        return name

    def test_repeat_hit_zero_load_episode_304_and_invalidation(self, client):
        proj = self._seed_project()

        with patch("utils.storage.load_episode", wraps=storage.load_episode) as spy_load:
            r1 = client.get(f"/projects/{proj}/script-guard/scan")
            assert r1.status_code == 200
            etag1 = r1.headers.get("etag")
            assert etag1 and etag1.startswith('W/"')
            body1 = r1.json()
            assert body1["chars_fixed"] == 1
            assert body1["lines_flagged"] == 1
            assert body1["episodes_affected"] == 1
            assert spy_load.call_count == 1

            # Verify cached entry holds only compact summary (no raw episode row arrays)
            with psc._scan_cache_lock:
                entries = [v for k, v in psc._scan_cache.items() if k[2] == "script_guard_scan"]
            assert len(entries) == 1
            assert set(entries[0].payload.keys()) == {
                "project",
                "chars_fixed",
                "lines_flagged",
                "estimated_requests",
                "episodes_affected",
                "episodes",
                "samples",
            }

            spy_load.reset_mock()
            r2 = client.get(f"/projects/{proj}/script-guard/scan")
            assert r2.status_code == 200
            assert r2.headers.get("etag") == etag1
            assert r2.json() == body1
            assert spy_load.call_count == 0

            r3 = client.get(f"/projects/{proj}/script-guard/scan", headers={"If-None-Match": etag1})
            assert r3.status_code == 304
            assert r3.headers.get("etag") == etag1
            assert r3.content == b""
            assert spy_load.call_count == 0

        # Out-of-band clean write invalidates cache
        data_file = storage.episode_dir(proj, "S01E01") / "data.json"
        _touch_out_of_band(
            data_file,
            [
                {"original": "I don't know.", "translated": "Δεν ξέρω.", "translations": {"el": "Δεν ξέρω."}, "src_hash": "aaaaaaaaaaaaaaaa"},
                {"original": "Major!", "translated": "Ταγματάρχη!", "translations": {"el": "Ταγματάρχη!"}, "src_hash": "bbbbbbbbbbbbbbbb"},
            ],
        )
        r4 = client.get(f"/projects/{proj}/script-guard/scan", headers={"If-None-Match": etag1})
        assert r4.status_code == 200
        assert r4.headers["etag"] != etag1
        assert r4.json()["chars_fixed"] == 0
        assert r4.json()["lines_flagged"] == 0

    def test_collect_project_issues_still_returns_full_mutable_rows(self):
        proj = self._seed_project("MutableGuardShow")
        found = script_repair_service.collect_project_issues(proj, "el")
        assert "S01E01" in found["episodes"]
        rows = found["episodes"]["S01E01"]
        assert isinstance(rows, list) and len(rows) == 2
        # Mutating returned rows must work as expected for repair_project_scripts
        rows[1]["translated"] = "Ταγματάρχη!"
        assert rows[1]["translated"] == "Ταγματάρχη!"


# ---------------------------------------------------------------------------
# 5. POST /projects/{project_name}/batch-translate/estimate
# ---------------------------------------------------------------------------


class TestBatchEstimateCache:
    def _seed_project(self, name: str = "EstShow"):
        storage.create_project(name, {"show_name": name, "target_language": "Greek"})
        for ep in ("S01E01", "S01E02"):
            storage.save_episode(
                name,
                ep,
                [
                    {"id": str(i + 1), "timecode": f"00:00:{i:02d},000 --> 00:00:{i + 1:02d},000", "original": f"Line {i} in {ep}", "translated": "", "translations": {}}
                    for i in range(10)
                ],
                {"translated": False, "line_count": 10},
            )
        return name

    def test_repeat_estimate_zero_load_episode_and_live_rate_limiter(self, client, monkeypatch):
        proj = self._seed_project()
        storage.save_global_config({"episode_request_mode": "auto", "whole_episode_max_cues": 1200, "max_lines_per_scene": 200})

        quota_state = {"estimated_minutes": 1.5, "exceeds_daily": False, "remaining_daily": 500}
        monkeypatch.setattr(
            translation_rate_limiter,
            "estimate_requests_from_scenes",
            lambda calls: dict(quota_state),
        )

        with patch("utils.storage.load_episode", wraps=storage.load_episode) as spy_load:
            r1 = client.post(f"/projects/{proj}/batch-translate/estimate", json={"episode_names": ["S01E01", "S01E02"]})
            assert r1.status_code == 200
            body1 = r1.json()
            assert body1["total_episodes"] == 2
            assert body1["total_lines"] == 20
            assert body1["daily_remaining"] == 500
            assert body1["exceeds_daily_limit"] is False
            assert body1["estimated_minutes"] == 1.5
            assert spy_load.call_count == 2

            # Change live quota without touching episodes
            quota_state["remaining_daily"] = 1
            quota_state["exceeds_daily"] = True
            quota_state["estimated_minutes"] = 42.0

            spy_load.reset_mock()
            r2 = client.post(f"/projects/{proj}/batch-translate/estimate", json={"episode_names": ["S01E01", "S01E02"]})
            assert r2.status_code == 200
            body2 = r2.json()
            assert spy_load.call_count == 0
            assert body2["total_lines"] == body1["total_lines"]
            assert body2["estimated_input_tokens"] == body1["estimated_input_tokens"]
            assert body2["daily_remaining"] == 1
            assert body2["exceeds_daily_limit"] is True
            assert body2["estimated_minutes"] == 42.0

    def test_scenes_mode_and_max_lines_change_and_disk_mutation(self, client):
        proj = self._seed_project("EstScenesShow")
        storage.save_global_config({"episode_request_mode": "scenes", "max_lines_per_scene": 5})

        with patch("utils.storage.load_episode", wraps=storage.load_episode) as spy_load:
            r1 = client.post(f"/projects/{proj}/batch-translate/estimate", json={"episode_names": ["S01E01"]})
            assert r1.status_code == 200
            assert spy_load.call_count == 1
            calls_at_5 = r1.json()["estimated_api_calls"]
            assert calls_at_5 >= 2

            # Repeat with same max_lines_per_scene -> 0 load_episode calls
            spy_load.reset_mock()
            r2 = client.post(f"/projects/{proj}/batch-translate/estimate", json={"episode_names": ["S01E01"]})
            assert r2.status_code == 200
            assert r2.json()["estimated_api_calls"] == calls_at_5
            assert spy_load.call_count == 0

            # Change max_lines_per_scene -> cache miss and recompute
            storage.save_global_config({"episode_request_mode": "scenes", "max_lines_per_scene": 200})
            r3 = client.post(f"/projects/{proj}/batch-translate/estimate", json={"episode_names": ["S01E01"]})
            assert r3.status_code == 200
            assert spy_load.call_count == 1
            assert r3.json()["estimated_api_calls"] == 1

            # Out-of-band data.json edit -> cache miss and updated line count
            spy_load.reset_mock()
            data_file = storage.episode_dir(proj, "S01E01") / "data.json"
            _touch_out_of_band(
                data_file,
                [
                    {"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Only one line", "translated": "", "translations": {}, "src_hash": "1234567890abcdef"},
                ],
            )
            r4 = client.post(f"/projects/{proj}/batch-translate/estimate", json={"episode_names": ["S01E01"]})
            assert r4.status_code == 200
            assert spy_load.call_count == 1
            assert r4.json()["total_lines"] == 1


# ---------------------------------------------------------------------------
# 6. Legacy data.json self-healing post-load re-stat
# ---------------------------------------------------------------------------


def test_legacy_self_healing_episode_still_hits_cache_and_304(client):
    proj = "LegacyHealShow"
    storage.create_project(proj, {"show_name": proj, "target_language": "Greek"})
    ep_dir = storage.episode_dir(proj, "S01E01")
    ep_dir.mkdir(parents=True, exist_ok=True)
    # Write legacy format missing "translations" and "src_hash" so load_episode rewrites data.json
    (ep_dir / "data.json").write_text(
        json.dumps({"data": [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hi", "translated": ""}]}),
        encoding="utf-8",
    )

    with patch("utils.storage.load_episode", wraps=storage.load_episode) as spy_load:
        r1 = client.get(f"/projects/{proj}/check-missing")
        assert r1.status_code == 200
        etag = r1.headers["etag"]
        assert spy_load.call_count == 1

        spy_load.reset_mock()
        r2 = client.get(f"/projects/{proj}/check-missing")
        assert r2.status_code == 200
        assert r2.headers["etag"] == etag
        assert spy_load.call_count == 0

        r3 = client.get(f"/projects/{proj}/check-missing", headers={"If-None-Match": etag})
        assert r3.status_code == 304
        assert spy_load.call_count == 0
