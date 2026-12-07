"""One-time changes to the stored settings (``config.json``).

Each migration runs once: its id is recorded in the ``config_migrations`` list of the config, and
``apply_config_migrations`` (called at startup) skips the ones already there. A migration gets the raw
stored config, changes it in place and returns a short description of what it did, "" when the config
needed nothing (recorded all the same, so it never runs again), or None when it cannot decide yet (not
recorded: it runs again at the next start).
"""
import logging
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional, Tuple

from utils.storage_modules import config_store

logger = logging.getLogger(__name__)

APPLIED_KEY = "config_migrations"


def _agent_engine(cfg: Dict) -> Optional[str]:
    """Omnisub translates through an agent CLI (agy) first. An install still on the Gemini worker is
    switched to the agent engine when an agent CLI is installed; the worker pause it kept to stop
    Gemini from translating is lifted, since with the agent engine it would stop the runner too."""
    if cfg.get("translation_engine", "model") == "agent":
        return ""
    from services import agent_cli
    if not any(agent_cli.engine_command(e) for e in ("antigravity", "claude")):
        return None  # no agent CLI yet: decide again once one is installed
    cfg["translation_engine"] = "agent"
    lifted = bool(cfg.pop("queue_worker_paused", False))
    return "translation engine set to agent" + ("; translation pause lifted" if lifted else "")


def _autopilot_only(cfg: Dict) -> str:
    """The Autopilot replaced the webhook auto-translate mode. An install that had the old mode on gets
    the Autopilot instead (new imports only: no backlog); the old keys go."""
    legacy = cfg.pop("arr_auto_translate", None)
    cfg.pop("arr_non_anime_delay_minutes", None)
    if legacy in ("smart", True, "true", "True") and not cfg.get("autopilot_enabled"):
        cfg["autopilot_enabled"] = True
        cfg["autopilot_backlog_mode"] = "off"
        if not cfg.get("autopilot_enabled_at"):
            from services.autopilot.store import iso_utc
            cfg["autopilot_enabled_at"] = iso_utc(datetime.now(timezone.utc))
        return "legacy auto-translate replaced by the Autopilot (new imports only)"
    return "legacy auto-translate settings removed" if legacy is not None else ""


def _update_channel(cfg: Dict) -> str:
    """"releases" was the stored default before the main channel existed; nothing was ever released, so
    such an install could never update. "auto" follows main until the repository has release tags."""
    if cfg.get("update_channel") == "releases":
        cfg["update_channel"] = "auto"
        return "update channel set to auto"
    return ""


# The sampling values Omnisub used to write by default (into the settings and into every new project).
_OLD_SAMPLING_DEFAULTS = {"temperature": 0.3, "top_k": 64, "top_p": 0.95}


def _google_sampling_defaults(cfg: Dict) -> str:
    """Temperature, top-k and top-p now follow Google's defaults for each model unless set by hand. The
    values Omnisub stored only because they were its old defaults are removed, from the settings and from
    every project; any other value was chosen by someone and stays."""
    removed = [k for k, v in _OLD_SAMPLING_DEFAULTS.items() if k in cfg and cfg[k] == v]
    for k in removed:
        cfg.pop(k)
    cfg.pop("max_output_tokens", None)  # a setting nothing ever read
    from utils.storage_modules import project_store
    projects = 0
    for name in project_store.list_projects():
        meta = project_store.load_project_metadata(name) or {}
        settings = meta.get("settings")
        if not isinstance(settings, dict):
            continue
        stale = [k for k, v in _OLD_SAMPLING_DEFAULTS.items() if k in settings and settings[k] in (v, None)]
        if stale:
            for k in stale:
                settings.pop(k)
            project_store.save_project_metadata(name, meta)
            projects += 1
    if not removed and not projects:
        return ""
    return f"sampling follows Google's defaults (cleared {', '.join(removed) or 'nothing'} in settings, {projects} project(s))"


def _engine_chosen(cfg: Dict) -> str:
    """An install that never chose who translates gets an explicit choice: an agent CLI when one is installed, the
    Gemini API otherwise. Without it the missing setting counted as "agent" even where no CLI can exist (the Docker
    image), and nothing was translated until someone found the setting."""
    if cfg.get("translation_engine") in ("agent", "model"):
        return ""
    from services import agent_cli
    has_cli = any(agent_cli.engine_command(e) for e in agent_cli.ENGINES)
    cfg["translation_engine"] = "agent" if has_cli else "model"
    return f"translation engine set to {cfg['translation_engine']} (" + ("an agent CLI is installed)" if has_cli else "no agent CLI is installed)")


def _english_source(cfg: Dict) -> str:
    """Omnisub translates from English only (its prompts, checks and glossary matching are written for an English
    source), and the setting that chose another source language is gone. An install that had set one is set back."""
    code = str(cfg.get("arr_source_language") or "en").strip().lower()
    if code in ("en", "eng", "english"):
        return ""
    cfg["arr_source_language"] = "en"
    return f"source language set back to English (was {code!r})"


