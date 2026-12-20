"""Translate what people are about to watch.

Plex (Plex Pass webhooks), Tautulli, Jellyfin (Webhook plugin) and Emby (webhooks) can tell Omnisub that playback
started. The episode being watched and the next ones (``playback_queue_ahead``, 1 by default) are moved to the front
of the queue when they are not translated yet: already queued -> to the front; not queued but with an English source
-> queued at the top. A movie that starts playing is queued the same way. Off by default (``playback_queue_enabled``).

Nothing happens for shows marked Ignored, media under an ``.omnisub-skip`` folder, or (with the Autopilot setting
"Skip media whose original language is ...") media that is already in the target language. Repeated events (resume,
a second client) count once per episode within ten minutes.
"""
import json
import logging
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from utils import storage

logger = logging.getLogger("omnisub.playback")

DEDUP_SECONDS = 600
MAX_AHEAD = 3
_seen: Dict[Tuple[str, str], float] = {}
_lock = threading.Lock()

_PLAY_EVENTS = {
    "plex": {"media.play", "media.resume"},
    "tautulli": {"play", "playback.start", "playback_start", "resume", "playback.resume"},
    "jellyfin": {"playbackstart"},
    "emby": {"playback.start", "playback.unpause"},
}


# ------------------------------------------------------------------ payloads

def _int(value: Any) -> Optional[int]:
    try:
        n = int(str(value).strip())
        return n if n >= 0 else None
    except (TypeError, ValueError):
        return None


def _ids_from_guids(guids: Any) -> Dict[str, str]:
    """Plex/Emby provider ids: ``[{"id": "tvdb://123"}]`` or ``{"Tvdb": "123"}``."""
    ids: Dict[str, str] = {}
    if isinstance(guids, list):
        for g in guids:
            raw = str((g or {}).get("id") if isinstance(g, dict) else g or "")
            m = re.match(r"^(tvdb|tmdb|imdb)://(.+)$", raw.strip(), re.I)
            if m:
                ids[m.group(1).lower()] = m.group(2).strip()
    elif isinstance(guids, dict):
        for k, v in guids.items():
            if str(k).lower() in ("tvdb", "tmdb", "imdb") and v:
                ids[str(k).lower()] = str(v).strip()
    return ids


def parse_event(source: str, payload: Dict) -> Optional[Dict]:
    """A playback-start event as ``{kind: "episode"|"movie", show, season, episode, title, year}``, or None when
    the payload is something else (a stop, a pause, music, a test)."""
    source = source.lower()
    p = payload or {}
    if source == "plex":
        event = str(p.get("event") or "").lower()
        md = p.get("Metadata") or {}
        kind = str(md.get("type") or "").lower()
        if event not in _PLAY_EVENTS["plex"]:
            return None
        if kind == "episode":
            return {"kind": "episode", "show": md.get("grandparentTitle"), "season": _int(md.get("parentIndex")),
                    "episode": _int(md.get("index")), "year": None, "ids": {}}
        if kind == "movie":
            return {"kind": "movie", "title": md.get("title"), "year": _int(md.get("year")),
                    "ids": _ids_from_guids(md.get("Guid"))}
        return None
    if source == "tautulli":
        event = str(p.get("event") or p.get("action") or "").lower()
        kind = str(p.get("media_type") or "").lower()
        if event not in _PLAY_EVENTS["tautulli"]:
            return None
        if kind == "episode":
            return {"kind": "episode", "show": p.get("show_name") or p.get("grandparent_title"),
                    "season": _int(p.get("season_num")), "episode": _int(p.get("episode_num")), "year": None,
                    "ids": {k: str(p[f]) for k, f in (("tvdb", "thetvdb_id"),) if p.get(f)}}
        if kind == "movie":
            return {"kind": "movie", "title": p.get("title"), "year": _int(p.get("year")),
                    "ids": {k: str(p[f]) for k, f in (("tmdb", "themoviedb_id"), ("imdb", "imdb_id")) if p.get(f)}}
        return None
    if source == "jellyfin":
        event = str(p.get("NotificationType") or p.get("Event") or "").lower().replace(".", "")
        kind = str(p.get("ItemType") or "").lower()
        if event not in _PLAY_EVENTS["jellyfin"]:
            return None
        if kind == "episode":
            return {"kind": "episode", "show": p.get("SeriesName"), "season": _int(p.get("SeasonNumber")),
                    "episode": _int(p.get("EpisodeNumber")), "year": None,
                    "ids": {"tvdb": str(p["Provider_tvdb"])} if p.get("Provider_tvdb") else {}}
        if kind == "movie":
            ids = {k: str(p[f]) for k, f in (("tmdb", "Provider_tmdb"), ("imdb", "Provider_imdb")) if p.get(f)}
            return {"kind": "movie", "title": p.get("Name"), "year": _int(p.get("Year")), "ids": ids}
        return None
    if source == "emby":
        event = str(p.get("Event") or "").lower()
        item = p.get("Item") or {}
        kind = str(item.get("Type") or "").lower()
        if event not in _PLAY_EVENTS["emby"]:
            return None
        if kind == "episode":
            return {"kind": "episode", "show": item.get("SeriesName"), "season": _int(item.get("ParentIndexNumber")),
                    "episode": _int(item.get("IndexNumber")), "year": None, "ids": {}}
        if kind == "movie":
            return {"kind": "movie", "title": item.get("Name"), "year": _int(item.get("ProductionYear")),
                    "ids": _ids_from_guids(item.get("ProviderIds"))}
        return None
    return None


