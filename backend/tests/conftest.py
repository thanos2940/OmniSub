import atexit
import gc
import os
import shutil
import tempfile
import pytest
from pathlib import Path

# Must run before any backend module is imported. Several of them bind
# utils.paths values at import time — TranslationQueue's and media_probe_cache's
# default db_path, main.py's log file handler, module-level config reads — and a
# per-test monkeypatch cannot reach a default argument. Pointing the whole session
# at a scratch dir first is what keeps the suite out of the real queue, library,
# config and logs. The fake key stops main.py's load_dotenv from pulling the real
# Gemini key in (it never overrides a variable that is already set).
_SESSION_DATA_DIR = tempfile.mkdtemp(prefix="omnisub-tests-")
os.environ["OMNISUB_DATA_DIR"] = _SESSION_DATA_DIR
os.environ["GOOGLE_API_KEY"] = "fake-test-key-for-unit-tests"
atexit.register(shutil.rmtree, _SESSION_DATA_DIR, ignore_errors=True)

@pytest.fixture(autouse=True)
def isolate_test_data_dir(monkeypatch, tmp_path):
    """Isolate mutable state (config.json, projects, db) for every test run to prevent corrupting production config."""
    test_data_dir = tmp_path / "omnisub_test_data"
    test_data_dir.mkdir(parents=True, exist_ok=True)
    
    # Set env var
    monkeypatch.setenv("OMNISUB_DATA_DIR", str(test_data_dir))
    monkeypatch.setenv("GOOGLE_API_KEY", "fake-test-key-for-unit-tests")
    
    # Patch paths module
    from utils import paths, storage
    monkeypatch.setattr(paths, "DATA_DIR", test_data_dir)
    monkeypatch.setattr(paths, "PROJECTS_DIR", test_data_dir / "projects")
    monkeypatch.setattr(paths, "CONFIG_FILE", test_data_dir / "config.json")
    monkeypatch.setattr(paths, "DB_FILE", test_data_dir / "omnisub.db")
    monkeypatch.setattr(paths, "SESSIONS_DB_FILE", test_data_dir / "omnisub_sessions.db")
    monkeypatch.setattr(paths, "RATE_LIMITER_STATE_FILE", test_data_dir / "rate_limiter_state.json")
    monkeypatch.setattr(paths, "TRANSLATION_MEMORY_DIR", test_data_dir / "translation_memory")
    
    # Patch storage module references
    monkeypatch.setattr(storage, "PROJECTS_DIR", test_data_dir / "projects")
    monkeypatch.setattr(storage, "CONFIG_FILE", test_data_dir / "config.json")
    # Isolate metadata_index per test so episodes_index rows never leak across tests.
    from utils import metadata_index
    monkeypatch.setattr(metadata_index, "DB_FILE", test_data_dir / "omnisub.db")
    metadata_index._init()
    # The storage submodules captured PROJECTS_DIR at import. atomic_io's resolver
    # returns its own copy whenever paths/storage agree on a value that differs from
    # it — which is exactly the state the two patches above create — so without these
    # every storage write in the suite landed in the real backend/projects library.
    from utils.storage_modules import atomic_io, episode_store, project_store
    for module in (atomic_io, episode_store, project_store):
        monkeypatch.setattr(module, "PROJECTS_DIR", test_data_dir / "projects")
    
    (test_data_dir / "projects").mkdir(parents=True, exist_ok=True)
    (test_data_dir / "translation_memory").mkdir(parents=True, exist_ok=True)

    yield test_data_dir
    metadata_index._close_thread_connection()
    from utils.translation_queue import TranslationQueue
    TranslationQueue._close_thread_connections()


@pytest.fixture(autouse=True)
def no_leaked_daily_quota():
    """The per-model rate limiter is one per process: a model a test marks as out of daily quota
    must not stay so for the next test, where model failover would then pick another model."""
    yield
    from utils.rate_limiter import batch_per_model_rate_limiter, per_model_rate_limiter
    for limiters in (per_model_rate_limiter, batch_per_model_rate_limiter):
        for model in list(limiters.exhausted_models()):
            # Set directly: clear_daily_limit() would also save, to whatever STATE_FILE this test mocked.
            limiter = limiters.get_limiter(model)
            limiter._daily_exhausted = False
            limiter._next_daily_probe = 0.0


@pytest.fixture(autouse=True)
def no_real_plex_refresh():
    """Exports ask Plex for a rescan; a test that switches Plex on must never reach a real server.

    Tests that look at the refresh install their own refresher with a fake client.
    """
    from services import plex_refresh
    plex_refresh.set_refresher(plex_refresh.PlexRefresher(delay=0, client_factory=lambda cfg: None))
    yield
    plex_refresh.set_refresher(None)


@pytest.fixture(autouse=True)
def no_real_gemini_requests(monkeypatch):
    """No test may reach Google: a request the test did not mock fails here instead of over the network.

    Besides the wait, a real connection could freeze the whole run on Windows. The client is dropped unclosed, the
    garbage collector closes its connection in whichever thread it runs, and a send from another thread than the
    event loop's can lose its completion notice, for which ``loop.close()`` then waits forever."""
    from google.genai import _api_client

    def refuse(self, *args, **kwargs):
        raise ConnectionError("Tests do not send requests to the Gemini API")

    async def refuse_async(self, *args, **kwargs):
        raise ConnectionError("Tests do not send requests to the Gemini API")

    monkeypatch.setattr(_api_client.BaseApiClient, "_request", refuse)
    monkeypatch.setattr(_api_client.BaseApiClient, "_async_request", refuse_async)


