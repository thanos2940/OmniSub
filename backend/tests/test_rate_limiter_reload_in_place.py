"""Regression tests for in-place rate-limiter config reloads and off-lock state reads."""

import json
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from routers.schemas import SettingsRequest
from routers.settings import configure_rate_limit, update_settings
from utils.rate_limiter import PerModelRateLimiter, RateLimiter, per_model_rate_limiter
import utils.storage as storage_mod


def _can_acquire_lock_from_other_thread(dual_lock) -> bool:
    """Return True iff another thread can immediately acquire dual_lock non-blocking."""
    result = []

    def _probe():
        acquired = dual_lock.acquire(blocking=False)
        if acquired:
            dual_lock.release()
        result.append(acquired)

    t = threading.Thread(target=_probe)
    t.start()
    t.join(timeout=2.0)
    return bool(result and result[0])


class TestRateLimiterUpdateLimits:
    def test_update_limits_clamps_tokens_on_rpm_reduction_and_preserves_state(self):
        limiter = RateLimiter(requests_per_minute=30, daily_limit=1500, model_name="gemini-2.5-flash")
        limiter._tokens = 25.0
        limiter._daily_count = 42
        limiter._backoff_epoch = 3
        limiter._daily_exhausted = True
        limiter._daily_reset = time.time() + 3600.0
        limiter._next_daily_probe = limiter._daily_reset
        saved_reset = limiter._daily_reset
        saved_probe = limiter._next_daily_probe

        limiter.update_limits(requests_per_minute=10, daily_limit=500)

        assert limiter.requests_per_minute == 10
        assert limiter.daily_limit == 500
        assert limiter._tokens == pytest.approx(10.0)
        assert limiter._daily_count == 42
        assert limiter._backoff_epoch == 3
        assert limiter._daily_exhausted is True
        assert limiter._daily_reset == saved_reset
        assert limiter._next_daily_probe == saved_probe

    def test_update_limits_does_not_inflate_tokens_on_rpm_increase(self):
        limiter = RateLimiter(requests_per_minute=5, daily_limit=100, model_name="gemini-2.5-flash")
        limiter._tokens = 2.5

        limiter.update_limits(requests_per_minute=30, daily_limit=2000)

        assert limiter.requests_per_minute == 30
        assert limiter.daily_limit == 2000
        assert limiter._tokens == pytest.approx(2.5)

    def test_update_limits_preserves_backoff_and_clamps_tokens_to_unit_interval(self):
        limiter = RateLimiter(requests_per_minute=30, daily_limit=1500, model_name="gemini-2.5-flash")
        limiter.report_rate_limit(retry_after=45.0)
        backoff_until = limiter._backoff_until
        backoff_epoch = limiter._backoff_epoch
        assert limiter._tokens == pytest.approx(1.0)

        # Even if RPM increases during active backoff, tokens stay clamped to [0.0, 1.0].
        limiter._tokens = 5.0
        limiter.update_limits(requests_per_minute=60, daily_limit=3000)
        assert limiter.requests_per_minute == 60
        assert limiter.daily_limit == 3000
        assert limiter._tokens == pytest.approx(1.0)
        assert limiter._backoff_until == backoff_until
        assert limiter._backoff_epoch == backoff_epoch

        # Sub-1.0 tokens during backoff are preserved.
        limiter._tokens = 0.5
        limiter.update_limits(requests_per_minute=20, daily_limit=1000)
        assert limiter._tokens == pytest.approx(0.5)

        # Negative tokens during backoff clamp to 0.0.
        limiter._tokens = -2.0
        limiter.update_limits(requests_per_minute=20, daily_limit=1000)
        assert limiter._tokens == pytest.approx(0.0)


