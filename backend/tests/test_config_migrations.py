"""One-time settings migrations (utils/config_migrations.py)."""
import json

import pytest

from services import agent_cli
from utils.config_migrations import APPLIED_KEY, MIGRATIONS, apply_config_migrations
from utils.storage_modules import config_store


def _write(cfg):
    path = config_store._get_config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cfg), encoding="utf-8")


def _read():
    return json.loads(config_store._get_config_file().read_text(encoding="utf-8"))


@pytest.fixture
def agy_installed(monkeypatch):
    monkeypatch.setattr(agent_cli, "engine_command", lambda engine: ["agy"] if engine == "antigravity" else None)


@pytest.fixture
def no_agent_cli(monkeypatch):
    monkeypatch.setattr(agent_cli, "engine_command", lambda engine: None)


def test_install_from_before_the_overhaul(agy_installed):
    """The owner's server config: Gemini worker paused, legacy smart auto-translate, releases channel."""
    _write({"translation_engine": "model", "queue_worker_paused": True, "arr_auto_translate": "smart",
            "arr_non_anime_delay_minutes": 30, "autopilot_enabled": False, "autopilot_backlog_mode": "off",
            "update_channel": "releases", "sonarr_url": "http://sonarr:8989"})

    changes = apply_config_migrations()

    cfg = _read()
    assert cfg["translation_engine"] == "agent" and "queue_worker_paused" not in cfg
    assert cfg["autopilot_enabled"] is True and cfg["autopilot_backlog_mode"] == "off" and cfg["autopilot_enabled_at"]
    assert "arr_auto_translate" not in cfg and "arr_non_anime_delay_minutes" not in cfg
    assert cfg["update_channel"] == "auto"
    assert cfg["sonarr_url"] == "http://sonarr:8989"  # everything else untouched
    assert cfg[APPLIED_KEY] == [mid for mid, _ in MIGRATIONS]
    assert cfg["second_engine"] == "refused"   # the runner's refused-line rescue was on (its default)
    assert len(changes) == 4
    assert config_store.GLOBAL_CONFIG["translation_engine"] == "agent"


def test_runs_once(agy_installed):
    _write({"translation_engine": "model", "arr_auto_translate": "smart"})
    apply_config_migrations()
    # The owner turns the Autopilot off again: a later start must not switch it back on.
    cfg = _read()
    cfg["autopilot_enabled"] = False
    _write(cfg)
    assert apply_config_migrations() == []
    assert _read()["autopilot_enabled"] is False


def test_legacy_mode_off_only_drops_the_keys(agy_installed):
    _write({"translation_engine": "agent", "arr_auto_translate": False, "arr_non_anime_delay_minutes": 30})
    apply_config_migrations()
    cfg = _read()
    assert "arr_auto_translate" not in cfg and "arr_non_anime_delay_minutes" not in cfg
    assert not cfg.get("autopilot_enabled")


def test_engine_switch_waits_for_an_agent_cli(no_agent_cli, monkeypatch):
    _write({"translation_engine": "model", "queue_worker_paused": True})
    apply_config_migrations()
    cfg = _read()
    assert cfg["translation_engine"] == "model" and cfg["queue_worker_paused"] is True
    assert "2026-10-19-agent-engine" not in cfg[APPLIED_KEY]

    monkeypatch.setattr(agent_cli, "engine_command", lambda engine: ["claude"] if engine == "claude" else None)
    apply_config_migrations()
    cfg = _read()
    assert cfg["translation_engine"] == "agent" and "queue_worker_paused" not in cfg
    assert "2026-10-19-agent-engine" in cfg[APPLIED_KEY]


def test_nothing_to_write_when_only_deferred_migrations_remain(no_agent_cli):
    _write({"translation_engine": "model"})
    apply_config_migrations()
    path = config_store._get_config_file()
    before = path.stat().st_mtime_ns
    assert apply_config_migrations() == []
    assert path.stat().st_mtime_ns == before


def test_main_channel_is_kept(agy_installed):
    _write({"update_channel": "main"})
    apply_config_migrations()
    assert _read()["update_channel"] == "main"


