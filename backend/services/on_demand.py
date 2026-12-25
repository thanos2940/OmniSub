"""
On-demand subtitle requests — "I want Greek subtitles for this, now".

MorpiceHub (the Plex front-end) calls this when a viewer asks for a subtitle
that does not exist yet. Everything downstream is the ordinary pipeline; this
module only decides, per episode, which entry point that episode needs:

  target already beside the file, or muxed in  -> nothing to do  ("available")
  source sidecar on disk (imported by the sync) -> translation queue
  no sidecar, but a usable muxed text track     -> extraction lane, chained into translation
  nothing to translate from                     -> "unavailable", with the reason

To make that decision it syncs only the requested episodes — importing a whole
500-episode series to translate one episode would be all cost. A brand-new
project comes out of that sync exactly as a scheduled sync would create it, and
its context guide and glossary are built by the first translation it runs
(``ensure_context`` -> services.project_bootstrap).

Requests are persisted (who asked, for what, what each episode got at request
time) but progress is always derived live from the queue and episode metadata —
see ``render``. There is no status column to drift away from what the worker did.
"""

import asyncio
import contextvars
import functools
import json
import logging
import os
import re
import unicodedata
import uuid
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Optional, Sequence, Tuple

from services.autopilot import media_inspect
from utils import metadata_index, on_demand_store, paths, storage
from utils.language_codes import LANG_CODES, to_code
from utils.translation_queue import (
    _DEFAULT_SUMMARY_COLUMNS,
    KIND_EXTRACTION,
    KIND_TRANSLATION,
    PRIORITY_BACKLOG,
    PRIORITY_MANUAL,
    TranslationQueue,
)

logger = logging.getLogger(__name__)

# Episode states a request can report.
ACTIVE_STATES = {"queued", "extracting", "translating", "paused"}
DONE_STATES = {"available", "completed"}
CANCELLABLE = ("pending", "queued", "running", "paused_daily_limit", "postponed")

# Bounded like the sync's own probes: ffprobe is a header read, but a season of
# them unbounded over SMB still saturates the link.
_PROBE_CONCURRENCY = 4
# Bounded title workers for library-wide "Translate all missing" scans so Arr
# servers and storage are not saturated.
_LIBRARY_SCAN_CONCURRENCY = 8
# A lookup probes containers only for small selections; beyond this it reports
# what the filesystem shows and leaves the probe to request time.
_LOOKUP_PROBE_LIMIT = 30