class TestPerModelReloadConfig:
    def test_reload_config_preserves_identity_and_debounced_state_without_reading_state_file(
        self, monkeypatch, tmp_path
    ):
        state_file = tmp_path / "rate_limiter_state.json"
        state_file.write_text(
            json.dumps(
                {
                    "gemini-2.5-flash": {
                        "daily_count": 0,
                        "daily_exhausted": False,
                        "backoff_until": 0.0,
                        "tokens": 15.0,
                    }
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(PerModelRateLimiter, "STATE_FILE", state_file)

        current_cfg = {
            "rate_limits": {
                "default": {"rpm": 15, "rpd": 1500},
                "gemini-2.5-flash": {"rpm": 15, "rpd": 1500},
            }
        }
        monkeypatch.setattr(storage_mod, "load_global_config", lambda: current_cfg)

        pml = PerModelRateLimiter()
        # Simulate a recent save so subsequent on_change() calls are inside the 2.0s debounce window.
        pml._last_save = time.time()

        limiter_before = pml.get_limiter("gemini-2.5-flash")
        limiter_before.report_rate_limit(45.0)
        limiter_before.trigger_daily_limit()
        epoch_before = limiter_before._backoff_epoch
        backoff_before = limiter_before._backoff_until
        reset_before = limiter_before._daily_reset
        probe_before = limiter_before._next_daily_probe

        # Ensure STATE_FILE.read_text is NOT invoked by reload_config().
        fake_state_file = MagicMock(spec=Path)
        fake_state_file.exists.side_effect = AssertionError("reload_config must not touch STATE_FILE")
        fake_state_file.read_text.side_effect = AssertionError("reload_config must not read STATE_FILE")
        monkeypatch.setattr(pml, "STATE_FILE", fake_state_file)

        # Update config and reload without passing rate_limits explicitly.
        current_cfg["rate_limits"] = {
            "default": {"rpm": 12, "rpd": 1200},
            "gemini-2.5-flash": {"rpm": 8, "rpd": 800},
            "gemini-2.5-pro": {"rpm": 4, "rpd": 200},
        }
        pml.reload_config()

        limiter_after = pml.get_limiter("gemini-2.5-flash")
        assert limiter_after is limiter_before
        assert limiter_after.requests_per_minute == 8
        assert limiter_after.daily_limit == 800
        assert limiter_after._backoff_epoch == epoch_before
        assert limiter_after._backoff_until == backoff_before
        assert limiter_after._daily_reset == reset_before
        assert limiter_after._next_daily_probe == probe_before

        stats = limiter_after.get_stats()
        assert stats["is_backing_off"] is True
        assert stats["daily_exhausted"] is True

        # Newly configured model is initialized with its configured limits.
        pro_limiter = pml.get_limiter("gemini-2.5-pro")
        assert pro_limiter.requests_per_minute == 4
        assert pro_limiter.daily_limit == 200

        # Removing a model resets it to "default" limits in place without replacing the instance.
        pml.reload_config({"default": {"rpm": 10, "rpd": 1000}})
        assert pml.get_limiter("gemini-2.5-flash") is limiter_before
        assert limiter_before.requests_per_minute == 10
        assert limiter_before.daily_limit == 1000
        assert limiter_before.get_stats()["is_backing_off"] is True
        assert limiter_before.get_stats()["daily_exhausted"] is True
        assert pml.get_limiter("gemini-2.5-pro") is pro_limiter
        assert pro_limiter.requests_per_minute == 10
        assert pro_limiter.daily_limit == 1000

    def test_reload_config_reads_global_config_outside_lock(self, monkeypatch, tmp_path):
        state_file = tmp_path / "rate_limiter_state.json"
        monkeypatch.setattr(PerModelRateLimiter, "STATE_FILE", state_file)
        monkeypatch.setattr(storage_mod, "load_global_config", lambda: {"rate_limits": {}})

        pml = PerModelRateLimiter()
        lock_free_during_config_read = []

        def _spy_load_config():
            lock_free_during_config_read.append(_can_acquire_lock_from_other_thread(pml._lock))
            return {"rate_limits": {"gemini-2.5-flash": {"rpm": 20, "rpd": 2000}}}

        monkeypatch.setattr(storage_mod, "load_global_config", _spy_load_config)
        pml.reload_config()

        assert lock_free_during_config_read == [True]
        assert pml.get_limiter("gemini-2.5-flash").requests_per_minute == 20


class TestLoadConfigAndStateOffLockAndInPlace:
    def test_load_config_and_state_reads_outside_lock_and_updates_in_place(self, monkeypatch, tmp_path):
        state_file = tmp_path / "rate_limiter_state.json"
        now = time.time()
        state_file.write_text(
            json.dumps(
                {
                    "gemini-2.5-flash": {
                        "daily_count": 77,
                        "daily_reset": now + 3600.0,
                        "daily_exhausted": True,
                        "backoff_until": now + 60.0,
                        "tokens": 25.0,
                        "last_refill": now,
                        "next_daily_probe": now + 3600.0,
                    }
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(PerModelRateLimiter, "STATE_FILE", state_file)
        monkeypatch.setattr(
            storage_mod,
            "load_global_config",
            lambda: {"rate_limits": {"gemini-2.5-flash": {"rpm": 15, "rpd": 1500}}},
        )

        pml = PerModelRateLimiter()
        existing_limiter = pml.get_limiter("gemini-2.5-flash")

        lock_free_during_cfg = []
        lock_free_during_state = []

        class _SpyPath:
            def __init__(self, inner: Path):
                self._inner = inner

            def exists(self) -> bool:
                return self._inner.exists()

            def read_text(self, *args, **kwargs) -> str:
                lock_free_during_state.append(_can_acquire_lock_from_other_thread(pml._lock))
                return self._inner.read_text(*args, **kwargs)

        def _spy_load_config():
            lock_free_during_cfg.append(_can_acquire_lock_from_other_thread(pml._lock))
            return {"rate_limits": {"gemini-2.5-flash": {"rpm": 30, "rpd": 3000}}}

        monkeypatch.setattr(storage_mod, "load_global_config", _spy_load_config)
        monkeypatch.setattr(pml, "STATE_FILE", _SpyPath(state_file))

        pml.load_config_and_state()

        assert lock_free_during_cfg == [True]
        assert lock_free_during_state == [True]
        assert pml.get_limiter("gemini-2.5-flash") is existing_limiter
        assert existing_limiter.requests_per_minute == 30
        assert existing_limiter.daily_limit == 3000
        assert existing_limiter._daily_count == 77
        assert existing_limiter._daily_exhausted is True
        # Active backoff still clamps tokens to [0.0, 1.0].
        assert existing_limiter._tokens == pytest.approx(1.0)


class TestSettingsRoutesInPlaceReload:
    @pytest.mark.asyncio
    async def test_post_api_settings_and_rate_limit_configure_preserve_identity_and_skip_state_file(
        self, monkeypatch, tmp_path
    ):
        model = "gemini-2.5-flash"
        stored_cfg = {
            "rate_limits": {
                "default": {"rpm": 15, "rpd": 1500},
                model: {"rpm": 20, "rpd": 2000},
            }
        }

        def _fake_load_global_config():
            return dict(stored_cfg)

        def _fake_save_global_config(new_cfg):
            stored_cfg.update(new_cfg)

        monkeypatch.setattr(storage_mod, "load_global_config", _fake_load_global_config)
        monkeypatch.setattr(storage_mod, "save_global_config", _fake_save_global_config)

        # Isolate global per_model_rate_limiter state for this test.
        orig_limiters = dict(per_model_rate_limiter._limiters)
        orig_config = dict(per_model_rate_limiter._config)
        orig_last_save = per_model_rate_limiter._last_save
        try:
            per_model_rate_limiter.reload_config(stored_cfg["rate_limits"])
            per_model_rate_limiter._last_save = time.time()

            limiter_before = per_model_rate_limiter.get_limiter(model)
            limiter_before._tokens = 18.0
            limiter_before.report_rate_limit(45.0)
            limiter_before.trigger_daily_limit()

            # Block any STATE_FILE reads during settings endpoint execution.
            spy_state_file = MagicMock(spec=Path)
            spy_state_file.exists.side_effect = AssertionError("settings route must not touch STATE_FILE")
            spy_state_file.read_text.side_effect = AssertionError("settings route must not read STATE_FILE")
            monkeypatch.setattr(per_model_rate_limiter, "STATE_FILE", spy_state_file)

            # 1. POST /api/settings saving a general setting while rate_limits changed in config
            stored_cfg["rate_limits"][model] = {"rpm": 9, "rpd": 900}
            res = await update_settings(SettingsRequest(concurrent_scenes=4))
            assert res["status"] == "success"
            assert per_model_rate_limiter.get_limiter(model) is limiter_before
            assert limiter_before.requests_per_minute == 9
            assert limiter_before.daily_limit == 900
            assert limiter_before.get_stats()["is_backing_off"] is True
            assert limiter_before.get_stats()["daily_exhausted"] is True

            # 2. POST /rate-limit/configure updating rpm/rpd
            res2 = await configure_rate_limit(model=model, rpm=5, rpd=500)
            assert res2 == {"status": "updated", "model": model, "rpm": 5, "rpd": 500}
            assert per_model_rate_limiter.get_limiter(model) is limiter_before
            assert limiter_before.requests_per_minute == 5
            assert limiter_before.daily_limit == 500
            assert limiter_before.get_stats()["is_backing_off"] is True
            assert limiter_before.get_stats()["daily_exhausted"] is True
            assert limiter_before._tokens <= 1.0
        finally:
            per_model_rate_limiter._limiters = orig_limiters
            per_model_rate_limiter._config = orig_config
            per_model_rate_limiter._last_save = orig_last_save
