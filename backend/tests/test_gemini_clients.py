"""Gemini clients are shared, and closed on the event loop: never left to the garbage collector."""
import asyncio
import threading
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from adk_agents.llm_factory import create_model
from utils import gemini_clients


class FakeClient:
    def __init__(self, error=None):
        self.closed_in = []
        self.aio = SimpleNamespace(aclose=self._aclose)
        self._error = error

    async def _aclose(self):
        self.closed_in.append(threading.current_thread())
        if self._error:
            raise self._error


@pytest.fixture(autouse=True)
def no_clients(monkeypatch):
    monkeypatch.setattr(gemini_clients, "_clients", {})


def test_agents_share_one_client_per_api_key(monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "key-one")
    first = create_model("gemini-2.5-flash", role="review")
    second = create_model("gemini-2.5-pro", role="translation")
    assert first.api_client is second.api_client
    assert first.api_client._api_client.api_key == "key-one"

    monkeypatch.setenv("GOOGLE_API_KEY", "key-two")
    third = create_model("gemini-2.5-flash", role="review")
    assert third.api_client is not first.api_client
    assert third.api_client._api_client.api_key == "key-two"


@pytest.mark.asyncio
async def test_shutdown_closes_every_client_on_the_loop_even_when_one_fails():
    clients = [FakeClient(error=RuntimeError("gone")), FakeClient()]
    for n, client in enumerate(clients):
        gemini_clients.shared_client(lambda c=client: c, n)
    await gemini_clients.close_shared_clients()
    assert [c.closed_in for c in clients] == [[threading.current_thread()]] * 2
    replacement = FakeClient()
    assert gemini_clients.shared_client(lambda: replacement, 0) is replacement


@pytest.mark.asyncio
async def test_a_client_that_does_not_close_does_not_hold_up_the_shutdown():
    async def never():
        await asyncio.Event().wait()

    gemini_clients.shared_client(lambda: SimpleNamespace(aio=SimpleNamespace(aclose=never)), "stuck")
    await asyncio.wait_for(gemini_clients.close_shared_clients(timeout=0.05), timeout=5)


def test_the_server_closes_the_clients_when_it_stops():
    from main import app
    client = FakeClient()
    with TestClient(app):
        gemini_clients.shared_client(lambda: client, "fake")
        assert not client.closed_in
    assert len(client.closed_in) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [None, RuntimeError("400 API key not valid")])
async def test_the_key_check_closes_its_client(monkeypatch, error):
    from google import genai
    from routers import settings

    client = FakeClient()

    async def models_list(config=None):
        if error:
            raise error

    client.aio.models = SimpleNamespace(list=models_list)
    monkeypatch.setattr(genai, "Client", lambda api_key=None: client)
    verdict = await settings.verify_gemini_key("some-key", use_cache=False)
    assert verdict["valid"] is (error is None)
    assert len(client.closed_in) == 1


@pytest.mark.asyncio
async def test_closing_ends_real_connections(monkeypatch):
    """With the real google-genai client: its connection to a local server is closed, not abandoned."""
    disconnected = asyncio.Event()

    async def serve(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        body = b'{"candidates": []}'
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
        await writer.drain()
        while await reader.read(4096):
            pass
        disconnected.set()
        writer.close()

    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    model = create_model("gemini-2.5-flash")
    session = await model.api_client._api_client._get_aiohttp_session()
    async with session.get(f"http://127.0.0.1:{port}/") as response:
        await response.read()
    assert not disconnected.is_set()
    await gemini_clients.close_shared_clients()
    assert session.closed
    await asyncio.wait_for(disconnected.wait(), timeout=5)
    server.close()


@pytest.mark.asyncio
async def test_close_client_closes_both_async_and_sync_pools():
    class DualPoolClient:
        def __init__(self, async_error=None, sync_error=None):
            self.async_closed = 0
            self.sync_closed = 0
            self._async_error = async_error
            self._sync_error = sync_error
            self.aio = SimpleNamespace(aclose=self._aclose)

        async def _aclose(self):
            self.async_closed += 1
            if self._async_error:
                raise self._async_error

        def close(self):
            self.sync_closed += 1
            if self._sync_error:
                raise self._sync_error

    c_ok = DualPoolClient()
    c_async_err = DualPoolClient(async_error=RuntimeError("async boom"))
    c_sync_err = DualPoolClient(sync_error=RuntimeError("sync boom"))

    gemini_clients.shared_client(lambda: c_ok, "dual-ok")
    gemini_clients.shared_client(lambda: c_async_err, "dual-async-err")
    gemini_clients.shared_client(lambda: c_sync_err, "dual-sync-err")

    await gemini_clients.close_shared_clients()

    assert (c_ok.async_closed, c_ok.sync_closed) == (1, 1)
    assert (c_async_err.async_closed, c_async_err.sync_closed) == (1, 1)
    assert (c_sync_err.async_closed, c_sync_err.sync_closed) == (1, 1)


def test_clear_shared_clients_drops_cached_entries():
    first = FakeClient()
    second = FakeClient()
    assert gemini_clients.shared_client(lambda: first, "slot") is first
    gemini_clients.clear_shared_clients()
    assert gemini_clients.shared_client(lambda: second, "slot") is second


@pytest.mark.asyncio
async def test_cache_manager_and_cached_translator_share_managed_clients_and_close_on_shutdown(monkeypatch):
    from google import genai
    from services import cached_translator
    from utils import cache_manager

    monkeypatch.setenv("GOOGLE_API_KEY", "shared-test-key")
    created = []

    class TrackedClient:
        def __init__(self, api_key=None):
            self.api_key = api_key
            self.async_closed = 0
            self.sync_closed = 0
            self.aio = SimpleNamespace(aclose=self._aclose)
            created.append(self)

        async def _aclose(self):
            self.async_closed += 1

        def close(self):
            self.sync_closed += 1

    monkeypatch.setattr(genai, "Client", TrackedClient)
    gemini_clients.clear_shared_clients()

    c_cache = cache_manager._get_client()
    c_trans = cached_translator._get_client()
    assert c_cache is c_trans
    assert len(created) == 1

    c_other = cached_translator._get_client(api_key="other-explicit-key")
    assert c_other is not c_cache
    assert len(created) == 2

    await gemini_clients.close_shared_clients()
    assert [(c.async_closed, c.sync_closed) for c in created] == [(1, 1), (1, 1)]

    # After shutdown, a new request gets a fresh managed client.
    c_fresh = cache_manager._get_client()
    assert c_fresh is not c_cache
    assert len(created) == 3

    cache_manager.clear_client_cache()
    c_after_clear = cached_translator._get_client()
    assert c_after_clear is not c_fresh
    assert len(created) == 4

