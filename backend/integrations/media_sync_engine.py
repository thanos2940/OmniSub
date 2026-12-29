"""
MediaSyncEngine — Sonarr + Radarr library synchronization.

Uses Sonarr (/api/v3/series, /api/v3/episode)
and Radarr (/api/v3/movie) as the source of truth, then scans the local
filesystem via SubtitleScannerService to determine translation needs.

Responsibilities:
  - Create/update Omnisub projects from Sonarr/Radarr data
  - Import English subtitle files found on disk
  - Detect episodes/movies missing the target subtitle
  - Mark removed projects as disabled; prune episodes whose source subtitle is gone
    from disk (mirroring the directory), deleting their exported translations too

Does NOT trigger translations — that is handled by the translation
pipeline in main.py.
"""

import asyncio
import contextlib
import json
import logging
import os
import re
import time
import weakref
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Any, Tuple

from .sonarr import SonarrConfig, get_all_series, get_episodes, get_episode_files
from .radarr import RadarrConfig, get_all_movies
from .subtitle_scanner import ScanResult, SubtitleScannerService, _DirectoryIndex
from .path_resolver import PathResolver
from utils.text_repair import decode_subtitle_bytes

logger = logging.getLogger(__name__)

# Sentinel distinguishing omitted prefetch arguments from an explicit None
# (e.g. a prefetched None from get_episode_files that must still trigger INT-P0-01).
_UNSET = object()

# Single-flight lock for full_sync() ONLY (event-loop-scoped so tests with fresh loops
# never hit cross-loop errors; filtered/on-demand _sync_series/_sync_movie never acquire it).
_FULL_SYNC_LOCKS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = (
    weakref.WeakKeyDictionary()
)


def _get_full_sync_lock() -> asyncio.Lock:
    """Return the single-flight asyncio.Lock for full_sync() on the current event loop."""
    loop = asyncio.get_running_loop()
    lock = _FULL_SYNC_LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _FULL_SYNC_LOCKS[loop] = lock
    return lock


# ---------------------------------------------------------------------------
# Sanitization helpers
# ---------------------------------------------------------------------------

def make_project_name(title: str) -> str:
    """Sanitize a show/movie title into a valid Omnisub project name."""
    sanitized = re.sub(r'[<>:"/\\|?*]', '', title)
    sanitized = re.sub(r'\s+', ' ', sanitized).strip()
    return sanitized[:80] if sanitized else "Untitled"


def make_episode_name(season: int, episode: int) -> str:
    """Generate a zero-padded SxxExx episode identifier."""
    return f"S{season:02d}E{episode:02d}"


def secondary_episode_name(base: str, ext: str) -> str:
    """Generate f"{base} [{ext}]" for alternate subtitle formats."""
    return f"{base} [{ext}]"


_ASS_EXTENSIONS = (".ass", ".ssa")


def prefer_ass_for_project(project_meta: Optional[Dict]) -> bool:
    """Should this project treat ``.ass`` as the subtitle format that must exist?

    When on, an episode with only an ``.srt`` still gets its container probed for a
    muxed ASS track, and the extracted ``.ass`` becomes the episode's primary source
    (the ``.srt`` moves to a dual-format sibling and keeps its own translation).

    The project setting ``prefer_ass_format`` is a tri-state:

    - ``"auto"`` (default) — on for Sonarr series typed **anime**, off otherwise.
      Anime releases carry their real subtitles as typeset ASS; an ``.srt`` next to
      one is usually a stripped-down convenience track, so "has a subtitle already"
      is the wrong test for them.
    - ``True`` / ``"always"`` — on regardless of type.
    - ``False`` / ``"never"`` — off regardless of type.

    Explicit beats automatic, so a user who turns it off for one anime keeps it off.
    """
    meta = project_meta or {}
    value = (meta.get("settings") or {}).get("prefer_ass_format", "auto")

    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in ("always", "true", "on", "yes", "1"):
            return True
        if normalized in ("never", "false", "off", "no", "0"):
            return False
    elif value is not None:
        return bool(value)

    if (meta.get("series_type") or "").strip().lower() == "anime":
        return True
    if meta.get("is_anime") is True or str(meta.get("type", "")).strip().lower() == "anime":
        return True
    genres = meta.get("genres") or []
    if any(str(g).strip().lower() == "anime" for g in genres):
        return True
    tags = meta.get("tags") or []
    if any("anime" in str(t).strip().lower() for t in tags):
        return True
    if "anime" in (meta.get("show_name") or "").strip().lower():
        return True
    return False


def work_facts(item: Dict) -> Dict:
    """What Sonarr/Radarr know of a series or movie that helps translate it: the year, genres and overview
    (stored as ``arr_year``, ``arr_genres``, ``arr_overview``; a new show's context guide and glossary are
    built from them, services/project_bootstrap.py)."""
    facts: Dict[str, Any] = {}
    if isinstance(item.get("year"), int) and item["year"] > 0:
        facts["arr_year"] = item["year"]
    genres = [g for g in item.get("genres") or [] if isinstance(g, str) and g.strip()]
    if genres:
        facts["arr_genres"] = genres[:8]
    overview = " ".join(str(item.get("overview") or "").split())
    if overview:
        facts["arr_overview"] = overview[:1500]
    # Provider ids: playback webhooks (services/playback.py) match a show or movie by them before the title.
    for key, field_name in (("tvdb", "tvdbId"), ("tmdb", "tmdbId"), ("imdb", "imdbId")):
        value = item.get(field_name)
        if value not in (None, "", 0):
            facts[f"arr_{key}_id"] = str(value)
    language = item.get("originalLanguage")   # Sonarr v4 / Radarr: {"id": 8, "name": "Japanese"}
    if isinstance(language, dict):
        language = language.get("name")
    if isinstance(language, str) and language.strip() and language.strip().lower() not in ("unknown", "any"):
        facts["arr_original_language"] = language.strip()[:40]
    return facts


def _movie_disambiguator(movie_data: Dict) -> str:
    """Suffix (year, or Radarr id as fallback) for movies that share a title —
    e.g. two different releases both titled "The Power". Extracted once so every
    call site agrees on the same suffix instead of re-deriving it independently."""
    movie_year = movie_data.get("year")
    if not movie_year:
        movie_file = movie_data.get("movieFile") or {}
        path = movie_file.get("path", "")
        if path:
            match = re.search(r'\b(19\d\d|20\d\d)\b', Path(path).name)
            if match:
                movie_year = int(match.group(1))
    return f" ({movie_year})" if movie_year else f" (id-{movie_data.get('id')})"


def movie_project_name(movie_data: Dict, adopted: Optional[str] = None) -> str:
    """Resolve the Omnisub project name for a movie.

    If ``adopted`` is given (an existing project already linked to this Radarr
    movie via arr_radarr_id), it wins — reusing the project a user already has
    translations/glossary/TM in, rather than minting a new disambiguated name and
    orphaning the old one. Only movies with no matching existing project get the
    new "Title (year)" / "Title (id-N)" disambiguated name.
    """
    if adopted:
        return adopted
    title = movie_data.get("title", "Unknown")
    return make_project_name(f"{title}{_movie_disambiguator(movie_data)}")


# ---------------------------------------------------------------------------
# Result type
# ---------------------------------------------------------------------------

@dataclass
class SyncResult:
    """Summary of a full sync run."""
    new_projects: int = 0
    updated_episodes: int = 0
    new_episodes: int = 0
    removed_episodes: int = 0
    disabled_projects: int = 0
    re_enabled_projects: int = 0
    skipped_no_subs: int = 0
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    synced_series: List[Dict] = field(default_factory=list)
    synced_movies: List[Dict] = field(default_factory=list)
    unreachable_paths: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict:
        return {
            "new_projects": self.new_projects,
            "updated_episodes": self.updated_episodes,
            "new_episodes": self.new_episodes,
            "removed_episodes": self.removed_episodes,
            "disabled_projects": self.disabled_projects,
            "re_enabled_projects": self.re_enabled_projects,
            "skipped_no_subs": self.skipped_no_subs,
            "errors": self.errors,
            "warnings": self.warnings,
            "synced_series_count": len(self.synced_series),
            "synced_movies_count": len(self.synced_movies),
            "unreachable_paths": self.unreachable_paths,
        }


# ---------------------------------------------------------------------------
# Sync engine
# ---------------------------------------------------------------------------

