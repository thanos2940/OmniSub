"""Follows Sonarr and Radarr like Bazarr does (docs/PLAN_autopilot.md 4.4).

Three ways in, all landing in the same store and deduplicated by ``(source, arr_file_id)``:
history polling (``poll_once``), the library walk (``reconcile_once``) and webhooks
(``ingest_webhook``). Each source fails and backs off on its own.
"""

import asyncio
from collections import OrderedDict
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from integrations import radarr as radarr_api
from integrations import sonarr as sonarr_api
from services.autopilot import language, media_inspect
from services.autopilot.config import AutopilotSettings
from services.autopilot.store import AutopilotStore, iso_utc, parse_iso
from utils import storage

logger = logging.getLogger(__name__)

SOURCES = ("sonarr", "radarr")
EVENT_TYPES = {
    "sonarr": ("downloadFolderImported", "episodeFileRenamed", "episodeFileDeleted"),
    "radarr": ("downloadFolderImported", "movieFileRenamed", "movieFileDeleted"),
}
_IMPORTED = "downloadFolderImported"
_RENAMED = ("episodefilerenamed", "moviefilerenamed")
_DELETED = ("episodefiledeleted", "moviefiledeleted")

BACKOFF_SECONDS = (60, 120, 300, 600)
# A record that keeps failing to resolve (say, its episode was removed from Sonarr) is
# given up on after this many polls instead of blocking the cursor forever.
MAX_RECORD_ATTEMPTS = 5
MEDIA_INFO_TTL_SECONDS = 300
MEDIA_INFO_CACHE_MAX = 2048
SONARR_RECONCILE_CONCURRENCY = 8
RECONCILE_IO_CONCURRENCY = 8
LIVE_STATES = ("waiting", "checking", "extracting", "translating", "no_source", "failed")
CANCEL_STATES = ("waiting", "checking", "extracting", "translating")
_UNSET = object()


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _lowest_episode(episodes: List[Dict]) -> Dict:
    return min(episodes, key=lambda e: (e.get("seasonNumber") or 0, e.get("episodeNumber") or 0))


class _SourceState:
    def __init__(self) -> None:
        self.configured = False
        self.ok: Optional[bool] = None
        self.since: Optional[str] = None
        self.error: Optional[str] = None
        self.fail_count = 0
        self.next_try: Optional[datetime] = None


class _ReconcileContext:
    """Short-lived per-pass caches scoped strictly to a single ``reconcile_once`` call."""

    def __init__(
        self,
        cfg: Dict,
        radarr_id_to_project: Dict[str, str],
        ignored_projects: Set[str],
        project_target_codes: Dict[str, str],
        default_target_code: str,
        source_lang_code: str,
        *,
        items_by_file: Optional[Dict[Tuple[str, int], Dict[str, Any]]] = None,
        items_by_media_no_file: Optional[Dict[Tuple[str, Optional[int]], Dict[str, Any]]] = None,
        has_store_index: bool = False,
    ) -> None:
        self.cfg = cfg
        self.radarr_id_to_project = radarr_id_to_project
        self.ignored_projects = ignored_projects
        self.project_target_codes = project_target_codes
        self.default_target_code = default_target_code
        self.source_lang_code = source_lang_code
        self.has_store_index = has_store_index
        self._items_by_file: Dict[Tuple[str, int], Dict[str, Any]] = items_by_file if items_by_file is not None else {}
        self._items_by_media_no_file: Dict[Tuple[str, Optional[int]], Dict[str, Any]] = (
            items_by_media_no_file if items_by_media_no_file is not None else {}
        )
        self._lock = threading.Lock()
        self._dir_locks: Dict[str, threading.Lock] = {}
        self._dir_files: Dict[str, Optional[List[Path]]] = {}
        self._dir_file_names: Dict[str, Set[str]] = {}
        self._dir_sidecars: Dict[str, Optional[media_inspect.SortedSidecars]] = {}
        self._dir_indexes: Dict[str, Dict] = {}
        self._scanner = None
        from integrations.path_resolver import PathResolver
        self._path_resolver = PathResolver(cfg.get("arr_path_mappings", []))

    @classmethod
    def build(
        cls,
        cfg: Dict,
        *,
        load_projects: bool = True,
        store: Optional[AutopilotStore] = None,
    ) -> "_ReconcileContext":
        from utils.language_codes import to_code
        radarr_id_to_project: Dict[str, str] = {}
        ignored_projects: Set[str] = set()
        project_target_codes: Dict[str, str] = {}
        if load_projects:
            try:
                summaries = storage.list_project_summaries() or []
            except Exception as e:
                logger.warning(f"Could not list project summaries during reconcile: {e}")
                summaries = []
            for summary in summaries:
                if not isinstance(summary, dict):
                    continue
                p_name = summary.get("name")
                if not p_name:
                    continue
                rid = summary.get("arr_radarr_id")
                if rid is not None:
                    radarr_id_to_project.setdefault(str(rid), p_name)
                try:
                    if storage.resolve_project_priority(summary) == "ignored":
                        ignored_projects.add(p_name)
                except Exception:
                    pass
                target_lang = summary.get("target_language")
                if target_lang:
                    project_target_codes[p_name] = to_code(target_lang)
        items_by_file: Dict[Tuple[str, int], Dict[str, Any]] = {}
        items_by_media_no_file: Dict[Tuple[str, Optional[int]], Dict[str, Any]] = {}
        has_store_index = False
        if store is not None:
            for row in store.list_lookup_keys():
                if row["arr_file_id"] is not None:
                    items_by_file[(row["source"], row["arr_file_id"])] = row
                else:
                    items_by_media_no_file.setdefault((row["source"], row["arr_item_id"]), row)
            has_store_index = True
        default_target_code = language.default_target(cfg)[0]
        source_lang_code = cfg.get("arr_source_language") or "en"
        return cls(
            cfg=cfg,
            radarr_id_to_project=radarr_id_to_project,
            ignored_projects=ignored_projects,
            project_target_codes=project_target_codes,
            default_target_code=default_target_code,
            source_lang_code=source_lang_code,
            items_by_file=items_by_file,
            items_by_media_no_file=items_by_media_no_file,
            has_store_index=has_store_index,
        )

    def find_item(
        self,
        source: str,
        arr_item_id: Optional[int],
        arr_file_id: Optional[int],
    ) -> Optional[Dict[str, Any]]:
        """Look up an item from the pass-scoped store index."""
        with self._lock:
            if arr_file_id is not None:
                return self._items_by_file.get((source, arr_file_id))
            return self._items_by_media_no_file.get((source, arr_item_id))

    def record_item(self, item: Dict[str, Any]) -> None:
        """Update the pass-scoped store index after an in-pass insert or state transition."""
        entry = {
            "id": item["id"],
            "source": item["source"],
            "arr_item_id": item.get("arr_item_id"),
            "arr_file_id": item.get("arr_file_id"),
            "state": item["state"],
        }
        with self._lock:
            if entry["arr_file_id"] is not None:
                self._items_by_file[(entry["source"], entry["arr_file_id"])] = entry
            else:
                self._items_by_media_no_file[(entry["source"], entry["arr_item_id"])] = entry

    def is_project_ignored(self, project_name: Optional[str]) -> bool:
        return bool(project_name and project_name in self.ignored_projects)

    def target_code(self, project_name: Optional[str]) -> str:
        if project_name and project_name in self.project_target_codes:
            return self.project_target_codes[project_name]
        return self.default_target_code

    def resolve_path(self, raw_path: str) -> str:
        """Resolve a remote *arr path using the pass-scoped PathResolver."""
        if not raw_path:
            return raw_path
        with self._lock:
            return self._path_resolver.resolve(raw_path)

    def try_cached_resolve_and_exists(self, raw_path: str) -> Tuple[bool, str, bool]:
        """Non-blocking fast path when ``map_prefix()`` hits an already-cached parent directory.

        Returns ``(hit, mapped_path, True)`` when the mapped file is present in the cached
        directory snapshot, or ``(False, raw_path, False)`` when directory listing or fallback
        resolution is still required.
        """
        if not raw_path:
            return True, raw_path, False
        mapped_path = self._path_resolver.map_prefix(raw_path)
        if mapped_path is None:
            return False, raw_path, False
        media = Path(mapped_path)
        key = self._dir_key(media.parent)
        with self._lock:
            names = self._dir_file_names.get(key)
        if names is not None and os.path.normcase(media.name) in names:
            return True, mapped_path, True
        return False, raw_path, False

    def resolve_and_check_exists(self, raw_path: str) -> Tuple[str, bool]:
        """Resolve ``raw_path`` and check existence via the per-pass directory snapshot.

        Calls pure-string ``PathResolver.map_prefix()`` without acquiring ``self._lock`` and
        checks ``media_exists(mapped_path)``. Falls back to ``resolve_path()`` only when no
        explicit prefix matched or the mapped file is absent from the cached directory listing.
        """
        if not raw_path:
            return raw_path, False
        mapped_path = self._path_resolver.map_prefix(raw_path)
        if mapped_path is not None and self.media_exists(mapped_path):
            return mapped_path, True
        resolved = self.resolve_path(raw_path)
        if resolved == mapped_path:
            return resolved, False
        return resolved, self.media_exists(resolved)

    @staticmethod
    def _dir_key(parent: Path) -> str:
        return os.path.normcase(os.path.normpath(str(parent)))

    def _get_dir_lock(self, key: str) -> threading.Lock:
        with self._lock:
            lock = self._dir_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._dir_locks[key] = lock
            return lock

    def get_dir_files(self, media_path: str) -> Optional[List[Path]]:
        """List ``Path(media_path).parent`` at most once per reconcile pass."""
        parent = Path(media_path).parent
        key = self._dir_key(parent)
        with self._lock:
            if key in self._dir_files:
                return self._dir_files[key]
            dir_lock = self._dir_locks.get(key)
            if dir_lock is None:
                dir_lock = threading.Lock()
                self._dir_locks[key] = dir_lock
        with dir_lock:
            with self._lock:
                if key in self._dir_files:
                    return self._dir_files[key]
            try:
                files = media_inspect._list_dir_files(parent)
                names = {os.path.normcase(f.name) for f in files}
                sidecars = media_inspect.build_sorted_sidecars(files)
            except OSError as e:
                logger.debug(f"Could not list {parent}: {e}")
                files = None
                names = set()
                sidecars = None
            with self._lock:
                self._dir_files[key] = files
                self._dir_file_names[key] = names
                self._dir_sidecars[key] = sidecars
            return files

    def get_cached_dir_sidecars(self, media_path: str) -> Tuple[bool, Optional[media_inspect.SortedSidecars]]:
        """Return ``(hit, sidecars)`` from the per-pass cache without performing filesystem I/O."""
        key = self._dir_key(Path(media_path).parent)
        with self._lock:
            if key in self._dir_sidecars:
                return True, self._dir_sidecars[key]
        return False, None

    def get_dir_sidecars(self, media_path: str) -> Optional[media_inspect.SortedSidecars]:
        """Return the pre-filtered, pre-sorted sidecar snapshot for ``Path(media_path).parent``."""
        hit, sidecars = self.get_cached_dir_sidecars(media_path)
        if hit:
            return sidecars
        self.get_dir_files(media_path)
        _, sidecars = self.get_cached_dir_sidecars(media_path)
        return sidecars

    def media_exists(self, media_path: str) -> bool:
        """Check whether ``media_path`` exists using the per-pass parent directory cache."""
        if not media_path:
            return False
        media = Path(media_path)
        files = self.get_dir_files(media_path)
        if files is None:
            return False
        key = self._dir_key(media.parent)
        with self._lock:
            names = self._dir_file_names.get(key)
        return os.path.normcase(media.name) in names if names is not None else False

    @property
    def scanner(self):
        if self._scanner is None:
            with self._lock:
                if self._scanner is None:
                    from integrations.subtitle_scanner import SubtitleScannerService
                    self._scanner = SubtitleScannerService(self.source_lang_code, self.default_target_code)
        return self._scanner

    def get_dir_index(self, media_path: str) -> Optional[Dict]:
        """Return a per-pass ``SubtitleScannerService`` directory index built from cached files."""
        from integrations.subtitle_scanner import ScanResult
        files = self.get_dir_files(media_path)
        if files is None:
            return None
        media = Path(media_path)
        key = self._dir_key(media.parent)
        scanner = self.scanner
        dir_lock = self._get_dir_lock(key)
        with dir_lock:
            with self._lock:
                dir_index = self._dir_indexes.get(key)
            if dir_index is None:
                dir_index = scanner.scan_directory_index(str(media.parent), files=files)
                with self._lock:
                    self._dir_indexes[key] = dir_index
            stem = scanner._get_clean_stem(media)
            if stem not in dir_index:
                src_path, _src_ext, tgt_path, src_all = scanner._match_source_target(files, stem)
                dir_index[stem] = ScanResult(
                    media_path=media_path,
                    has_source_sub=bool(src_path),
                    has_target_sub=bool(tgt_path),
                    source_sub_path=src_path,
                    target_sub_path=tgt_path,
                    source_subs=src_all,
                )
            return dir_index


