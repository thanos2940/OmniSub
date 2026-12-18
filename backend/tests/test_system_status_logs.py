"""GET /api/system/status and the log viewer (/api/system/logs, /api/system/logs/list)."""

import os

import pytest
from fastapi.testclient import TestClient

from main import app
from services import system_info
from utils import storage
from utils.auth import generate_api_key


@pytest.fixture
def logs(tmp_path, monkeypatch):
    monkeypatch.setattr(system_info, "DATA_DIR", tmp_path)
    (tmp_path / "logs").mkdir()
    return tmp_path / "logs"


@pytest.fixture
def client():
    return TestClient(app)


# ------------------------------------------------------------------ tail_lines

def test_tail_returns_the_last_lines_in_order(tmp_path):
    f = tmp_path / "a.log"
    f.write_text("".join(f"line {i}\n" for i in range(1, 101)), encoding="utf-8")
    assert system_info.tail_lines(f, 3) == ["line 98", "line 99", "line 100"]


def test_tail_of_a_short_file_returns_everything(tmp_path):
    f = tmp_path / "a.log"
    f.write_text("one\ntwo", encoding="utf-8")  # no trailing newline
    assert system_info.tail_lines(f, 50) == ["one", "two"]


def test_tail_across_read_blocks_loses_and_cuts_no_line(tmp_path):
    f = tmp_path / "big.log"
    lines = [f"{i:06d} " + "x" * (i % 97) for i in range(6000)]  # ~300 KB: several 64 KB blocks
    f.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert system_info.tail_lines(f, 4000) == lines[-4000:]
    assert system_info.tail_lines(f, 1) == lines[-1:]


def test_tail_handles_crlf_empty_file_and_bad_utf8(tmp_path):
    crlf = tmp_path / "c.log"
    crlf.write_bytes(b"a\r\nb\r\nc\r\n")
    assert system_info.tail_lines(crlf, 2) == ["b", "c"]
    empty = tmp_path / "e.log"
    empty.write_bytes(b"")
    assert system_info.tail_lines(empty, 5) == []
    bad = tmp_path / "b.log"
    bad.write_bytes(b"ok \xff\xfe broken\nnext\n")
    assert system_info.tail_lines(bad, 2) == ["ok \ufffd\ufffd broken", "next"]


def test_tail_of_a_log_without_line_breaks_is_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(system_info, "_MAX_TAIL_BYTES", 128 * 1024)
    f = tmp_path / "one_line.log"
    f.write_bytes(b"y" * (2 * 1024 * 1024))
    lines = system_info.tail_lines(f, 10)
    assert sum(len(x) for x in lines) <= 128 * 1024 + 64 * 1024


# ------------------------------------------------------------------ the endpoints

def test_log_endpoint_returns_name_path_lines_size_modified(client, logs):
    (logs / "omnisub.log").write_text("".join(f"row {i}\n" for i in range(10)), encoding="utf-8")
    resp = client.get("/api/system/logs", params={"name": "omnisub", "lines": 3})
    assert resp.status_code == 200
    assert resp.headers.get("etag", "").startswith('W/"')
    body = resp.json()
    assert body["name"] == "omnisub"
    assert body["lines"] == ["row 7", "row 8", "row 9"]
    assert body["size"] == (logs / "omnisub.log").stat().st_size
    assert body["path"].endswith("omnisub.log") and body["modified"]


def test_log_endpoint_304_short_circuits_without_reading_disk(client, logs, monkeypatch):
    (logs / "omnisub.log").write_text("line 1\nline 2\n", encoding="utf-8")
    first = client.get("/api/system/logs", params={"name": "omnisub", "lines": 500})
    assert first.status_code == 200
    etag = first.headers.get("etag")
    assert etag and etag.startswith('W/"')

    def fail_if_read(*_args, **_kwargs):
        raise AssertionError("tail_lines must not be called when ETag matches")

    monkeypatch.setattr(system_info, "tail_lines", fail_if_read)
    second = client.get(
        "/api/system/logs",
        params={"name": "omnisub", "lines": 500},
        headers={"If-None-Match": etag},
    )
    assert second.status_code == 304
    assert second.headers.get("etag") == etag
    assert not second.content


