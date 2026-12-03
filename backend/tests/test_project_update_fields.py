"""PUT /projects/{name} keeps server-owned fields out of a client's reach."""
from fastapi.testclient import TestClient

from main import app
from utils import storage
from utils.auth import generate_api_key, hash_password

NAME = "FieldGuardShow"


def test_put_cannot_overwrite_server_owned_fields():
    key = generate_api_key()
    storage.save_global_config({
        "auth_enabled": True,
        "auth_username": "admin",
        "auth_password_hash": hash_password("correct-horse-battery-staple"),
        "api_key": key,
    })
    storage.create_project(NAME)
    meta = storage.load_project_metadata(NAME)
    meta.update({"arr_source": True, "arr_sonarr_id": 7, "arr_media_path": "/media/show", "settings": {"a": 1}})
    storage.save_project_metadata(NAME, meta)

    with TestClient(app) as client:
        res = client.put(
            f"/projects/{NAME}",
            headers={"X-Api-Key": key},
            json={
                "arr_sonarr_id": 999, "arr_media_path": "/etc", "arr_source": False, "name": "Other",
                "context_cache_name": "x", "context_guide": "A guide.", "settings": {"b": 2},
            },
        )
    assert res.status_code == 200
    after = storage.load_project_metadata(NAME)
    assert after["arr_sonarr_id"] == 7
    assert after["arr_media_path"] == "/media/show"
    assert after["arr_source"] is True
    assert after.get("name") != "Other"
    assert after.get("context_cache_name") != "x"
    # what a client may change still changes
    assert after["context_guide"] == "A guide."
    assert after["settings"]["a"] == 1 and after["settings"]["b"] == 2


def test_put_still_accepts_ignore_flag():
    from routers.projects import _client_project_fields

    kept = _client_project_fields({"arr_disabled": True, "translation_priority": "low", "arr_last_sync": "x"})
    assert kept == {"arr_disabled": True, "translation_priority": "low"}