class ArrWatcher:
    def __init__(self, store: AutopilotStore, *, config_provider: Optional[Callable[[], Dict]] = None,
                 clock: Optional[Callable[[], datetime]] = None):
        self.store = store
        self._config_provider = config_provider
        self._clock = clock or _utcnow
        self._state = {s: _SourceState() for s in SOURCES}

    # ------------------------------------------------------------------
    # Config helpers
    # ------------------------------------------------------------------

    def now(self) -> datetime:
        return self._clock()

    def _cfg(self) -> Dict:
        provider = self._config_provider or storage.load_global_config
        try:
            return provider() or {}
        except Exception as e:
            logger.warning(f"Could not load the global config: {e}")
            return {}

    @staticmethod
    def arr_config(source: str, cfg: Dict):
        """The Sonarr/Radarr client config when that source is enabled and has a key, else None."""
        if source == "sonarr":
            arr = sonarr_api.SonarrConfig(
                base_url=cfg.get("sonarr_url", "http://localhost:8989"),
                api_key=cfg.get("sonarr_api_key", ""),
                enabled=cfg.get("sonarr_enabled", False),
            )
        else:
            arr = radarr_api.RadarrConfig(
                base_url=cfg.get("radarr_url", "http://localhost:7878"),
                api_key=cfg.get("radarr_api_key", ""),
                enabled=cfg.get("radarr_enabled", False),
            )
        return arr if arr.enabled and arr.api_key else None

    @staticmethod
    def _resolve_path(cfg: Dict, raw_path: str, resolver=None) -> str:
        if not raw_path:
            return raw_path
        if resolver is None:
            from integrations.path_resolver import PathResolver
            resolver = PathResolver(cfg.get("arr_path_mappings", []))
        return resolver.resolve(raw_path)

    async def _resolve_path_async(
        self,
        cfg: Dict,
        raw_path: str,
        *,
        ctx: Optional[_ReconcileContext] = None,
    ) -> str:
        if not raw_path:
            return raw_path
        if ctx is not None:
            return await asyncio.to_thread(ctx.resolve_path, raw_path)
        return await asyncio.to_thread(self._resolve_path, cfg, raw_path)

    async def _resolve_and_exists_async(
        self,
        cfg: Dict,
        raw_path: str,
        *,
        ctx: Optional[_ReconcileContext] = None,
    ) -> Tuple[str, bool]:
        if not raw_path:
            return raw_path, False
        if ctx is not None:
            hit, resolved, exists = ctx.try_cached_resolve_and_exists(raw_path)
            if hit:
                return resolved, exists
            return await asyncio.to_thread(ctx.resolve_and_check_exists, raw_path)
        media_path = await asyncio.to_thread(self._resolve_path, cfg, raw_path)
        exists = await asyncio.to_thread(os.path.exists, media_path)
        return media_path, exists

    # ------------------------------------------------------------------
    # Health / backoff
    # ------------------------------------------------------------------

    def _record_ok(self, source: str) -> None:
        st = self._state[source]
        if st.ok is not True:
            st.since = iso_utc(self.now())
        st.ok, st.error, st.fail_count, st.next_try = True, None, 0, None

    def _record_failure(self, source: str, error: Any) -> None:
        st = self._state[source]
        if st.ok is not False:
            st.since = iso_utc(self.now())
        st.ok = False
        st.error = str(error)[:300] or type(error).__name__
        st.fail_count += 1
        delay = BACKOFF_SECONDS[min(st.fail_count, len(BACKOFF_SECONDS)) - 1]
        st.next_try = self.now() + timedelta(seconds=delay)
        logger.warning(f"{source} unreachable ({st.error}); next attempt in {delay}s")

    def health(self) -> Dict[str, Dict]:
        """Per source: ``{configured, ok, since, error, cursor}`` (``ok`` is None before the first call)."""
        cfg = self._cfg()
        out = {}
        for source in SOURCES:
            st = self._state[source]
            configured = self.arr_config(source, cfg) is not None
            out[source] = {
                "configured": configured,
                "ok": st.ok if configured else None,
                "since": st.since if configured else None,
                "error": st.error if configured else None,
                "cursor": self.store.get_cursor(source),
            }
        return out

    def _backing_off(self, source: str) -> bool:
        nxt = self._state[source].next_try
        return nxt is not None and self.now() < nxt

    # ------------------------------------------------------------------
    # Polling
    # ------------------------------------------------------------------

    async def poll_once(self) -> Dict:
        """Poll both sources' history. One source failing never stops the other."""
        cfg = await asyncio.to_thread(self._cfg)
        settings = AutopilotSettings.from_config(cfg)
        summary: Dict[str, Dict] = {}
        for source in SOURCES:
            arr = self.arr_config(source, cfg)
            self._state[source].configured = arr is not None
            if arr is None:
                summary[source] = {"skipped": "not_configured"}
                continue
            if self._backing_off(source):
                summary[source] = {"skipped": "backoff", "error": self._state[source].error}
                continue
            try:
                summary[source] = await self._poll_source(source, arr, cfg, settings)
            except Exception as e:
                self._record_failure(source, e)
                summary[source] = {"ok": False, "error": self._state[source].error}
            else:
                self._record_ok(source)
        return summary

    async def _poll_source(self, source: str, arr, cfg: Dict, settings: AutopilotSettings) -> Dict:
        cursor = await asyncio.to_thread(self.store.get_cursor, source)
        if not cursor or not parse_iso(cursor.get("date")):
            await asyncio.to_thread(self.store.set_cursor, source, {"date": iso_utc(self.now()), "ids": []})
            return {"ok": True, "initialized": True}

        fetch = sonarr_api.get_history_since if source == "sonarr" else radarr_api.get_history_since
        records: Dict[Any, Dict] = {}
        for event_type in EVENT_TYPES[source]:
            rows = await fetch(arr, cursor["date"], event_type)
            if rows is None:
                raise RuntimeError(f"{source} history request failed ({event_type})")
            for rec in rows:
                records.setdefault(rec.get("id"), rec)

        seen_ids = set(cursor.get("ids") or [])
        previous_retry = cursor.get("retry") or {}
        cursor_date = parse_iso(cursor["date"])

        ordered = []
        for rid, rec in records.items():
            when = parse_iso(rec.get("date"))
            if when is None or rid is None or rid in seen_ids:
                continue
            ordered.append((when, rid, rec))
        ordered.sort(key=lambda t: (t[0], t[1]))

        summary = {"ok": True, "records": len(ordered), "created": 0, "renamed": 0, "gone": 0}
        last_date, last_ids = cursor_date, set(seen_ids)
        retry: Dict = {}
        for when, rid, rec in ordered:
            try:
                outcome = await self._handle_record(source, arr, rec, cfg, settings, when)
            except Exception as e:
                tries = previous_retry.get("n", 0) + 1 if previous_retry.get("id") == rid else 1
                if tries < MAX_RECORD_ATTEMPTS:
                    # Stop here and keep the cursor in front of this record: it is tried again next poll.
                    logger.warning(f"{source} history record {rid} could not be resolved yet ({e}); will retry")
                    retry = {"id": rid, "n": tries}
                    summary["deferred"] = str(e)
                    break
                logger.error(f"{source} history record {rid} skipped after {tries} attempts: {e}")
                outcome = "skipped"
            if outcome in summary:
                summary[outcome] += 1
            if when > last_date:
                last_date, last_ids = when, set()
            last_ids.add(rid)
        await asyncio.to_thread(self.store.set_cursor, source, self._cursor_value(last_date, last_ids, retry))
        return summary

    @staticmethod
    def _cursor_value(date: datetime, ids: set, retry: Dict) -> Dict:
        value = {"date": date.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z", "ids": sorted(ids)}
        if retry:
            value["retry"] = retry
        return value

    def _record_import(self, detection: Dict, when: datetime, grace_seconds: int) -> str:
        if self._is_project_ignored(detection.get("project_name")):
            return "ignored"
        _, created = self._upsert_detection_and_cancel(
            **detection, detected_at=when, grace_seconds=grace_seconds)
        return "created" if created else "duplicate"

    async def _handle_record(self, source: str, arr, rec: Dict, cfg: Dict, settings: AutopilotSettings,
                             when: datetime) -> str:
        kind = str(rec.get("eventType") or "")
        if kind == _IMPORTED:
            detection = await (self._sonarr_detection if source == "sonarr" else self._radarr_detection)(
                arr, rec, cfg)
            if detection is None:
                return "ignored"
            return await asyncio.to_thread(self._record_import, detection, when, settings.grace_seconds)
        if kind.lower() in _RENAMED:
            return await self._handle_rename(source, arr, rec, cfg)
        if kind.lower() in _DELETED:
            return await self._handle_delete(source, arr, rec)
        return "ignored"

    # ---- imported ----

    async def _sonarr_detection(self, arr, rec: Dict, cfg: Dict) -> Optional[Dict]:
        ep = rec.get("episode") or {}
        episode_id = rec.get("episodeId") or ep.get("id")
        if not episode_id:
            return None
        if ep.get("episodeFileId") is None or ep.get("seasonNumber") is None:
            ep = await sonarr_api.get_episode(arr, episode_id)
            if ep is None:
                raise RuntimeError(f"episode {episode_id} could not be fetched")
        file_id = ep.get("episodeFileId") or 0
        if not file_id:
            return None  # the file is already gone again
        data = rec.get("data") or {}
        file = ep.get("episodeFile")
        if not (file and file.get("path")):
            file = await sonarr_api.get_episode_file(arr, file_id)
        raw_path = (file or {}).get("path") or data.get("importedPath")
        if not raw_path:
            raise RuntimeError(f"episode file {file_id} has no path")

        series = rec.get("series") or {}
        series_id = rec.get("seriesId") or series.get("id") or ep.get("seriesId")
        if not series.get("title"):
            series = await sonarr_api.get_series(arr, series_id) if series_id else None
            if not series:
                raise RuntimeError(f"series {series_id} could not be fetched")
        return await asyncio.to_thread(
            self._sonarr_fields, cfg, series, ep, episode_id, series_id, file_id, raw_path,
        )

    def _sonarr_fields(
        self,
        cfg: Dict,
        series: Dict,
        ep: Dict,
        episode_id,
        series_id,
        file_id,
        raw_path,
        *,
        resolve_path: bool = True,
    ) -> Dict:
        from integrations.media_sync_engine import make_episode_name, make_project_name
        season, number = ep.get("seasonNumber") or 0, ep.get("episodeNumber") or 0
        media_path = self._resolve_path(cfg, raw_path) if resolve_path else raw_path
        return dict(
            source="sonarr", kind="episode", arr_item_id=episode_id, arr_parent_id=series_id,
            arr_file_id=file_id, media_path=media_path,
            project_name=make_project_name(series.get("title") or "Unknown"),
            episode_name=make_episode_name(season, number), title=series.get("title"),
            season=season, episode=number,
        )

    async def _radarr_detection(self, arr, rec: Dict, cfg: Dict) -> Optional[Dict]:
        movie = dict(rec.get("movie") or {})
        movie_id = rec.get("movieId") or movie.get("id")
        if not movie_id:
            return None
        mf = movie.get("movieFile")
        if not (mf and mf.get("path")):
            file_id = (mf or {}).get("id") or movie.get("movieFileId")
            if not file_id:
                fresh = await radarr_api.get_movie(arr, movie_id)
                if fresh is None:
                    raise RuntimeError(f"movie {movie_id} could not be fetched")
                movie = {**movie, **fresh}
                mf = fresh.get("movieFile")
                file_id = (mf or {}).get("id") or fresh.get("movieFileId")
            if file_id and not (mf and mf.get("path")):
                mf = await radarr_api.get_movie_file(arr, file_id)
                if mf is None:
                    data_path = (rec.get("data") or {}).get("importedPath")
                    if not data_path:
                        raise RuntimeError(f"movie file {file_id} could not be fetched")
                    mf = {"id": file_id, "path": data_path}
        if not (mf and mf.get("path")):
            return None
        if not movie.get("title"):
            fresh = await radarr_api.get_movie(arr, movie_id)
            if fresh is None:
                raise RuntimeError(f"movie {movie_id} could not be fetched")
            movie = {**fresh, **movie}
        movie["movieFile"] = mf
        return await asyncio.get_running_loop().run_in_executor(
            None, self._radarr_fields, cfg, movie, mf)

    def _radarr_fields(
        self,
        cfg: Dict,
        movie: Dict,
        mf: Dict,
        radarr_id_to_project: Optional[Dict[str, str]] = None,
        *,
        resolve_path: bool = True,
    ) -> Dict:
        from integrations.media_sync_engine import MediaSyncEngine, movie_project_name
        movie_id = movie.get("id")
        if radarr_id_to_project is not None:
            adopted = radarr_id_to_project.get(str(movie_id)) if movie_id is not None else None
        else:
            adopted = MediaSyncEngine._find_project_by_radarr_id(storage, movie_id)
        project = movie_project_name(movie, adopted=adopted)
        raw_path = mf.get("path")
        media_path = self._resolve_path(cfg, raw_path) if resolve_path else raw_path
        return dict(
            source="radarr", kind="movie", arr_item_id=movie_id, arr_parent_id=None,
            arr_file_id=mf.get("id"), media_path=media_path,
            project_name=project, episode_name=project, title=movie.get("title"), season=None, episode=None,
        )

    # ---- renamed / deleted ----

    async def _current_file(self, source: str, arr, rec: Dict) -> Tuple[Optional[int], Optional[str], Optional[int]]:
        """``(arr_item_id, current file id or None, current raw path or None)`` for a rename/delete record."""
        if source == "sonarr":
            episode_id = rec.get("episodeId") or (rec.get("episode") or {}).get("id")
            if not episode_id:
                return None, None, None
            ep = await sonarr_api.get_episode(arr, episode_id)
            if ep is None:
                raise RuntimeError(f"episode {episode_id} could not be fetched")
            file_id = ep.get("episodeFileId") or 0
            if not file_id:
                return episode_id, None, None
            file = ep.get("episodeFile")
            if not (file and file.get("path")):
                file = await sonarr_api.get_episode_file(arr, file_id)
            return episode_id, file_id, (file or {}).get("path")
        movie_id = rec.get("movieId") or (rec.get("movie") or {}).get("id")
        if not movie_id:
            return None, None, None
        movie = await radarr_api.get_movie(arr, movie_id)
        if movie is None:
            raise RuntimeError(f"movie {movie_id} could not be fetched")
        mf = movie.get("movieFile") or {}
        return movie_id, (mf.get("id") or None), mf.get("path")

    async def _handle_rename(self, source: str, arr, rec: Dict, cfg: Dict) -> str:
        item_id, file_id, raw_path = await self._current_file(source, arr, rec)
        if not item_id or not file_id or not raw_path:
            return "ignored"
        new_path = await self._resolve_path_async(cfg, raw_path)
        renamed = 0
        for item in await asyncio.to_thread(self.store.find_for_media, source, item_id):
            if item["arr_file_id"] == file_id and item["state"] not in ("superseded", "gone"):
                renamed += await self._apply_rename(item, new_path)
        return "renamed" if renamed else "ignored"

    async def _apply_rename(self, item: Dict, new_path: str) -> int:
        if item["media_path"] == new_path:
            return 0
        old_path = item["media_path"]

        def _run() -> None:
            cfg = self._cfg()
            project_name = item.get("project_name")
            moved = self.rename_sidecars(
                old_path,
                new_path,
                project_name,
                language.target(project_name, cfg)[0],
                cfg.get("arr_source_language") or "en",
                item.get("episode_name"),
            )
            outputs = list(item.get("outputs") or [])
            mapping = dict(moved)
            outputs = [mapping.get(o, o) for o in outputs]
            self.store.transition(
                item["id"],
                item["state"],
                message=f"media file renamed to {Path(new_path).name}",
                media_path=new_path,
                outputs=outputs,
            )

        await asyncio.to_thread(_run)
        return 1

    @staticmethod
    def rename_sidecars(
        old_path: str,
        new_path: str,
        project_name: Optional[str] = None,
        lang_code: Optional[str] = None,
        source_lang_code: Optional[str] = None,
        episode_name: Optional[str] = None,
        dir_files=None,
    ) -> List[Tuple[str, str]]:
        """Follow a video rename with its target and source-language sidecars.

        Updates ``subtitle_ownership.db`` and episode metadata (``arr_media_path``,
        ``arr_target_path``, ``arr_sub_path``) when ``project_name``/``episode_name``
        are provided. Never overwrites; returns the ``(old, new)`` pairs that moved.
        """
        from services.autopilot.media_inspect import find_language_sidecars
        from services.autopilot import ownership
        old, new = Path(old_path), Path(new_path)
        if old.stem == new.stem:
            return []
        if dir_files is None and not old.parent.exists():
            return []

        tgt_code = lang_code or language.target(project_name)[0]
        src_code = source_lang_code or (storage.load_global_config() or {}).get("arr_source_language") or "en"
        candidates: List[str] = []
        seen: set = set()
        for code in (tgt_code, src_code):
            for sidecar in find_language_sidecars(
                old_path, code, include_non_dialogue=True, dir_files=dir_files,
            ):
                key = sidecar.lower()
                if key not in seen:
                    seen.add(key)
                    candidates.append(sidecar)

        moved: List[Tuple[str, str]] = []
        for sidecar in candidates:
            src = Path(sidecar)
            target = new.parent / (new.stem + src.name[len(old.stem):])
            if target.exists() or not src.exists():
                continue
            try:
                os.replace(src, target)
                moved.append((str(src), str(target)))
                if ownership.is_ours(src):
                    ownership.forget(src)
                    ownership.register_file(target, project_name, episode_name)
            except OSError as e:
                logger.warning(f"Could not rename {src.name} to {target.name}: {e}")

        if project_name and episode_name:
            try:
                ep_meta = storage.load_episode_metadata(project_name, episode_name)
                if ep_meta:
                    mapping = dict(moved)
                    changed = False
                    if ep_meta.get("arr_media_path") == old_path:
                        ep_meta["arr_media_path"] = new_path
                        changed = True
                    if ep_meta.get("arr_target_path") in mapping:
                        ep_meta["arr_target_path"] = mapping[ep_meta["arr_target_path"]]
                        changed = True
                    if ep_meta.get("arr_sub_path") in mapping:
                        ep_meta["arr_sub_path"] = mapping[ep_meta["arr_sub_path"]]
                        changed = True
                    if changed:
                        storage.save_episode_metadata(project_name, episode_name, ep_meta, update_stats=False)
            except Exception as e:
                logger.warning(f"Could not update episode metadata after rename for {project_name}/{episode_name}: {e}")
        return moved

    def _delete_media_items(self, source: str, item_id, file_id) -> int:
        gone = 0
        for item in self.store.find_for_media(source, item_id):
            if item["state"] in LIVE_STATES and item["arr_file_id"] != file_id:
                self._mark_gone(item, "file deleted in the arr")
                gone += 1
        return gone

    async def _handle_delete(self, source: str, arr, rec: Dict) -> str:
        item_id, file_id, _ = await self._current_file(source, arr, rec)
        if not item_id:
            return "ignored"
        gone = await asyncio.to_thread(self._delete_media_items, source, item_id, file_id)
        return "gone" if gone else "ignored"

    def _mark_gone(self, item: Dict, message: str) -> None:
        was_active = item["state"] in CANCEL_STATES
        self.store.transition(item["id"], "gone", reason="file_deleted", message=message)
        if was_active:
            self._cancel_queue_rows(item)

    def _cancel_queue_rows(self, item: Dict) -> None:
        """Cancel the queue rows of an episode no live item of ours still waits for."""
        project, episode = item.get("project_name"), item.get("episode_name")
        if not project or not episode:
            return
        for other in self.store.find_for_media(item["source"], item["arr_item_id"]):
            if other["id"] != item["id"] and other["state"] in CANCEL_STATES:
                return
        try:
            from services.queue_service import cancel_item
            from utils.translation_queue import KIND_EXTRACTION, KIND_TRANSLATION, TranslationQueue
            queue = TranslationQueue()
            for kind in (KIND_EXTRACTION, KIND_TRANSLATION):
                row = queue.find_item(project, episode, "", kind)
                if row and row["status"] in ("pending", "running", "paused_daily_limit"):
                    cancel_item(row["id"])   # a runner lane on it stops too: the file is gone
        except Exception as e:
            logger.warning(f"Could not cancel queue rows for {project}/{episode}: {e}")

    def _upsert_detection_and_cancel(self, **kwargs) -> Tuple[Dict, bool]:
        """Upsert a detection and cancel active queue rows if an older live row became superseded."""
        prev_live_ids = {
            o["id"] for o in self.store.find_for_media(kwargs["source"], kwargs["arr_item_id"])
            if o["state"] in CANCEL_STATES
        }
        item, created = self.store.upsert_detection(**kwargs)
        if prev_live_ids:
            for o in self.store.find_for_media(kwargs["source"], kwargs["arr_item_id"]):
                if o["id"] in prev_live_ids and o["state"] == "superseded":
                    self._cancel_queue_rows(o)
                    break
        return item, created

    @staticmethod
    def _is_project_ignored(project_name: Optional[str]) -> bool:
        if not project_name:
            return False
        try:
            meta = storage.load_project_metadata(project_name)
            return bool(meta and storage.resolve_project_priority(meta) == "ignored")
        except Exception:
            return False

    # ------------------------------------------------------------------
    # Webhooks
    # ------------------------------------------------------------------

    def ingest_webhook(self, source: str, payload: Dict) -> Optional[Dict]:
        """Feed a Sonarr/Radarr webhook payload into the store (same dedupe as polling)."""
        if source not in SOURCES or not isinstance(payload, dict):
            return None
        event = str(payload.get("eventType") or "")
        cfg = self._cfg()
        settings = AutopilotSettings.from_config(cfg)
        try:
            if event == "Rename":
                items = self._webhook_renames(source, payload, cfg)
                return items[-1] if items else None
            if source == "sonarr":
                return self._ingest_sonarr(event, payload, cfg, settings)
            return self._ingest_radarr(event, payload, cfg, settings)
        except Exception as e:
            logger.error(f"Autopilot could not ingest the {source} webhook ({event}): {e}", exc_info=True)
            return None

    def ingest_rename_webhook(self, source: str, payload: Dict) -> List[Dict]:
        """A real ``Rename`` webhook: the items whose media path followed one of its renamed files."""
        if source not in SOURCES or not isinstance(payload, dict):
            return []
        try:
            return self._webhook_renames(source, payload, self._cfg())
        except Exception as e:
            logger.error(f"Autopilot could not ingest the {source} rename webhook: {e}", exc_info=True)
            return []

    @classmethod
    def _validate_webhook_path(
        cls,
        cfg: Dict,
        raw_path: Any,
        *,
        field_name: str,
        allowed_roots: Any = _UNSET,
        resolver: Any = None,
    ) -> Tuple[Optional[str], Optional[str]]:
        """Resolve *raw_path* and validate it (inside the mapped folders in strict mode)."""
        from utils.media_roots import mapped_roots, validate_media_path_containment

        if not isinstance(raw_path, str) or not raw_path.strip() or "\x00" in raw_path:
            return None, f"Invalid '{field_name}': must be a non-empty path without null bytes."

        if allowed_roots is _UNSET:
            allowed_roots = mapped_roots(cfg)
        resolved = cls._resolve_path(cfg, raw_path, resolver=resolver)
        canonical, err = validate_media_path_containment(
            resolved, allowed_roots, field_name=field_name,
        )
        if err:
            return None, err
        return (resolved if allowed_roots is None else str(canonical)), None

    def _ingest_sonarr(self, event: str, payload: Dict, cfg: Dict, settings: AutopilotSettings) -> Optional[Dict]:
        series = payload.get("series") or {}
        episodes = payload.get("episodes") or []
        file = payload.get("episodeFile") or {}
        if not episodes or not file.get("path"):
            return None
        if event not in ("Download", "EpisodeFileRenamed", "EpisodeFileDelete"):
            return None

        if series.get("path") not in (None, ""):
            _, series_err = self._validate_webhook_path(cfg, series.get("path"), field_name="series.path")
            if series_err:
                logger.warning(f"Autopilot rejected Sonarr webhook ({event}): {series_err}")
                return None

        media_path, path_err = self._validate_webhook_path(cfg, file.get("path"), field_name="episodeFile.path")
        if path_err or not media_path:
            logger.warning(f"Autopilot rejected Sonarr webhook ({event}): {path_err}")
            return None

        ep = _lowest_episode(episodes)
        if event == "Download":
            fields = self._sonarr_fields(
                cfg, series, ep, ep.get("id"), series.get("id") or ep.get("seriesId"),
                file.get("id"), media_path, resolve_path=False,
            )
            item, _ = self._upsert_detection_and_cancel(
                **fields, detected_at=self.now(), grace_seconds=settings.grace_seconds)
            return item
        if event == "EpisodeFileRenamed":
            return self._webhook_rename("sonarr", ep.get("id"), file, cfg)
        if event == "EpisodeFileDelete":
            return self._webhook_delete("sonarr", ep.get("id"), file.get("id"))
        return None

    def _ingest_radarr(self, event: str, payload: Dict, cfg: Dict, settings: AutopilotSettings) -> Optional[Dict]:
        movie = dict(payload.get("movie") or {})
        file = payload.get("movieFile") or {}
        if not file.get("path"):
            return None
        if event not in ("Download", "MovieFileRenamed", "MovieFileDelete"):
            return None

        for movie_key in ("path", "folderPath"):
            if movie.get(movie_key) not in (None, ""):
                _, movie_err = self._validate_webhook_path(cfg, movie.get(movie_key), field_name=f"movie.{movie_key}")
                if movie_err:
                    logger.warning(f"Autopilot rejected Radarr webhook ({event}): {movie_err}")
                    return None

        media_path, path_err = self._validate_webhook_path(cfg, file.get("path"), field_name="movieFile.path")
        if path_err or not media_path:
            logger.warning(f"Autopilot rejected Radarr webhook ({event}): {path_err}")
            return None

        validated_file = {**file, "path": media_path}
        movie["movieFile"] = validated_file
        if event == "Download":
            fields = self._radarr_fields(cfg, movie, validated_file, resolve_path=False)
            item, _ = self._upsert_detection_and_cancel(
                **fields, detected_at=self.now(), grace_seconds=settings.grace_seconds)
            return item
        if event == "MovieFileRenamed":
            return self._webhook_rename("radarr", movie.get("id"), file, cfg)
        if event == "MovieFileDelete":
            return self._webhook_delete("radarr", movie.get("id"), file.get("id"))
        return None

    def _webhook_rename(self, source: str, item_id, file: Dict, cfg: Dict) -> Optional[Dict]:
        field_name = "episodeFile.path" if source == "sonarr" else "movieFile.path"
        new_path, path_err = self._validate_webhook_path(cfg, file.get("path"), field_name=field_name)
        if path_err or not new_path:
            logger.warning(f"Autopilot rejected {source} rename webhook: {path_err}")
            return None
        result = None
        for item in self.store.find_for_media(source, item_id):
            if item["arr_file_id"] == file.get("id"):
                result = self._rename_item(item, new_path, cfg) or result
        return result

    def _rename_item(
        self,
        item: Dict,
        new_path: str,
        cfg: Dict,
        *,
        dir_files=None,
        skip_sidecars: bool = False,
    ) -> Optional[Dict]:
        if item["state"] in ("superseded", "gone") or item["media_path"] == new_path:
            return None
        if skip_sidecars:
            moved: List[Tuple[str, str]] = []
        else:
            moved = self.rename_sidecars(
                item["media_path"],
                new_path,
                item.get("project_name"),
                language.target(item.get("project_name"), cfg)[0],
                source_lang_code=cfg.get("arr_source_language") or "en",
                episode_name=item.get("episode_name"),
                dir_files=dir_files,
            )
        mapping = dict(moved)
        return self.store.transition(
            item["id"], item["state"], message=f"media file renamed to {Path(new_path).name}",
            media_path=new_path, outputs=[mapping.get(o, o) for o in item.get("outputs") or []])

    def _webhook_renames(self, source: str, payload: Dict, cfg: Dict) -> List[Dict]:
        """Every file of a ``Rename`` webhook (``renamedEpisodeFiles`` / ``renamedMovieFiles``).

        An entry carries the file id, the new ``path`` and the ``previousPath`` but no episode id,
        so an item is matched by ``(source, arr_file_id)`` first, else by ``(source, media_path)``.
        """
        from integrations.path_resolver import PathResolver
        from utils.media_roots import mapped_roots

        key = "renamedEpisodeFiles" if source == "sonarr" else "renamedMovieFiles"
        files = [f for f in payload.get(key) or [] if isinstance(f, dict) and f.get("path")]
        if not files:
            return []

        allowed_roots = mapped_roots(cfg)
        resolver = PathResolver(cfg.get("arr_path_mappings", []))

        parent_id = None
        movie_id = None
        if source == "sonarr":
            series = payload.get("series") or {}
            if series.get("path") not in (None, ""):
                _, series_err = self._validate_webhook_path(
                    cfg, series.get("path"), field_name="series.path",
                    allowed_roots=allowed_roots, resolver=resolver,
                )
                if series_err:
                    logger.warning(f"Autopilot rejected Sonarr Rename webhook: {series_err}")
                    return []
            parent_id = series.get("id")
        else:
            movie = payload.get("movie") or {}
            for movie_key in ("path", "folderPath"):
                if movie.get(movie_key) not in (None, ""):
                    _, movie_err = self._validate_webhook_path(
                        cfg, movie.get(movie_key), field_name=f"movie.{movie_key}",
                        allowed_roots=allowed_roots, resolver=resolver,
                    )
                    if movie_err:
                        logger.warning(f"Autopilot rejected Radarr Rename webhook: {movie_err}")
                        return []
            movie_id = movie.get("id")

        validated_entries: List[Tuple[Any, str, str]] = []
        for idx, f in enumerate(files):
            new_path, new_err = self._validate_webhook_path(
                cfg, f["path"], field_name=f"{key}[{idx}].path",
                allowed_roots=allowed_roots, resolver=resolver,
            )
            if new_err or not new_path:
                logger.warning(f"Autopilot rejected {source} Rename entry: {new_err}")
                continue
            old_path = ""
            if f.get("previousPath") not in (None, ""):
                old_path_val, old_err = self._validate_webhook_path(
                    cfg, f.get("previousPath"), field_name=f"{key}[{idx}].previousPath",
                    allowed_roots=allowed_roots, resolver=resolver,
                )
                if old_err or not old_path_val:
                    logger.warning(f"Autopilot rejected {source} Rename entry: {old_err}")
                    continue
                old_path = old_path_val
            validated_entries.append((f.get("id"), new_path, old_path))

        if not validated_entries:
            return []

        file_ids = [fid for fid, _, _ in validated_entries if fid is not None]
        by_file_id: Dict[Any, Dict] = {}
        if file_ids:
            for item in self.store.find_by_files(source, file_ids):
                if source == "sonarr" and parent_id is not None and item["arr_parent_id"] != parent_id:
                    continue
                if source == "radarr" and movie_id is not None and item["arr_item_id"] != movie_id:
                    continue
                by_file_id[item["arr_file_id"]] = item

        fallback_paths = [
            old_path
            for fid, _, old_path in validated_entries
            if old_path and (fid is None or fid not in by_file_id)
        ]
        by_media_path: Dict[str, List[Dict]] = {}
        if fallback_paths:
            for item in self.store.find_by_media_paths(source, fallback_paths):
                by_media_path.setdefault(item["media_path"], []).append(item)

        dir_cache: Dict[str, Optional[media_inspect.SortedSidecars]] = {}

        def _get_dir_sidecars(media_path: str) -> Optional[media_inspect.SortedSidecars]:
            parent = Path(media_path).parent
            dir_key = _ReconcileContext._dir_key(parent)
            if dir_key not in dir_cache:
                try:
                    dir_cache[dir_key] = media_inspect.build_sorted_sidecars(
                        media_inspect._list_dir_files(parent)
                    )
                except OSError as e:
                    logger.debug(f"Could not list {parent}: {e}")
                    dir_cache[dir_key] = None
            return dir_cache[dir_key]

        out = []
        for fid, new_path, old_path in validated_entries:
            if fid is not None and fid in by_file_id:
                matches = [by_file_id[fid]]
            elif old_path:
                matches = by_media_path.get(old_path, [])
            else:
                matches = []
            for item in matches:
                if item["state"] in ("superseded", "gone") or item["media_path"] == new_path:
                    continue
                if Path(item["media_path"]).stem == Path(new_path).stem:
                    updated = self._rename_item(item, new_path, cfg, skip_sidecars=True)
                else:
                    sidecars = _get_dir_sidecars(item["media_path"])
                    updated = self._rename_item(
                        item, new_path, cfg, dir_files=sidecars, skip_sidecars=(sidecars is None),
                    )
                if updated:
                    out.append(updated)
        return out

    def _webhook_delete(self, source: str, item_id, file_id) -> Optional[Dict]:
        result = None
        for item in self.store.find_for_media(source, item_id):
            if item["state"] in LIVE_STATES and item["arr_file_id"] == file_id:
                self._mark_gone(item, "file deleted in the arr")
                result = self.store.get(item["id"])
        return result

    # ------------------------------------------------------------------
    # Reconcile
    # ------------------------------------------------------------------

    def _enabled_at(self, settings: AutopilotSettings) -> datetime:
        """When the autopilot was switched on; files imported before are backlog."""
        enabled = parse_iso(settings.enabled_at)
        if enabled:
            return enabled
        fallback = self.store.get_cursor("enabled_at_fallback")
        if fallback and parse_iso(fallback.get("value")):
            return parse_iso(fallback["value"])
        now = self.now()
        self.store.set_cursor("enabled_at_fallback", {"value": iso_utc(now)})
        return now

    def _backlog_quota(self, settings: AutopilotSettings) -> int:
        if settings.backlog_mode == "off":
            return 0
        day = self.now().strftime("%Y-%m-%d")
        used = self.store.get_cursor("backlog") or {}
        count = used.get("count", 0) if used.get("day") == day else 0
        return max(0, settings.backlog_daily_limit - count)

    def _backlog_used(self, added: int) -> None:
        if not added:
            return
        day = self.now().strftime("%Y-%m-%d")
        used = self.store.get_cursor("backlog") or {}
        count = used.get("count", 0) if used.get("day") == day else 0
        self.store.set_cursor("backlog", {"day": day, "count": count + added})

    def _prepare_reconcile(self) -> Tuple[Dict, AutopilotSettings, datetime, _ReconcileContext]:
        cfg = self._cfg()
        settings = AutopilotSettings.from_config(cfg)
        enabled_at = self._enabled_at(settings)
        any_configured = any(self.arr_config(source, cfg) is not None for source in SOURCES)
        ctx = _ReconcileContext.build(
            cfg,
            load_projects=any_configured,
            store=self.store if any_configured else None,
        )
        return cfg, settings, enabled_at, ctx

    async def reconcile_once(self) -> Dict:
        """Walk the libraries: queue files that have no item and no subtitle in the target language (new ones, plus
        backlog)."""
        cfg, settings, enabled_at, ctx = await asyncio.to_thread(self._prepare_reconcile)
        quota = await asyncio.to_thread(self._backlog_quota, settings)
        collect_backlog = quota > 0
        summary: Dict[str, Any] = {"created": 0, "requeued": 0, "backlog": 0}

        configured_sources: List[Tuple[str, Any]] = []
        for source in SOURCES:
            arr = self.arr_config(source, cfg)
            self._state[source].configured = arr is not None
            if arr is not None:
                configured_sources.append((source, arr))

        async def _run_source(source: str, arr: Any) -> Tuple[str, Optional[Dict], Optional[Exception], List[Dict]]:
            source_candidates: List[Dict] = []
            try:
                walker = self._walk_sonarr if source == "sonarr" else self._walk_radarr
                found = await walker(
                    arr, cfg, settings, enabled_at, source_candidates, ctx=ctx, collect_backlog=collect_backlog
                )
                return source, found, None, source_candidates
            except Exception as e:
                return source, None, e, []

        results = await asyncio.gather(*(_run_source(source, arr) for source, arr in configured_sources))

        candidates: List[Dict] = []  # older files, backlog only
        for source, found, err, source_candidates in results:
            if err is not None:
                self._record_failure(source, err)
                summary[source] = {"ok": False, "error": self._state[source].error}
                continue
            self._record_ok(source)
            summary[source] = {"ok": True, **found}
            summary["created"] += found["created"]
            summary["requeued"] += found["requeued"]
            candidates.extend(source_candidates)

        summary["backlog"] = await self._add_backlog(candidates, settings, ctx=ctx, quota=quota)
        return summary

    async def _greek_present(
        self,
        media_path: str,
        project_name: Optional[str] = None,
        *,
        ctx: Optional[_ReconcileContext] = None,
    ) -> bool:
        """A subtitle in the title's target language is already beside the video (the name is historical)."""
        if ctx is not None:
            code = ctx.target_code(project_name)
            hit, sidecars = ctx.get_cached_dir_sidecars(media_path)
            if hit:
                if sidecars is None:
                    return False
                return bool(media_inspect.find_language_sidecars(media_path, code, dir_entries=sidecars))

            def _check_cached() -> bool:
                loaded_sidecars = ctx.get_dir_sidecars(media_path)
                if loaded_sidecars is None:
                    return False
                return bool(media_inspect.find_language_sidecars(media_path, code, dir_entries=loaded_sidecars))

            return await asyncio.to_thread(_check_cached)

        def _check() -> bool:
            code = language.target(project_name)[0]
            return bool(media_inspect.find_language_sidecars(media_path, code))

        return await asyncio.to_thread(_check)

    async def _consider(
        self,
        source: str,
        fields: Dict,
        added: Optional[datetime],
        cfg: Dict,
        settings: AutopilotSettings,
        enabled_at: datetime,
        candidates: List[Dict],
        counts: Dict,
        *,
        ctx: Optional[_ReconcileContext] = None,
        collect_backlog: bool = True,
        resolve_media_path: bool = False,
    ) -> None:
        """Queue one library file now, remember it as backlog, or leave it alone."""
        project_name = fields.get("project_name")
        if ctx is not None:
            if ctx.is_project_ignored(project_name):
                return
        elif await asyncio.to_thread(self._is_project_ignored, project_name):
            return

        arr_file_id = fields.get("arr_file_id")
        if ctx is not None and ctx.has_store_index:
            item = ctx.find_item(source, fields.get("arr_item_id"), arr_file_id)
        elif arr_file_id is not None:
            item = await asyncio.to_thread(self.store.find_by_file, source, arr_file_id)
        else:
            rows = await asyncio.to_thread(self.store.find_for_media, source, fields["arr_item_id"])
            item = next((i for i in rows if i["arr_file_id"] is None), None)
        if item is not None:
            if item["state"] == "no_source":
                media_path = fields["media_path"]
                if resolve_media_path:
                    if ctx is not None:
                        media_path, _ = await self._resolve_and_exists_async(cfg, media_path, ctx=ctx)
                    else:
                        media_path = await self._resolve_path_async(cfg, media_path, ctx=None)
                if await self._has_external_source(media_path, ctx=ctx):
                    updated = await asyncio.to_thread(
                        self.store.transition,
                        item["id"],
                        "waiting",
                        message="a source subtitle appeared",
                        due_at=self.now(),
                        attempts=0,
                    )
                    if ctx is not None and ctx.has_store_index:
                        ctx.record_item(updated if isinstance(updated, dict) else {**item, "state": "waiting"})
                    counts["requeued"] += 1
            return
        is_new = added is not None and added >= enabled_at
        if not is_new:
            if settings.backlog_mode == "off" or not collect_backlog:
                return
            cand = {"fields": fields, "added": added}
            if resolve_media_path:
                cand["resolve_path"] = True
            candidates.append(cand)
            return
        media_path = fields["media_path"]
        if resolve_media_path:
            media_path, exists = await self._resolve_and_exists_async(cfg, media_path, ctx=ctx)
            fields = {**fields, "media_path": media_path}
        elif ctx is not None:
            exists = await asyncio.to_thread(ctx.media_exists, media_path)
        else:
            exists = await asyncio.to_thread(os.path.exists, media_path)
        if not exists:
            return
        if await self._greek_present(media_path, project_name, ctx=ctx):
            return
        created_item, created = await asyncio.to_thread(
            self._upsert_detection_and_cancel,
            **fields,
            detected_at=added,
            grace_seconds=0,
        )
        if ctx is not None and ctx.has_store_index and isinstance(created_item, dict):
            ctx.record_item(created_item)
        counts["created"] += int(created)

    async def _has_external_source(
        self,
        media_path: str,
        *,
        ctx: Optional[_ReconcileContext] = None,
    ) -> bool:
        from integrations.subtitle_scanner import SubtitleScannerService
        if ctx is not None:
            def _scan_cached() -> bool:
                dir_index = ctx.get_dir_index(media_path)
                if dir_index is None:
                    return False
                scan = ctx.scanner.scan_media_file(media_path, dir_index=dir_index)
                return bool(scan.has_source_sub)

            return await asyncio.to_thread(_scan_cached)

        def _scan() -> bool:
            cfg = self._cfg()
            source = cfg.get("arr_source_language") or "en"
            scan = SubtitleScannerService(source, language.default_target(cfg)[0]).scan_media_file(media_path)
            return bool(scan.has_source_sub)

        return await asyncio.to_thread(_scan)

    async def _consider_items(
        self,
        source: str,
        work_items: List[Tuple[Dict, Optional[datetime]]],
        cfg: Dict,
        settings: AutopilotSettings,
        enabled_at: datetime,
        candidates: List[Dict],
        counts: Dict,
        *,
        ctx: Optional[_ReconcileContext] = None,
        collect_backlog: bool = True,
    ) -> None:
        """Run ``_consider`` across ``work_items`` with bounded I/O concurrency and deterministic candidate order."""
        if not work_items:
            return
        io_sem = asyncio.Semaphore(RECONCILE_IO_CONCURRENCY)
        per_item_candidates: List[List[Dict]] = [[] for _ in work_items]

        async def _consider_one(idx: int, fields: Dict, added: Optional[datetime]) -> None:
            async with io_sem:
                await self._consider(
                    source, fields, added, cfg, settings, enabled_at,
                    per_item_candidates[idx], counts, ctx=ctx, collect_backlog=collect_backlog,
                    resolve_media_path=True,
                )

        consider_tasks = [
            asyncio.create_task(_consider_one(idx, fields, added))
            for idx, (fields, added) in enumerate(work_items)
        ]
        try:
            await asyncio.gather(*consider_tasks)
        except BaseException:
            for t in consider_tasks:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*consider_tasks, return_exceptions=True)
            raise
        for item_cands in per_item_candidates:
            candidates.extend(item_cands)

    async def _walk_sonarr(
        self,
        arr,
        cfg: Dict,
        settings: AutopilotSettings,
        enabled_at: datetime,
        candidates: List[Dict],
        *,
        ctx: Optional[_ReconcileContext] = None,
        collect_backlog: bool = True,
    ) -> Dict:
        counts = {"created": 0, "requeued": 0}
        eligible_series: List[Dict] = []
        for series in await sonarr_api.get_all_series(arr):
            if settings.monitored_only and not series.get("monitored", True):
                continue
            stats = series.get("statistics")
            if stats is not None and not stats.get("episodeFileCount"):
                continue
            eligible_series.append(series)

        if not eligible_series:
            return counts

        sem = asyncio.Semaphore(SONARR_RECONCILE_CONCURRENCY)

        async def _fetch_series(series: Dict) -> Tuple[Dict, Any, Any]:
            async with sem:
                ep_task = asyncio.create_task(sonarr_api.get_episodes(arr, series["id"]))
                file_task = asyncio.create_task(sonarr_api.get_episode_files(arr, series["id"]))
                try:
                    episodes, files = await asyncio.gather(ep_task, file_task)
                except BaseException:
                    for t in (ep_task, file_task):
                        if not t.done():
                            t.cancel()
                    await asyncio.gather(ep_task, file_task, return_exceptions=True)
                    raise
                return series, episodes, files

        tasks = [asyncio.create_task(_fetch_series(series)) for series in eligible_series]
        try:
            fetched = await asyncio.gather(*tasks)
        except BaseException:
            for t in tasks:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

        work_items: List[Tuple[Dict, Optional[datetime]]] = []
        for series, episodes, files in fetched:
            if not episodes or files is None:
                continue
            by_id = {f.get("id"): f for f in files}
            used = set()
            for ep in sorted(episodes, key=lambda e: (e.get("seasonNumber") or 0, e.get("episodeNumber") or 0)):
                file_id = ep.get("episodeFileId") or 0
                file = by_id.get(file_id)
                if not file or file_id in used or not file.get("path"):
                    continue
                if settings.monitored_only and not ep.get("monitored", True):
                    continue
                used.add(file_id)
                fields = self._sonarr_fields(
                    cfg, series, ep, ep.get("id"), series["id"], file_id, file["path"],
                    resolve_path=False,
                )
                work_items.append((fields, parse_iso(file.get("dateAdded"))))

        await self._consider_items(
            "sonarr", work_items, cfg, settings, enabled_at, candidates, counts,
            ctx=ctx, collect_backlog=collect_backlog,
        )
        return counts

    async def _walk_radarr(
        self,
        arr,
        cfg: Dict,
        settings: AutopilotSettings,
        enabled_at: datetime,
        candidates: List[Dict],
        *,
        ctx: Optional[_ReconcileContext] = None,
        collect_backlog: bool = True,
    ) -> Dict:
        counts = {"created": 0, "requeued": 0}
        radarr_map = ctx.radarr_id_to_project if ctx is not None else None
        work_items: List[Tuple[Dict, Optional[datetime]]] = []
        for movie in await radarr_api.get_all_movies(arr):
            mf = movie.get("movieFile") or {}
            if not movie.get("hasFile", bool(mf)) or not mf.get("path"):
                continue
            if settings.monitored_only and not movie.get("monitored", True):
                continue
            if radarr_map is not None:
                fields = self._radarr_fields(
                    cfg, movie, mf, radarr_id_to_project=radarr_map, resolve_path=False,
                )
            else:
                fields = await asyncio.to_thread(self._radarr_fields, cfg, movie, mf, resolve_path=False)
            work_items.append((fields, parse_iso(mf.get("dateAdded"))))

        await self._consider_items(
            "radarr", work_items, cfg, settings, enabled_at, candidates, counts,
            ctx=ctx, collect_backlog=collect_backlog,
        )
        return counts

    async def _add_backlog(
        self,
        candidates: List[Dict],
        settings: AutopilotSettings,
        *,
        ctx: Optional[_ReconcileContext] = None,
        quota: Optional[int] = None,
    ) -> int:
        if quota is None:
            quota = await asyncio.to_thread(self._backlog_quota, settings)
        if quota <= 0 or not candidates:
            return 0
        floor = datetime.min.replace(tzinfo=timezone.utc)
        candidates.sort(key=lambda c: c["added"] or floor, reverse=settings.backlog_mode == "newest")
        cfg = ctx.cfg if ctx is not None else None
        added = 0
        idx = 0
        total = len(candidates)

        async def _prefetch_candidate(cand: Dict) -> Optional[Dict]:
            nonlocal cfg
            project_name = cand["fields"].get("project_name")
            if ctx is not None:
                if ctx.is_project_ignored(project_name):
                    return None
            elif await asyncio.to_thread(self._is_project_ignored, project_name):
                return None
            fields = cand["fields"]
            media_path = fields["media_path"]
            if cand.get("resolve_path"):
                if cfg is None:
                    cfg = await asyncio.to_thread(self._cfg)
                media_path, exists = await self._resolve_and_exists_async(cfg, media_path, ctx=ctx)
                fields = {**fields, "media_path": media_path}
            elif ctx is not None:
                exists = await asyncio.to_thread(ctx.media_exists, media_path)
            else:
                exists = await asyncio.to_thread(os.path.exists, media_path)
            if not exists:
                return None
            if await self._greek_present(media_path, project_name, ctx=ctx):
                return None
            return fields

        while added < quota and idx < total:
            remaining = quota - added
            batch_size = min(remaining, RECONCILE_IO_CONCURRENCY, total - idx)
            batch = candidates[idx:idx + batch_size]
            idx += batch_size
            if batch_size <= 1 or quota <= 2:
                prefetched = [await _prefetch_candidate(cand) for cand in batch]
            else:
                prefetched = await asyncio.gather(*(_prefetch_candidate(cand) for cand in batch))
            for fields in prefetched:
                if added >= quota:
                    break
                if fields is None:
                    continue
                created_item, created = await asyncio.to_thread(
                    self._upsert_detection_and_cancel,
                    **fields,
                    detected_at=self.now(),
                    grace_seconds=0,
                )
                if ctx is not None and ctx.has_store_index and isinstance(created_item, dict):
                    ctx.record_item(created_item)
                added += int(created)
        await asyncio.to_thread(self._backlog_used, added)
        return added