class MediaSyncEngine:
    """Synchronize Sonarr + Radarr libraries with Omnisub projects.

    Usage::

        engine = MediaSyncEngine(
            sonarr_config=sonarr_cfg,
            radarr_config=radarr_cfg,
            resolver=PathResolver(mappings),
            target_lang_code="el",
        )
        result = await engine.full_sync(progress_callback=update_job)
    """

    _EMBEDDED_PROBE_CONCURRENCY = 4

    def __init__(
        self,
        sonarr_config: Optional[SonarrConfig] = None,
        radarr_config: Optional[RadarrConfig] = None,
        resolver: Optional[PathResolver] = None,
        source_lang_code: str = "en",
        target_lang_code: str = "el",
        target_language: str = "Greek",      # Human-readable name for metadata
        embedded_extraction: bool = False,
        embedded_keywords: Optional[str] = None,
        scan_ass: bool = True,
    ):
        self.sonarr = sonarr_config
        self.radarr = radarr_config
        self.resolver = resolver or PathResolver()
        self.scan_ass = scan_ass
        self.scanner = SubtitleScannerService(source_lang_code, target_lang_code, include_ass=scan_ass)
        self.source_lang_code = source_lang_code
        self.target_lang_code = target_lang_code
        self.target_language = target_language
        # Embedded ASS extraction (docs/PLAN_embedded_ass_extraction.md). Off by default
        # or when scan_ass is disabled.
        self.embedded_extraction = embedded_extraction and scan_ass
        from integrations import embedded_subs as _embedded_subs
        self.embedded_keywords = _embedded_subs.parse_keywords(embedded_keywords)
        self._embedded_tools = None
        self._embedded_tools_resolved = False
        self._embedded_probe_semaphores: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = (
            weakref.WeakKeyDictionary()
        )

    # ------------------------------------------------------------------
    # Webhook Payload Validation & Translation Reuse Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def validate_sonarr_payload(payload: Any) -> Optional[str]:
        """Validate Sonarr webhook payload schema synchronously (INT-P1-06).
        Returns None if valid, or a diagnostic error string if invalid.
        """
        if not isinstance(payload, dict):
            return "Payload body must be a JSON object."
        event_type = payload.get("eventType")
        if not event_type or not isinstance(event_type, str):
            return "Missing or invalid 'eventType' string field."
        if event_type == "Test":
            return None
        if event_type in ("Download", "EpisodeFileRenamed"):
            errors = []
            series = payload.get("series")
            if not isinstance(series, dict) or not series.get("title"):
                errors.append("missing or invalid 'series.title'")
            episodes = payload.get("episodes")
            if not isinstance(episodes, list) or len(episodes) == 0:
                errors.append("missing or empty 'episodes' list")
            episode_file = payload.get("episodeFile")
            if not isinstance(episode_file, dict) or not episode_file.get("path"):
                errors.append("missing or invalid 'episodeFile.path'")
            if errors:
                return f"Invalid Sonarr payload for event '{event_type}': {'; '.join(errors)}"
        if event_type == "Rename":
            # The real webhook: no 'episodes' / 'episodeFile', one entry per renamed file.
            return MediaSyncEngine._validate_rename_payload(
                "Sonarr", payload, "series", "renamedEpisodeFiles")
        return None

    @staticmethod
    def _validate_rename_payload(service: str, payload: Dict, parent_key: str, list_key: str) -> Optional[str]:
        errors = []
        parent = payload.get(parent_key)
        if not isinstance(parent, dict) or not parent.get("title"):
            errors.append(f"missing or invalid '{parent_key}.title'")
        files = payload.get(list_key)
        if not isinstance(files, list):
            errors.append(f"missing or invalid '{list_key}' list")
        elif any(not isinstance(f, dict) or not f.get("path") for f in files):
            errors.append(f"every '{list_key}' entry needs a 'path'")
        if errors:
            return f"Invalid {service} payload for event 'Rename': {'; '.join(errors)}"
        return None

    @staticmethod
    def validate_radarr_payload(payload: Any) -> Optional[str]:
        """Validate Radarr webhook payload schema synchronously (INT-P1-06).
        Returns None if valid, or a diagnostic error string if invalid.
        """
        if not isinstance(payload, dict):
            return "Payload body must be a JSON object."
        event_type = payload.get("eventType")
        if not event_type or not isinstance(event_type, str):
            return "Missing or invalid 'eventType' string field."
        if event_type == "Test":
            return None
        if event_type in ("Download", "MovieFileRenamed"):
            errors = []
            movie = payload.get("movie")
            if not isinstance(movie, dict) or not movie.get("title"):
                errors.append("missing or invalid 'movie.title'")
            movie_file = payload.get("movieFile")
            if not isinstance(movie_file, dict) or not movie_file.get("path"):
                errors.append("missing or invalid 'movieFile.path'")
            if errors:
                return f"Invalid Radarr payload for event '{event_type}': {'; '.join(errors)}"
        if event_type == "Rename":
            return MediaSyncEngine._validate_rename_payload("Radarr", payload, "movie", "renamedMovieFiles")
        return None

    def _mark_queue_item_completed(self, project_name: str, episode_name: str) -> None:
        """Mark translation queue items completed when target subtitle exists or is imported."""
        try:
            from services.agent_task_service import agent_task_service
            agent_task_service.mark_task_completed(project_name, episode_name)
        except Exception:
            try:
                from utils.translation_queue import TranslationQueue
                from datetime import datetime, timezone
                q = TranslationQueue()
                now_str = datetime.now(timezone.utc).isoformat()
                with q._conn() as conn:
                    conn.execute("""
                        UPDATE translation_queue
                        SET status = 'completed', completed_at = COALESCE(completed_at, ?)
                        WHERE project_name = ? AND episode_name = ? AND status IN ('pending', 'running')
                    """, (now_str, project_name, episode_name))
                    conn.commit()
            except Exception:
                pass

    def _reuse_and_export_existing_translation(
        self,
        project_name: str,
        episode_name: str,
        media_path: str,
        scan,
        storage,
        existing_meta: Optional[Dict] = None,
    ) -> bool:
        """Reuse existing translation in storage upon media release upgrade/rename (INT-P1-04).

        If storage contains translated cues (data.json), re-exports the existing
        translation to the new media stem instead of triggering an LLM re-translation.
        Returns True if an existing translation was successfully reused and re-exported.
        """
        if scan.has_target_sub:
            return False

        if existing_meta is None:
            existing_meta = storage.load_episode_metadata(project_name, episode_name)
        if not existing_meta:
            return False

        meta_has_translated_cues = existing_meta.get("has_translated_cues")
        meta_marked_translated = bool(
            existing_meta.get("translated")
            or existing_meta.get("translation_status") == "completed"
        )
        if not meta_marked_translated:
            if meta_has_translated_cues is False:
                return False
            if existing_meta.get("line_count") == 0 and meta_has_translated_cues is not True:
                return False

        ep_data = storage.load_episode(project_name, episode_name)
        if not ep_data or not ep_data.get("data"):
            if meta_has_translated_cues is None and not meta_marked_translated:
                existing_meta["has_translated_cues"] = False
                try:
                    storage.save_episode_metadata(project_name, episode_name, existing_meta, update_stats=False)
                except Exception:
                    pass
            return False

        from utils.language_codes import to_code
        target_lang = self.target_language or "Greek"
        target_code = to_code(target_lang) or "el"

        has_translated_cues = any(
            bool((line.get("translations", {}) or {}).get(target_code) or line.get("translated"))
            for line in ep_data["data"]
        )
        if not has_translated_cues and not existing_meta.get("translated"):
            if meta_has_translated_cues is None:
                any_translated_cue = any(
                    isinstance(line.get("translations"), dict)
                    and any(bool(v) for v in line["translations"].values())
                    for line in ep_data["data"]
                )
                if not any_translated_cue:
                    existing_meta["has_translated_cues"] = False
                    try:
                        storage.save_episode_metadata(project_name, episode_name, existing_meta, update_stats=False)
                    except Exception:
                        pass
            return False

        try:
            from services.translation.export_formatter import auto_export_translated_subtitle

            existing_meta["arr_media_path"] = media_path
            exported_path = auto_export_translated_subtitle(
                project_name, episode_name, ep_data["data"], existing_meta, lang_code=target_code
            )
            if not exported_path:
                return False

            # Update scan result so downstream callers know target sub is present on disk
            scan.has_target_sub = True
            scan.target_sub_path = exported_path

            # Update metadata
            existing_meta["arr_media_path"] = media_path
            existing_meta["arr_has_target"] = True
            existing_meta["arr_target_path"] = exported_path
            existing_meta["translated"] = True
            existing_meta["translation_status"] = "completed"
            existing_meta["has_translated_cues"] = True
            storage.save_episode_metadata(project_name, episode_name, existing_meta, update_stats=False)

            logger.info(
                f"Sync/Webhook: Reused existing translation for {project_name}/{episode_name} upon "
                f"media release upgrade/rename; re-exported to {exported_path}"
            )
            return True
        except Exception as e:
            logger.error(
                f"Failed to reuse and re-export existing translation for {project_name}/{episode_name}: {e}",
                exc_info=True,
            )
            return False

    # ------------------------------------------------------------------
    # Full sync
    # ------------------------------------------------------------------

    async def full_sync(self, progress_callback=None) -> SyncResult:
        """Run a complete sync cycle against both Sonarr and Radarr.

        Serialized by a module-level single-flight lock so overlapping full_sync()
        triggers never race on create_project / import_and_clean_srt / pruning.
        Filtered/on-demand syncs (_sync_series(episode_filter=...), webhooks) do
        NOT acquire this lock and remain non-blocking.
        """
        async with _get_full_sync_lock():
            return await self._run_full_sync(progress_callback=progress_callback)

    async def _run_full_sync(self, progress_callback=None) -> SyncResult:
        from utils import storage
        from utils.srt_parser import parse_srt

        result = SyncResult()

        def _progress(pct: float, msg: str):
            if progress_callback:
                progress_callback(progress=pct, message=msg)

        loop = asyncio.get_running_loop()
        # Track all project names seen during this sync
        seen_project_names: set = set()
        existing_projects = await loop.run_in_executor(None, storage.list_projects)
        existing_projects_set = set(existing_projects)
        
        existing_arr_projects: set = set()
        existing_project_meta: Dict[str, Dict] = {}
        all_project_meta: Dict[str, Dict] = {}
        # Maps a Radarr movie id to the existing project already linked to it, so a
        # movie whose project predates the "Title (year)" disambiguation naming
        # scheme is adopted (reused) instead of spawning a duplicate suffixed
        # project and orphaning the original's translations/glossary/TM.
        radarr_id_to_project: Dict[str, str] = {}
        meta_sem = asyncio.Semaphore(16)
        async def load_meta(p_name):
            async with meta_sem:
                try:
                    meta = await loop.run_in_executor(None, storage.load_project_metadata, p_name)
                except Exception as e:
                    logger.warning(f"Failed to load metadata for project '{p_name}': {e}")
                    meta = None
                if meta:
                    all_project_meta[p_name] = meta
                    if meta.get("arr_source"):
                        existing_arr_projects.add(p_name)
                        existing_project_meta[p_name] = meta
                    rid = meta.get("arr_radarr_id")
                    if rid is not None:
                        radarr_id_to_project[str(rid)] = p_name
        await asyncio.gather(*[load_meta(p) for p in existing_projects])

        # O(1) sibling glossary/context inheritance index built in sorted project order
        inheritance_index: Dict[str, tuple] = {}
        for p_name in sorted(existing_projects):
            meta = all_project_meta.get(p_name)
            if not meta:
                continue
            show_name_lower = (meta.get("show_name") or "").lower()
            if not show_name_lower or show_name_lower in inheritance_index:
                continue
            glossary = meta.get("glossary") or {}
            if glossary.get("terms"):
                inheritance_index[show_name_lower] = (
                    p_name,
                    glossary,
                    meta.get("context_guide", ""),
                )

        # --- Sonarr & Radarr sync (concurrent when both enabled) ---
        pending_sync_timestamps: List[Tuple[str, str]] = []
        sonarr_enabled = bool(self.sonarr and self.sonarr.enabled and self.sonarr.api_key)
        radarr_enabled = bool(self.radarr and self.radarr.enabled and self.radarr.api_key)

        sonarr_weight = 45.0 if (sonarr_enabled and radarr_enabled) else (85.0 if sonarr_enabled else 0.0)
        radarr_weight = 40.0 if (sonarr_enabled and radarr_enabled) else (85.0 if radarr_enabled else 0.0)
        sonarr_frac = 0.0
        radarr_frac = 0.0
        max_reported_pct = 0.0

        def _report_sync_progress(msg: str):
            nonlocal max_reported_pct
            pct = 5.0 + sonarr_weight * sonarr_frac + radarr_weight * radarr_frac
            pct = min(90.0, max(max_reported_pct, pct))
            max_reported_pct = pct
            _progress(pct, msg)

        sonarr_queried = False
        sonarr_failed = False
        all_series = []

        async def _sync_sonarr_source():
            nonlocal sonarr_queried, sonarr_failed, all_series, sonarr_frac
            if not sonarr_enabled:
                return
            _report_sync_progress("Fetching series from Sonarr...")
            sonarr_queried = True
            try:
                all_series = await get_all_series(self.sonarr)
            except Exception as e:
                err = f"Failed to fetch Sonarr series: {e}"
                logger.error(err)
                result.errors.append(err)
                all_series = []
                sonarr_failed = True
                sonarr_frac = 1.0
                return

            total = len(all_series)
            done = 0

            sem = asyncio.Semaphore(8)  # Concurrency limit for series syncing

            async def sync_one_series(series):
                nonlocal done, sonarr_frac
                series_title = series.get("title", "Unknown")
                project_name = make_project_name(series_title)
                seen_project_names.add(project_name)

                async with sem:
                    try:
                        sync_info = await self._sync_series(
                            series,
                            project_name,
                            result,
                            storage,
                            parse_srt,
                            existing_projects_set,
                            preloaded_meta=all_project_meta.get(project_name),
                            inheritance_index=inheritance_index,
                            pending_sync_timestamps=pending_sync_timestamps,
                        )
                        if sync_info:
                            result.synced_series.append(sync_info)
                    except Exception as e:
                        err = f"Error syncing series '{series_title}': {e}"
                        logger.error(err, exc_info=True)
                        result.errors.append(err)

                done += 1
                sonarr_frac = done / max(total, 1)
                _report_sync_progress(f"Synced series: {series_title} ({done}/{total})")

            await asyncio.gather(*[sync_one_series(s) for s in all_series])
            sonarr_frac = 1.0

        radarr_queried = False
        radarr_failed = False
        all_movies = []

        async def _sync_radarr_source():
            nonlocal radarr_queried, radarr_failed, all_movies, radarr_frac
            if not radarr_enabled:
                return
            _report_sync_progress("Fetching movies from Radarr...")
            radarr_queried = True
            try:
                all_movies = await get_all_movies(self.radarr)
            except Exception as e:
                err = f"Failed to fetch Radarr movies: {e}"
                logger.error(err)
                result.errors.append(err)
                all_movies = []
                radarr_failed = True
                radarr_frac = 1.0
                return

            total = len(all_movies)
            done = 0

            sem = asyncio.Semaphore(15)  # Concurrency limit for movie syncing (faster disk scans)

            async def sync_one_movie(movie):
                nonlocal done, radarr_frac
                movie_title = movie.get("title", "Unknown")
                radarr_id = movie.get("id")
                adopted_name = radarr_id_to_project.get(str(radarr_id)) if radarr_id is not None else None
                project_name = movie_project_name(movie, adopted=adopted_name)
                seen_project_names.add(project_name)

                async with sem:
                    try:
                        sync_info = await self._sync_movie(
                            movie,
                            project_name,
                            result,
                            storage,
                            parse_srt,
                            existing_projects_set,
                            preloaded_meta=all_project_meta.get(project_name),
                            pending_sync_timestamps=pending_sync_timestamps,
                        )
                        if sync_info:
                            result.synced_movies.append(sync_info)
                    except Exception as e:
                        err = f"Error syncing movie '{movie_title}': {e}"
                        logger.error(err, exc_info=True)
                        result.errors.append(err)

                done += 1
                radarr_frac = done / max(total, 1)
                _report_sync_progress(f"Synced movie: {movie_title} ({done}/{total})")

            await asyncio.gather(*[sync_one_movie(m) for m in all_movies])
            radarr_frac = 1.0

        await asyncio.gather(_sync_sonarr_source(), _sync_radarr_source())

        # --- Disable removed projects ---
        _progress(92.0, "Checking for removed entries...")

        existing_series_count = sum(1 for m in existing_project_meta.values() if m.get("arr_media_type") == "series")
        existing_movies_count = sum(1 for m in existing_project_meta.values() if m.get("arr_media_type") == "movie")

        # Determine if each service is safe to prune from
        sonarr_safe_to_prune = sonarr_queried and not sonarr_failed
        if sonarr_safe_to_prune and len(all_series) == 0 and existing_series_count > 0:
            logger.warning(
                f"Sonarr returned 0 series while {existing_series_count} series exist in storage. "
                "Skipping series disablement as an empty-response safeguard."
            )
            result.warnings.append("Sonarr returned 0 series; skipped series disablement safeguard.")
            sonarr_safe_to_prune = False

        radarr_safe_to_prune = radarr_queried and not radarr_failed
        if radarr_safe_to_prune and len(all_movies) == 0 and existing_movies_count > 0:
            logger.warning(
                f"Radarr returned 0 movies while {existing_movies_count} movies exist in storage. "
                "Skipping movie disablement as an empty-response safeguard."
            )
            result.warnings.append("Radarr returned 0 movies; skipped movie disablement safeguard.")
            radarr_safe_to_prune = False

        series_to_disable = []
        movies_to_disable = []
        other_to_disable = []

        for p in existing_arr_projects:
            if p in seen_project_names:
                continue
            meta = existing_project_meta.get(p)
            if not meta or meta.get("arr_disabled"):
                continue

            media_type = meta.get("arr_media_type")
            if media_type == "series":
                if sonarr_safe_to_prune:
                    series_to_disable.append(p)
            elif media_type == "movie":
                if radarr_safe_to_prune:
                    movies_to_disable.append(p)
            else:
                # Unknown/unspecified type: only allow if BOTH services ran safely
                if sonarr_safe_to_prune and radarr_safe_to_prune:
                    other_to_disable.append(p)

        # Circuit breaker: Abort mass disablement if candidate count exceeds threshold
        if existing_series_count > 0 and len(series_to_disable) > 10 and len(series_to_disable) > 0.3 * existing_series_count:
            msg = (
                f"Circuit breaker triggered: Sonarr sync candidate disable count ({len(series_to_disable)}) "
                f"exceeds 30% of existing series ({existing_series_count}). Disablement skipped."
            )
            logger.warning(msg)
            result.warnings.append(msg)
            series_to_disable.clear()

        if existing_movies_count > 0 and len(movies_to_disable) > 20 and len(movies_to_disable) > 0.3 * existing_movies_count:
            msg = (
                f"Circuit breaker triggered: Radarr sync candidate disable count ({len(movies_to_disable)}) "
                f"exceeds 30% of existing movies ({existing_movies_count}). Disablement skipped."
            )
            logger.warning(msg)
            result.warnings.append(msg)
            movies_to_disable.clear()

        candidates_to_disable = series_to_disable + movies_to_disable + other_to_disable

        async def disable_project(p_name):
            disabled = await loop.run_in_executor(
                None, self._disable_project_atomic, storage, p_name
            )
            if disabled:
                result.disabled_projects += 1

        await asyncio.gather(*[disable_project(p) for p in candidates_to_disable])

        # --- Re-enable projects that reappeared ---
        async def re_enable_project(p_name):
            re_enabled = await loop.run_in_executor(
                None, self._re_enable_project_atomic, storage, p_name
            )
            if re_enabled:
                result.re_enabled_projects += 1

        re_enable_candidates = [
            p for p in seen_project_names
            if p in existing_arr_projects
            and existing_project_meta.get(p, {}).get("arr_disabled")
            and not existing_project_meta.get(p, {}).get("ignored_by_user")
        ]
        await asyncio.gather(*[re_enable_project(p) for p in re_enable_candidates])

        if pending_sync_timestamps:
            await loop.run_in_executor(
                None, self._flush_sync_timestamps, storage, pending_sync_timestamps
            )

        _progress(98.0, "Finalizing sync...")
        logger.info(
            f"MediaSyncEngine complete: {result.new_projects} new projects, "
            f"{result.new_episodes} new episodes, "
            f"{result.disabled_projects} disabled"
        )
        return result

    # ------------------------------------------------------------------
    # Metadata update helper
    # ------------------------------------------------------------------

    @staticmethod
    def _has_substantive_metadata_changes(preloaded_meta: Optional[Dict], updates: Dict) -> bool:
        """Return True if preloaded_meta is absent or any non-timestamp field in updates differs."""
        if preloaded_meta is None:
            return True
        for k, v in updates.items():
            if k == "arr_last_sync":
                continue
            if k not in preloaded_meta or preloaded_meta[k] != v:
                return True
        return False

    @staticmethod
    def _flush_sync_timestamps(storage, items: List[Tuple[str, str]]) -> None:
        """Persist queued arr_last_sync timestamps in one SQLite commit and one cache patch."""
        if not items:
            return
        latest_by_project: Dict[str, str] = {}
        for project_name, ts in items:
            if project_name and ts:
                prev = latest_by_project.get(project_name)
                if prev is None or ts > prev:
                    latest_by_project[project_name] = ts
        if not latest_by_project:
            return

        flush_fn = getattr(storage, "batch_update_sync_timestamps", None)
        if callable(flush_fn):
            flush_fn(latest_by_project)
            return

        try:
            from utils import metadata_index
            from utils.storage_modules.atomic_io import _get_resolved_projects_dir
            from utils.storage_modules.stats_and_index import batch_update_library_cache_sync_timestamps

            projects_root = str(_get_resolved_projects_dir())
            metadata_index.batch_update_arr_last_sync(projects_root, list(latest_by_project.items()))
            batch_update_library_cache_sync_timestamps(latest_by_project, projects_root=projects_root)
        except Exception as e:
            logger.debug(f"Failed to flush sync timestamps: {e}")

    @staticmethod
    def _update_project_metadata(storage, project_name: str, updates: Dict) -> Optional[Dict]:
        """Merge updates into project.json atomically, with fallback for mock storage."""
        update_fn = getattr(storage, "update_project_metadata", None)
        if callable(update_fn):
            return update_fn(project_name, updates)
        meta = storage.load_project_metadata(project_name)
        if not meta:
            return None
        meta.update(updates)
        storage.save_project_metadata(project_name, meta)
        return meta

    @staticmethod
    def _read_project_json_unlocked(storage, project_name: str) -> Optional[Dict]:
        """Read project.json directly when available (caller holds project lock)."""
        proj_dir_fn = getattr(storage, "project_dir", None)
        if not callable(proj_dir_fn):
            return None
        try:
            proj_file = proj_dir_fn(project_name) / "project.json"
            if not proj_file.exists():
                return None
            data = json.loads(proj_file.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    @classmethod
    def _disable_project_atomic(cls, storage, project_name: str) -> bool:
        """Disable a project via atomic metadata merge, preserving concurrent edits."""
        update_fn = getattr(storage, "update_project_metadata", None)
        if callable(update_fn):
            lock_fn = getattr(storage, "get_project_lock", None)
            lock = lock_fn(project_name) if callable(lock_fn) else contextlib.nullcontext()
            with lock:
                current = cls._read_project_json_unlocked(storage, project_name)
                if current is not None and current.get("arr_disabled"):
                    return False
                updated = update_fn(
                    project_name,
                    {"arr_disabled": True, "arr_disabled_at": datetime.now().isoformat()},
                )
                return bool(updated is not None and updated.get("arr_disabled"))
        meta = storage.load_project_metadata(project_name)
        if not meta or meta.get("arr_disabled"):
            return False
        meta = dict(meta)
        meta["arr_disabled"] = True
        meta["arr_disabled_at"] = datetime.now().isoformat()
        storage.save_project_metadata(project_name, meta)
        return True

    @classmethod
    def _re_enable_project_atomic(cls, storage, project_name: str) -> bool:
        """Re-enable a sync-disabled project via atomic merge without un-ignoring user-ignored titles."""
        update_fn = getattr(storage, "update_project_metadata", None)
        if callable(update_fn):
            lock_fn = getattr(storage, "get_project_lock", None)
            lock = lock_fn(project_name) if callable(lock_fn) else contextlib.nullcontext()
            with lock:
                current = cls._read_project_json_unlocked(storage, project_name)
                if current is not None:
                    # A title the user set to Ignored (even mid-sync) MUST stay ignored.
                    if not current.get("arr_disabled") or current.get("ignored_by_user"):
                        return False
                updated = update_fn(
                    project_name,
                    {"arr_disabled": False, "arr_disabled_at": None},
                )
                return bool(updated is not None and not updated.get("arr_disabled"))
        meta = storage.load_project_metadata(project_name)
        if not meta or not meta.get("arr_disabled") or meta.get("ignored_by_user"):
            return False
        meta = dict(meta)
        meta["arr_disabled"] = False
        meta.pop("arr_disabled_at", None)
        storage.save_project_metadata(project_name, meta)
        return True

    # ------------------------------------------------------------------
    # Series sync
    # ------------------------------------------------------------------

    async def _sync_series(
        self, series_data: Dict, project_name: str,
        result: SyncResult, storage, parse_srt, existing_projects_set: set,
        episode_filter: Optional[set] = None,
        preloaded_meta: Optional[Dict] = None,
        inheritance_index: Optional[Dict[str, tuple]] = None,
        *,
        episodes: Any = _UNSET,
        episode_files: Any = _UNSET,
        dir_scans_out: Optional[Dict[str, Any]] = None,
        pending_sync_timestamps: Optional[List[Tuple[str, str]]] = None,
    ) -> Optional[Dict]:
        """Create/update project and import episodes for one series.

        ``episode_filter`` (a set of SxxExx names) restricts the pass to those
        episodes — used by on-demand requests, where importing a whole 500-episode
        anime to translate one episode would be all cost and no benefit. A filtered
        pass sees only part of the series, so it must not prune or rewrite the
        series-wide stats: both read "not seen" as "gone from disk".
        """
        series_id = series_data.get("id")
        series_title = series_data.get("title", "Unknown")
        series_type = series_data.get("seriesType", "standard")
        series_path = series_data.get("path", "")

        loop = asyncio.get_running_loop()

        header_updates: Dict = {
            "arr_last_sync": datetime.now().isoformat(),
            "arr_sonarr_id": series_id,
            "arr_media_type": "series",
            "type": "show",
            # Keep series_type current: the "auto" prefer_ass_format default reads it,
            # so a project created before this field existed (or one Sonarr has since
            # retyped as anime) would otherwise never pick up the anime behaviour.
            "series_type": series_type,
            **work_facts(series_data),
        }

        is_new = project_name not in existing_projects_set
        if is_new:
            # Snapshot before handing the names to a worker thread: full_sync runs
            # several series concurrently and each new one adds to the shared
            # existing_projects_set, so iterating the live set off-thread raises
            # "Set changed size during iteration". Reserve the name in the same
            # breath, before the first await — two titles can sanitize to one
            # project_name (the 80-char truncation in make_project_name collides
            # on long titles), and without the reservation both tasks would see
            # is_new and each create_project over the other.
            existing_snapshot = list(existing_projects_set)
            existing_projects_set.add(project_name)

            if inheritance_index is not None:
                inherited_glossary = {"terms": []}
                inherited_context = ""
                match = inheritance_index.get(series_title.lower())
                if match:
                    sibling_name, sibling_glossary, sibling_context = match
                    inherited_glossary = dict(sibling_glossary)
                    inherited_context = sibling_context
                    logger.info(f"Inherited glossary and context from sibling project: {sibling_name}")
            else:
                # Sibling project inheritance check (run in executor to avoid blocking)
                def get_inherited_data(existing_names):
                    inherited_glossary = {"terms": []}
                    inherited_context = ""
                    show_name_lower = series_title.lower()
                    for existing in existing_names:
                        try:
                            meta = storage.load_project_metadata(existing)
                        except Exception as e:
                            logger.warning(f"Failed to load metadata for {existing} during inheritance check: {e}")
                            meta = None
                        if meta and meta.get("show_name", "").lower() == show_name_lower:
                            if meta.get("glossary", {}).get("terms"):
                                inherited_glossary = meta["glossary"]
                                inherited_context = meta.get("context_guide", "")
                                logger.info(f"Inherited glossary and context from sibling project: {existing}")
                                break
                    return inherited_glossary, inherited_context

                inherited_glossary, inherited_context = await loop.run_in_executor(None, get_inherited_data, existing_snapshot)

            project_meta = await loop.run_in_executor(None, storage.create_project, project_name, {
                "show_name": series_title,
                "target_language": self.target_language,
                "type": "show",
                "arr_source": True,
                "arr_media_type": "series",
                "arr_sonarr_id": series_id,
                "arr_disabled": False,
                "arr_last_sync": header_updates["arr_last_sync"],
                "series_type": series_type,
                "glossary": inherited_glossary,
                "context_guide": inherited_context,
                **work_facts(series_data),
            })
            if project_meta is None:
                project_meta = await loop.run_in_executor(None, storage.load_project_metadata, project_name)
            result.new_projects += 1
            logger.info(f"Created project from Sonarr: {project_name}")
        else:
            if preloaded_meta is not None:
                project_meta = dict(preloaded_meta)
                project_meta.update(header_updates)
            else:
                try:
                    loaded_meta = await loop.run_in_executor(None, storage.load_project_metadata, project_name)
                except Exception as e:
                    logger.warning(f"Failed to load metadata for existing project '{project_name}': {e}")
                    loaded_meta = None
                if loaded_meta:
                    project_meta = dict(loaded_meta)
                    project_meta.update(header_updates)
                else:
                    project_meta = None

        # Resolved once per series: gates embedded probing for .srt-only episodes and
        # the default for dual-format sibling creation below.
        prefer_ass = prefer_ass_for_project(project_meta)

        # Fetch episodes and episode files only when not prefetched by the caller
        if episodes is _UNSET and episode_files is _UNSET:
            episodes, episode_files = await asyncio.gather(
                get_episodes(self.sonarr, series_id),
                get_episode_files(self.sonarr, series_id),
            )
        elif episodes is _UNSET:
            episodes = await get_episodes(self.sonarr, series_id)
        elif episode_files is _UNSET:
            episode_files = await get_episode_files(self.sonarr, series_id)

        # INT-P0-01: Detect Sonarr file API error or empty anomaly
        has_file_episodes = any(ep.get("hasFile") for ep in episodes)
        file_api_error = False
        if episode_files is None:
            file_api_error = True
            msg = f"{project_name}: Sonarr episodefile API returned an error for series {series_id} — aborting series pruning to safeguard subtitles."
            logger.warning(msg)
            result.warnings.append(msg)
            episode_file_map = {}
        elif not episode_files and has_file_episodes:
            file_api_error = True
            msg = f"{project_name}: Sonarr episodefile API returned 0 files but {len(episodes)} episodes report hasFile=True — aborting series pruning to safeguard subtitles."
            logger.warning(msg)
            result.warnings.append(msg)
            episode_file_map = {}
        else:
            episode_file_map = {ef.get("id"): ef.get("path", "") for ef in episode_files if ef.get("id")}

        imported_count = 0
        total_with_file = 0
        translated_count = 0
        episodes_changed = False
        # Episodes found WITH a source subtitle on disk this sync — anything arr-sourced
        # and NOT in here is pruned below so the dashboard mirrors the directory.
        seen_episode_names: set = set()

        # Step 1: Pre-resolve paths (batched off the event loop) and find unique parent directories
        pending_episodes = []
        resolved_episodes = []
        parent_dirs = set()

        for ep in episodes:
            if not ep.get("hasFile"):
                continue

            season = ep.get("seasonNumber", 0)
            episode_num = ep.get("episodeNumber", 0)
            ep_title = ep.get("title", "")
            episode_name = make_episode_name(season, episode_num)
            if episode_filter is not None and episode_name not in episode_filter:
                continue

            # Resolve media path
            ep_file = ep.get("episodeFile")
            if ep_file and isinstance(ep_file, dict):
                raw_media_path = ep_file.get("path", "")
            else:
                ep_file_id = ep.get("episodeFileId")
                if not ep_file_id:
                    continue
                raw_media_path = episode_file_map.get(ep_file_id, "")

            if not raw_media_path:
                continue

            pending_episodes.append({
                "ep": ep,
                "episode_name": episode_name,
                "raw_media_path": raw_media_path,
                "season": season,
                "episode_num": episode_num,
                "ep_title": ep_title,
            })

        dir_scans: Dict[str, Any] = {}
        if pending_episodes:
            map_prefix_fn = getattr(self.resolver, "map_prefix", None)
            mapped_paths: List[Optional[str]] = []
            initial_parent_dirs = set()
            for item in pending_episodes:
                mapped = map_prefix_fn(item["raw_media_path"]) if callable(map_prefix_fn) else None
                mapped_paths.append(mapped)
                if mapped is not None:
                    initial_parent_dirs.add(str(Path(mapped).parent))

            # Step 2: Scan unique mapped parent directories in parallel in a single pass.
            # Iterate a fixed list, not the set — the zip below pairs results back up by
            # position, so the two traversals must be in the same order.
            if initial_parent_dirs:
                parent_dir_list = sorted(initial_parent_dirs)
                scan_tasks = [
                    loop.run_in_executor(None, self.scanner.scan_directory, d_path)
                    for d_path in parent_dir_list
                ]
                scan_results = await asyncio.gather(*scan_tasks)
                dir_scans.update(zip(parent_dir_list, scan_results))

            # Accept mapped paths already confirmed by the directory scan without
            # calling resolver.resolve(); fall back to resolver.resolve() only for
            # unmapped paths, inaccessible folders, or files missing from entries.
            lower_entry_keys: Dict[str, set] = {}

            def _entry_present(d_path: str, d_scan, path_str: str) -> bool:
                if d_scan is None or not d_scan.accessible or not d_scan.entries:
                    return False
                if path_str in d_scan.entries:
                    return True
                norm = str(Path(path_str))
                if norm in d_scan.entries:
                    return True
                if os.name == "nt":
                    lowered = lower_entry_keys.get(d_path)
                    if lowered is None:
                        lowered = {os.path.normcase(k) for k in d_scan.entries}
                        lower_entry_keys[d_path] = lowered
                    return os.path.normcase(norm) in lowered
                return False

            final_paths: List[Optional[str]] = [None] * len(pending_episodes)
            needs_resolve_indices: List[int] = []
            for idx, (item, mapped) in enumerate(zip(pending_episodes, mapped_paths)):
                if mapped is not None:
                    p_dir = str(Path(mapped).parent)
                    if _entry_present(p_dir, dir_scans.get(p_dir), mapped):
                        final_paths[idx] = mapped
                        continue
                needs_resolve_indices.append(idx)

            if needs_resolve_indices:
                fallback_raw_paths = [
                    pending_episodes[idx]["raw_media_path"] for idx in needs_resolve_indices
                ]
                fallback_resolved_paths = await loop.run_in_executor(
                    None, lambda: [self.resolver.resolve(p) for p in fallback_raw_paths]
                )
                extra_parent_dirs = set()
                for idx, media_path in zip(needs_resolve_indices, fallback_resolved_paths):
                    final_paths[idx] = media_path
                    p_dir = str(Path(media_path).parent)
                    if p_dir not in dir_scans:
                        extra_parent_dirs.add(p_dir)
                if extra_parent_dirs:
                    extra_dir_list = sorted(extra_parent_dirs)
                    extra_scan_tasks = [
                        loop.run_in_executor(None, self.scanner.scan_directory, d_path)
                        for d_path in extra_dir_list
                    ]
                    extra_scan_results = await asyncio.gather(*extra_scan_tasks)
                    dir_scans.update(zip(extra_dir_list, extra_scan_results))

            for item, media_path in zip(pending_episodes, final_paths):
                resolved_episodes.append({
                    "ep": item["ep"],
                    "episode_name": item["episode_name"],
                    "media_path": media_path,
                    "season": item["season"],
                    "episode_num": item["episode_num"],
                    "ep_title": item["ep_title"],
                })
                parent_dirs.add(str(Path(media_path).parent))

        if dir_scans_out is not None and dir_scans:
            dir_scans_out.update(dir_scans)

        for d_path in sorted(parent_dirs):
            d_scan = dir_scans.get(d_path)
            if d_scan is not None and not d_scan.accessible:
                if d_path not in result.unreachable_paths:
                    result.unreachable_paths.append(d_path)

        # Pre-resolve per-episode scans and batch-compute fingerprints in parallel using
        # DirEntry handles captured during Step 2.
        fp_targets: Dict[str, Optional[os.DirEntry]] = {}
        for item in resolved_episodes:
            media_path = item["media_path"]
            p_dir = str(Path(media_path).parent)
            dir_scan = dir_scans.get(p_dir)
            if dir_scan is not None and not dir_scan.accessible:
                pre_scan = ScanResult(media_path=media_path, has_source_sub=False, has_target_sub=False)
            else:
                dir_index = dir_scan.index if dir_scan is not None else None
                dir_files = dir_scan.files if dir_scan is not None else None
                if isinstance(dir_index, _DirectoryIndex) or dir_files is not None:
                    # The folder listing is already in memory: the scan is pure lookups.
                    pre_scan = self.scanner.scan_media_file(media_path, dir_index, dir_files)
                else:
                    pre_scan = await loop.run_in_executor(
                        None, self.scanner.scan_media_file, media_path, dir_index, dir_files
                    )
            item["_pre_scan"] = pre_scan
            if pre_scan.has_source_sub:
                entries_map = dir_scan.entries if dir_scan is not None else {}
                if pre_scan.source_sub_path and pre_scan.source_sub_path not in fp_targets:
                    fp_targets[pre_scan.source_sub_path] = entries_map.get(pre_scan.source_sub_path)
                if pre_scan.source_subs and len(pre_scan.source_subs) > 1:
                    seen_exts = set()
                    for sec_path in pre_scan.source_subs[1:]:
                        sec_ext = Path(sec_path).suffix.lstrip(".").lower()
                        if sec_ext in seen_exts:
                            continue
                        seen_exts.add(sec_ext)
                        if sec_path not in fp_targets:
                            fp_targets[sec_path] = entries_map.get(sec_path)

        fingerprint_map: Dict[str, Optional[str]] = {}
        if fp_targets:
            fp_paths = list(fp_targets.keys())
            fp_tasks = [
                loop.run_in_executor(None, self._fingerprint, sub_path, fp_targets[sub_path])
                for sub_path in fp_paths
            ]
            fp_values = await asyncio.gather(*fp_tasks)
            fingerprint_map = dict(zip(fp_paths, fp_values))

        logger.debug(f"Step 3: Processing {len(resolved_episodes)} resolved episodes...")
        # Batch-prefetch existing episode metadata, data.json presence, and original.<ext>
        # presence in one off-thread pass instead of issuing per-episode executor hops.
        prefetched_ep_state: Optional[Dict] = None
        batch_load_sync_state = getattr(storage, "load_episodes_sync_state", None)
        if callable(batch_load_sync_state) and resolved_episodes:
            candidate_state = await loop.run_in_executor(None, batch_load_sync_state, project_name)
            if isinstance(candidate_state, dict):
                prefetched_ep_state = candidate_state

        # Media files with no source sidecar — probed for embedded ASS after the loop
        # so the probes run concurrently instead of serialising this pass.
        embedded_candidates: List[Dict] = []
        lower_dir_entries: Dict[str, Dict[str, os.DirEntry]] = {}
        for item in resolved_episodes:
            ep = item["ep"]
            episode_name = item["episode_name"]
            media_path = item["media_path"]
            season = item["season"]
            episode_num = item["episode_num"]
            ep_title = item["ep_title"]

            p_dir = str(Path(media_path).parent)
            dir_scan = dir_scans.get(p_dir)

            logger.debug(f"  [{episode_name}] Scanning media file...")
            scan = item.pop("_pre_scan")
            logger.debug(f"  [{episode_name}] Scan complete: has_source={scan.has_source_sub}, has_target={scan.has_target_sub}")

            total_with_file += 1
            if scan.has_target_sub:
                translated_count += 1

            # Probe for a muxed ASS track when there's nothing on disk, or when this is
            # an ass-preferring (e.g. anime) project that only has an .srt. Deliberately
            # before the has_source_sub check: an .srt-only episode still imports its
            # .srt now and gains the .ass on the pass after extraction lands.
            if self._wants_embedded_probe(scan, prefer_ass):
                embedded_candidates.append({
                    "episode_name": episode_name,
                    "media_path": media_path,
                    "dir_entry": self._lookup_dir_entry(dir_scan, media_path, lower_dir_entries, p_dir),
                    "import_metadata": {
                        "arr_sonarr_episode_id": ep.get("id"),
                        "episode_title": ep_title,
                        "season": season,
                        "episode": episode_num,
                    },
                })

            if not scan.has_source_sub:
                # Retain the episode so it is visible in the UI with 'No Subtitle' status and can be extracted
                seen_episode_names.add(episode_name)
                if prefetched_ep_state is not None:
                    ep_state = prefetched_ep_state.get(episode_name)
                    existing_meta = ep_state.meta if ep_state is not None else None
                    prefetched_has_orig = ep_state.has_original if ep_state is not None else False
                else:
                    existing_meta = await loop.run_in_executor(None, storage.load_episode_metadata, project_name, episode_name)
                    prefetched_has_orig = None
                if not existing_meta:
                    new_meta = {
                        "arr_source": True,
                        "arr_media_path": media_path,
                        "arr_sonarr_episode_id": ep.get("id"),
                        "episode_title": ep_title,
                        "season": season,
                        "episode": episode_num,
                        "has_source_sub": False,
                        "arr_has_target": scan.has_target_sub,
                        "arr_target_path": scan.target_sub_path if scan.has_target_sub else None,
                        "translated": scan.has_target_sub,
                        "line_count": 0,
                        "original_filename": Path(media_path).name,
                    }
                    def _init_empty_ep():
                        ep_dir = storage.episode_dir(project_name, episode_name)
                        ep_dir.mkdir(parents=True, exist_ok=True)
                        storage.save_episode(project_name, episode_name, [], new_meta, update_stats=False)
                    await loop.run_in_executor(None, _init_empty_ep)
                    episodes_changed = True
                    if scan.has_target_sub:
                        await loop.run_in_executor(None, self._mark_queue_item_completed, project_name, episode_name)
                    imported_count += 1
                    result.new_episodes += 1
                else:
                    meta_changed = False
                    # INT-P1-04: Reuse existing translation if media was upgraded/renamed
                    if not scan.has_target_sub:
                        reused = await loop.run_in_executor(
                            None,
                            self._reuse_and_export_existing_translation,
                            project_name, episode_name, media_path, scan, storage, existing_meta,
                        )
                        if reused:
                            meta_changed = True
                            await loop.run_in_executor(None, self._mark_queue_item_completed, project_name, episode_name)
                    if existing_meta.get("arr_media_path") != media_path:
                        existing_meta["arr_media_path"] = media_path
                        meta_changed = True
                    if existing_meta.get("arr_has_target") != scan.has_target_sub:
                        existing_meta["arr_has_target"] = scan.has_target_sub
                        if scan.has_target_sub:
                            existing_meta["translated"] = True
                            existing_meta["translation_status"] = "completed"
                            await loop.run_in_executor(None, self._mark_queue_item_completed, project_name, episode_name)
                        meta_changed = True
                    if existing_meta.get("has_source_sub") is not False and not existing_meta.get("line_count"):
                        if prefetched_has_orig is not None:
                            orig_exists = prefetched_has_orig
                        else:
                            orig_exists = await loop.run_in_executor(None, storage.original_subtitle_exists, project_name, episode_name)
                        if not orig_exists:
                            existing_meta["has_source_sub"] = False
                            meta_changed = True
                    if meta_changed:
                        await loop.run_in_executor(None, storage.save_episode_metadata, project_name, episode_name, existing_meta, False)
                        episodes_changed = True
                    imported_count += 1

                result.skipped_no_subs += 1
                continue

            seen_episode_names.add(episode_name)
            item["scan"] = scan

            logger.debug(f"  [{episode_name}] Generating fingerprint for {scan.source_sub_path}...")
            if scan.source_sub_path in fingerprint_map:
                fingerprint = fingerprint_map[scan.source_sub_path]
            else:
                dir_entry = dir_scan.entries.get(scan.source_sub_path) if dir_scan is not None else None
                fingerprint = await loop.run_in_executor(
                    None, self._fingerprint, scan.source_sub_path, dir_entry
                )
            if prefetched_ep_state is not None:
                ep_state = prefetched_ep_state.get(episode_name)
                existing_meta = ep_state.meta if ep_state is not None else None
                data_file_exists = ep_state.has_data if ep_state is not None else False
            else:
                logger.debug(f"  [{episode_name}] Loading episode metadata...")
                existing_meta = await loop.run_in_executor(None, storage.load_episode_metadata, project_name, episode_name)
                data_file_exists = None

            should_import = True
            if existing_meta:
                old_fp = existing_meta.get("arr_sub_fingerprint")
                if data_file_exists is None:
                    data_file_exists = await loop.run_in_executor(
                        None,
                        lambda p=project_name, e=episode_name: (storage.episode_dir(p, e) / "data.json").exists(),
                    )
                if not data_file_exists or not existing_meta.get("arr_media_path"):
                    should_import = True
                elif fingerprint is None:
                    should_import = False
                elif old_fp and fingerprint == old_fp:
                    should_import = False
                elif old_fp and fingerprint != old_fp:
                    result.updated_episodes += 1
                else:
                    should_import = False

            # An .ass that has appeared next to the .srt this episode was imported from
            # makes the .ass the new primary. Move the old episode to its sibling name
            # first, or the import below overwrites its translations.
            migrated_sibling = None
            if should_import and existing_meta:
                migrated_sibling = await loop.run_in_executor(
                    None, self._migrate_primary_format_flip,
                    project_name, episode_name, scan, existing_meta,
                )
                if migrated_sibling:
                    seen_episode_names.add(migrated_sibling)
                    existing_meta = None  # the base slot is free; import the .ass fresh

            item["existing_meta"] = existing_meta
            item["was_imported"] = False
            item["migrated_sibling"] = migrated_sibling

            if should_import:
                logger.debug(f"  [{episode_name}] Reading subtitle file...")
                srt_content = await loop.run_in_executor(None, self._read_file, scan.source_sub_path)
                if not srt_content:
                    result.warnings.append(f"Cannot read subtitle: {scan.source_sub_path}")
                    continue
                    
                target_srt_content = None
                if scan.has_target_sub and scan.target_sub_path:
                    # Seed translations from the on-disk target only for a brand-new or
                    # not-yet-translated episode. For one already translated in the app,
                    # the incremental carry-over preserves in-app translations; re-aligning
                    # the on-disk target here would clobber user edits with a possibly-stale
                    # exported file.
                    already_translated = bool(
                        existing_meta and (existing_meta.get("translated")
                                           or existing_meta.get("translation_status") == "completed")
                    )
                    if not already_translated:
                        target_srt_content = await loop.run_in_executor(None, self._read_file, scan.target_sub_path)

                from utils.source_clean import import_and_clean_srt
                def _do_import():
                    logger.debug(f"  [{episode_name}] Running import_and_clean_srt...")
                    import_and_clean_srt(
                        project_name,
                        episode_name,
                        srt_content,
                        filename=Path(scan.source_sub_path).name,
                        fingerprint=fingerprint,
                        target_srt_content=target_srt_content,
                        extra_metadata={
                            "arr_source": True,
                            "arr_sub_path": scan.source_sub_path,
                            "arr_media_path": media_path,
                            "arr_sonarr_episode_id": ep.get("id"),
                            "episode_title": ep_title,
                            "season": season,
                            "episode": episode_num,
                            "arr_has_target": scan.has_target_sub,
                            "arr_target_path": scan.target_sub_path if scan.has_target_sub else None,
                            "arr_translated_from_fingerprint": existing_meta.get("arr_translated_from_fingerprint") if existing_meta else None,
                        },
                        update_stats=False,
                    )
                await loop.run_in_executor(None, _do_import)
                item["was_imported"] = True
                item["existing_meta"] = None
                episodes_changed = True
                if scan.has_target_sub:
                    await loop.run_in_executor(None, self._mark_queue_item_completed, project_name, episode_name)
                imported_count += 1
                result.new_episodes += 1
            else:
                logger.debug(f"  [{episode_name}] Updating existing metadata/target status...")
                # Update existing_meta if source sub or target sub status changed on disk
                meta_changed = False
                if scan.has_source_sub and not existing_meta.get("has_source_sub"):
                    existing_meta["has_source_sub"] = True
                    meta_changed = True

                # INT-P1-04: Reuse existing translation if media was upgraded/renamed
                if not scan.has_target_sub:
                    reused = await loop.run_in_executor(
                        None,
                        self._reuse_and_export_existing_translation,
                        project_name, episode_name, media_path, scan, storage, existing_meta,
                    )
                    if reused:
                        meta_changed = True
                        await loop.run_in_executor(None, self._mark_queue_item_completed, project_name, episode_name)

                if existing_meta.get("arr_has_target") != scan.has_target_sub:
                    existing_meta["arr_has_target"] = scan.has_target_sub
                    if scan.has_target_sub:
                        existing_meta["translated"] = True
                        existing_meta["translation_status"] = "completed"
                        await loop.run_in_executor(None, self._mark_queue_item_completed, project_name, episode_name)
                    meta_changed = True
                
                tgt_path_on_disk = scan.target_sub_path if scan.has_target_sub else None

                if existing_meta.get("arr_target_path") != tgt_path_on_disk:
                    existing_meta["arr_target_path"] = tgt_path_on_disk
                    meta_changed = True

                # Source renamed on disk (same content → same fingerprint, but new path):
                # keep the stored source path/filename current so the dashboard reflects it.
                if existing_meta.get("arr_sub_path") != scan.source_sub_path:
                    existing_meta["arr_sub_path"] = scan.source_sub_path
                    existing_meta["original_filename"] = Path(scan.source_sub_path).name
                    meta_changed = True

                # Media moved/renamed (e.g. *arr relocated it to another share): the export
                # writes next to arr_media_path, so a stale one makes every export fail
                # silently. Refresh it here — this branch is the only path a long-lived,
                # already-imported episode ever takes.
                if existing_meta.get("arr_media_path") != media_path:
                    existing_meta["arr_media_path"] = media_path
                    meta_changed = True

                if meta_changed:
                    await loop.run_in_executor(None, storage.save_episode_metadata, project_name, episode_name, existing_meta, False)
                    episodes_changed = True
                imported_count += 1

        # Episodes with no sidecar: look inside the container for an embedded ASS track.
        if embedded_candidates:
            from utils.translation_queue import PRIORITY_SYNC
            queued = await self._run_embedded_probes(
                project_name, embedded_candidates, PRIORITY_SYNC, result,
                existing_project_meta=project_meta,
            )
            # Treat a queued extraction as "seen" so prune doesn't delete an episode —
            # and its exported translation — in the window before the sidecar is
            # (re)written. Without this, deleting a sidecar by hand would cost the
            # translation too, then silently re-translate it.
            seen_episode_names.update(queued)

        # Sync secondary formats
        create_alt = self._create_alt_formats(project_meta, prefer_ass)

        for item in resolved_episodes:
            if "scan" not in item:
                continue
            scan = item["scan"]
            episode_name = item["episode_name"]
            existing_meta = item.get("existing_meta")
            was_imported = bool(item.get("was_imported"))
            migrated_sibling = item.get("migrated_sibling")
            has_secondary_subs = bool(scan and scan.source_subs and len(scan.source_subs) > 1)
            if not has_secondary_subs and not was_imported and not (existing_meta and existing_meta.get("arr_alt_formats")):
                continue

            media_path = item["media_path"]
            season = item["season"]
            episode_num = item["episode_num"]
            ep_title = item["ep_title"]
            ep = item["ep"]

            p_dir = str(Path(media_path).parent)
            dir_scan = dir_scans.get(p_dir)
            dir_files = dir_scan.files if dir_scan is not None and dir_scan.accessible else None
            dir_index = dir_scan.index if dir_scan is not None and dir_scan.accessible else None

            base_extra_meta = {
                "episode_title": ep_title,
                "season": season,
                "episode": episode_num,
                "arr_sonarr_episode_id": ep.get("id"),
            }
            seen_siblings = await loop.run_in_executor(
                None,
                self._sync_secondary_formats,
                project_name,
                episode_name,
                scan,
                media_path,
                base_extra_meta,
                create_alt,
                result,
                storage,
                dir_files,
                fingerprint_map,
                None if was_imported else existing_meta,
                dir_index,
                None if migrated_sibling else prefetched_ep_state,
            )
            seen_episode_names.update(seen_siblings)

        # Prune arr-sourced episodes whose source subtitle is no longer on disk, so the
        # dashboard mirrors the directory. Their exported translation files are preserved.
        if file_api_error:
            logger.warning(f"{project_name}: skipping series pruning due to Sonarr episode file API error/empty response.")
        elif episode_filter is None:
            removed = await loop.run_in_executor(
                None, self._prune_removed_episodes, project_name, seen_episode_names, result
            )
            result.removed_episodes += removed

        # Persist stats (and deferred header updates for existing projects)
        if not is_new:
            final_updates = dict(header_updates)
            if episode_filter is None:
                final_updates["arr_total_episodes"] = total_with_file
                final_updates["arr_translated_episodes"] = translated_count
            if self._has_substantive_metadata_changes(preloaded_meta, final_updates):
                updated_meta = await loop.run_in_executor(
                    None, self._update_project_metadata, storage, project_name, final_updates
                )
            else:
                updated_meta = preloaded_meta
                sync_ts = final_updates.get("arr_last_sync")
                if sync_ts:
                    if pending_sync_timestamps is not None:
                        pending_sync_timestamps.append((project_name, sync_ts))
                    else:
                        await loop.run_in_executor(
                            None, self._flush_sync_timestamps, storage, [(project_name, sync_ts)]
                        )
            if updated_meta and episode_filter is not None and episodes_changed:
                await loop.run_in_executor(None, storage.update_project_stats_on_change, project_name)
        elif episode_filter is None:
            await loop.run_in_executor(
                None,
                self._update_project_metadata,
                storage,
                project_name,
                {
                    "arr_total_episodes": total_with_file,
                    "arr_translated_episodes": translated_count,
                },
            )
        elif episodes_changed:
            await loop.run_in_executor(None, storage.update_project_stats_on_change, project_name)

        return {
            "title": series_title,
            "project_name": project_name,
            "total_episodes": len(episodes),
            "episodes_with_file": total_with_file,
            "imported_episodes": imported_count,
            "translated_on_disk": translated_count,
            "is_new": is_new,
        }

    def _prune_removed_episodes(self, project_name: str, seen_episode_names: set, result) -> int:
        """Remove arr-sourced episodes whose source subtitle is gone from disk, plus their
        exported translation files. Manually-uploaded episodes are left untouched.

        Safety valve: if NOTHING was seen this sync but episodes exist, treat it as a
        transient scan failure (e.g. an unmounted drive) and skip removal rather than
        wiping the whole project.
        """
        from utils import storage
        existing_eps = storage.list_episodes(project_name)
        if not existing_eps:
            return 0
        if not seen_episode_names:
            result.warnings.append(
                f"{project_name}: no source subtitles found this sync — skipping episode "
                "removal (possible transient scan failure / unmounted path)."
            )
            return 0

        # Match case/whitespace-insensitively: on Windows the regenerated episode_name
        # can differ from the stored folder name only by case, which would otherwise
        # make us delete a still-present episode.
        seen_norm = {s.strip().casefold() for s in seen_episode_names}
        removed = 0
        for ep_name in existing_eps:
            if ep_name in seen_episode_names or ep_name.strip().casefold() in seen_norm:
                continue
            em = storage.load_episode_metadata(project_name, ep_name) or {}
            if not em.get("arr_source"):
                continue  # leave manual uploads alone

            # If the episode's media path or parent folder is unreachable, do NOT prune it.
            media_path = em.get("arr_media_path")
            if media_path:
                parent_dir = str(Path(media_path).parent)
                if parent_dir in result.unreachable_paths:
                    logger.warning(f"Sync: skipping removal of {project_name}/{ep_name} because parent directory is in unreachable_paths: {parent_dir}")
                    continue
                try:
                    if not Path(parent_dir).exists():
                        if parent_dir not in result.unreachable_paths:
                            result.unreachable_paths.append(parent_dir)
                        logger.warning(f"Sync: skipping removal of {project_name}/{ep_name} because parent directory is unreachable: {parent_dir}")
                        continue
                except Exception as e:
                    if parent_dir not in result.unreachable_paths:
                        result.unreachable_paths.append(parent_dir)
                    logger.warning(f"Sync: skipping removal of {project_name}/{ep_name} due to directory access error: {e}")
                    continue

            # Work in flight (a waiting/running queue row or an agent claim) would recreate a
            # bare folder on its next save; leave the episode for the next sync.
            try:
                from utils.translation_queue import TranslationQueue
                busy = TranslationQueue().has_active_row(project_name, ep_name)
            except Exception as e:
                logger.warning(f"Sync: skipping removal of {project_name}/{ep_name}: could not check the queue: {e}")
                continue
            if busy:
                logger.info(f"Sync: not pruning {project_name}/{ep_name} yet — it has queued or running work.")
                continue

            # INT-P0-01: Under NO circumstances delete target subtitles (.el.srt / .el.ass) during sync pruning!
            # Translated subtitles represent expensive LLM work and user edits.
            # Only unregister the missing episode from project storage.
            storage.delete_episode(project_name, ep_name)
            removed += 1
            logger.info(f"Sync: pruned removed episode {project_name}/{ep_name} from project storage (preserved target subtitles on disk).")
        return removed

    def _sync_secondary_formats(
        self, project_name: str, base_episode_name: str, scan, media_path: str,
        base_extra_meta: Dict, create_new: bool, result: SyncResult, storage,
        dir_files=None,
        fingerprints: Optional[Dict[str, Optional[str]]] = None,
        base_meta: Optional[Dict] = None,
        dir_index: Optional[dict] = None,
        prefetched_ep_state: Optional[Dict] = None,
    ) -> set:
        """Import/maintain sibling episodes for every non-primary source format in
        scan.source_subs. Returns the set of sibling episode names that are 'seen'
        (on disk) so the caller can protect them from _prune_removed_episodes.
        """
        seen_siblings = set()
        if not scan or not scan.source_subs or len(scan.source_subs) <= 1:
            if base_meta is None:
                base_meta = storage.load_episode_metadata(project_name, base_episode_name)
            if base_meta and base_meta.get("arr_alt_formats"):
                base_meta["arr_alt_formats"] = []
                storage.save_episode_metadata(project_name, base_episode_name, base_meta, update_stats=False)
            return seen_siblings

        media = Path(media_path)
        stem = self.scanner._get_clean_stem(media)
        has_indexed_subs = isinstance(getattr(dir_index, "subs_by_stem", None), dict)
        if has_indexed_subs:
            files = dir_files
        elif dir_files is not None:
            files = list(dir_files)
        else:
            if not media.parent.exists():
                return seen_siblings
            try:
                files = [f for f in media.parent.iterdir() if f.is_file()]
            except Exception as e:
                logger.warning(f"Failed to list directory for secondary formats: {e}")
                files = []

        # Two source files can share an extension (e.g. "Show.en.srt" AND
        # "Show.eng.srt") — both would otherwise map to the same sibling episode
        # name and fight over its fingerprint every sync. scan.source_subs is
        # already sorted deterministically (richest format, then alphabetical), so
        # keeping the first occurrence per extension is a stable, repeatable pick.
        seen_exts = set()
        deduped_secondaries = []
        for source_path in scan.source_subs[1:]:
            ext = Path(source_path).suffix.lstrip('.').lower()
            if ext in seen_exts:
                continue
            seen_exts.add(ext)
            deduped_secondaries.append(source_path)

        seen_formats = []
        for source_path in deduped_secondaries:
            ext = Path(source_path).suffix.lstrip('.').lower()
            sib_name = secondary_episode_name(base_episode_name, ext)
            if prefetched_ep_state is not None:
                sib_state = prefetched_ep_state.get(sib_name)
                existing_meta = sib_state.meta if sib_state is not None else None
                data_file_exists = sib_state.has_data if sib_state is not None else False
            else:
                existing_meta = storage.load_episode_metadata(project_name, sib_name)
                data_file_exists = None

            if existing_meta is None and not create_new:
                continue

            if fingerprints is not None and source_path in fingerprints:
                fp = fingerprints[source_path]
            else:
                fp = self._fingerprint(source_path)
            tgt_path = self.scanner.same_format_target(
                files, stem, "." + ext, dir_index=dir_index
            )
            has_target = bool(tgt_path)

            should_import = True
            if existing_meta:
                if data_file_exists is None:
                    data_file_exists = (storage.episode_dir(project_name, sib_name) / "data.json").exists()
                old_fp = existing_meta.get("arr_sub_fingerprint")
                if not data_file_exists or not existing_meta.get("arr_media_path"):
                    should_import = True
                elif fp is None:
                    should_import = False
                elif old_fp and fp == old_fp:
                    should_import = False
                elif old_fp and fp != old_fp:
                    result.updated_episodes += 1
                else:
                    should_import = False

            if should_import:
                srt_content = self._read_file(source_path)
                if not srt_content:
                    result.warnings.append(f"Cannot read sibling subtitle: {source_path}")
                    if existing_meta is not None:
                        seen_formats.append(ext)
                    continue

                target_srt_content = None
                if has_target and tgt_path:
                    already_translated = bool(
                        existing_meta and (existing_meta.get("translated")
                                           or existing_meta.get("translation_status") == "completed")
                    )
                    if not already_translated:
                        target_srt_content = self._read_file(tgt_path)

                from utils.source_clean import import_and_clean_srt
                # Clean/merge extra metadata
                extra = dict(base_extra_meta)
                extra.pop("arr_target_path", None)
                extra.pop("arr_has_target", None)
                extra.pop("arr_sub_path", None)
                extra.pop("arr_sub_fingerprint", None)

                import_and_clean_srt(
                    project_name,
                    sib_name,
                    srt_content,
                    filename=Path(source_path).name,
                    fingerprint=fp,
                    target_srt_content=target_srt_content,
                    extra_metadata={
                        "arr_source": True,
                        "arr_sub_path": source_path,
                        "arr_media_path": media_path,
                        "arr_secondary_of": base_episode_name,
                        "arr_source_format": ext,
                        "arr_has_target": has_target,
                        "arr_target_path": tgt_path if has_target else None,
                        "arr_translated_from_fingerprint": existing_meta.get("arr_translated_from_fingerprint") if existing_meta else None,
                        **extra,
                    },
                    update_stats=False,
                )
                result.new_episodes += 1
            else:
                meta_changed = False
                if existing_meta.get("arr_has_target") != has_target:
                    existing_meta["arr_has_target"] = has_target
                    meta_changed = True
                
                tgt_path_on_disk = tgt_path if has_target else None
                if existing_meta.get("arr_target_path") != tgt_path_on_disk:
                    existing_meta["arr_target_path"] = tgt_path_on_disk
                    meta_changed = True

                if existing_meta.get("arr_sub_path") != source_path:
                    existing_meta["arr_sub_path"] = source_path
                    existing_meta["original_filename"] = Path(source_path).name
                    meta_changed = True

                # Keep the export target current when the media file moved (see base episode).
                if existing_meta.get("arr_media_path") != media_path:
                    existing_meta["arr_media_path"] = media_path
                    meta_changed = True

                if meta_changed:
                    storage.save_episode_metadata(project_name, sib_name, existing_meta, False)

            seen_siblings.add(sib_name)
            seen_formats.append(ext)

        if base_meta is None:
            base_meta = storage.load_episode_metadata(project_name, base_episode_name)
        if base_meta:
            if base_meta.get("arr_alt_formats") != seen_formats:
                base_meta["arr_alt_formats"] = seen_formats
                storage.save_episode_metadata(project_name, base_episode_name, base_meta, update_stats=False)

        return seen_siblings

    # ------------------------------------------------------------------
    # Movie sync
    # ------------------------------------------------------------------

    async def _sync_movie(
        self, movie_data: Dict, project_name: str,
        result: SyncResult, storage, parse_srt, existing_projects_set: set,
        preloaded_meta: Optional[Dict] = None,
        *,
        dir_scans_out: Optional[Dict[str, Any]] = None,
        pending_sync_timestamps: Optional[List[Tuple[str, str]]] = None,
    ) -> Optional[Dict]:
        """Create/update project and import subtitle for one movie."""
        loop = asyncio.get_running_loop()
        movie_title = movie_data.get("title", "Unknown")
        radarr_id = movie_data.get("id")

        # Radarr includes movieFile inline if the movie has been downloaded
        movie_file = movie_data.get("movieFile")
        raw_media_path = movie_file.get("path", "") if movie_file else ""

        header_updates: Dict = {
            "arr_last_sync": datetime.now().isoformat(),
            "arr_radarr_id": radarr_id,
            "arr_media_type": "movie",
            "type": "movie",
            **work_facts(movie_data),
        }

        is_new = project_name not in existing_projects_set
        if is_new:
            # Reserve before the first await so two movies resolving to the same
            # project_name can't both create it (see _sync_series).
            existing_projects_set.add(project_name)
            project_meta = await loop.run_in_executor(None, storage.create_project, project_name, {
                "show_name": movie_title,
                "target_language": self.target_language,
                "type": "movie",
                "arr_source": True,
                "arr_media_type": "movie",
                "arr_radarr_id": radarr_id,
                "arr_disabled": False,
                "arr_last_sync": header_updates["arr_last_sync"],
                **work_facts(movie_data),
            })
            if project_meta is None:
                project_meta = await loop.run_in_executor(None, storage.load_project_metadata, project_name)
            result.new_projects += 1
        else:
            if preloaded_meta is not None:
                project_meta = dict(preloaded_meta)
                project_meta.update(header_updates)
            else:
                try:
                    loaded_meta = await loop.run_in_executor(None, storage.load_project_metadata, project_name)
                except Exception as e:
                    logger.warning(f"Failed to load metadata for existing project '{project_name}': {e}")
                    loaded_meta = None
                if loaded_meta:
                    project_meta = dict(loaded_meta)
                    project_meta.update(header_updates)
                else:
                    project_meta = None

        if not raw_media_path:
            if not is_new:
                if self._has_substantive_metadata_changes(preloaded_meta, header_updates):
                    await loop.run_in_executor(
                        None, self._update_project_metadata, storage, project_name, header_updates
                    )
                else:
                    sync_ts = header_updates.get("arr_last_sync")
                    if sync_ts:
                        if pending_sync_timestamps is not None:
                            pending_sync_timestamps.append((project_name, sync_ts))
                        else:
                            await loop.run_in_executor(
                                None, self._flush_sync_timestamps, storage, [(project_name, sync_ts)]
                            )
            result.skipped_no_subs += 1
            return {
                "title": movie_title,
                "project_name": project_name,
                "has_file": False,
                "is_new": is_new,
            }

        map_prefix_fn = getattr(self.resolver, "map_prefix", None)
        mapped = map_prefix_fn(raw_media_path) if callable(map_prefix_fn) else None

        parent_dir: Optional[str] = None
        dir_scan = None
        media_path: Optional[str] = None

        if mapped is not None:
            parent_dir = str(Path(mapped).parent)
            dir_scan = await loop.run_in_executor(None, self.scanner.scan_directory, parent_dir)
            entry_present = False
            if dir_scan is not None and dir_scan.accessible and dir_scan.entries:
                if mapped in dir_scan.entries:
                    entry_present = True
                else:
                    norm = str(Path(mapped))
                    if norm in dir_scan.entries:
                        entry_present = True
                    elif os.name == "nt":
                        norm_lower = os.path.normcase(norm)
                        entry_present = any(
                            os.path.normcase(k) == norm_lower for k in dir_scan.entries
                        )
            if entry_present:
                media_path = mapped

        if media_path is None:
            media_path = await loop.run_in_executor(None, self.resolver.resolve, raw_media_path)
            fallback_parent_dir = str(Path(media_path).parent)
            if fallback_parent_dir != parent_dir or dir_scan is None:
                parent_dir = fallback_parent_dir
                dir_scan = await loop.run_in_executor(None, self.scanner.scan_directory, parent_dir)

        # Single-pass parent directory scan (accessibility + file list + stem index)
        if dir_scans_out is not None:
            dir_scans_out[parent_dir] = dir_scan
        if not dir_scan.accessible:
            if parent_dir not in result.unreachable_paths:
                result.unreachable_paths.append(parent_dir)
            scan = ScanResult(media_path=media_path, has_source_sub=False, has_target_sub=False)
        elif isinstance(dir_scan.index, _DirectoryIndex) or dir_scan.files is not None:
            # The folder listing is already in memory: the scan is pure lookups.
            scan = self.scanner.scan_media_file(media_path, dir_scan.index, dir_scan.files)
        else:
            scan = await loop.run_in_executor(
                None, self.scanner.scan_media_file, media_path, dir_scan.index, dir_scan.files
            )

        prefer_ass = prefer_ass_for_project(project_meta)

        has_target = scan.has_target_sub
        imported = False
        was_imported = False
        existing_meta = None
        fingerprint_map: Dict[str, Optional[str]] = {}
        migrated_sibling = None

        # Movies are single-episode-per-project: the episode folder always mirrors
        # the (caller-resolved, possibly adopted) project name. Previously this was
        # recomputed independently from movie_data, which could diverge from
        # project_name — e.g. an adopted legacy project ("Snow Queen") would get a
        # freshly-suffixed episode ("Snow Queen (2002)"), silently orphaning the
        # existing episode's translations inside the very project meant to preserve them.
        episode_name = project_name

        if scan.has_source_sub:
            entries_map = (dir_scan.entries or {}) if dir_scan is not None else {}
            fp_targets: Dict[str, Optional[os.DirEntry]] = {}
            if scan.source_sub_path:
                fp_targets[scan.source_sub_path] = entries_map.get(scan.source_sub_path)
            if scan.source_subs and len(scan.source_subs) > 1:
                seen_exts = set()
                for sec_path in scan.source_subs[1:]:
                    sec_ext = Path(sec_path).suffix.lstrip(".").lower()
                    if sec_ext in seen_exts:
                        continue
                    seen_exts.add(sec_ext)
                    if sec_path not in fp_targets:
                        fp_targets[sec_path] = entries_map.get(sec_path)
            if fp_targets:
                fp_paths = list(fp_targets.keys())
                if len(fp_paths) == 1:
                    fp_val = await loop.run_in_executor(
                        None, self._fingerprint, fp_paths[0], fp_targets[fp_paths[0]]
                    )
                    fingerprint_map[fp_paths[0]] = fp_val
                else:
                    fp_tasks = [
                        loop.run_in_executor(None, self._fingerprint, sub_path, fp_targets[sub_path])
                        for sub_path in fp_paths
                    ]
                    fp_values = await asyncio.gather(*fp_tasks)
                    fingerprint_map = dict(zip(fp_paths, fp_values))
            fingerprint = fingerprint_map.get(scan.source_sub_path)
            existing_meta = await loop.run_in_executor(None, storage.load_episode_metadata, project_name, episode_name)

            should_import = True
            if existing_meta:
                data_file = storage.episode_dir(project_name, episode_name) / "data.json"
                old_fp = existing_meta.get("arr_sub_fingerprint")
                data_file_exists = await loop.run_in_executor(None, data_file.exists)
                if not data_file_exists or not existing_meta.get("arr_media_path"):
                    should_import = True
                elif fingerprint is None:
                    should_import = False
                    imported = True
                elif old_fp and fingerprint == old_fp:
                    should_import = False
                    imported = True
                elif old_fp and fingerprint != old_fp:
                    result.updated_episodes += 1
                else:
                    # No stored fingerprint (episode predates fingerprinting): treat as
                    # up to date rather than re-importing over it, matching the series
                    # and secondary-format paths.
                    should_import = False
                    imported = True

            if should_import and existing_meta:
                migrated_sibling = await loop.run_in_executor(
                    None, self._migrate_primary_format_flip,
                    project_name, episode_name, scan, existing_meta,
                )
                if migrated_sibling:
                    existing_meta = None

            if should_import:
                srt_content = await loop.run_in_executor(None, self._read_file, scan.source_sub_path)
                if srt_content:
                    target_srt_content = None
                    if has_target and scan.target_sub_path:
                        # Seed translations from the on-disk target only for a brand-new or
                        # not-yet-translated movie. import_and_clean_srt re-aligns the target
                        # over the source and rewrites data.json, so doing this for an already
                        # translated movie replaces in-app edits with a possibly-stale export.
                        already_translated = bool(
                            existing_meta and (existing_meta.get("translated")
                                               or existing_meta.get("translation_status") == "completed")
                        )
                        if not already_translated:
                            target_srt_content = await loop.run_in_executor(None, self._read_file, scan.target_sub_path)

                    from utils.source_clean import import_and_clean_srt
                    def _do_import_movie():
                        import_and_clean_srt(
                            project_name,
                            episode_name,
                            srt_content,
                            filename=Path(scan.source_sub_path).name,
                            fingerprint=fingerprint,
                            target_srt_content=target_srt_content,
                            extra_metadata={
                                "arr_source": True,
                                "arr_sub_path": scan.source_sub_path,
                                "arr_media_path": media_path,
                                "arr_radarr_id": radarr_id,
                                "arr_has_target": has_target,
                                "arr_target_path": scan.target_sub_path if has_target else None,
                                "arr_translated_from_fingerprint": existing_meta.get("arr_translated_from_fingerprint") if existing_meta else None,
                            },
                        )
                    await loop.run_in_executor(None, _do_import_movie)
                    was_imported = True
                    existing_meta = None
                    if has_target:
                        await loop.run_in_executor(None, self._mark_queue_item_completed, project_name, episode_name)
                    imported = True
                    result.new_episodes += 1
                else:
                    result.warnings.append(f"Cannot read subtitle for movie: {movie_title}")
            else:
                # Update existing_meta if target sub status changed on disk
                meta_changed = False
                if existing_meta.get("arr_has_target") != has_target:
                    existing_meta["arr_has_target"] = has_target
                    if has_target:
                        existing_meta["translated"] = True
                        existing_meta["translation_status"] = "completed"
                        await loop.run_in_executor(None, self._mark_queue_item_completed, project_name, episode_name)
                    meta_changed = True
                
                tgt_path_on_disk = scan.target_sub_path if has_target else None
                if existing_meta.get("arr_target_path") != tgt_path_on_disk:
                    existing_meta["arr_target_path"] = tgt_path_on_disk
                    meta_changed = True

                if existing_meta.get("arr_sub_path") != scan.source_sub_path:
                    existing_meta["arr_sub_path"] = scan.source_sub_path
                    existing_meta["original_filename"] = Path(scan.source_sub_path).name
                    meta_changed = True

                # Keep the export target current when the media file moved (see series sync).
                if existing_meta.get("arr_media_path") != media_path:
                    existing_meta["arr_media_path"] = media_path
                    meta_changed = True

                if meta_changed:
                    await loop.run_in_executor(None, storage.save_episode_metadata, project_name, episode_name, existing_meta, False)
                imported = True
        else:

            # Retain the movie episode so it is visible in the UI with 'No Subtitle' status and can be extracted
            existing_meta = await loop.run_in_executor(None, storage.load_episode_metadata, project_name, episode_name)
            if not existing_meta:
                new_meta = {
                    "arr_source": True,
                    "arr_media_path": media_path,
                    "arr_radarr_id": radarr_id,
                    "episode_title": movie_title,
                    "has_source_sub": False,
                    "arr_has_target": has_target,
                    "arr_target_path": scan.target_sub_path if has_target else None,
                    "translated": has_target,
                    "line_count": 0,
                    "original_filename": Path(media_path).name,
                }
                def _init_empty_movie():
                    ep_dir = storage.episode_dir(project_name, episode_name)
                    ep_dir.mkdir(parents=True, exist_ok=True)
                    storage.save_episode(project_name, episode_name, [], new_meta)
                await loop.run_in_executor(None, _init_empty_movie)
                if has_target:
                    await loop.run_in_executor(None, self._mark_queue_item_completed, project_name, episode_name)
                imported = True
                result.new_episodes += 1
            else:
                meta_changed = False
                if existing_meta.get("arr_media_path") != media_path:
                    existing_meta["arr_media_path"] = media_path
                    meta_changed = True
                if existing_meta.get("arr_has_target") != has_target:
                    existing_meta["arr_has_target"] = has_target
                    if has_target:
                        existing_meta["translated"] = True
                        existing_meta["translation_status"] = "completed"
                        await loop.run_in_executor(None, self._mark_queue_item_completed, project_name, episode_name)
                    meta_changed = True
                if existing_meta.get("has_source_sub") is not False and not existing_meta.get("line_count"):
                    orig_exists = await loop.run_in_executor(None, storage.original_subtitle_exists, project_name, episode_name)
                    if not orig_exists:
                        existing_meta["has_source_sub"] = False
                        meta_changed = True
                if meta_changed:
                    await loop.run_in_executor(None, storage.save_episode_metadata, project_name, episode_name, existing_meta, False)
                imported = True
            result.skipped_no_subs += 1

        # Mirror the directory: prune the episode if its media file AND source subtitle are gone
        _seen = {episode_name}
        if migrated_sibling:
            _seen.add(migrated_sibling)


        # No sidecar (or no .ass on an ass-preferring project): look inside the container.
        # A queued extraction counts as "seen" so prune leaves the episode (and its
        # export) alone until the job lands.
        if self._wants_embedded_probe(scan, prefer_ass):
            from utils.translation_queue import PRIORITY_SYNC
            _seen.update(await self._run_embedded_probes(
                project_name,
                [{
                    "episode_name": episode_name,
                    "media_path": media_path,
                    "dir_entry": self._lookup_dir_entry(dir_scan, media_path),
                    "import_metadata": {"arr_radarr_id": radarr_id},
                }],
                PRIORITY_SYNC,
                result,
                existing_project_meta=project_meta,
            ))
        if scan.has_source_sub:
            has_secondary_subs = bool(scan.source_subs and len(scan.source_subs) > 1)
            if has_secondary_subs or was_imported or (existing_meta and existing_meta.get("arr_alt_formats")):
                create_alt = self._create_alt_formats(project_meta, prefer_ass)

                base_extra_meta = {
                    "arr_radarr_id": radarr_id,
                }
                seen_siblings = await loop.run_in_executor(
                    None,
                    self._sync_secondary_formats,
                    project_name,
                    episode_name,
                    scan,
                    media_path,
                    base_extra_meta,
                    create_alt,
                    result,
                    storage,
                    dir_scan.files if dir_scan.accessible else None,
                    fingerprint_map,
                    None if was_imported else existing_meta,
                    dir_scan.index if dir_scan.accessible else None,
                )
                _seen.update(seen_siblings)

        result.removed_episodes += await loop.run_in_executor(
            None, self._prune_removed_episodes, project_name, _seen, result
        )

        # Persist stats (and deferred header updates for existing projects)
        final_updates: Dict = {
            "arr_total_episodes": 1 if raw_media_path else 0,
            "arr_translated_episodes": 1 if has_target else 0,
        }
        if not is_new:
            final_updates = {**header_updates, **final_updates}
            if self._has_substantive_metadata_changes(preloaded_meta, final_updates):
                await loop.run_in_executor(
                    None, self._update_project_metadata, storage, project_name, final_updates
                )
            else:
                sync_ts = final_updates.get("arr_last_sync")
                if sync_ts:
                    if pending_sync_timestamps is not None:
                        pending_sync_timestamps.append((project_name, sync_ts))
                    else:
                        await loop.run_in_executor(
                            None, self._flush_sync_timestamps, storage, [(project_name, sync_ts)]
                        )
        else:
            await loop.run_in_executor(
                None, self._update_project_metadata, storage, project_name, final_updates
            )

        return {
            "title": movie_title,
            "project_name": project_name,
            "has_source_sub": scan.has_source_sub,
            "has_target_sub": has_target,
            "imported": imported,
            "is_new": is_new,
        }

    # ------------------------------------------------------------------
    # Webhook processing
    # ------------------------------------------------------------------

    def _resolve_and_validate_webhook_path(
        self, raw_path: Any, storage, *, field_name: str,
    ) -> Tuple[Optional[str], Optional[str]]:
        """Resolve *raw_path* and validate it (inside the mapped folders in strict mode)."""
        from utils.media_roots import mapped_roots, validate_media_path_containment

        if not isinstance(raw_path, str) or not raw_path.strip() or "\x00" in raw_path:
            return None, f"Invalid '{field_name}': must be a non-empty path without null bytes."

        global_config: Dict[str, Any] = {}
        if storage is not None and hasattr(storage, "load_global_config"):
            try:
                global_config = storage.load_global_config() or {}
            except Exception:
                global_config = {}

        allowed_roots = mapped_roots(global_config, extra_mappings=getattr(self.resolver, "mappings", None))
        resolved = self.resolver.resolve(raw_path)
        canonical, err = validate_media_path_containment(
            resolved, allowed_roots, field_name=field_name,
        )
        if err:
            return None, err
        return (resolved if allowed_roots is None else str(canonical)), None

    async def process_sonarr_webhook(
        self, payload: Dict, storage, parse_srt,
    ) -> Optional[str]:
        """Handle a Sonarr 'Download' webhook event.

        Returns the project_name + episode_name of the imported episode,
        or None if nothing was imported.
        """
        event_type = payload.get("eventType", "")
        if event_type == "Test":
            return None

        series = payload.get("series") or {}
        episodes = payload.get("episodes") or []
        episode_file = payload.get("episodeFile") or {}

        series_title = series.get("title", "Unknown")
        raw_media_path = episode_file.get("path", "")

        if not raw_media_path or not episodes:
            return None

        loop = asyncio.get_running_loop()
        series_path = series.get("path")
        if series_path not in (None, ""):
            _, series_err = await loop.run_in_executor(
                None,
                lambda: self._resolve_and_validate_webhook_path(
                    series_path, storage, field_name="series.path",
                ),
            )
            if series_err:
                logger.warning(f"Sonarr webhook rejected: {series_err}")
                return None

        media_path, path_err = await loop.run_in_executor(
            None,
            lambda: self._resolve_and_validate_webhook_path(
                raw_media_path, storage, field_name="episodeFile.path",
            ),
        )
        if path_err or not media_path:
            logger.warning(f"Sonarr webhook rejected: {path_err}")
            return None

        scan = await loop.run_in_executor(None, self.scanner.scan_media_file, media_path)

        project_name = make_project_name(series_title)
        ep_data = episodes[0]  # Sonarr sends one episode per download event
        season = ep_data.get("seasonNumber", 0)
        episode_num = ep_data.get("episodeNumber", 0)
        episode_name = make_episode_name(season, episode_num)

        # Resolve prefer_ass from the existing project, falling back to the seriesType
        # in the payload so a brand-new anime show gets the behaviour on its very first
        # download rather than only after the next full sync.
        proj_meta = await loop.run_in_executor(None, storage.load_project_metadata, project_name) or {}
        if not proj_meta.get("series_type"):
            proj_meta = {**proj_meta, "series_type": series.get("seriesType", "standard")}
        prefer_ass = prefer_ass_for_project(proj_meta)

        if self._wants_embedded_probe(scan, prefer_ass):
            from utils.translation_queue import PRIORITY_WEBHOOK
            new_meta = {
                **self._new_project_metadata(series_title, "series"),
                "arr_sonarr_id": series.get("id"),
                "arr_path": series.get("path", ""),
                "series_type": proj_meta.get("series_type", "standard"),
                **work_facts(series),
            }
            queued = await self._run_embedded_probes(
                project_name,
                [{
                    "episode_name": episode_name,
                    "media_path": media_path,
                    "import_metadata": {
                        "arr_sonarr_series_id": series.get("id"),
                        "arr_sonarr_episode_id": ep_data.get("id"),
                        "episode_title": ep_data.get("title", ""),
                        "season": season,
                        "episode": episode_num,
                    },
                }],
                PRIORITY_WEBHOOK,
                SyncResult(),
                project_metadata=new_meta,
            )
            if queued and not scan.has_source_sub:
                logger.info(f"Sonarr webhook: queued embedded extraction for {raw_media_path}")
                return None

        # INT-P1-04: Reuse existing translation if media was upgraded/renamed
        existing_meta = await loop.run_in_executor(None, storage.load_episode_metadata, project_name, episode_name)
        reused_trans = False
        if existing_meta and not scan.has_target_sub:
            reused_trans = await loop.run_in_executor(
                None,
                self._reuse_and_export_existing_translation,
                project_name, episode_name, media_path, scan, storage, existing_meta
            )

        if not scan.has_source_sub:
            if reused_trans:
                logger.info(f"Sonarr webhook: re-exported existing translation for upgraded file {raw_media_path} (no new source sub needed).")
                return None
            logger.info(f"Sonarr webhook: no source subtitle found for {raw_media_path}")
            return None

        result = SyncResult()
        await self._import_episode_file(
            project_name=project_name,
            series_title=series_title,
            episode_name=episode_name,
            media_path=media_path,
            scan=scan,
            ep_meta={
                "episode_title": ep_data.get("title", ""),
                "season": season,
                "episode": episode_num,
                "arr_sonarr_series_id": series.get("id"),
                "arr_sonarr_episode_id": ep_data.get("id"),
            },
            result=result,
            storage=storage,
            parse_srt=parse_srt,
            media_type="series",
        )

        return f"{project_name}/{episode_name}" if result.new_episodes > 0 or result.updated_episodes > 0 else None

    async def process_radarr_webhook(
        self, payload: Dict, storage, parse_srt,
    ) -> Optional[str]:
        """Handle a Radarr 'Download' webhook event.

        Returns the project_name/episode_name of the imported movie,
        or None if nothing was imported.
        """
        event_type = payload.get("eventType", "")
        if event_type == "Test":
            return None

        movie = payload.get("movie") or {}
        movie_file = payload.get("movieFile") or {}

        movie_title = movie.get("title", "Unknown")
        raw_media_path = movie_file.get("path", "")

        if not raw_media_path:
            return None

        loop = asyncio.get_running_loop()
        for movie_key in ("path", "folderPath"):
            movie_dir = movie.get(movie_key)
            if movie_dir not in (None, ""):
                _, movie_err = await loop.run_in_executor(
                    None,
                    lambda k=movie_key, p=movie_dir: self._resolve_and_validate_webhook_path(
                        p, storage, field_name=f"movie.{k}",
                    ),
                )
                if movie_err:
                    logger.warning(f"Radarr webhook rejected: {movie_err}")
                    return None

        media_path, path_err = await loop.run_in_executor(
            None,
            lambda: self._resolve_and_validate_webhook_path(
                raw_media_path, storage, field_name="movieFile.path",
            ),
        )
        if path_err or not media_path:
            logger.warning(f"Radarr webhook rejected: {path_err}")
            return None

        scan = await loop.run_in_executor(None, self.scanner.scan_media_file, media_path)

        radarr_id = movie.get("id")
        adopted_name = await loop.run_in_executor(None, self._find_project_by_radarr_id, storage, radarr_id)
        project_name = movie_project_name(movie, adopted=adopted_name)
        episode_name = project_name

        proj_meta = await loop.run_in_executor(None, storage.load_project_metadata, project_name) or {}
        prefer_ass = prefer_ass_for_project(proj_meta)

        if self._wants_embedded_probe(scan, prefer_ass):
            from utils.translation_queue import PRIORITY_WEBHOOK
            new_movie_meta = {
                **self._new_project_metadata(movie_title, "movie"),
                "arr_radarr_id": radarr_id,
                "arr_path": movie.get("path", ""),
                **work_facts(movie),
            }
            queued = await self._run_embedded_probes(
                project_name,
                [{
                    "episode_name": episode_name,
                    "media_path": media_path,
                    "import_metadata": {"arr_radarr_id": radarr_id},
                }],
                PRIORITY_WEBHOOK,
                SyncResult(),
                project_metadata=new_movie_meta,
            )
            if queued and not scan.has_source_sub:
                logger.info(f"Radarr webhook: queued embedded extraction for {raw_media_path}")
                return None

        # INT-P1-04: Reuse existing translation if media was upgraded/renamed
        existing_meta = await loop.run_in_executor(None, storage.load_episode_metadata, project_name, episode_name)
        reused_trans = False
        if existing_meta and not scan.has_target_sub:
            reused_trans = await loop.run_in_executor(
                None,
                self._reuse_and_export_existing_translation,
                project_name, episode_name, media_path, scan, storage, existing_meta
            )

        if not scan.has_source_sub:
            if reused_trans:
                logger.info(f"Radarr webhook: re-exported existing translation for upgraded file {raw_media_path} (no new source sub needed).")
                return None
            logger.info(f"Radarr webhook: no source subtitle found for {raw_media_path}")
            return None

        result = SyncResult()
        await self._import_episode_file(
            project_name=project_name,
            series_title=movie_title,
            episode_name=episode_name,
            media_path=media_path,
            scan=scan,
            ep_meta={
                "arr_radarr_id": movie.get("id"),
            },
            result=result,
            storage=storage,
            parse_srt=parse_srt,
            media_type="movie",
        )

        return f"{project_name}/{episode_name}" if result.new_episodes > 0 or result.updated_episodes > 0 else None

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _import_episode_file(
        self, project_name: str, series_title: str, episode_name: str,
        media_path: str, scan, ep_meta: Dict,
        result: SyncResult, storage, parse_srt, media_type: str,
    ):
        """Shared import logic for both webhook and full-sync paths."""
        loop = asyncio.get_running_loop()
        existing_projects = await loop.run_in_executor(None, storage.list_projects)
        if project_name not in existing_projects:
            init_meta = {
                "show_name": series_title,
                "target_language": self.target_language,
                "type": media_type,
                "arr_source": True,
                "arr_media_type": media_type,
                "arr_disabled": False,
                "arr_last_sync": datetime.now().isoformat(),
            }
            if ep_meta.get("arr_sonarr_series_id") is not None:
                init_meta["arr_sonarr_id"] = ep_meta["arr_sonarr_series_id"]
            if ep_meta.get("arr_radarr_id") is not None:
                init_meta["arr_radarr_id"] = ep_meta["arr_radarr_id"]
            if media_path:
                init_meta["arr_path"] = str(Path(media_path).parent)
            await loop.run_in_executor(None, storage.create_project, project_name, init_meta)
            result.new_projects += 1

        fingerprint = await loop.run_in_executor(None, self._fingerprint, scan.source_sub_path)
        existing_meta = await loop.run_in_executor(None, storage.load_episode_metadata, project_name, episode_name)

        if existing_meta:
            old_fp = existing_meta.get("arr_sub_fingerprint")
            if fingerprint is None:
                return  # Fingerprint failed. Prevent spurious update.
            if old_fp and fingerprint == old_fp:
                project_meta = await loop.run_in_executor(None, storage.load_project_metadata, project_name)
                create_alt = self._create_alt_formats(project_meta, prefer_ass_for_project(project_meta))
                await loop.run_in_executor(
                    None,
                    self._sync_secondary_formats,
                    project_name,
                    episode_name,
                    scan,
                    media_path,
                    ep_meta,
                    create_alt,
                    result,
                    storage
                )
                return  # Unchanged
            if old_fp:
                result.updated_episodes += 1

            # A newly-arrived .ass outranks the .srt this episode was imported from;
            # move the old episode to its sibling name so its translations survive.
            migrated_sibling = await loop.run_in_executor(
                None, self._migrate_primary_format_flip,
                project_name, episode_name, scan, existing_meta,
            )
            if migrated_sibling:
                existing_meta = None

        srt_content = await loop.run_in_executor(None, self._read_file, scan.source_sub_path)
        if not srt_content:
            result.warnings.append(f"Cannot read: {scan.source_sub_path}")
            return

        alass_synced = False
        if (
            not scan.has_target_sub
            and media_path
            and Path(scan.source_sub_path).suffix.lower() == ".srt"
        ):
            gc = await loop.run_in_executor(None, storage.load_global_config)
            if isinstance(gc, dict) and gc.get("alass_auto_sync", False):
                from services.subtitle_timing import sync_srt_to_media_audio
                srt_content, alass_synced = await loop.run_in_executor(
                    None,
                    lambda: sync_srt_to_media_audio(
                        media_path,
                        srt_content,
                        alass_path=gc.get("alass_path"),
                        ffmpeg_path=gc.get("ffmpeg_path"),
                    ),
                )

        target_srt_content = None
        if scan.has_target_sub and scan.target_sub_path:
            target_srt_content = await loop.run_in_executor(None, self._read_file, scan.target_sub_path)

        from utils.source_clean import import_and_clean_srt
        def _do_import_webhook():
            import_and_clean_srt(
                project_name,
                episode_name,
                srt_content,
                filename=Path(scan.source_sub_path).name,
                fingerprint=fingerprint,
                target_srt_content=target_srt_content,
                extra_metadata={
                    "arr_source": True,
                    "arr_sub_path": scan.source_sub_path,
                    "arr_media_path": media_path,
                    "arr_has_target": scan.has_target_sub,
                    "arr_translated_from_fingerprint": existing_meta.get("arr_translated_from_fingerprint") if existing_meta else None,
                    "alass_synced": alass_synced,
                    **ep_meta,
                },
            )
        await loop.run_in_executor(None, _do_import_webhook)
        if scan.has_target_sub:
            await loop.run_in_executor(None, self._mark_queue_item_completed, project_name, episode_name)
        result.new_episodes += 1

        project_meta = await loop.run_in_executor(None, storage.load_project_metadata, project_name)
        create_alt = self._create_alt_formats(project_meta, prefer_ass_for_project(project_meta))
        await loop.run_in_executor(
            None,
            self._sync_secondary_formats,
            project_name,
            episode_name,
            scan,
            media_path,
            ep_meta,
            create_alt,
            result,
            storage
        )

    @staticmethod
    def _find_project_by_radarr_id(storage, radarr_id) -> Optional[str]:
        """Find an existing project already linked to this Radarr movie id.

        Uses SQLite-backed ``storage.find_project_by_radarr_id`` when available,
        falling back to a full project scan for test doubles or on lookup errors.
        """
        if radarr_id is None or isinstance(radarr_id, bool):
            return None
        target = str(radarr_id).strip()
        if not target:
            return None

        finder = getattr(storage, "find_project_by_radarr_id", None)
        if callable(finder):
            try:
                matched = finder(radarr_id)
                if matched is None or isinstance(matched, str):
                    return matched
            except Exception as e:
                logger.warning(f"Indexed radarr_id lookup failed for {radarr_id}, falling back to scan: {e}")

        try:
            for p_name in storage.list_projects():
                meta = storage.load_project_metadata(p_name)
                if not meta:
                    continue
                rid = meta.get("arr_radarr_id")
                if rid is not None and not isinstance(rid, bool) and str(rid).strip() == target:
                    return p_name
        except Exception as e:
            logger.warning(f"Failed to scan projects for radarr_id {radarr_id}: {e}")
        return None

    # ------------------------------------------------------------------
    # Embedded subtitle discovery (docs/PLAN_embedded_ass_extraction.md)
    # ------------------------------------------------------------------

    def _get_embedded_tools(self):
        """Resolve the ffmpeg pair once per engine instead of once per media file."""
        if not self._embedded_tools_resolved:
            from integrations import embedded_subs
            from utils import storage
            self._embedded_tools = embedded_subs.resolve_tools(storage.load_global_config())
            self._embedded_tools_resolved = True
            if not self._embedded_tools:
                logger.warning(
                    "Embedded subtitle extraction is enabled but ffmpeg/ffprobe was not found. "
                    "Set ffmpeg_path in Settings or install ffmpeg on PATH."
                )
        return self._embedded_tools

    @staticmethod
    def _create_alt_formats(project_meta: Optional[Dict], prefer_ass: bool) -> bool:
        """Whether to create dual-format sibling episodes for non-primary source formats.

        An explicit ``translate_all_source_formats`` on the project always wins. When it
        is unset, ass-preferring projects default to **on**: the point of preferring
        ``.ass`` is to get the typeset track, and the ``.srt`` that was there first is
        still worth translating so viewers keep both options.
        """
        if not project_meta:
            return False
        from utils import storage
        return bool(storage.get_project_setting(
            project_meta, "translate_all_source_formats", prefer_ass
        ))

    @staticmethod
    def _has_ass_source(scan) -> bool:
        """True when a source-language .ass/.ssa sidecar is already on disk."""
        return any(
            Path(p).suffix.lower() in _ASS_EXTENSIONS for p in (scan.source_subs or [])
        )

    def _wants_embedded_probe(self, scan, prefer_ass: bool) -> bool:
        """Should this media file be probed for a muxed ASS or SRT track?

        Two triggers:
        1. No source subtitle on disk at all (not scan.has_source_sub) -> probe for any embedded text track (ASS or SRT).
        2. prefer_ass is True and no .ass exists on disk (an .srt-only episode still needs its typeset track).
        """
        if not self.embedded_extraction:
            return False
        if not scan.has_source_sub:
            return True
        if prefer_ass and not self._has_ass_source(scan):
            return True
        return False

    @staticmethod
    def _migrate_primary_format_flip(project_name: str, episode_name: str,
                                     scan, existing_meta: Dict) -> Optional[str]:
        """Move an episode aside when its primary source format changes underneath it.

        An ``.ass`` appearing next to the ``.srt`` an episode was imported from (whether
        extracted from the container or dropped in by hand) makes the ``.ass`` the new
        primary, because ``_EXT_PRIORITY`` ranks it first. Left alone, the base episode
        keeps its name, gets the new fingerprint, and ``import_and_clean_srt`` rewrites
        its ``data.json`` — silently destroying every translation and edit made against
        the old format.

        Renaming it to ``"<episode> [srt]"`` is precisely where the dual-format sibling
        model would have put it anyway: the next ``_sync_secondary_formats`` pass finds
        it, matches its unchanged fingerprint, and leaves its translations alone.

        Returns the sibling episode name when the episode was moved (so the caller can
        import the new primary into a clean slot and protect the sibling from prune),
        or None when nothing needed to happen.
        """
        from utils import storage

        old_ext = (existing_meta.get("original_extension") or "").lstrip(".").lower()
        if not old_ext:
            old_ext = Path(existing_meta.get("arr_sub_path") or "").suffix.lstrip(".").lower()
        new_ext = Path(scan.source_sub_path or "").suffix.lstrip(".").lower()
        if not old_ext or not new_ext or old_ext == new_ext:
            return None

        # Only migrate when the old format is STILL on disk. If it's gone, there is no
        # sibling for it to become — the source genuinely changed and a re-import is right.
        if not any(Path(p).suffix.lstrip(".").lower() == old_ext for p in (scan.source_subs or [])):
            return None

        sibling = secondary_episode_name(episode_name, old_ext)
        if storage.load_episode_metadata(project_name, sibling) is not None:
            return None  # a sibling for that format already exists; never clobber it
        if not storage.rename_episode(project_name, episode_name, sibling):
            return None

        sib_meta = storage.load_episode_metadata(project_name, sibling) or {}
        sib_meta["arr_secondary_of"] = episode_name
        sib_meta["arr_source_format"] = old_ext
        storage.save_episode_metadata(project_name, sibling, sib_meta, False)
        logger.info(
            f"Primary subtitle format for {project_name}/{episode_name} changed "
            f"{old_ext} -> {new_ext}; moved the existing episode to '{sibling}' so its "
            f"translations survive."
        )
        return sibling

    def _new_project_metadata(self, title: str, media_type: str) -> Dict:
        """Metadata for a project the extraction job may have to create itself.

        Webhook paths queue an extraction for a show/movie that has no project yet.
        Creating it here and enqueuing separately would race the worker, so the
        metadata travels with the job and the worker creates the project only if it
        is still missing when the job runs.
        """
        return {
            "show_name": title,
            "target_language": self.target_language,
            "type": media_type,
            "arr_source": True,
            "arr_media_type": media_type,
            "arr_disabled": False,
            "arr_last_sync": datetime.now().isoformat(),
        }

    def _get_embedded_probe_semaphore(
        self, loop: Optional[asyncio.AbstractEventLoop] = None
    ) -> asyncio.Semaphore:
        """Return the engine-wide embedded probe semaphore bound to ``loop``."""
        active_loop = loop or asyncio.get_running_loop()
        semaphores = getattr(self, "_embedded_probe_semaphores", None)
        if semaphores is None:
            semaphores = weakref.WeakKeyDictionary()
            self._embedded_probe_semaphores = semaphores
        sem = semaphores.get(active_loop)
        if sem is not None:
            return sem
        fallback = getattr(self, "_embedded_probe_sem_fallback", None)
        if fallback is not None and fallback[0] is active_loop:
            return fallback[1]
        sem = asyncio.Semaphore(self._EMBEDDED_PROBE_CONCURRENCY)
        try:
            semaphores[active_loop] = sem
        except TypeError:
            self._embedded_probe_sem_fallback = (active_loop, sem)
        return sem

    @staticmethod
    def _lookup_dir_entry(
        dir_scan: Any,
        path_str: Optional[str],
        lower_cache: Optional[Dict[str, Dict[str, os.DirEntry]]] = None,
        dir_key: Optional[str] = None,
    ) -> Optional[os.DirEntry]:
        """Look up a scanned ``os.DirEntry`` in ``dir_scan.entries`` using the same
        normalized and Windows case-folded fallback as directory presence checks."""
        if not path_str or dir_scan is None or not dir_scan.accessible or not dir_scan.entries:
            return None
        entries = dir_scan.entries
        entry = entries.get(path_str)
        if entry is not None:
            return entry
        norm = os.path.normpath(path_str)
        entry = entries.get(norm)
        if entry is not None:
            return entry
        if os.name == "nt":
            norm_lower = os.path.normcase(norm)
            if lower_cache is not None and dir_key is not None:
                lowered = lower_cache.get(dir_key)
                if lowered is None:
                    lowered = {os.path.normcase(k): v for k, v in entries.items()}
                    lower_cache[dir_key] = lowered
                return lowered.get(norm_lower)
            for k, v in entries.items():
                if os.path.normcase(k) == norm_lower:
                    return v
        return None

    async def _run_embedded_probes(
        self, project_name: str, candidates: List[Dict], priority: int, result: SyncResult,
        project_metadata: Optional[Dict] = None,
        existing_project_meta: Optional[Dict] = None,
    ) -> set:
        """Probe several containers concurrently; return the episode names that got a job.

        Bounded at 4 across the entire engine: ffprobe is a header read, but on a
        network share concurrent series/movie/webhook probes would otherwise saturate
        the link and default executor.
        """
        if existing_project_meta is not None:
            from utils import storage
            if (
                existing_project_meta.get("arr_disabled")
                or storage.resolve_project_priority(existing_project_meta) == "ignored"
            ):
                return set()

        loop = asyncio.get_running_loop()
        sem = self._get_embedded_probe_semaphore(loop)
        queued: set = set()

        async def probe_one(candidate: Dict):
            async with sem:
                try:
                    ok = await loop.run_in_executor(
                        None, self._probe_and_enqueue_extraction,
                        project_name, candidate["episode_name"], candidate["media_path"],
                        candidate["import_metadata"], priority, result, project_metadata,
                        None, existing_project_meta, candidate.get("dir_entry"),
                    )
                except Exception as e:
                    logger.warning(
                        f"Embedded probe failed for {project_name}/{candidate['episode_name']}: {e}"
                    )
                    return
            if ok:
                queued.add(candidate["episode_name"])

        await asyncio.gather(*[probe_one(c) for c in candidates])
        return queued

    def _probe_and_enqueue_extraction(
        self, project_name: str, episode_name: str, media_path: str,
        import_metadata: Dict, priority: int, result: SyncResult,
        project_metadata: Optional[Dict] = None,
        extra_options: Optional[Dict] = None,
        existing_project_meta: Optional[Dict] = None,
        dir_entry: Optional[os.DirEntry] = None,
    ) -> bool:
        """Probe a container that has no source sidecar and queue an extraction job.

        Runs during sync because ffprobe only reads container headers — cheap even
        over SMB, and cached by media fingerprint so a library full of files with no
        embedded subtitles isn't re-probed on every pass. The *extraction* (which streams
        the whole file) is deliberately not done here; it goes to the worker.

        ``extra_options`` is merged over the job options last, so a caller that needs
        a different follow-up than the library-wide default (on-demand requests
        translate immediately, with their own options) can say so per job.

        Returns True when a job was queued.
        """
        from integrations import embedded_subs
        from utils import media_probe_cache, storage

        existing_proj_meta = (
            existing_project_meta
            if existing_project_meta is not None
            else storage.load_project_metadata(project_name)
        )
        if existing_proj_meta and (
            existing_proj_meta.get("arr_disabled")
            or storage.resolve_project_priority(existing_proj_meta) == "ignored"
        ):
            return False

        tools = self._get_embedded_tools()
        if not tools:
            return False

        tracks = media_probe_cache.get_or_probe_tracks(
            media_path, tools, raise_on_failure=False, dir_entry=dir_entry
        )

        if not tracks:
            return False

        track = embedded_subs.select_track(tracks, self.source_lang_code, self.embedded_keywords)
        if not track:
            # Something is in there, it's just not usable — say so once, because
            # "found 3 PGS tracks" is a very different problem from "found nothing".
            image_tracks = [t for t in tracks if t.is_image]
            if image_tracks:
                result.warnings.append(
                    f"{project_name}/{episode_name}: {len(image_tracks)} image-based subtitle "
                    f"track(s) found in the media file — these need OCR and cannot be extracted."
                )
            return False

        return self._enqueue_extraction_track(
            project_name=project_name,
            episode_name=episode_name,
            media_path=media_path,
            track=track,
            candidates=embedded_subs.describe_candidates(tracks),
            import_metadata=import_metadata,
            priority=priority,
            project_metadata=project_metadata,
            extra_options=extra_options,
            existing_project_meta=existing_proj_meta,
        )

    def _enqueue_extraction_track(
        self,
        project_name: str,
        episode_name: str,
        media_path: str,
        track,
        candidates: Optional[List[Dict]],
        import_metadata: Dict,
        priority: int,
        project_metadata: Optional[Dict] = None,
        extra_options: Optional[Dict] = None,
        existing_project_meta: Optional[Dict] = None,
    ) -> bool:
        """Enqueue an extraction job for an already-selected track without re-probing."""
        from integrations import embedded_subs
        from utils import storage

        existing_proj_meta = (
            existing_project_meta
            if existing_project_meta is not None
            else storage.load_project_metadata(project_name)
        )
        if existing_proj_meta and (
            existing_proj_meta.get("arr_disabled")
            or storage.resolve_project_priority(existing_proj_meta) == "ignored"
        ):
            return False

        if isinstance(track, dict):
            track = embedded_subs.SubtitleTrack.from_dict(track)
        if not track:
            return False

        if not existing_proj_meta and project_metadata:
            storage.create_project(project_name, project_metadata)

        track_dict = track.to_dict()
        candidate_list = list(candidates) if candidates is not None else [track_dict]

        from services.queue_service import enqueue_extraction
        enqueue_extraction(
            project_name,
            episode_name,
            priority,
            {
                "media_path": media_path,
                "stream_index": track.index,
                "source_lang_code": self.source_lang_code,
                "output_format": track.output_format,
                "track": track_dict,
                "candidates": candidate_list,
                "import_metadata": import_metadata,
                "project_metadata": project_metadata,
                **(extra_options or {}),
            },
        )
        logger.info(
            f"Queued embedded subtitle extraction for {project_name}/{episode_name}: "
            f"stream {track.index} [{track.output_format.upper()}] ({track.title or 'untitled'}, {track.frames or '?'} events"
            f"{', deprioritized: ' + '; '.join(track.penalty_reasons) if track.penalized else ''})"
        )
        return True

    @staticmethod
    def _fingerprint(
        path: Optional[str],
        dir_entry: Optional[os.DirEntry] = None,
    ) -> Optional[str]:
        """mtime_ns_size fingerprint for change detection."""
        if not path:
            return None
        try:
            if dir_entry is not None:
                stat = dir_entry.stat(follow_symlinks=True)
            else:
                stat = Path(path).stat()
            return f"{int(stat.st_mtime_ns)}_{stat.st_size}"
        except OSError:
            return None

    @staticmethod
    def _read_file(path: Optional[str]) -> Optional[str]:
        """Read subtitle file with encoding fallback (``utils.text_repair.decode_subtitle_bytes``).

        utf-16 is only attempted when the file actually starts with a utf-16 BOM
        (\\xff\\xfe or \\xfe\\xff). Without that guard, an even-length cp1252/latin-1
        file (e.g. accented Western text with an even byte count) can "successfully"
        decode as BOM-less utf-16 into mojibake instead of falling through to the
        codec that actually matches it — silently corrupting the import.
        A legacy file is read as cp1253 when its accented bytes are Greek text (read as
        cp1252 a Greek file became mojibake that was then imported as the translation).
        """
        if not path:
            return None
        # One read, decoded in memory: on the media shares every read is a network
        # round-trip, and this runs for every subtitle on every sync. A refused read
        # is retried briefly — Plex or another scanner holding the file open over SMB
        # is the usual cause, and it clears in well under a second.
        raw = None
        for delay in (0.0, 0.3, 1.0):
            if delay:
                time.sleep(delay)
            try:
                raw = Path(path).read_bytes()
                break
            except FileNotFoundError:
                return None
            except OSError:
                continue
        if raw is None:
            return None
        try:
            text = decode_subtitle_bytes(raw)
        except Exception as e:
            logger.warning(f"Could not decode subtitle {path}: {e}")
            return None
        # Same newline handling read_text() gave callers before.
        return text.replace("\r\n", "\n").replace("\r", "\n")

    async def sync_project(self, project_name: str, progress_callback=None) -> SyncResult:
        """Sync a single project (series or movie) from Sonarr/Radarr and filesystem."""
        from utils import storage
        from utils.srt_parser import parse_srt
        from .sonarr import get_series
        from .radarr import get_movie

        result = SyncResult()

        def _progress(pct: float, msg: str):
            if progress_callback:
                progress_callback(progress=pct, message=msg)

        loop = asyncio.get_running_loop()
        meta = await loop.run_in_executor(None, storage.load_project_metadata, project_name)
        if not meta:
            raise ValueError(f"Project metadata not found for {project_name}")

        existing_projects = await loop.run_in_executor(None, storage.list_projects)
        existing_projects_set = set(existing_projects)

        media_type = meta.get("arr_media_type") or meta.get("type")
        is_movie = media_type == "movie"

        if is_movie:
            if not self.radarr or not self.radarr.enabled or not self.radarr.api_key:
                raise ValueError("Radarr is not enabled or api key is missing")

            radarr_id = meta.get("arr_radarr_id")
            movie_data = None
            if radarr_id:
                _progress(20.0, f"Fetching movie '{project_name}' from Radarr...")
                movie_data = await get_movie(self.radarr, int(radarr_id))
            
            if not movie_data:
                # Fallback: search all movies. Match either the new disambiguated
                # name ("Title (year)") or the legacy bare-title name — a project
                # created before the disambiguation suffix existed (and missing
                # arr_radarr_id) is named just "Title" and would never match the
                # suffixed form.
                _progress(20.0, f"Searching for movie '{meta.get('show_name')}' in Radarr...")
                all_movies = await get_all_movies(self.radarr)
                for m in all_movies:
                    if movie_project_name(m) == project_name or make_project_name(m.get("title", "")) == project_name:
                        movie_data = m
                        break

            if not movie_data:
                raise ValueError(f"Movie '{project_name}' not found in Radarr")

            _progress(50.0, f"Scanning movie filesystem path...")
            sync_info = await self._sync_movie(
                movie_data, project_name, result, storage, parse_srt, existing_projects_set,
                preloaded_meta=meta,
            )
            if sync_info:
                result.synced_movies.append(sync_info)
        else:
            # Series/Show
            if not self.sonarr or not self.sonarr.enabled or not self.sonarr.api_key:
                raise ValueError("Sonarr is not enabled or api key is missing")

            sonarr_id = meta.get("arr_sonarr_id")
            series_data = None
            if sonarr_id:
                _progress(20.0, f"Fetching series '{project_name}' from Sonarr...")
                series_data = await get_series(self.sonarr, int(sonarr_id))

            if not series_data:
                # Fallback: search all series
                _progress(20.0, f"Searching for series '{meta.get('show_name')}' in Sonarr...")
                all_series = await get_all_series(self.sonarr)
                clean_target = make_project_name(meta.get("show_name", project_name))
                for s in all_series:
                    if make_project_name(s.get("title", "")) == clean_target:
                        series_data = s
                        break

            if not series_data:
                raise ValueError(f"Series '{project_name}' not found in Sonarr")

            _progress(50.0, f"Syncing series episodes and scanning filesystem...")
            sync_info = await self._sync_series(
                series_data, project_name, result, storage, parse_srt, existing_projects_set,
                preloaded_meta=meta,
            )
            if sync_info:
                result.synced_series.append(sync_info)

        _progress(100.0, "Sync complete")
        return result