def test_log_etag_invalidates_on_append_rotation_and_lines_change(client, logs):
    log_path = logs / "omnisub.log"
    log_path.write_text("row 1\nrow 2\nrow 3\n", encoding="utf-8")

    first = client.get("/api/system/logs", params={"name": "omnisub", "lines": 2})
    assert first.status_code == 200
    etag1 = first.headers["etag"]
    assert first.json()["lines"] == ["row 2", "row 3"]

    # Append invalidates ETag and returns fresh 200.
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write("row 4\n")
    appended = client.get(
        "/api/system/logs",
        params={"name": "omnisub", "lines": 2},
        headers={"If-None-Match": etag1},
    )
    assert appended.status_code == 200
    etag2 = appended.headers["etag"]
    assert etag2 != etag1
    assert appended.json()["lines"] == ["row 3", "row 4"]

    # Log rotation (new inode even with identical size and mtime) invalidates ETag.
    old_stat = log_path.stat()
    rotated_tmp = logs / "omnisub.log.new"
    rotated_tmp.write_text("new 1\nnew 2\nnew 3\nnew 4\n", encoding="utf-8")
    assert rotated_tmp.stat().st_size == old_stat.st_size
    os.utime(rotated_tmp, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
    rotated_tmp.replace(log_path)
    assert log_path.stat().st_ino != old_stat.st_ino

    rotated = client.get(
        "/api/system/logs",
        params={"name": "omnisub", "lines": 2},
        headers={"If-None-Match": etag2},
    )
    assert rotated.status_code == 200
    etag3 = rotated.headers["etag"]
    assert etag3 != etag2
    assert rotated.json()["lines"] == ["new 3", "new 4"]

    # Changing requested line count invalidates ETag.
    more_lines = client.get(
        "/api/system/logs",
        params={"name": "omnisub", "lines": 4},
        headers={"If-None-Match": etag3},
    )
    assert more_lines.status_code == 200
    etag4 = more_lines.headers["etag"]
    assert etag4 != etag3
    assert more_lines.json()["lines"] == ["new 1", "new 2", "new 3", "new 4"]

    # Values clamped to MAX_LINES share the same clamped ETag.
    max_first = client.get("/api/system/logs", params={"name": "omnisub", "lines": 5000})
    assert max_first.status_code == 200
    max_second = client.get(
        "/api/system/logs",
        params={"name": "omnisub", "lines": 9999},
        headers={"If-None-Match": max_first.headers["etag"]},
    )
    assert max_second.status_code == 304


def test_log_endpoint_defaults_to_omnisub_and_500_lines(client, logs):
    (logs / "omnisub.log").write_text("".join(f"{i}\n" for i in range(800)), encoding="utf-8")
    assert len(client.get("/api/system/logs").json()["lines"]) == 500


def test_line_count_is_clamped(client, logs):
    (logs / "omnisub.log").write_text("".join(f"{i}\n" for i in range(6000)), encoding="utf-8")
    assert len(client.get("/api/system/logs", params={"lines": 100000}).json()["lines"]) == 5000
    assert len(client.get("/api/system/logs", params={"lines": 0}).json()["lines"]) == 1
    assert client.get("/api/system/logs", params={"lines": "many"}).status_code == 422


def test_missing_log_is_a_404_not_a_500(client, logs):
    resp = client.get("/api/system/logs", params={"name": "tray_app"})
    assert resp.status_code == 404
    assert "not been written" in resp.json()["detail"]


@pytest.mark.parametrize("name", [
    "../config", "..\\config", "config.json", "omnisub.log", "/etc/passwd", "C:\\Windows\\win.ini",
    "omnisub/../../config", "%2e%2e%2fconfig", "", "OMNISUB",
])
def test_only_whitelisted_names_are_readable(client, logs, tmp_path, name):
    (tmp_path / "config.json").write_text('{"api_key": "secret"}')
    (logs / "omnisub.log").write_text("fine\n")
    resp = client.get("/api/system/logs", params={"name": name})
    assert resp.status_code == 404
    assert "secret" not in resp.text


def test_list_shows_only_existing_whitelisted_logs(client, logs):
    (logs / "omnisub.log").write_text("x")
    (logs / "service_console.log").write_text("yy")
    (logs / "other.log").write_text("not listed")
    listed = client.get("/api/system/logs/list").json()["logs"]
    assert {entry["name"] for entry in listed} == {"omnisub", "service_console"}
    sizes = {entry["name"]: entry["size"] for entry in listed}
    assert sizes == {"omnisub": 1, "service_console": 2}


@pytest.mark.real_auth
def test_logs_and_status_sit_behind_the_api_key_gate(client, logs, tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "CONFIG_FILE", tmp_path / "config.json")
    key = generate_api_key()
    storage.save_global_config({"auth_enabled": True, "api_key": key})
    for path in ("/api/system/status", "/api/system/logs", "/api/system/logs/list"):
        assert client.get(path).status_code == 401
    ok = client.get("/api/system/logs/list", headers={"X-Api-Key": key})
    assert ok.status_code == 200


# ------------------------------------------------------------------ /api/system/status

def test_status_reports_the_runtime(client, logs, tmp_path, monkeypatch):
    monkeypatch.setenv("OMNISUB_PORT", "2945")
    monkeypatch.setenv("OMNISUB_SUPERVISOR", "tray")
    monkeypatch.setattr(storage, "load_global_config", lambda: {"url_base": "omnisub/"})
    (logs / "omnisub.log").write_text("x")

    body = client.get("/api/system/status").json()

    assert body["port"] == "2945"
    assert body["supervisor"] == "tray"
    assert body["url_base"] == "/omnisub"
    assert body["data_dir"] == str(system_info.DATA_DIR)
    assert body["python"]["version"].count(".") >= 1
    assert body["uptime_seconds"] >= 0 and body["started_at"]
    assert set(body["agent_clis"]) == {"agy", "claude"}
    assert "free_bytes" in body["disk"]
    assert [entry["name"] for entry in body["logs"]] == ["omnisub"]
    assert "agent_runner" in body and "ffmpeg" in body and "ffprobe" in body
    assert body["commit"] is not None and "branch" in body


def test_status_without_supervisor_says_none(client, monkeypatch):
    monkeypatch.delenv("OMNISUB_SUPERVISOR", raising=False)
    assert client.get("/api/system/status").json()["supervisor"] == "none"


def test_status_survives_a_broken_runner(client, monkeypatch):
    import services.agent_runner as agent_runner

    def boom():
        raise RuntimeError("runner exploded")

    monkeypatch.setattr(agent_runner, "get_runner", boom)
    body = client.get("/api/system/status").json()
    assert body["agent_runner"] == {"error": "runner exploded"}


def test_status_finds_agent_clis_where_the_runner_does(client, logs, monkeypatch):
    """agy's default Windows install is not on PATH; the status shows what the runner would run."""
    from services import agent_cli
    monkeypatch.setattr(agent_cli, "engine_command",
                        lambda engine: [r"C:\Users\me\AppData\Local\agy\bin\agy.exe"] if engine == "antigravity" else None)
    body = client.get("/api/system/status").json()
    assert body["agent_clis"] == {"agy": r"C:\Users\me\AppData\Local\agy\bin\agy.exe", "claude": None}