# ----------------------------------------------------------------------
# Series / movie facts for the skip rules
# ----------------------------------------------------------------------

class ArrMediaInfo:
    """Default ``media_info`` of the pipeline: facts from Sonarr/Radarr, cached for a few minutes.

    Returns ``{title, original_language, tags (names), monitored, series_type}``; ``{}`` when the
    source is not configured. Raises when the arr cannot be reached (the pipeline retries).
    """

    def __init__(self, config_provider: Optional[Callable[[], Dict]] = None,
                 ttl_seconds: float = MEDIA_INFO_TTL_SECONDS,
                 max_entries: int = MEDIA_INFO_CACHE_MAX):
        self._config_provider = config_provider
        self._ttl = ttl_seconds
        self._max_entries = max(1, int(max_entries))
        self._cache: "OrderedDict[Tuple, Tuple[float, Any]]" = OrderedDict()

    def _evict_expired(self, now: float) -> None:
        expired = [k for k, (ts, _) in self._cache.items() if now - ts >= self._ttl]
        for k in expired:
            self._cache.pop(k, None)

    async def _cached(self, key: Tuple, fetch):
        now = time.monotonic()
        hit = self._cache.get(key)
        if hit is not None:
            if now - hit[0] < self._ttl:
                self._cache.move_to_end(key)
                return hit[1]
            self._cache.pop(key, None)
        value = await fetch()
        if value is not None:
            now = time.monotonic()
            self._cache[key] = (now, value)
            self._cache.move_to_end(key)
            if len(self._cache) > self._max_entries:
                self._evict_expired(now)
                while len(self._cache) > self._max_entries:
                    self._cache.popitem(last=False)
        return value

    async def _tag_names(self, source: str, arr, ids) -> List[str]:
        if not ids:
            return []
        api = sonarr_api if source == "sonarr" else radarr_api
        tags = await self._cached((source, "tags"), lambda: api.get_tags(arr)) or []
        labels = {t.get("id"): str(t.get("label") or "") for t in tags}
        return [labels[i] for i in ids if i in labels]

    async def __call__(self, item: Dict) -> Dict:
        provider = self._config_provider or storage.load_global_config
        cfg = (await asyncio.to_thread(provider)) or {}
        source = item["source"]
        arr = ArrWatcher.arr_config(source, cfg)
        if arr is None:
            return {}
        if source == "sonarr":
            series_id = item.get("arr_parent_id")
            series = await self._cached(("series", series_id), lambda: sonarr_api.get_series(arr, series_id)) \
                if series_id else None
            if series is None:
                raise RuntimeError(f"Sonarr series {series_id} could not be fetched")
            ep = await self._cached(("episode", item["arr_item_id"]),
                                    lambda: sonarr_api.get_episode(arr, item["arr_item_id"]))
            monitored = bool(series.get("monitored", True)) and bool((ep or {}).get("monitored", True))
            return {
                "title": series.get("title"),
                "original_language": (series.get("originalLanguage") or {}).get("name"),
                "tags": await self._tag_names(source, arr, series.get("tags")),
                "monitored": monitored,
                "series_type": series.get("seriesType"),
            }
        movie_id = item["arr_item_id"]
        movie = await self._cached(("movie", movie_id), lambda: radarr_api.get_movie(arr, movie_id))
        if movie is None:
            raise RuntimeError(f"Radarr movie {movie_id} could not be fetched")
        return {
            "title": movie.get("title"),
            "original_language": (movie.get("originalLanguage") or {}).get("name"),
            "tags": await self._tag_names(source, arr, movie.get("tags")),
            "monitored": bool(movie.get("monitored", True)),
            "series_type": None,
        }