@pytest.fixture(autouse=True)
def no_real_runner_autostart(request, monkeypatch):
    """Booting the app (a TestClient lifespan) must never start the real agent runner: with the agent
    engine as the default it would drive the installed agy CLI against the test queue. Tests of
    autostart itself carry the ``real_autostart`` marker (they stub the runner's start)."""
    if request.node.get_closest_marker("real_autostart"):
        return
    from services import agent_runner
    monkeypatch.setattr(agent_runner, "autostart", lambda: False)


@pytest.fixture(autouse=True)
def no_real_agent_cli(monkeypatch):
    """No test may find the agent CLIs installed on the machine (agy, claude, gemini): with the agent engine as
    the default, any code path that asks the CLI (term harvest, retranslate-line, the guide buttons) would
    spend a real request and quota on the developer's account. A test that wants a CLI points
    ``OMNISUB_<ENGINE>_CMD`` at tests/fake_agent_cli.py or patches ``agent_cli.engine_command``."""
    from services import agent_cli
    monkeypatch.setattr(agent_cli, "_locate", lambda engine: None)


@pytest.fixture(autouse=True)
def no_review_pass(monkeypatch):
    """The runner's second pass (services/runner/review.py) adds a request to every part; the tests that count
    prompts were written before it. Tests of the review turn it on for their run (``review="fix"``)."""
    from services import agent_runner
    monkeypatch.setitem(agent_runner.DEFAULT_CONFIG, "review", "off")


@pytest.fixture(autouse=True)
def login_not_required(request, monkeypatch):
    """Login is always required (utils/auth.py). Tests of the API itself call it without a key; tests of the
    login gate carry the ``real_auth`` marker and see the real check."""
    if request.node.get_closest_marker("real_auth"):
        return
    from utils import auth
    monkeypatch.setattr(auth, "request_authorized", lambda *a, **k: True)


@pytest.fixture(autouse=True)
def no_leftover_update_hold():
    """A hold on new work (services/work_hold.py) or a waiting update left by one test must not reach the next:
    a held runner takes no episode, and a waiter would go on looking for a moment to install."""
    yield
    from services import work_hold
    from services.update_service import update_service
    with work_hold._lock:
        work_hold._holds.clear()
    waiter = update_service._waiter
    if waiter is not None and not waiter.done():
        try:
            waiter.cancel()
        except RuntimeError:   # its loop is already closed
            pass
    update_service._waiter = None
    update_service._wake = None
    update_service._pending = None
    update_service._last_deferred = None
    update_service._updating = False


@pytest.fixture(autouse=True)
def no_garbage_collection_while_timing(request):
    """A full collection of a test process this size takes 200-500 ms and stops every thread. It starts wherever
    the allocation count happens to run over, so a test that times something would report it as a stall of the
    code it runs."""
    if not request.node.get_closest_marker("timing") or not gc.isenabled():
        yield
        return
    gc.disable()
    try:
        yield
    finally:
        gc.enable()


TIMING_ATTEMPTS = 3
_timing_retries = []


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_protocol(item, nextitem):
    """A test marked ``timing`` fails when it is too slow every time out of TIMING_ATTEMPTS. Code that blocks does so
    on every attempt; a shared CI machine that stops for a moment does not. Every retry is listed at the end of
    the run."""
    if not item.get_closest_marker("timing"):
        return None
    from _pytest.runner import runtestprotocol
    item.ihook.pytest_runtest_logstart(nodeid=item.nodeid, location=item.location)
    for attempt in range(1, TIMING_ATTEMPTS + 1):
        reports = runtestprotocol(item, nextitem=nextitem, log=False)
        failed = next((r for r in reports if r.failed), None)
        reason = getattr(getattr(failed and failed.longrepr, "reprcrash", None), "message", "")
        if not reason.startswith(("AssertionError", "assert ")) or attempt == TIMING_ATTEMPTS:
            break
        _timing_retries.append(f"{item.nodeid} (attempt {attempt}): {reason.splitlines()[0]}")
    for report in reports:
        item.ihook.pytest_runtest_logreport(report=report)
    item.ihook.pytest_runtest_logfinish(nodeid=item.nodeid, location=item.location)
    return True


def pytest_terminal_summary(terminalreporter):
    if _timing_retries:
        terminalreporter.section("timing tests that were tried again")
        for line in _timing_retries:
            terminalreporter.write_line(line)


def pytest_collection_modifyitems(config, items):
    """Platform-bound tests: Windows path semantics only hold on Windows (the server's usual home), and a read-only
    file stays writable for root (containers often run the suite as root)."""
    import sys
    as_root = hasattr(os, "geteuid") and os.geteuid() == 0
    for item in items:
        if sys.platform != "win32" and item.get_closest_marker("windows_only"):
            item.add_marker(pytest.mark.skip(reason="Windows path semantics"))
        if as_root and item.get_closest_marker("not_as_root"):
            item.add_marker(pytest.mark.skip(reason="root ignores file permissions"))