def _second_engine(cfg: Dict) -> str:
    """Both engines can now work together (services/engine_policy.py: ``second_engine``). The runner's own switch for
    sending refused lines to the Gemini API (``api_rescue`` in agent_runner.json) became that setting: off when it
    was off with the agent CLI first, else "refused" (lines one engine refuses go to the other). A plain-text
    ``gemini_api_key`` is moved into the obfuscated key field."""
    notes = []
    raw = str(cfg.get("gemini_api_key") or "").strip()
    if raw and raw != "__SECRET_UNCHANGED__":
        import base64
        if not cfg.get("api_key_obfuscated"):   # the same encoding as routers/settings.obfuscate_api_key
            cfg["api_key_obfuscated"] = base64.b64encode(raw.encode("utf-8")).decode("utf-8")
        notes.append("plain-text Gemini key moved to the obfuscated field")
    if "gemini_api_key" in cfg:
        cfg.pop("gemini_api_key", None)
    if cfg.get("second_engine") in ("off", "refused", "standby", "both"):
        return "; ".join(notes)
    rescue = True
    try:
        import json
        from utils import paths
        state = json.loads((paths.DATA_DIR / "agent_runner.json").read_text(encoding="utf-8"))
        rescue = (state.get("config") or {}).get("api_rescue", True) not in (False, "false", 0, "0")
    except Exception:
        pass
    agent_first = cfg.get("translation_engine", "agent") == "agent"
    cfg["second_engine"] = "off" if agent_first and not rescue else "refused"
    notes.append(f"second engine set to {cfg['second_engine']}")
    return "; ".join(notes)


_PROJECT_MODEL_KEYS = {
    "translation_model": "default_translation_model",
    "fallback_translation_model": "fallback_translation_model",
    "scan_model": "default_scan_model",
    "context_model": "default_context_model",
    "glossary_model": "default_glossary_model",
    "review_model": "review_model",
}


def _project_models_follow_settings(cfg: Dict) -> str:
    """New projects used to get a copy of the default model names, so a later change of a default in Settings never
    reached them. A project's model that is the same as the default now is removed (nothing changes today, and it
    follows Settings from now on); a model chosen for the project stays. The unused ``apply_subtitle_edit_fixes`` copy
    goes too."""
    from utils.storage_modules import project_store
    changed = 0
    for name in project_store.list_projects():
        meta = project_store.load_project_metadata(name) or {}
        settings = meta.get("settings")
        if not isinstance(settings, dict):
            continue
        drop = [k for k, g in _PROJECT_MODEL_KEYS.items()
                if k in settings and (not settings[k] or (cfg.get(g) and settings[k] == cfg.get(g)))]
        if "apply_subtitle_edit_fixes" in settings:
            drop.append("apply_subtitle_edit_fixes")
        if drop:
            for k in drop:
                settings.pop(k, None)
            project_store.save_project_metadata(name, meta)
            changed += 1
    return f"{changed} project(s) now follow the default models in Settings" if changed else ""


MIGRATIONS: List[Tuple[str, Callable[[Dict], Optional[str]]]] = [
    ("2026-10-19-agent-engine", _agent_engine),
    ("2026-10-19-autopilot-only", _autopilot_only),
    ("2026-10-19-update-channel", _update_channel),
    ("2026-10-23-google-sampling-defaults", _google_sampling_defaults),
    ("2026-11-30-english-source", _english_source),
    ("2026-11-30-engine-chosen", _engine_chosen),
    ("2026-12-07-second-engine", _second_engine),
    ("2026-12-07-project-models-follow-settings", _project_models_follow_settings),
]


def apply_config_migrations() -> List[str]:
    """Run the migrations this config has not had yet; returns the descriptions of what changed."""
    with config_store._config_lock:
        cfg = config_store._load_raw_config()
        applied = list(cfg.get(APPLIED_KEY) or [])
        pending = [(mid, fn) for mid, fn in MIGRATIONS if mid not in applied]
        if not pending:
            return []
        changes: List[str] = []
        for mid, fn in pending:
            try:
                note = fn(cfg)
            except Exception as e:  # a migration that cannot run now is tried again at the next start
                logger.warning(f"Config migration {mid} failed: {e}")
                continue
            if note is None:
                continue
            applied.append(mid)
            if note:
                changes.append(f"{mid}: {note}")
        if len(applied) == len(cfg.get(APPLIED_KEY) or []):
            return []  # only migrations that wait for later: nothing to write
        cfg[APPLIED_KEY] = applied
        config_store._atomic_write_json(config_store._get_config_file(), cfg)
        config_store.GLOBAL_CONFIG.clear()
        config_store.GLOBAL_CONFIG.update(cfg)
    for change in changes:
        logger.info(f"Config migration {change}")
    return changes