def test_sampling_follows_google_defaults(agy_installed):
    """The old defaults Omnisub wrote (0.3 / 64 / 0.95) go, from the settings and the projects; values
    someone chose stay."""
    from utils import storage
    from utils.storage_modules import project_store
    storage.create_project("Kept", {"show_name": "Kept"})
    storage.create_project("Old", {"show_name": "Old"})
    for name, sampling in (("Kept", {"temperature": 0.7, "top_k": 64}), ("Old", {"temperature": 0.3, "top_k": 64, "top_p": 0.95})):
        meta = project_store.load_project_metadata(name)
        meta["settings"].update(sampling)
        project_store.save_project_metadata(name, meta)
    _write({"translation_engine": "agent", "temperature": 0.3, "top_k": 64, "top_p": 0.8, "max_output_tokens": 8192})

    changes = apply_config_migrations()

    cfg = _read()
    assert "temperature" not in cfg and "top_k" not in cfg and "max_output_tokens" not in cfg
    assert cfg["top_p"] == 0.8
    kept = project_store.load_project_metadata("Kept")["settings"]
    old = project_store.load_project_metadata("Old")["settings"]
    assert kept["temperature"] == 0.7 and "top_k" not in kept
    assert not {"temperature", "top_k", "top_p"} & set(old)
    assert any("google-sampling" in c for c in changes)


def test_new_projects_store_no_sampling():
    from utils import storage
    meta = storage.create_project("Fresh", {"show_name": "Fresh"})
    assert not {"temperature", "top_k", "top_p"} & set(meta["settings"])


def test_a_source_language_other_than_english_is_set_back(no_agent_cli):
    """Omnisub translates from English only; the setting that picked another source language is gone."""
    _write({"arr_source_language": "ja", "sonarr_url": "http://sonarr:8989"})
    changes = apply_config_migrations()
    cfg = _read()
    assert cfg["arr_source_language"] == "en" and cfg["sonarr_url"] == "http://sonarr:8989"
    assert any("source language set back to English" in c for c in changes)

    _write({"arr_source_language": "eng"})
    apply_config_migrations()
    assert _read()["arr_source_language"] == "eng"   # an English code is left as it is


def test_an_install_that_never_chose_an_engine_gets_one(no_agent_cli):
    """In the Docker image there is no agent CLI: the Gemini API is chosen instead of an 'agent' default that
    could never run."""
    _write({"sonarr_url": "http://sonarr:8989"})
    changes = apply_config_migrations()
    assert _read()["translation_engine"] == "model"
    assert any("translation engine set to model" in c for c in changes)


def test_an_install_with_an_agent_cli_and_no_choice_gets_the_agent(agy_installed):
    _write({"sonarr_url": "http://sonarr:8989"})
    apply_config_migrations()
    assert _read()["translation_engine"] == "agent"


def test_a_chosen_engine_is_kept(no_agent_cli):
    _write({"translation_engine": "agent"})
    apply_config_migrations()
    assert _read()["translation_engine"] == "agent"


def test_the_runner_rescue_switch_becomes_the_second_engine(agy_installed, tmp_path):
    """An install whose runner had "send refused lines to the Gemini API" off keeps that: second_engine "off". A
    plain-text Gemini key in the settings is moved to the obfuscated field."""
    import json
    from utils import paths
    (paths.DATA_DIR / "agent_runner.json").write_text(json.dumps({"config": {"api_rescue": False}}), encoding="utf-8")
    _write({"translation_engine": "agent", "gemini_api_key": "plain-key", "config_migrations": [
        mid for mid, _ in MIGRATIONS if mid != "2026-12-07-second-engine"]})
    apply_config_migrations()
    cfg = _read()
    assert cfg["second_engine"] == "off"
    assert "gemini_api_key" not in cfg and cfg["api_key_obfuscated"]


def test_project_models_that_copied_the_default_follow_settings_again(agy_installed):
    """New projects used to get a copy of the default models; the copies go (behaviour unchanged today), a model chosen
    for one project stays, and a new project gets none."""
    from utils import storage
    storage.create_project("Copied", {"settings": {"translation_model": "gemini-flash-lite-latest",
                                                   "apply_subtitle_edit_fixes": True}})
    storage.create_project("Chosen", {"settings": {"translation_model": "gemini-3-pro"}})
    _write({"default_translation_model": "gemini-flash-lite-latest", "config_migrations": [
        mid for mid, _ in MIGRATIONS if mid != "2026-12-07-project-models-follow-settings"]})
    apply_config_migrations()
    assert "translation_model" not in storage.load_project_metadata("Copied")["settings"]
    assert "apply_subtitle_edit_fixes" not in storage.load_project_metadata("Copied")["settings"]
    assert storage.load_project_metadata("Chosen")["settings"]["translation_model"] == "gemini-3-pro"
    storage.create_project("Fresh")
    assert set(storage.load_project_metadata("Fresh")["settings"]) == {"inherit_glossary", "inherit_context",
                                                                       "inherit_characters"}