class OnDemandError(Exception):
    """A request that cannot proceed, with an HTTP status and a stable code the
    client can branch on (and localise) instead of parsing the message."""

    def __init__(self, status_code: int, code: str, message: str, extra: Optional[Dict] = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.extra = extra or {}


@dataclass
class MediaQuery:
    media_type: str                       # "movie" | "series"
    tmdb_id: Optional[int] = None
    tvdb_id: Optional[int] = None
    imdb_id: Optional[str] = None
    radarr_id: Optional[int] = None
    sonarr_id: Optional[int] = None
    title: Optional[str] = None
    year: Optional[int] = None
    season: Optional[int] = None
    seasons: List[int] = field(default_factory=list)
    episodes: List[int] = field(default_factory=list)
    language: Optional[str] = None
    # Translate again even where a target already exists (the viewer says it is bad).
    retranslate: bool = False


# Queue options of a retranslation: a full new translation (``force``), not resumed from
# translation memory or the old lines (``disable_tm``), whose export may replace a
# subtitle Omnisub did not write (episode mark ``replace_target_once``).
RETRANSLATE_OPTIONS = {"force": True, "translation_type": "original", "disable_tm": True, "retranslate": True}


@dataclass
class _Unit:
    """One episode (or the movie) a request covers."""
    episode_name: str
    season: Optional[int]
    episode: Optional[int]
    title: str
    has_file: bool
    import_metadata: Dict
    raw_media_path: str = ""


# ---------------------------------------------------------------------------
# Resolution: which library item, which episodes, which language
# ---------------------------------------------------------------------------

def _engine(config: Dict):
    from routers.integrations import _build_arr_engine
    # Never let a targeted pass fan out into probing the rest of the show: the
    # requested episodes are probed explicitly, with this request's own options.
    return _build_arr_engine(config, extract_embedded_ass=False)


def _language(config: Dict, requested: Optional[str]) -> Tuple[str, str]:
    """Resolve the requested language to (ISO code, display name)."""
    code = to_code(requested or config.get("default_target_language") or "Greek")
    name = next((n for n, c in LANG_CODES.items() if c == code), requested or code)
    return code, name


def _normalise_title(value: Optional[str]) -> str:
    text = unicodedata.normalize("NFKD", value or "").lower()
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return re.sub(r"[^\w]+", " ", text).strip()


def _match_library(items: List[Dict], q: MediaQuery) -> Optional[Dict]:
    """Pick one library item by external id, falling back to title (+year)."""
    for item in items:
        if q.imdb_id and item.get("imdbId") and item.get("imdbId") == q.imdb_id:
            return item
        if q.tmdb_id and item.get("tmdbId") and str(item.get("tmdbId")) == str(q.tmdb_id):
            return item
        if q.tvdb_id and item.get("tvdbId") and str(item.get("tvdbId")) == str(q.tvdb_id):
            return item

    if not q.title:
        return None
    wanted = _normalise_title(q.title)
    hits = [
        item for item in items
        if _normalise_title(item.get("title")) == wanted
        or any(_normalise_title(a.get("title")) == wanted for a in item.get("alternateTitles") or [])
    ]
    if q.year:
        hits = [h for h in hits if h.get("year") == q.year] or hits
    if len(hits) > 1 and not q.year:
        raise OnDemandError(
            409, "ambiguous",
            f"Several library titles match '{q.title}'. Pass a year or an id.",
            {"candidates": [{"title": h.get("title"), "year": h.get("year")} for h in hits[:5]]},
        )
    return hits[0] if hits else None


@dataclass
class _LibraryScanContext:
    """Shared read-only snapshot and prefetched Arr catalogs for a library-wide scan."""
    config: Dict
    engine: Any
    existing_projects: frozenset
    project_metas: Dict[str, Dict]
    radarr_movies: Optional[List[Dict]] = None
    radarr_by_id: Dict[int, Dict] = field(default_factory=dict)
    radarr_error: Optional[Exception] = None
    sonarr_series: Optional[List[Dict]] = None
    sonarr_by_id: Dict[int, Dict] = field(default_factory=dict)
    sonarr_error: Optional[Exception] = None


_library_scan_ctx: contextvars.ContextVar[Optional[_LibraryScanContext]] = contextvars.ContextVar(
    "_library_scan_ctx", default=None
)


def _index_by_id(items: List[Dict]) -> Dict[int, Dict]:
    """Index Arr catalog entries by integer ``id`` for O(1) lookup."""
    indexed: Dict[int, Dict] = {}
    for item in items:
        raw_id = item.get("id")
        if raw_id is None:
            continue
        try:
            indexed[int(raw_id)] = item
        except (ValueError, TypeError):
            continue
    return indexed


async def _resolve_movie(engine, q: MediaQuery) -> Optional[Dict]:
    from integrations.radarr import find_movie_by_tmdb, get_all_movies, get_movie
    cfg = engine.radarr
    if not (cfg and cfg.enabled and cfg.api_key):
        raise OnDemandError(503, "radarr_not_configured", "Radarr is not configured in Omnisub.")
    scan_ctx = _library_scan_ctx.get()
    if scan_ctx is not None:
        if scan_ctx.radarr_error is not None:
            raise scan_ctx.radarr_error
        if scan_ctx.radarr_movies is not None:
            if q.tmdb_id:
                for movie in scan_ctx.radarr_movies:
                    if movie.get("tmdbId") and str(movie.get("tmdbId")) == str(q.tmdb_id):
                        return movie
            if q.radarr_id:
                if movie := scan_ctx.radarr_by_id.get(int(q.radarr_id)):
                    return movie
            if q.imdb_id or q.title:
                return _match_library(scan_ctx.radarr_movies, q)
            return None
    if q.tmdb_id:
        if movie := await find_movie_by_tmdb(cfg, int(q.tmdb_id)):
            return movie
    if q.radarr_id:
        if movie := await get_movie(cfg, int(q.radarr_id)):
            return movie
    if q.imdb_id or q.title:
        return _match_library(await get_all_movies(cfg), q)
    return None


async def _resolve_series(engine, q: MediaQuery) -> Optional[Dict]:
    from integrations.sonarr import find_series_by_tvdb, get_all_series, get_series
    cfg = engine.sonarr
    if not (cfg and cfg.enabled and cfg.api_key):
        raise OnDemandError(503, "sonarr_not_configured", "Sonarr is not configured in Omnisub.")
    scan_ctx = _library_scan_ctx.get()
    if scan_ctx is not None:
        if scan_ctx.sonarr_error is not None:
            raise scan_ctx.sonarr_error
        if scan_ctx.sonarr_series is not None:
            if q.tvdb_id:
                for series in scan_ctx.sonarr_series:
                    if series.get("tvdbId") and str(series.get("tvdbId")) == str(q.tvdb_id):
                        return series
            if q.sonarr_id:
                if series := scan_ctx.sonarr_by_id.get(int(q.sonarr_id)):
                    return series
            if q.imdb_id or q.tmdb_id or q.title:
                return _match_library(scan_ctx.sonarr_series, q)
            return None
    if q.tvdb_id:
        if series := await find_series_by_tvdb(cfg, int(q.tvdb_id)):
            return series
    if q.sonarr_id:
        if series := await get_series(cfg, int(q.sonarr_id)):
            return series
    if q.imdb_id or q.tmdb_id or q.title:
        return _match_library(await get_all_series(cfg), q)
    return None


def _select_episodes(
    episodes: List[Dict],
    season: Optional[int],
    numbers: List[int],
    seasons: Optional[List[int]] = None,
) -> List[Dict]:
    target_seasons = sorted(set((seasons or []) + ([season] if season is not None else [])))
    if numbers:
        if not target_seasons:
            raise OnDemandError(400, "season_required", "Episode numbers need a season number.")
        if len(target_seasons) > 1:
            raise OnDemandError(400, "single_season_required", "Episode numbers require a single season.")
        wanted = set(numbers)
        chosen = [
            e for e in episodes
            if e.get("seasonNumber") == target_seasons[0] and e.get("episodeNumber") in wanted
        ]
    elif target_seasons:
        wanted_seasons = set(target_seasons)
        chosen = [e for e in episodes if e.get("seasonNumber") in wanted_seasons and e.get("hasFile")]
    else:
        # The whole show: every downloaded regular episode. Specials only on request.
        chosen = [e for e in episodes if e.get("hasFile") and (e.get("seasonNumber") or 0) > 0]
    return sorted(chosen, key=lambda e: (e.get("seasonNumber") or 0, e.get("episodeNumber") or 0))


async def _movie_units(
    engine, q: MediaQuery, *, known_project_name: Optional[str] = None
) -> Tuple[Dict, str, List[_Unit]]:
    from integrations.media_sync_engine import MediaSyncEngine, movie_project_name
    movie = await _resolve_movie(engine, q)
    if not movie:
        raise OnDemandError(404, "not_in_library", "This movie is not in the Radarr library.")
    if known_project_name is not None:
        project_name = known_project_name
    else:
        adopted = await asyncio.get_running_loop().run_in_executor(
            None, MediaSyncEngine._find_project_by_radarr_id, storage, movie.get("id")
        )
        project_name = movie_project_name(movie, adopted=adopted)
    movie_file = movie.get("movieFile") or {}
    unit = _Unit(
        episode_name=project_name,
        season=None,
        episode=None,
        title=movie.get("title") or project_name,
        has_file=bool(movie.get("hasFile") and movie_file.get("path")),
        import_metadata={"arr_radarr_id": movie.get("id")},
        raw_media_path=movie_file.get("path") or "",
    )
    return movie, project_name, [unit]


async def _series_units(engine, q: MediaQuery, *, require_selection: bool) -> Tuple[Dict, str, List[_Unit], List[Dict], Optional[List[Dict]]]:
    from integrations.media_sync_engine import make_episode_name, make_project_name
    from integrations.sonarr import get_episode_files, get_episodes
    series = await _resolve_series(engine, q)
    if not series:
        raise OnDemandError(404, "not_in_library", "This series is not in the Sonarr library.")
    episodes, raw_files = await asyncio.gather(
        get_episodes(engine.sonarr, series["id"]),
        get_episode_files(engine.sonarr, series["id"]),
    )
    if not episodes:
        raise OnDemandError(502, "arr_error", "Sonarr returned no episodes for this series.")

    chosen = _select_episodes(episodes, q.season, q.episodes, seasons=q.seasons)
    if not chosen and require_selection:
        raise OnDemandError(404, "no_episodes", "No matching downloaded episodes were found.")

    files = {}
    if any(e.get("hasFile") for e in chosen):
        files = {f.get("id"): f.get("path", "") for f in (raw_files or [])}

    units = []
    for ep in chosen:
        season, number = ep.get("seasonNumber", 0), ep.get("episodeNumber", 0)
        raw_path = ((ep.get("episodeFile") or {}).get("path")) or files.get(ep.get("episodeFileId"), "")
        units.append(_Unit(
            episode_name=make_episode_name(season, number),
            season=season,
            episode=number,
            title=ep.get("title") or "",
            has_file=bool(ep.get("hasFile") and raw_path),
            import_metadata={
                "arr_sonarr_episode_id": ep.get("id"),
                "episode_title": ep.get("title") or "",
                "season": season,
                "episode": number,
            },
            raw_media_path=raw_path,
        ))
    return series, make_project_name(series.get("title", "Unknown")), units, episodes, raw_files


# ---------------------------------------------------------------------------
# Inspection: what does this media file already have?
# ---------------------------------------------------------------------------

def _scanner_for(engine, lang_code: str):
    """The engine's scanner when it already targets this language, else one that does."""
    return media_inspect.scanner_for(engine, lang_code)


def _inspect_media(engine, media_path: str, lang_code: str, probe: bool,
                   dir_index: Optional[dict] = None, force_probe: bool = False,
                   dir_files: Optional[Sequence] = None) -> Dict:
    """Filesystem (+ optional container probe) facts for one media file. Blocking.

    ``force_probe`` also probes when a target sidecar exists — needed to know whether a
    retranslation has an embedded source to work from.
    """
    return media_inspect.inspect(
        media_path, target_code=lang_code, source_code=engine.source_lang_code,
        probe=probe, engine=engine, dir_index=dir_index, force_probe=force_probe,
        dir_files=dir_files,
    )


class _DirScanCache:
    """Per-operation cache of parent-directory scans (stem index + regular files).

    Scoped to a single lookup, request, or translate-missing call so subsequent
    operations always observe newly added or removed subtitle files on disk.
    """

    def __init__(self, engine, lang_code: str):
        self._scanner = _scanner_for(engine, lang_code)
        self._resolver = getattr(engine, "resolver", None)
        self._same_target_lang = (lang_code == engine.target_lang_code)
        self._cache: Dict[str, Tuple[Optional[dict], Optional[List[Path]], FrozenSet[str]]] = {}
        self._locks: Dict[str, asyncio.Lock] = {}

    @staticmethod
    def _dir_key(parent_dir: str) -> str:
        return os.path.normcase(str(Path(parent_dir)))

    @staticmethod
    def _build_norm_names(files: Optional[Sequence[Path]]) -> FrozenSet[str]:
        if not files:
            return frozenset()
        return frozenset(
            os.path.normcase(p.name if isinstance(p, Path) else Path(p).name)
            for p in files
        )

    def seed(self, parent_dir: str, dir_scan) -> None:
        """Seed the cache with a DirectoryScanResult already collected during sync.

        ``dir_scan.index`` is keyed to ``engine.scanner``'s target language, so it is
        only reused when ``lang_code == engine.target_lang_code``. ``dir_scan.files`` is
        language-independent and can always be reused when the directory is accessible.
        """
        if not parent_dir or dir_scan is None:
            return
        key = self._dir_key(parent_dir)
        if not dir_scan.accessible:
            self._cache[key] = (None, [], frozenset())
        elif self._same_target_lang:
            self._cache[key] = (dir_scan.index, dir_scan.files, self._build_norm_names(dir_scan.files))
        else:
            self._cache[key] = (None, dir_scan.files, self._build_norm_names(dir_scan.files))

    def _get_entry_sync(
        self, media_path: str
    ) -> Tuple[Optional[dict], Optional[List[Path]], FrozenSet[str]]:
        if not media_path:
            return None, None, frozenset()
        parent = str(Path(media_path).parent)
        key = self._dir_key(parent)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        scan = self._scanner.scan_directory(parent)
        value: Tuple[Optional[dict], Optional[List[Path]], FrozenSet[str]] = (
            (scan.index, scan.files, self._build_norm_names(scan.files))
            if scan.accessible
            else (None, [], frozenset())
        )
        self._cache[key] = value
        return value

    def get_sync(self, media_path: str) -> Tuple[Optional[dict], Optional[List[Path]]]:
        dir_index, dir_files, _ = self._get_entry_sync(media_path)
        return dir_index, dir_files

    async def _get_entry(
        self, media_path: str, loop: Optional[asyncio.AbstractEventLoop] = None
    ) -> Tuple[Optional[dict], Optional[List[Path]], FrozenSet[str]]:
        if not media_path:
            return None, None, frozenset()
        parent = str(Path(media_path).parent)
        key = self._dir_key(parent)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            cached = self._cache.get(key)
            if cached is not None:
                return cached
            active_loop = loop or asyncio.get_running_loop()
            scan = await active_loop.run_in_executor(None, self._scanner.scan_directory, parent)
            value: Tuple[Optional[dict], Optional[List[Path]], FrozenSet[str]] = (
                (scan.index, scan.files, self._build_norm_names(scan.files))
                if scan.accessible
                else (None, [], frozenset())
            )
            self._cache[key] = value
            return value

    async def get(
        self, media_path: str, loop: Optional[asyncio.AbstractEventLoop] = None
    ) -> Tuple[Optional[dict], Optional[List[Path]]]:
        dir_index, dir_files, _ = await self._get_entry(media_path, loop)
        return dir_index, dir_files

    def resolve_sync(
        self, raw_media_path: str
    ) -> Tuple[str, Optional[dict], Optional[List[Path]]]:
        """Resolve ``raw_media_path`` via prefix mapping + cached directory listing.

        Falls back to ``PathResolver.resolve`` only when no explicit prefix matches,
        the mapped parent folder is inaccessible, or the mapped filename is absent
        from the cached directory listing.
        """
        if not raw_media_path:
            return "", None, None
        mapped_path = self._resolver.map_prefix(raw_media_path) if self._resolver is not None else None
        dir_index: Optional[dict] = None
        dir_files: Optional[List[Path]] = None
        if mapped_path is not None:
            dir_index, dir_files, norm_names = self._get_entry_sync(mapped_path)
            if os.path.normcase(Path(mapped_path).name) in norm_names:
                return mapped_path, dir_index, dir_files
        resolved = self._resolver.resolve(raw_media_path) if self._resolver is not None else raw_media_path
        if mapped_path is not None and resolved == mapped_path:
            return resolved, dir_index, dir_files
        dir_index, dir_files, _ = self._get_entry_sync(resolved)
        return resolved, dir_index, dir_files

    async def resolve(
        self, raw_media_path: str, loop: Optional[asyncio.AbstractEventLoop] = None
    ) -> Tuple[str, Optional[dict], Optional[List[Path]]]:
        """Async variant of ``resolve_sync`` avoiding executor hops on cache hits."""
        if not raw_media_path:
            return "", None, None
        mapped_path = self._resolver.map_prefix(raw_media_path) if self._resolver is not None else None
        dir_index: Optional[dict] = None
        dir_files: Optional[List[Path]] = None
        if mapped_path is not None:
            dir_index, dir_files, norm_names = await self._get_entry(mapped_path, loop)
            if os.path.normcase(Path(mapped_path).name) in norm_names:
                return mapped_path, dir_index, dir_files
        active_loop = loop or asyncio.get_running_loop()
        if self._resolver is not None:
            resolved = await active_loop.run_in_executor(None, self._resolver.resolve, raw_media_path)
        else:
            resolved = raw_media_path
        if mapped_path is not None and resolved == mapped_path:
            return resolved, dir_index, dir_files
        dir_index, dir_files, _ = await self._get_entry(resolved, active_loop)
        return resolved, dir_index, dir_files


def _origin(info: Dict, ep_meta: Optional[Dict]) -> Optional[str]:
    """Who made the subtitle that is already there: ``omnisub``, ``other`` or ``embedded``."""
    from services.autopilot import ownership
    paths = info.get("target_paths") or []
    if info.get("has_target") or paths:
        return "omnisub" if any(ownership.is_ours(p, ep_meta) for p in paths) else "other"
    if info.get("embedded_target"):
        return "embedded"
    return None


def _mark_replace_target(project_name: str, episode_name: str) -> None:
    """Let this episode's next export replace the target that is there (see export_formatter)."""
    meta = storage.load_episode_metadata(project_name, episode_name) or {}
    meta["replace_target_once"] = True
    storage.save_episode_metadata(project_name, episode_name, meta)


def _lang_key(project_meta: Optional[Dict], lang_code: str) -> str:
    """Queue ``lang`` for this language: '' when it is the project's primary target."""
    primary = to_code((project_meta or {}).get("target_language") or "")
    return "" if not project_meta or primary == lang_code else lang_code


def _short_error(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    first = str(raw).strip().splitlines()[0] if str(raw).strip() else ""
    return first[:200] or None


# ---------------------------------------------------------------------------
# Live status
# ---------------------------------------------------------------------------

def _runner_progress(project_name: str, episode_name: str) -> Optional[int]:
    """Percentage of lines done of an episode an agent runner lane holds right now (None: no lane holds it)."""
    try:
        from services import agent_runner
        runner = agent_runner.current_runner()
        if runner is None:
            return None
        with runner.lock:
            lanes = [dict(v) for v in runner.lanes.values()]
    except Exception:
        return None
    for lane in lanes:
        if lane.get("project") == project_name and lane.get("episode") == episode_name and lane.get("units_total"):
            return round(100 * (lane.get("units_done") or 0) / lane["units_total"])
    return None


_AHEAD_RANK_SQL = "CASE WHEN priority = 10 THEN -3 WHEN priority = 1 THEN -2 ELSE priority END"
_SQLITE_IN_CHUNK = 500


@dataclass
class _RenderSnapshot:
    """Batched read of queue rows, pending ranks, fallback job_history logs, and episode target index."""

    items: Dict[Tuple[str, str, str, str], Dict] = field(default_factory=dict)
    ahead_by_id: Optional[Dict[str, int]] = field(default_factory=dict)
    job_history_logs: Dict[str, List[str]] = field(default_factory=dict)
    episode_targets: Dict[Tuple[str, str], Tuple[bool, Optional[str], Optional[str]]] = field(default_factory=dict)
    include_ahead: bool = True
    include_logs: bool = True

    def find_item(
        self,
        project_name: str,
        episode_name: str,
        lang: str = "",
        kind: str = KIND_TRANSLATION,
    ) -> Optional[Dict]:
        return self.items.get((project_name.lower(), episode_name.lower(), lang or "", kind))

    def ahead(self, row: Dict) -> Optional[int]:
        if not self.include_ahead or self.ahead_by_id is None:
            return None
        return self.ahead_by_id.get(row["id"])


def _needs_live_lookup(entry: Dict) -> bool:
    initial = entry.get("initial_state")
    return not (initial == "available" or (initial == "unavailable" and entry.get("retranslate")))


def _build_render_snapshot(
    queue: TranslationQueue,
    project_names: Sequence[str],
    *,
    include_ahead: bool = True,
    include_logs: bool = True,
) -> _RenderSnapshot:
    """Load queue rows, pending translation ranks, and fallback logs in batched SQLite queries."""
    seen_projects: Dict[str, str] = {}
    for name in project_names:
        if name:
            seen_projects.setdefault(name.lower(), name)
    unique_projects = list(seen_projects.values())
    if not unique_projects:
        return _RenderSnapshot(include_ahead=include_ahead, include_logs=include_logs)

    items: Dict[Tuple[str, str, str, str], Dict] = {}
    ahead_by_id: Optional[Dict[str, int]] = {} if include_ahead else None
    job_history_logs: Dict[str, List[str]] = {}

    select_sql = "*" if include_logs else ", ".join((*_DEFAULT_SUMMARY_COLUMNS, "options"))
    with queue._conn() as conn:
        for start in range(0, len(unique_projects), _SQLITE_IN_CHUNK):
            chunk = unique_projects[start:start + _SQLITE_IN_CHUNK]
            placeholders = ",".join("?" for _ in chunk)
            cursor = conn.execute(
                f"SELECT {select_sql} FROM translation_queue WHERE project_name COLLATE NOCASE IN ({placeholders})",
                chunk,
            )
            for row in cursor.fetchall():
                row_dict = dict(row)
                key = (
                    (row_dict.get("project_name") or "").lower(),
                    (row_dict.get("episode_name") or "").lower(),
                    row_dict.get("lang") or "",
                    row_dict.get("kind") or KIND_TRANSLATION,
                )
                items[key] = row_dict

        if include_ahead and any(
            item.get("kind") == KIND_TRANSLATION and item.get("status") in ("pending", "queued")
            for item in items.values()
        ):
            try:
                cursor = conn.execute(
                    f"SELECT id FROM translation_queue "
                    f"WHERE kind = ? AND status IN ('pending', 'queued') "
                    f"ORDER BY {_AHEAD_RANK_SQL} ASC, created_at ASC, rowid ASC",
                    (KIND_TRANSLATION,),
                )
                ahead_by_id = {row["id"]: idx for idx, row in enumerate(cursor.fetchall())}
            except Exception:
                ahead_by_id = None

        if include_logs and items:
            live_jobs = None
            try:
                from utils.jobs_manager import jobs as _jobs_manager
                live_jobs = _jobs_manager
            except Exception:
                live_jobs = None

            history_ids: List[str] = []
            seen_hist: set = set()
            for item in items.values():
                item_id = item.get("id")
                if not item_id:
                    continue
                job_id = f"bg_{item_id}"
                if job_id in seen_hist:
                    continue
                if live_jobs is not None:
                    try:
                        job = live_jobs.get(job_id)
                        if job is not None and job.logs:
                            continue
                    except Exception:
                        pass
                if _parse_log_lines(item.get("logs")):
                    continue
                seen_hist.add(job_id)
                history_ids.append(job_id)

            if history_ids:
                try:
                    for start in range(0, len(history_ids), _SQLITE_IN_CHUNK):
                        chunk = history_ids[start:start + _SQLITE_IN_CHUNK]
                        placeholders = ",".join("?" for _ in chunk)
                        cursor = conn.execute(
                            f"SELECT id, logs FROM job_history WHERE id IN ({placeholders})",
                            chunk,
                        )
                        for row in cursor.fetchall():
                            if row["logs"]:
                                job_history_logs[row["id"]] = _parse_log_lines(row["logs"])
                except Exception:
                    pass

    exact_projects = list(dict.fromkeys(name for name in project_names if name))
    episode_targets = metadata_index.get_episode_targets_by_projects(exact_projects)

    return _RenderSnapshot(
        items=items,
        ahead_by_id=ahead_by_id,
        job_history_logs=job_history_logs,
        episode_targets=episode_targets,
        include_ahead=include_ahead,
        include_logs=include_logs,
    )


def _ahead(queue: TranslationQueue, row: Dict) -> Optional[int]:
    """How many waiting translations come before this one in claim order (priority, then age, then insertion
    order for equal timestamps). Approximate: an item waiting for its retry time, or held back by a per-show limit,
    still counts."""
    rank = _AHEAD_RANK_SQL
    prio = row.get("priority")
    mine = -3 if prio == 10 else (-2 if prio == 1 else prio)
    created = row.get("created_at") or ""
    try:
        with queue._conn() as conn:
            return conn.execute(
                f"SELECT COUNT(*) FROM translation_queue WHERE kind = ? AND status IN ('pending', 'queued') AND id != ? "
                f"AND ({rank} < ? OR ({rank} = ? AND (created_at < ? OR (created_at = ? AND rowid < "
                f"(SELECT rowid FROM translation_queue WHERE id = ?)))))",
                (KIND_TRANSLATION, row["id"], mine, mine, created, created, row["id"])).fetchone()[0]
    except Exception:
        return None

def _parse_log_lines(raw) -> List[str]:
    if not raw:
        return []
    if isinstance(raw, list):
        return [str(line) for line in raw if line is not None]
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return [str(line) for line in parsed if line is not None]
        except Exception:
            pass
        return [line for line in raw.splitlines() if line.strip()]
    return []


def _collect_item_logs(
    queue: TranslationQueue,
    item: Optional[Dict],
    limit: int = 20,
    *,
    snapshot: Optional[_RenderSnapshot] = None,
) -> List[str]:
    """Collect recent log lines for a queue item from jobs_manager, translation_queue, or job_history."""
    if not item or not item.get("id"):
        return []
    if snapshot is not None and not snapshot.include_logs:
        return []
    item_id = item["id"]
    try:
        from utils.jobs_manager import jobs
        job = jobs.get(f"bg_{item_id}")
        if job is not None and job.logs:
            return [str(line) for line in job.logs[-limit:]]
    except Exception:
        pass

    lines = _parse_log_lines(item.get("logs"))
    if lines:
        return lines[-limit:]

    if snapshot is not None:
        cached = snapshot.job_history_logs.get(f"bg_{item_id}")
        return cached[-limit:] if cached else []

    try:
        with queue._conn() as conn:
            row = conn.execute(
                "SELECT logs FROM job_history WHERE id = ?",
                (f"bg_{item_id}",),
            ).fetchone()
            if row and row["logs"]:
                return _parse_log_lines(row["logs"])[-limit:]
    except Exception:
        pass
    return []


def _live_state(
    queue: TranslationQueue,
    project_name: str,
    entry: Dict,
    lang_key: str,
    *,
    request_cancelled: bool = False,
    snapshot: Optional[_RenderSnapshot] = None,
) -> Dict:
    """Current state of one requested episode, derived from queue + metadata."""
    initial = entry.get("initial_state")
    state, detail, progress = initial, entry.get("detail"), None
    if not _needs_live_lookup(entry):
        # A retranslation that could not start: the target on disk is the old one, not a result.
        return {"state": state, "detail": detail, "progress": None, "last_error": None, "logs": []}

    ep_name = entry["episode_name"]
    ep_meta: Optional[Dict] = None
    idx_entry = (
        snapshot.episode_targets.get((project_name, ep_name))
        if snapshot is not None and not lang_key
        else None
    )
    if idx_entry is not None:
        idx_has_target, src_fp, translated_fp = idx_entry
        is_stale = bool(translated_fp and src_fp and translated_fp != src_fp)
        has_target = bool(idx_has_target) and not is_stale
    else:
        try:
            ep_meta = storage.load_episode_metadata(project_name, ep_name)
        except ValueError:
            ep_meta = None
        meta_lang = lang_key or None
        has_target = bool(ep_meta) and storage.episode_has_target(ep_meta, meta_lang) \
            and not storage.episode_translation_is_stale(ep_meta, meta_lang)

    if snapshot is not None:
        tr = snapshot.find_item(project_name, ep_name, lang_key, KIND_TRANSLATION)
        ex = snapshot.find_item(project_name, ep_name, "", KIND_EXTRACTION)
    else:
        tr = queue.find_item(project_name, ep_name, lang_key, KIND_TRANSLATION)
        ex = queue.find_item(project_name, ep_name, "", KIND_EXTRACTION)
    if ex and not _chains_to(ex, lang_key):
        ex = None   # extracted for another language's translation (or none): not this language's progress

    retranslate = bool(entry.get("retranslate"))
    if retranslate and tr is not None and tr["status"] == "completed" \
            and (tr.get("completed_at") or "") < (entry.get("requested_at") or ""):
        tr = None  # the earlier translation's row, not this request's
    # For a retranslation the target on disk is the old one until this request's row completes.
    finished = tr["status"] == "completed" if tr is not None else not retranslate
    if has_target and finished:
        if ep_meta is None:
            try:
                ep_meta = storage.load_episode_metadata(project_name, ep_name)
            except ValueError:
                ep_meta = None
        target_path = (
            (((ep_meta or {}).get("arr_targets") or {}).get(lang_key) or {}).get("target_path")
            if lang_key else (ep_meta or {}).get("arr_target_path")
        )
        return {
            "state": "completed",
            "detail": Path(target_path).name if target_path else None,
            "progress": 100,
            "last_error": None,
            "logs": _collect_item_logs(queue, tr or ex, snapshot=snapshot),
        }

    if ex and ex["status"] in ("pending", "running"):
        err = _short_error(ex.get("last_error"))
        detail = err if ex.get("next_retry_at") else None
        ex_progress = None
        if ex["status"] == "running":
            try:
                from utils.jobs_manager import jobs
                job = jobs.get(f"bg_{ex['id']}")
                if job is not None:
                    ex_progress = round(float(job.progress or 0))
            except Exception:
                pass
        return {
            "state": "extracting",
            "detail": detail,
            "progress": ex_progress,
            "last_error": err,
            "logs": _collect_item_logs(queue, ex, snapshot=snapshot),
        }

    if tr:
        status = tr["status"]
        err = _short_error(tr.get("last_error"))
        logs = _collect_item_logs(queue, tr, snapshot=snapshot) or _collect_item_logs(queue, ex, snapshot=snapshot)
        if status in ("pending", "queued", "postponed"):
            state = "queued"
            detail = "postponed" if status == "postponed" else (err if tr.get("next_retry_at") else None)
            if status != "postponed":
                ahead = snapshot.ahead(tr) if snapshot is not None else _ahead(queue, tr)
                return {
                    "state": state,
                    "detail": detail,
                    "progress": None,
                    "ahead": ahead,
                    "queue_position": (int(ahead) + 1) if ahead is not None else None,
                    "last_error": err,
                    "logs": logs,
                }
        elif status == "running":
            state, detail = "translating", None
            try:
                from utils.jobs_manager import jobs
                job = jobs.get(f"bg_{tr['id']}")
                if job is not None:
                    progress = round(float(job.progress or 0))
            except Exception:
                pass
            if progress is None:   # the agent runner translates it: its lane counts the lines
                progress = _runner_progress(project_name, ep_name)
        elif status == "paused_daily_limit":
            state, detail = "paused", "daily_quota"
        elif status == "failed":
            state, detail = "failed", err
        elif status == "cancelled":
            state, detail = "cancelled", None
        elif status == "completed":
            state, detail, progress = "completed", None, 100
        return {
            "state": state,
            "detail": detail,
            "progress": progress,
            "last_error": err if status in ("failed", "pending", "paused_daily_limit", "postponed") else None,
            "logs": logs,
        }

    if ex and ex["status"] == "failed":
        err = _short_error(ex.get("last_error"))
        return {
            "state": "failed",
            "detail": err,
            "progress": None,
            "last_error": err,
            "logs": _collect_item_logs(queue, ex, snapshot=snapshot),
        }
    if ex and ex["status"] == "cancelled":
        return {
            "state": "cancelled",
            "detail": None,
            "progress": None,
            "last_error": None,
            "logs": _collect_item_logs(queue, ex, snapshot=snapshot),
        }
    if ex and ex["status"] == "completed":
        if request_cancelled:
            return {
                "state": "cancelled",
                "detail": "cancelled",
                "progress": None,
                "last_error": None,
                "logs": _collect_item_logs(queue, ex, snapshot=snapshot),
            }
        # Extracted for this language; its chained translation is being enqueued.
        return {
            "state": "queued",
            "detail": None,
            "progress": None,
            "last_error": None,
            "logs": _collect_item_logs(queue, ex, snapshot=snapshot),
        }
    if request_cancelled and state in ACTIVE_STATES:
        state = "cancelled"
        detail = "cancelled"
    return {"state": state, "detail": detail, "progress": progress, "last_error": None, "logs": []}


def _queue_position(queue: TranslationQueue, row: Dict) -> Optional[int]:
    """1-based place of a pending translation in the order the lanes take work."""
    ahead = _ahead(queue, row)
    return (int(ahead) + 1) if ahead is not None else None


def throughput() -> Dict:
    """Why queued work may not be moving right now, so a client can say "continues at HH:MM".

    ``reason``: ``quota`` (every model of the agent runner is paused, usually a used-up
    daily quota; ``paused_until`` is when the first comes back), ``paused`` (the owner
    paused translations), ``stopped`` (the agent engine is selected but its runner is not
    running), or None when work flows.
    """
    from datetime import datetime, timezone
    out: Dict = {"reason": None, "paused_until": None}
    try:
        config = storage.load_global_config() or {}
        if config.get("queue_worker_paused"):
            out["reason"] = "paused"
            return out
        from services import engine_policy
        if engine_policy.first(config) != "agent":
            return out
        from services import agent_runner
        runner = agent_runner.current_runner()
        if runner is None or not runner.enabled:
            out["reason"] = "stopped"
        else:
            import time
            now = time.time()
            with runner.lock:
                untils = [runner.pauses.get(m or "default", 0) for m in runner._models()]
            if untils and all(u > now for u in untils):
                out["reason"] = "quota"
                out["paused_until"] = datetime.fromtimestamp(min(untils), timezone.utc).isoformat()
        if out["reason"] and engine_policy.takes_queue("model", config) and engine_policy.model_available(config):
            out = {"reason": None, "paused_until": None}   # the Gemini API translates meanwhile (second engine)
    except Exception as e:
        logger.debug(f"Throughput unavailable: {e}")
    return out


def _chains_to(row: Dict, lang_key: str) -> bool:
    """An extraction that queues a translation into this language when it is done (``translate_after``)."""
    opts = row.get("options") or {}
    if isinstance(opts, str):
        try:
            opts = json.loads(opts or "{}") or {}
        except ValueError:
            return False
    after = opts.get("translate_after") if isinstance(opts, dict) else None
    return isinstance(after, dict) and (after.get("lang") or "") == (lang_key or "")


def _rollup(states: List[str]) -> str:
    if any(s in ACTIVE_STATES for s in states):
        return "in_progress"
    done = sum(1 for s in states if s in DONE_STATES)
    if states and done == len(states):
        return "completed"
    if done:
        return "partial"
    if "cancelled" in states and "failed" not in states:
        return "cancelled"
    if any(s in ("failed", "cancelled") for s in states):
        return "failed"
    return "unavailable"


def _detailed_stage(status: str, states: List[str]) -> str:
    if status != "in_progress":
        return status
    for candidate in ("translating", "extracting", "paused", "queued"):
        if candidate in states:
            return candidate
    return "queued"


def _overall_progress(status: str, episodes: List[Dict]) -> Optional[int]:
    if not episodes:
        return None
    if status == "completed":
        return 100
    if status in ("cancelled", "failed", "unavailable"):
        return 0
    weights: List[float] = []
    for ep in episodes:
        st = ep.get("state")
        if st in DONE_STATES:
            weights.append(100.0)
        elif st in ("translating", "extracting"):
            weights.append(float(ep.get("progress") or 0))
        elif st in ("queued", "paused"):
            weights.append(0.0)
    if not weights:
        return None
    return round(sum(weights) / len(weights))


def render(
    record: Dict,
    *,
    queue: Optional[TranslationQueue] = None,
    snapshot: Optional[_RenderSnapshot] = None,
    throughput_cache: Optional[Dict[str, Dict]] = None,
) -> Dict:
    """A stored request with every episode's live state."""
    if queue is None:
        queue = TranslationQueue(paths.DB_FILE)
    raw_episodes = record.get("episodes") or []
    if snapshot is None:
        project_names = [record["project_name"]] if any(_needs_live_lookup(e) for e in raw_episodes) else []
        snapshot = _build_render_snapshot(queue, project_names, include_ahead=True, include_logs=True)
    request_cancelled = bool(record.get("cancelled_at"))
    episodes = []
    aggregated_logs: List[str] = []
    multi = len(raw_episodes) > 1
    for entry in raw_episodes:
        live = _live_state(
            queue,
            record["project_name"],
            entry,
            record.get("lang_key") or "",
            request_cancelled=request_cancelled,
            snapshot=snapshot,
        )
        ep_row = {
            "episode_name": entry["episode_name"],
            "season": entry.get("season"),
            "episode": entry.get("episode"),
            "title": entry.get("title"),
            "retranslate": bool(entry.get("retranslate")),
            **live,
        }
        episodes.append(ep_row)
        for line in ep_row.get("logs") or []:
            aggregated_logs.append(f"[{entry['episode_name']}] {line}" if multi else line)
    states = [e["state"] for e in episodes]
    if request_cancelled and not any(s in ACTIVE_STATES for s in states):
        status = "cancelled"
    else:
        status = _rollup(states)
    stage = _detailed_stage(status, states)
    last_error = next(
        (
            e.get("last_error") or (e.get("detail") if e.get("state") == "failed" else None)
            for e in episodes
            if e.get("last_error") or e.get("state") == "failed"
        ),
        None,
    )
    if status == "in_progress":
        if throughput_cache is not None:
            if "value" not in throughput_cache:
                throughput_cache["value"] = throughput()
            throughput_info = dict(throughput_cache["value"])
        else:
            throughput_info = throughput()
    else:
        throughput_info = {"reason": None, "paused_until": None}
    return {
        "id": record["id"],
        "created_at": record["created_at"],
        "cancelled_at": record.get("cancelled_at"),
        "requested_by": record.get("requested_by"),
        "client": record.get("client"),
        "client_ref": record.get("client_ref"),
        "media_type": record["media_type"],
        "title": record["title"],
        "year": record.get("year"),
        "project_name": record["project_name"],
        "language": record["language"],
        # Stored per episode (the table has no column for it): any retranslated episode.
        "retranslate": any(e.get("retranslate") for e in raw_episodes),
        "status": status,
        "stage": stage,
        "progress": _overall_progress(status, episodes),
        "last_error": last_error,
        "error": last_error,
        "logs": aggregated_logs[-50:],
        "summary": dict(Counter(states)),
        "throughput": throughput_info,
        "episodes": episodes,
    }


def get_request(request_id: str) -> Optional[Dict]:
    record = on_demand_store.get(request_id)
    return render(record) if record else None


def _owner(row: Dict) -> Optional[str]:
    """The on-demand request a queue row's work belongs to (the last one that queued it), if any."""
    try:
        opts = json.loads(row.get("options") or "{}") if isinstance(row.get("options"), str) else (row.get("options") or {})
    except (TypeError, ValueError):
        return None
    if row.get("kind") == KIND_EXTRACTION:
        opts = ((opts.get("translate_after") or {}).get("options")) or {}
    return opts.get("on_demand_request_id")


_CANCEL_LOOKUP_COLUMNS = ("id", "project_name", "episode_name", "kind", "status", "options")


def cancel_request(request_id: str) -> Optional[Dict]:
    """Stop the work a request queued that has not finished: its waiting or running translations and extractions
    are cancelled (a runner lane on one lets go at once, nothing is saved for it). Work that belongs to another
    request since (a later request for the same episode took the queue row over), work queued by someone else,
    and everything already done stay as they are. The request as it stands now, or None for an unknown id."""
    from services.queue_service import cancel_items
    record = on_demand_store.get(request_id)
    if not record:
        return None
    queue = TranslationQueue(paths.DB_FILE)
    project_name = record["project_name"]
    lang_key = record.get("lang_key") or ""
    ep_pairs = [
        (project_name, entry["episode_name"])
        for entry in (record.get("episodes") or [])
        if entry.get("episode_name")
    ]
    lookup_maps: List[Dict[Tuple[str, str], Dict[str, Dict]]] = []
    if ep_pairs:
        if lang_key:
            lookup_maps.append(
                queue.find_items_by_episodes(
                    ep_pairs, lang=lang_key, kinds=(KIND_TRANSLATION,), columns=_CANCEL_LOOKUP_COLUMNS
                )
            )
            lookup_maps.append(
                queue.find_items_by_episodes(
                    ep_pairs, lang="", kinds=(KIND_EXTRACTION,), columns=_CANCEL_LOOKUP_COLUMNS
                )
            )
        else:
            lookup_maps.append(
                queue.find_items_by_episodes(
                    ep_pairs,
                    lang="",
                    kinds=(KIND_TRANSLATION, KIND_EXTRACTION),
                    columns=_CANCEL_LOOKUP_COLUMNS,
                )
            )
    to_cancel: Dict[str, Dict] = {}
    for by_ep in lookup_maps:
        for kind_map in by_ep.values():
            for row in kind_map.values():
                if row and row.get("status") in CANCELLABLE and _owner(row) == request_id:
                    to_cancel[str(row["id"])] = row
    cancelled = cancel_items(list(to_cancel), queue=queue, rows_by_id=to_cancel) if to_cancel else 0
    logger.info(f"On-demand request {request_id} cancelled: {cancelled} queue item(s) stopped.")
    updated = on_demand_store.mark_cancelled(request_id)
    return render(updated, queue=queue) if updated else None


def list_requests(limit: int = 50) -> List[Dict]:
    records = on_demand_store.list_recent(limit)
    if not records:
        return []
    queue = TranslationQueue(paths.DB_FILE)
    project_names = [
        r["project_name"]
        for r in records
        if any(_needs_live_lookup(e) for e in (r.get("episodes") or []))
    ]
    snapshot = _build_render_snapshot(queue, project_names, include_ahead=True, include_logs=True)
    throughput_cache: Dict[str, Dict] = {}
    return [
        render(r, queue=queue, snapshot=snapshot, throughput_cache=throughput_cache)
        for r in records
    ]


# ---------------------------------------------------------------------------
# Lookup (read-only)
# ---------------------------------------------------------------------------

async def lookup(q: MediaQuery) -> Dict:
    """What subtitles exist for a title, and what a request would do. No side effects."""
    loop = asyncio.get_running_loop()
    config = await loop.run_in_executor(None, storage.load_global_config)
    engine = _engine(config)
    lang_code, lang_name = _language(config, q.language)

    if q.media_type == "movie":
        movie, project_name, units = await _movie_units(engine, q)
        item = {"title": movie.get("title"), "year": movie.get("year")}
        all_episodes = []
    else:
        series, project_name, units, all_episodes, _ = await _series_units(engine, q, require_selection=False)
        item = {"title": series.get("title"), "year": series.get("year")}

    project_meta = await loop.run_in_executor(None, storage.load_project_metadata, project_name)
    lang_key = _lang_key(project_meta, lang_code)
    base = {
        "found": True,
        "media_type": q.media_type,
        **item,
        "language": lang_code,
        "language_name": lang_name,
        "project": {
            "name": project_name,
            "exists": bool(project_meta),
            "has_glossary": bool(((project_meta or {}).get("glossary") or {}).get("terms")),
            "has_context": bool(((project_meta or {}).get("context_guide") or "").strip()),
        },
        "extraction_enabled": bool(config.get("embedded_extraction_enabled", False)),
    }

    # A series asked about as a whole: per-season counts from the filesystem only.
    if q.media_type != "movie" and q.season is None and not q.seasons and not q.episodes:
        seasons: Dict[int, Dict] = {}
        for ep in all_episodes:
            number = ep.get("seasonNumber") or 0
            if number <= 0:
                continue
            seasons.setdefault(number, {"season": number, "episodes": 0, "downloaded": 0, "with_subtitle": 0})
            seasons[number]["episodes"] += 1
        dir_cache = _DirScanCache(engine, lang_code)

        def _count():
            for unit in units:
                media_path, dir_index, dir_files = dir_cache.resolve_sync(unit.raw_media_path)
                info = _inspect_media(
                    engine, media_path, lang_code, probe=False,
                    dir_index=dir_index, dir_files=dir_files,
                )
                row = seasons.get(unit.season)
                if row is None:
                    continue
                row["downloaded"] += 1
                if info["has_target"]:
                    row["with_subtitle"] += 1

        await loop.run_in_executor(None, _count)
        return {**base, "seasons": [seasons[k] for k in sorted(seasons)], "episodes": []}

    probe = len([u for u in units if u.has_file]) <= _LOOKUP_PROBE_LIMIT
    snapshot_projects = [project_name] if any(u.has_file for u in units) else []

    def _load_snapshot() -> Tuple[TranslationQueue, _RenderSnapshot]:
        q_db = TranslationQueue(paths.DB_FILE)
        snap = _build_render_snapshot(
            q_db,
            snapshot_projects,
            include_ahead=False,
            include_logs=False,
        )
        return q_db, snap

    queue, snapshot = await loop.run_in_executor(None, _load_snapshot)
    sem = asyncio.Semaphore(_PROBE_CONCURRENCY)
    dir_cache = _DirScanCache(engine, lang_code)

    async def describe(unit: _Unit) -> Dict:
        row = {
            "episode_name": unit.episode_name, "season": unit.season,
            "episode": unit.episode, "title": unit.title, "has_file": unit.has_file,
        }
        if not unit.has_file:
            return {**row, "state": "not_downloaded", "detail": None, "source": None}

        # Something already on its way wins over what the disk shows.
        live = await loop.run_in_executor(
            None,
            functools.partial(
                _live_state,
                queue,
                project_name,
                {"episode_name": unit.episode_name, "initial_state": None},
                lang_key,
                snapshot=snapshot,
            ),
        )
        if live["state"] in ACTIVE_STATES:
            return {**row, "state": "in_progress", "detail": live["state"], "progress": live["progress"], "source": None}

        origin = None
        async with sem:
            media_path, dir_index, dir_files = await dir_cache.resolve(unit.raw_media_path, loop)
            info = await loop.run_in_executor(
                None, _inspect_media, engine, media_path, lang_code, probe, dir_index, False, dir_files,
            )
            if info["has_target"] and probe and not info["has_source"]:
                # Whether a retranslation has anything to work from needs the container too.
                info = await loop.run_in_executor(
                    None, media_inspect.probe_into, info, media_path, lang_code, engine.source_lang_code, engine, True,
                )
            if info["has_target"] or info["embedded_target"]:
                def _resolve_origin() -> Optional[str]:
                    try:
                        ep_meta = storage.load_episode_metadata(project_name, unit.episode_name) if project_meta else None
                    except ValueError:
                        ep_meta = None
                    return _origin(info, ep_meta)

                origin = await loop.run_in_executor(None, _resolve_origin)
        if info["has_target"] or info["embedded_target"]:
            retranslatable = bool(info["has_source"] or info["embedded_source"]) or (
                None if not probe and info["embedded_source"] is None else False)
            existing = {"origin": origin, "retranslatable": retranslatable}
            if info["has_target"]:
                return {**row, "state": "available", "detail": info["target_file"], "source": None, **existing}
            return {**row, "state": "available", "detail": f"embedded_{info['embedded_target']}", "source": None,
                    **existing}
        if not info["reachable"]:
            return {**row, "state": "unavailable", "detail": "media_unreachable", "source": None}
        if info["has_source"]:
            return {**row, "state": "requestable", "detail": None, "source": "sidecar"}
        if info["embedded_source"]:
            return {**row, "state": "requestable", "detail": None, "source": "embedded"}
        if info["embedded_source"] is None and not probe:
            return {**row, "state": "requestable", "detail": None, "source": "unknown"}
        return {**row, "state": "unavailable", "detail": info["reason"], "source": None}

    rows = await asyncio.gather(*[describe(u) for u in units])
    return {**base, "episodes": list(rows), "summary": dict(Counter(r["state"] for r in rows))}


# ---------------------------------------------------------------------------
# Create
# ---------------------------------------------------------------------------

async def create_request(q: MediaQuery, requested_by: Optional[str] = None,
                         client: Optional[str] = None, client_ref: Optional[str] = None) -> Dict:
    """Sync the requested episodes, route each one into the pipeline, record the request."""
    from integrations.media_sync_engine import SyncResult
    from utils.srt_parser import parse_srt

    loop = asyncio.get_running_loop()
    config = await loop.run_in_executor(None, storage.load_global_config)
    engine = _engine(config)
    lang_code, lang_name = _language(config, q.language)
    request_id = uuid.uuid4().hex
    try:
        max_episodes = max(1, int(config.get("on_demand_max_episodes", 30) or 30))
    except (TypeError, ValueError):
        max_episodes = 30

    result = SyncResult()
    dir_scans: Dict[str, Any] = {}
    existing = set(await loop.run_in_executor(None, storage.list_projects))
    try:
        if q.media_type == "movie":
            movie, project_name, units = await _movie_units(engine, q)
            title, year = movie.get("title") or project_name, movie.get("year")
            if units[0].has_file:
                await engine._sync_movie(
                    movie, project_name, result, storage, parse_srt, existing,
                    dir_scans_out=dir_scans,
                )
        else:
            series, project_name, units, episodes, raw_files = await _series_units(engine, q, require_selection=True)
            title, year = series.get("title") or project_name, series.get("year")
            if len(units) > max_episodes:
                raise OnDemandError(
                    400, "too_many_episodes",
                    f"{len(units)} episodes requested; the limit per request is {max_episodes}.",
                    {"limit": max_episodes, "requested": len(units)},
                )
            wanted = {u.episode_name for u in units if u.has_file}
            if wanted:
                await engine._sync_series(
                    series, project_name, result, storage, parse_srt, existing, episode_filter=wanted,
                    episodes=episodes, episode_files=raw_files, dir_scans_out=dir_scans,
                )
    except OnDemandError:
        raise
    except PermissionError as e:
        raise OnDemandError(502, "arr_error", str(e))

    project_meta = await loop.run_in_executor(None, _reenable_project, project_name)
    lang_key = _lang_key(project_meta, lang_code)
    translation_options = {
        "target_language_name": lang_name,
        # The first translation in a fresh project builds its context guide and
        # glossary before translating (services.project_bootstrap).
        "ensure_context": True,
        "on_demand_request_id": request_id,
        "requested_by": requested_by,
    }

    sem = asyncio.Semaphore(_PROBE_CONCURRENCY)
    dir_cache = _DirScanCache(engine, lang_code)
    for parent_dir, dir_scan in dir_scans.items():
        dir_cache.seed(parent_dir, dir_scan)
    entries = await asyncio.gather(*[
        _route_unit(engine, config, project_name, unit, lang_code, lang_key, translation_options, result, sem,
                    retranslate=q.retranslate, dir_cache=dir_cache)
        for unit in units
    ])

    record = await loop.run_in_executor(None, on_demand_store.create, {
        "id": request_id,
        "requested_by": requested_by,
        "client": client,
        "client_ref": client_ref,
        "media_type": q.media_type,
        "title": title,
        "year": year,
        "project_name": project_name,
        "language": lang_code,
        "lang_key": lang_key,
        "episodes": list(entries),
    })
    dispositions = Counter(e["initial_state"] for e in entries)
    logger.info(
        f"On-demand {lang_code} subtitle request {request_id} from {requested_by or client or 'unknown'} "
        f"for {project_name}: {dict(dispositions)}"
    )
    return await loop.run_in_executor(None, render, record)


def _reenable_project(project_name: str) -> Optional[Dict]:
    """A title someone just asked for is, by definition, back in the library.

    A title the owner set to Ignored stays ignored: the request's own episodes are
    still queued (an explicit request is not automatic work), nothing else is."""
    meta = storage.load_project_metadata(project_name)
    if meta and meta.get("arr_disabled") and not meta.get("ignored_by_user"):
        meta["arr_disabled"] = False
        meta.pop("arr_disabled_at", None)
        storage.save_project_metadata(project_name, meta)
    return meta


async def _route_unit(engine, config: Dict, project_name: str, unit: _Unit, lang_code: str,
                      lang_key: str, translation_options: Dict, result, sem: asyncio.Semaphore,
                      priority: int = PRIORITY_MANUAL, retranslate: bool = False,
                      dir_cache: Optional[_DirScanCache] = None) -> Dict:
    """Send one episode down the right entry point; return its stored disposition.

    Shared by on-demand requests and "Translate missing" (``translate_missing``): the
    episode must already have an entry (the filtered sync creates it from the media file).

    ``retranslate``: an episode that already has the target is translated again from its
    source (``RETRANSLATE_OPTIONS``), and a target sidecar there is replaced on export. With
    no source to translate from it is reported ``unavailable`` / ``no_source_language`` and
    the existing subtitle is left alone. Episodes without a target route as usual.
    """
    entry = {
        "episode_name": unit.episode_name, "season": unit.season,
        "episode": unit.episode, "title": unit.title,
    }
    if not unit.has_file:
        return {**entry, "initial_state": "not_downloaded", "detail": None}

    loop = asyncio.get_running_loop()
    ep_meta = await loop.run_in_executor(None, storage.load_episode_metadata, project_name, unit.episode_name)
    media_path = (ep_meta or {}).get("arr_media_path")
    if not ep_meta or not media_path:
        return {**entry, "initial_state": "unavailable", "detail": "media_unreachable"}

    async with sem:
        if dir_cache is not None:
            dir_index, dir_files = await dir_cache.get(media_path, loop)
        else:
            dir_index, dir_files = None, None
        info = await loop.run_in_executor(
            None, _inspect_media, engine, media_path, lang_code, True, dir_index, retranslate, dir_files,
        )

    existing = info["has_target"] or info["embedded_target"]
    if existing and not retranslate:
        if info["has_target"]:
            return {**entry, "initial_state": "available", "detail": info["target_file"]}
        return {**entry, "initial_state": "available", "detail": f"embedded_{info['embedded_target']}"}

    if not existing:
        return await _route_to_pipeline(engine, config, project_name, unit, media_path, info, lang_key,
                                        translation_options, result, priority, entry)

    from datetime import datetime, timezone
    entry["retranslate"] = True
    entry["requested_at"] = datetime.now(timezone.utc).isoformat()
    options = {**translation_options, **RETRANSLATE_OPTIONS}
    routed = await _route_to_pipeline(engine, config, project_name, unit, media_path, info, lang_key,
                                      options, result, priority, entry)
    if routed["initial_state"] == "unavailable":
        return {**routed, "detail": "no_source_language"}
    if info["has_target"]:
        await loop.run_in_executor(None, _mark_replace_target, project_name, unit.episode_name)
    return routed


async def _route_to_pipeline(engine, config: Dict, project_name: str, unit: _Unit, media_path: str,
                             info: Dict, lang_key: str, translation_options: Dict, result, priority: int,
                             entry: Dict) -> Dict:
    """Queue translation (or extraction chained into it) for an episode that needs one."""
    from services.queue_service import enqueue_translation

    loop = asyncio.get_running_loop()
    has_imported_source = await loop.run_in_executor(
        None, storage.original_subtitle_exists, project_name, unit.episode_name
    )
    if has_imported_source:
        await loop.run_in_executor(
            None,
            functools.partial(
                enqueue_translation, project_name, unit.episode_name, priority, dict(translation_options), lang=lang_key
            ),
        )
        return {**entry, "initial_state": "queued", "detail": None}

    if not info["embedded_source"]:
        return {**entry, "initial_state": "unavailable", "detail": info["reason"] or "no_subtitles"}

    if config.get("embedded_extraction_enabled", False):
        extra_options = {
            "on_demand_request_id": translation_options.get("on_demand_request_id"),
            "translate_after": {"options": dict(translation_options), "lang": lang_key},
        }
        source_choice = info.get("source_choice")
        pre_probed_track = source_choice.get("track") if isinstance(source_choice, dict) else None
        if pre_probed_track is not None:
            queued = await loop.run_in_executor(
                None, engine._enqueue_extraction_track,
                project_name, unit.episode_name, media_path,
                pre_probed_track, info.get("candidates"), unit.import_metadata,
                priority, None, extra_options,
            )
        else:
            queued = await loop.run_in_executor(
                None, engine._probe_and_enqueue_extraction,
                project_name, unit.episode_name, media_path, unit.import_metadata,
                priority, result, None, extra_options,
            )
        if queued:
            return {**entry, "initial_state": "extracting", "detail": None}
        return {**entry, "initial_state": "unavailable", "detail": info["reason"] or "no_subtitles"}

    # The extraction lane is switched off; the translation worker extracts a muxed
    # track inline when an episode has no source (translation_item_worker).
    await loop.run_in_executor(
        None,
        functools.partial(
            enqueue_translation, project_name, unit.episode_name, priority, dict(translation_options), lang=lang_key
        ),
    )
    return {**entry, "initial_state": "queued", "detail": None}


# ---------------------------------------------------------------------------
# Timing fix: "the subtitles are 1.5 s early"
# ---------------------------------------------------------------------------

async def shift_subtitles(q: MediaQuery, offset_ms: int) -> Dict:
    """Move one episode's (or the movie's) target subtitles by ``offset_ms`` (positive = later).

    Every target-language sidecar beside the video is shifted on disk. For the ones Omnisub
    wrote, the offset is also stored on the episode (``timing_offset_ms``) so the next export
    (a retranslation, a re-export) keeps it — see ``services.subtitle_timing``.
    """
    from services import subtitle_timing
    from services.autopilot import ownership

    try:
        offset_ms = int(offset_ms)
    except (TypeError, ValueError):
        offset_ms = 0
    if not offset_ms or abs(offset_ms) > subtitle_timing.MAX_OFFSET_MS:
        raise OnDemandError(400, "bad_offset",
                            f"offset_ms must be non-zero and within ±{subtitle_timing.MAX_OFFSET_MS}.")

    loop = asyncio.get_running_loop()
    config = await loop.run_in_executor(None, storage.load_global_config)
    engine = _engine(config)
    lang_code, _ = _language(config, q.language)

    if q.media_type == "movie":
        _, project_name, units = await _movie_units(engine, q)
    else:
        if q.season is None or len(q.episodes) != 1:
            raise OnDemandError(400, "episode_required", "A timing fix is for one episode: give season and episode.")
        _, project_name, units, _, _ = await _series_units(engine, q, require_selection=True)
    unit = units[0]
    if not unit.has_file:
        raise OnDemandError(404, "not_downloaded", "This episode is not downloaded.")

    def _work() -> Dict:
        media_path = engine.resolver.resolve(unit.raw_media_path)
        if not Path(media_path).exists():
            raise OnDemandError(503, "media_unreachable", "The video file cannot be reached right now.")
        sidecars = [p for p in media_inspect.find_language_sidecars(media_path, lang_code)
                    if subtitle_timing.shiftable(p)]
        if not sidecars:
            raise OnDemandError(404, "no_target", "There is no subtitle file in this language to shift.")
        try:
            ep_meta = storage.load_episode_metadata(project_name, unit.episode_name)
        except ValueError:
            ep_meta = None

        shifted, failed, any_ours = [], [], False
        for path in sidecars:
            ours = ownership.is_ours(path, ep_meta)
            try:
                subtitle_timing.shift_file(path, offset_ms)
            except Exception as e:
                logger.warning(f"Timing fix: could not shift '{path}': {e}")
                failed.append(Path(path).name)
                continue
            if ours:
                ownership.register_file(path, project_name, unit.episode_name)  # still ours, new hash
                any_ours = True
            shifted.append(Path(path).name)
        if not shifted:
            raise OnDemandError(500, "shift_failed", "The subtitle file could not be changed.")

        total = None
        if any_ours and ep_meta is not None:
            total = int(ep_meta.get("timing_offset_ms") or 0) + offset_ms
            ep_meta["timing_offset_ms"] = total
            history = list(ep_meta.get("timing_offsets") or [])[-19:]
            from datetime import datetime, timezone
            history.append({"offset_ms": offset_ms, "at": datetime.now(timezone.utc).isoformat()})
            ep_meta["timing_offsets"] = history
            storage.save_episode_metadata(project_name, unit.episode_name, ep_meta)
        try:
            from services.plex_refresh import request_refresh
            request_refresh(Path(sidecars[0]))
        except Exception as e:
            logger.debug(f"Plex refresh after timing fix not requested: {e}")
        return {"files": shifted, "failed": failed, "total_offset_ms": total}

    outcome = await loop.run_in_executor(None, _work)
    logger.info(f"Timing fix {offset_ms:+d} ms on {project_name}/{unit.episode_name}: {outcome['files']}")
    return {
        "title": unit.title,
        "project_name": project_name,
        "episode_name": unit.episode_name,
        "season": unit.season,
        "episode": unit.episode,
        "language": lang_code,
        "offset_ms": offset_ms,
        **outcome,
    }


# ---------------------------------------------------------------------------
# "Translate missing" for one library title
# ---------------------------------------------------------------------------

_MAX_REPORTED_UNAVAILABLE = 50


async def translate_missing(project_name: str, priority: int = PRIORITY_BACKLOG,
                            include_imported: bool = True) -> Dict:
    """Queue every episode of a library title that has no translation yet.

    Episodes whose source subtitle is already imported go straight to the queue
    (``enqueue_missing_for_project``). For a Sonarr/Radarr title, the episodes Omnisub has
    never imported (no sidecar was ever there) get an entry created from the media file and
    are routed exactly like an on-demand request: a muxed text track goes to the extraction
    lane chained into translation, or to the translation queue when the lane is off (the
    runner and the model worker extract inline). Nothing usable is reported with its reason.
    The extraction and translation are queued for the title's primary language.

    Returns ``enqueued_count`` (queue items created) plus the counts ``queued_for_translation``,
    ``queued_for_extraction``, ``no_usable_source`` and ``already_available``;
    ``unavailable`` lists the episodes without a usable source and ``error`` says why the
    Sonarr/Radarr part could not run (the imported episodes are queued regardless).
    """
    from integrations.media_sync_engine import SyncResult
    from services.queue_service import enqueue_missing_for_project, translation_options_for
    from utils.srt_parser import parse_srt

    loop = asyncio.get_running_loop()
    scan_ctx = _library_scan_ctx.get()
    if scan_ctx is not None and project_name in scan_ctx.project_metas:
        meta = scan_ctx.project_metas[project_name]
    else:
        meta = await loop.run_in_executor(None, storage.load_project_metadata, project_name)
    if not meta:
        raise OnDemandError(404, "project_not_found", f"Project '{project_name}' not found.")

    queued = (await loop.run_in_executor(None, enqueue_missing_for_project, project_name, priority)
              if include_imported else [])
    report: Dict = {
        "status": "success", "project": project_name,
        "queued_for_translation": len([q for q in queued if q]), "queued_for_extraction": 0,
        "no_usable_source": 0, "already_available": 0, "unavailable": [],
    }

    is_movie = (meta.get("arr_media_type") or meta.get("type")) == "movie"
    has_arr_id = meta.get("arr_radarr_id") if is_movie else meta.get("arr_sonarr_id")
    if meta.get("arr_disabled") or not (meta.get("arr_source") or has_arr_id):
        report["enqueued_count"] = report["queued_for_translation"]
        return report

    if scan_ctx is not None:
        config = scan_ctx.config
        engine = scan_ctx.engine
    else:
        config = await loop.run_in_executor(None, storage.load_global_config)
        engine = _engine(config)
    try:
        if is_movie:
            query = MediaQuery(media_type="movie", radarr_id=meta.get("arr_radarr_id"), title=meta.get("show_name"))
            movie, _, units = await _movie_units(engine, query, known_project_name=project_name)
            for unit in units:
                unit.episode_name = project_name
        else:
            query = MediaQuery(media_type="series", sonarr_id=meta.get("arr_sonarr_id"), title=meta.get("show_name"))
            series, _, units, episodes, raw_files = await _series_units(engine, query, require_selection=False)
        file_units = [u for u in units if u.has_file]
        if file_units:
            missing_names = await loop.run_in_executor(
                None,
                storage.missing_original_subtitles,
                project_name,
                [u.episode_name for u in file_units],
            )
            pending = [u for u in file_units if u.episode_name in missing_names]
        else:
            pending = []

        entries = []
        if pending:
            sync_result = SyncResult()
            dir_scans: Dict[str, Any] = {}
            existing = (
                set(scan_ctx.existing_projects)
                if scan_ctx is not None
                else set(await loop.run_in_executor(None, storage.list_projects))
            )
            if is_movie:
                await engine._sync_movie(
                    movie, project_name, sync_result, storage, parse_srt, existing,
                    dir_scans_out=dir_scans,
                )
            else:
                await engine._sync_series(
                    series, project_name, sync_result, storage, parse_srt, existing,
                    episode_filter={u.episode_name for u in pending},
                    episodes=episodes, episode_files=raw_files, dir_scans_out=dir_scans,
                )
            fresh = await loop.run_in_executor(None, storage.load_project_metadata, project_name) or meta
            lang_code, lang_name = _language(config, fresh.get("target_language"))
            lang_key = _lang_key(fresh, lang_code)
            base_options = await loop.run_in_executor(None, translation_options_for, project_name)
            options = {**{k: v for k, v in base_options.items() if v is not None},
                       "target_language_name": lang_name, "ensure_context": True}
            sem = asyncio.Semaphore(_PROBE_CONCURRENCY)
            dir_cache = _DirScanCache(engine, lang_code)
            for parent_dir, dir_scan in dir_scans.items():
                dir_cache.seed(parent_dir, dir_scan)
            entries = await asyncio.gather(*[
                _route_unit(engine, config, project_name, unit, lang_code, lang_key, options, sync_result, sem,
                            priority, dir_cache=dir_cache)
                for unit in pending
            ])
    except OnDemandError as e:
        report["error"] = e.message
    except Exception as e:
        logger.warning(f"Translate missing for '{project_name}' could not read Sonarr/Radarr: {e}")
        report["error"] = f"Sonarr/Radarr could not be read: {e}"
    else:
        for entry in entries:
            state = entry["initial_state"]
            if state == "queued":
                report["queued_for_translation"] += 1
            elif state == "extracting":
                report["queued_for_extraction"] += 1
            elif state == "available":
                report["already_available"] += 1
            else:
                report["no_usable_source"] += 1
                if len(report["unavailable"]) < _MAX_REPORTED_UNAVAILABLE:
                    report["unavailable"].append({"episode": entry["episode_name"], "reason": entry.get("detail")})
    report["enqueued_count"] = report["queued_for_translation"] + report["queued_for_extraction"]
    return report


# ---------------------------------------------------------------------------
# "Translate all missing" for the whole library
# ---------------------------------------------------------------------------

_library_job_id: Optional[str] = None


def library_job_running() -> Optional[str]:
    """The id of the library-wide "translate missing" job while it runs, else None."""
    from utils.jobs_manager import jobs
    job = jobs.get(_library_job_id) if _library_job_id else None
    return _library_job_id if job is not None and job.status in ("pending", "running") else None


def start_library_job() -> str:
    """Create the job the library-wide "translate missing" reports to (single flight: the running one
    is returned while it lasts). Run it with ``translate_missing_library(job_id)``."""
    global _library_job_id
    from utils.jobs_manager import create_job
    running = library_job_running()
    if running:
        return running
    _library_job_id = create_job("translate_missing_library")
    return _library_job_id


async def translate_missing_library(job_id: str, priority: int = PRIORITY_BACKLOG) -> Dict:
    """The part of "Translate all missing" that scans every Sonarr/Radarr title for episodes
    Omnisub has never imported (their subtitle only exists inside the video) and routes them to
    extraction and translation like ``translate_missing`` does. The episodes with an imported source
    were queued already by the caller."""
    from integrations import radarr, sonarr
    from utils.jobs_manager import update_job

    loop = asyncio.get_running_loop()

    def _load_snapshot():
        cfg = storage.load_global_config()
        all_names = storage.list_projects()
        active_titles: List[str] = []
        metas: Dict[str, Dict] = {}
        for name in all_names:
            meta = storage.load_project_metadata(name) or {}
            if meta.get("arr_source") and not meta.get("arr_disabled"):
                active_titles.append(name)
                metas[name] = meta
        return cfg, frozenset(all_names), active_titles, metas

    config, existing_projects, titles, project_metas = await loop.run_in_executor(None, _load_snapshot)
    totals = {"titles": len(titles), "queued_for_translation": 0, "queued_for_extraction": 0,
              "no_usable_source": 0, "errors": 0}
    update_job(job_id, status="running", progress=0.0,
               message=f"Looking for episodes with their subtitle inside the video in {len(titles)} titles")

    if titles:
        engine = _engine(config)
        scan_ctx = _LibraryScanContext(
            config=config,
            engine=engine,
            existing_projects=existing_projects,
            project_metas=project_metas,
        )

        has_movies = any(
            (project_metas[t].get("arr_media_type") or project_metas[t].get("type")) == "movie"
            for t in titles
        )
        has_series = any(
            (project_metas[t].get("arr_media_type") or project_metas[t].get("type")) != "movie"
            for t in titles
        )

        async def _prefetch_radarr() -> None:
            try:
                movies = await radarr.get_all_movies(engine.radarr) or []
                scan_ctx.radarr_movies = movies
                scan_ctx.radarr_by_id = _index_by_id(movies)
            except Exception as e:
                scan_ctx.radarr_error = e

        async def _prefetch_sonarr() -> None:
            try:
                series_list = await sonarr.get_all_series(engine.sonarr) or []
                scan_ctx.sonarr_series = series_list
                scan_ctx.sonarr_by_id = _index_by_id(series_list)
            except Exception as e:
                scan_ctx.sonarr_error = e

        prefetch_tasks = []
        if has_movies and engine.radarr and engine.radarr.enabled and engine.radarr.api_key:
            prefetch_tasks.append(_prefetch_radarr())
        if has_series and engine.sonarr and engine.sonarr.enabled and engine.sonarr.api_key:
            prefetch_tasks.append(_prefetch_sonarr())
        if prefetch_tasks:
            await asyncio.gather(*prefetch_tasks)

        sem = asyncio.Semaphore(_LIBRARY_SCAN_CONCURRENCY)
        completed = 0

        async def _scan_title(name: str) -> None:
            nonlocal completed
            async with sem:
                try:
                    report = await translate_missing(name, priority=priority, include_imported=False)
                except Exception as e:  # one title must never stop the rest
                    report = {"error": str(e)}
            completed += 1
            for key in ("queued_for_translation", "queued_for_extraction", "no_usable_source"):
                totals[key] += int(report.get(key) or 0)
            if report.get("error"):
                totals["errors"] += 1
                update_job(job_id, log=f"{name}: {report['error']}")
            update_job(job_id, progress=round(100.0 * completed / max(1, len(titles)), 1),
                       message=f"{completed}/{len(titles)} titles checked; {totals['queued_for_extraction']} episodes "
                               f"sent to extraction, {totals['queued_for_translation']} to translation")

        token = _library_scan_ctx.set(scan_ctx)
        try:
            await asyncio.gather(*[_scan_title(name) for name in titles])
        finally:
            _library_scan_ctx.reset(token)

    update_job(job_id, status="completed", progress=100.0, result=totals,
               message=f"Checked {len(titles)} titles: {totals['queued_for_extraction']} episodes sent to "
                       f"extraction, {totals['queued_for_translation']} to translation, "
                       f"{totals['no_usable_source']} without a usable subtitle")
    return totals


def capabilities() -> Dict:
    """What this Omnisub can do for on-demand requests — the client's health check."""
    from integrations import embedded_subs
    config = storage.load_global_config()
    code, name = _language(config, None)
    from services import engine_policy
    engine = engine_policy.first(config)
    runner = None
    if engine_policy.runner_needed(config):   # whether the runner takes the queue now: a client can say why a request waits
        from services import agent_runner
        current = agent_runner.current_runner()
        runner = current.status if current is not None else "stopped"
    return {
        "sonarr": bool(config.get("sonarr_enabled") and config.get("sonarr_api_key")),
        "radarr": bool(config.get("radarr_enabled") and config.get("radarr_api_key")),
        "extraction_enabled": bool(config.get("embedded_extraction_enabled", False)),
        "ffmpeg": bool(embedded_subs.resolve_tools(config)),
        "default_language": code,
        "default_language_name": name,
        "max_episodes": int(config.get("on_demand_max_episodes", 30) or 30),
        "engine": engine,
        "second_engine": engine_policy.second_mode(config),
        "paused": bool(config.get("queue_worker_paused", False)),
        "runner": runner,
        # Features newer than the first version of this API, for clients to check.
        "retranslate": True,
        "timing_fix": True,
    }