def payload_from_body(body: bytes, content_type: str, form: Optional[Dict] = None) -> Dict:
    """Plex posts multipart with a ``payload`` field, Emby JSON or multipart ``data``, the others JSON."""
    if form:
        for key in ("payload", "data"):
            if form.get(key):
                try:
                    return json.loads(form[key])
                except (TypeError, ValueError):
                    pass
        return {}
    try:
        data = json.loads(body.decode("utf-8") or "{}")
        return data if isinstance(data, dict) else {}
    except (UnicodeDecodeError, ValueError):
        return {}


# ------------------------------------------------------------------ library

def _norm_title(text: Any) -> str:
    s = str(text or "").lower()
    s = re.sub(r"\(\d{4}\)\s*$", "", s)
    return re.sub(r"[^\w]+", "", s)


def _episode_key(name: str) -> Optional[Tuple[int, int]]:
    m = re.search(r"(?i)s(\d{1,3})\s*e(\d{1,4})", name)
    return (int(m.group(1)), int(m.group(2))) if m else None


def find_project(event: Dict) -> Optional[str]:
    """The project for the event's show or movie: by provider id where stored, else by title (and year)."""
    want_kind = "series" if event["kind"] == "episode" else "movie"
    title = event.get("show") if event["kind"] == "episode" else event.get("title")
    wanted = _norm_title(title)
    ids = event.get("ids") or {}
    require_provider_fields = bool(ids) or bool(event.get("year"))
    by_title: List[str] = []
    for meta in storage.list_playback_project_candidates(require_provider_fields=require_provider_fields):
        name = meta.get("name")
        if not name:
            continue
        kind = str(meta.get("arr_media_type") or meta.get("type") or "").lower()
        if kind and kind not in (want_kind, "episode" if want_kind == "series" else "movie"):
            if not (want_kind == "series" and kind in ("series", "show", "tv")):
                continue
        for key in ("tvdb", "tmdb", "imdb"):
            if ids.get(key) and str(meta.get(f"arr_{key}_id") or "") == str(ids[key]):
                return name
        if wanted and wanted in (_norm_title(meta.get("show_name")), _norm_title(name)):
            if event.get("year") and meta.get("arr_year") and int(meta["arr_year"]) != int(event["year"]):
                continue
            by_title.append(name)
    return by_title[0] if by_title else None


def episodes_to_queue(project: str, event: Dict, ahead: int) -> List[str]:
    """The episode being watched and the ``ahead`` that follow it in the project (across seasons)."""
    names = storage.list_episodes(project)
    if event["kind"] == "movie":
        return list(names)
    if event.get("season") is None or event.get("episode") is None:
        return []
    keyed = sorted(((k, n) for n in names if (k := _episode_key(n))), key=lambda kn: kn[0])
    current = (event["season"], event["episode"])
    picked = [n for k, n in keyed if k == current]
    picked += [n for k, n in keyed if k > current][:ahead]
    return picked


# ------------------------------------------------------------------ action

def _recently_handled(project: str, episode: str, now: float) -> bool:
    with _lock:
        for key, at in list(_seen.items()):
            if now - at > DEDUP_SECONDS:
                _seen.pop(key, None)
        key = (project.lower(), episode.lower())
        if key in _seen:
            return True
        _seen[key] = now
        return False


def _already_in_target_language(project_meta: Dict, config: Dict) -> bool:
    """The Autopilot's "Skip media whose original language is <target>" applies here too."""
    if not config.get("autopilot_skip_original_greek", True):
        return False
    original = project_meta.get("arr_original_language")
    if not original:
        return False
    from utils.language_codes import to_code
    return to_code(str(original)) == to_code(project_meta.get("target_language") or config.get("default_target_language") or "")


def handle(source: str, payload: Dict) -> Dict:
    """Act on one webhook payload. Returns what was done, for the webhook's answer and the log."""
    config = storage.load_global_config()
    if not config.get("playback_queue_enabled", False):
        return {"status": "ignored", "reason": "playback queueing is off (Settings › Automation)"}
    event = parse_event(source, payload)
    if not event:
        return {"status": "ignored", "reason": "not a playback start of an episode or movie"}
    project = find_project(event)
    if not project:
        return {"status": "ignored", "reason": "no matching show or movie in the library"}
    meta = storage.load_project_metadata(project) or {}
    if storage.resolve_project_priority(meta) == "ignored":
        return {"status": "ignored", "reason": "the show is marked Ignored", "project": project}
    if _already_in_target_language(meta, config):
        return {"status": "ignored", "reason": "the media is already in the target language", "project": project}

    from services import queue_service
    from utils import skip_marker
    from utils.translation_queue import PRIORITY_HIGH, PRIORITY_WEBHOOK

    ahead = max(0, min(MAX_AHEAD, int(config.get("playback_queue_ahead", 1) or 0)))
    queue = queue_service.TranslationQueue()   # the queue the rest of the app enqueues into
    now = time.time()
    done: Dict[str, List[str]] = {"queued": [], "moved_up": [], "skipped": []}
    for episode in episodes_to_queue(project, event, ahead):
        ep_meta = storage.load_episode_metadata(project, episode) or {}
        if storage.episode_has_target(ep_meta) and not storage.episode_translation_is_stale(ep_meta):
            continue
        if skip_marker.episode_skipped(ep_meta):
            done["skipped"].append(episode)
            continue
        if _recently_handled(project, episode, now):
            continue
        row = queue.find_item(project, episode)
        if row and row.get("status") in ("pending", "queued", "postponed", "paused_daily_limit"):
            queue.prioritize(row["id"], PRIORITY_HIGH)
            done["moved_up"].append(episode)
        elif row and row.get("status") == "running":
            continue
        elif storage.original_subtitle_exists(project, episode):
            item_id = queue_service.enqueue_translation(
                project, episode, PRIORITY_WEBHOOK,
                {**queue_service.translation_options_for(project), "requested_by": f"playback ({source})"})
            if item_id:
                queue.prioritize(item_id, PRIORITY_HIGH)
                done["queued"].append(episode)
    if done["queued"] or done["moved_up"]:
        logger.info("Playback on %s (%s): queued %s, moved up %s", project, source, done["queued"], done["moved_up"])
    return {"status": "ok", "project": project, **done}


def reset() -> None:
    """For tests."""
    with _lock:
        _seen.clear()
