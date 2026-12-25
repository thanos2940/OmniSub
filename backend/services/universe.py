"""Universes: shows of one franchise that share a glossary, a context guide, characters and Translation Memory.

A show joins a universe with ``parent_project`` in its project.json. The universe is a project others link to: usually
one made for the purpose (``type: "parent"``), sometimes the main series its movies and spin-offs link to. Nothing is
copied: when a show is translated, storage.load_resolved_project_metadata gives it the universe's terms (its own
terms win), the universe's context guide after its own, utils/character_profiles.py its characters, and
utils/translation_memory.py its Translation Memory at read time. A show can switch each of the four off in its settings
(``inherit_glossary``, ``inherit_context``, ``inherit_characters``, ``inherit_tm``).

This module is what the pages need on top of that: who is in a universe, which of the members' own terms are worth
sharing (the same name in two or more shows) and where a show says something else than the universe (a conflict);
linking and unlinking shows without ever making a loop; creating a universe from a few shows; and sharing terms, which
moves them into the universe and drops the members' identical copies so they inherit them from now on.
"""

from __future__ import annotations

import logging
import threading
from typing import Dict, Iterable, List, Optional, Tuple

from utils import storage

logger = logging.getLogger("omnisub.universe")

TERM_FIELDS = ("term", "translation", "type", "gender", "description", "case_sensitive", "keep_original", "sense")

_overview_cache_lock = threading.RLock()
_overview_cache: Dict[Tuple[str, str], Dict] = {}


def _projects_root() -> str:
    from utils.storage_modules.atomic_io import _get_resolved_projects_dir
    return str(_get_resolved_projects_dir())


def invalidate_overview_cache(
    project_names: Optional[Iterable[str]] = None,
    projects_root: Optional[str] = None,
) -> None:
    """Evict cached universe overviews affected by mutations to ``project_names`` (or all if None)."""
    with _overview_cache_lock:
        if project_names is None:
            if projects_root is None:
                _overview_cache.clear()
            else:
                for key in [k for k in _overview_cache if k[0] == projects_root]:
                    _overview_cache.pop(key, None)
            return
        if isinstance(project_names, str):
            targets = {project_names}
        else:
            targets = {n for n in project_names if n}
        if not targets:
            return
        for key, cached in list(_overview_cache.items()):
            root, uni_name = key
            if projects_root is not None and root != projects_root:
                continue
            if uni_name in targets or (cached["member_set"] & targets):
                _overview_cache.pop(key, None)


class UniverseError(ValueError):
    """A request that cannot be done (unknown project, a loop, linking a universe to itself)."""


def _key(term: str) -> str:
    return " ".join(str(term or "").split()).lower()


def _meta(name: str) -> Dict:
    meta = storage.load_project_metadata(name)
    if not meta:
        raise UniverseError(f"No project named {name!r}.")
    return meta


def _index() -> Dict[str, Dict]:
    """Every project's name -> {type, parent_project, show_name}, from the library's cached index (one pass over the
    projects, kept until a project changes) rather than reading every project file again."""
    library = storage.get_library()
    out = {}
    for group in ("series", "movies", "universes", "other", "ignored"):
        for entry in library.get(group) or []:
            out[entry["name"]] = entry
    return out


def members(universe: str) -> List[str]:
    """The projects linked directly to ``universe``, by name."""
    return sorted((name for name, e in _index().items() if name != universe and e.get("parent_project") == universe),
                  key=str.lower)


def is_universe(name: str, meta: Optional[Dict] = None) -> bool:
    meta = meta if meta is not None else (storage.load_project_metadata(name) or {})
    return meta.get("type") == "parent" or bool(members(name))


def universe_of(name: str) -> Optional[str]:
    """The universe a project's page is about: itself when it is one, else the one it is linked to, else None."""
    meta = storage.load_project_metadata(name) or {}
    if is_universe(name, meta):
        return name
    parent = meta.get("parent_project")
    return parent if parent and storage.load_project_metadata(parent) else None


def list_universes() -> List[Dict]:
    """Every universe with its members, for pickers: projects of type "parent" and any project others link to."""
    index = _index()
    linked: Dict[str, List[str]] = {}
    for name, entry in index.items():
        parent = entry.get("parent_project")
        if parent and parent in index and parent != name:
            linked.setdefault(parent, []).append(name)
    return sorted(({"name": name, "show_name": entry.get("show_name") or name,
                    "members": sorted(linked.get(name, []), key=str.lower)}
                   for name, entry in index.items() if entry.get("type") == "parent" or name in linked),
                  key=lambda u: u["name"].lower())


def _own_terms(meta: Dict) -> List[Dict]:
    return [t for t in (meta.get("glossary") or {}).get("terms") or [] if isinstance(t, dict) and t.get("term")]


def _membership_from_index(name: str, index: Dict[str, Dict]) -> Dict:
    entry = index.get(name)
    if entry is None:
        raise UniverseError(f"No project named {name!r}.")
    is_uni = (
        entry.get("type") == "parent"
        or bool(entry.get("members_count"))
        or any(n != name and e.get("parent_project") == name for n, e in index.items())
    )
    parent = entry.get("parent_project") or None
    if is_uni:
        universe = name
    else:
        universe = parent if parent and parent in index else None
    universe_show_name = (index[universe].get("show_name") or universe) if universe else None
    return {
        "name": name,
        "universe": universe,
        "is_universe": is_uni,
        "universe_show_name": universe_show_name,
        "parent": parent,
    }


def membership(name: str) -> Dict:
    """Lightweight universe membership computed from the cached library index without disk scans or glossary diffs."""
    return _membership_from_index(name, _index())


def overview(name: str) -> Dict:
    """What the universe part of a project's page shows.

    ``universe``: the universe this page is about (None for a show on its own); ``is_universe``: the page is the
    universe itself. ``members``: each linked show with its episode count and how many terms it keeps on its own.
    ``candidates``: own terms of two or more members that the universe does not have yet, with each translation and
    who uses it (sharing them gives every member the same rendering). ``conflicts``: members whose own term renders a
    universe term differently (on purpose sometimes: a show may keep its own)."""
    index = _index()
    info = _membership_from_index(name, index)
    universe = info["universe"]
    parent = info["parent"]
    if not universe:
        return {
            "name": name,
            "universe": None,
            "is_universe": False,
            "parent": parent,
            "members": [],
            "shared_terms": 0,
            "candidates": [],
            "conflicts": [],
        }

    projects_root = _projects_root()
    cache_key = (projects_root, universe)
    with _overview_cache_lock:
        cached = _overview_cache.get(cache_key)
    if cached is not None:
        return {
            "name": name,
            "universe": universe,
            "is_universe": universe == name,
            "parent": parent,
            "members": cached["members"],
            "shared_terms": cached["shared_terms"],
            "universe_show_name": cached["universe_show_name"],
            "candidates": cached["candidates"],
            "conflicts": cached["conflicts"],
        }

    umeta = storage.load_project_metadata(universe) or {}
    shared = {_key(t["term"]): t for t in _own_terms(umeta)}
    universe_show_name = umeta.get("show_name") or info["universe_show_name"] or universe
    member_names = sorted(
        (n for n, e in index.items() if n != universe and e.get("parent_project") == universe),
        key=str.lower,
    )
    members_out: List[Dict] = []
    seen: Dict[str, Dict] = {}
    conflicts: Dict[str, Dict] = {}
    for member in member_names:
        mmeta = storage.load_project_metadata(member) or {}
        own = _own_terms(mmeta)
        settings = mmeta.get("settings") if isinstance(mmeta.get("settings"), dict) else {}
        episodes = int((index.get(member) or {}).get("episode_count") or 0)
        members_out.append({
            "name": member, "show_name": mmeta.get("show_name") or member, "type": mmeta.get("type") or "show",
            "arr_media_type": mmeta.get("arr_media_type"), "target_language": mmeta.get("target_language"),
            "episodes": episodes, "own_terms": len(own),
            "inherits": {k: settings.get(f"inherit_{k}", True) is not False for k in ("glossary", "context", "characters", "tm")},
        })
        for t in own:
            key = _key(t["term"])
            translation = str(t.get("translation") or "").strip()
            if key in shared:
                mine = str(shared[key].get("translation") or "").strip()
                if translation and translation != mine:
                    entry = conflicts.setdefault(key, {"term": shared[key]["term"], "universe": mine, "projects": []})
                    entry["projects"].append({"name": member, "translation": translation})
                continue
            entry = seen.setdefault(key, {"term": t["term"], "type": t.get("type") or "other", "projects": set(),
                                          "translations": {}})
            entry["projects"].add(member)
            entry["translations"].setdefault(translation, []).append(member)
    candidates_out: List[Dict] = []
    for entry in seen.values():
        if len(entry["projects"]) < 2:
            continue
        translations = sorted(({"translation": tr, "projects": sorted(ps, key=str.lower)}
                               for tr, ps in entry["translations"].items()),
                              key=lambda x: (-len(x["projects"]), x["translation"]))
        candidates_out.append({"term": entry["term"], "type": entry["type"], "shows": len(entry["projects"]),
                               "agreed": len(translations) == 1, "translations": translations})
    candidates_out.sort(key=lambda c: (c["agreed"] is False, -c["shows"], c["term"].lower()))
    conflicts_out = sorted(conflicts.values(), key=lambda c: c["term"].lower())

    cached_payload = {
        "universe_show_name": universe_show_name,
        "shared_terms": len(shared),
        "members": members_out,
        "candidates": candidates_out,
        "conflicts": conflicts_out,
        "member_set": frozenset(member_names),
    }
    with _overview_cache_lock:
        _overview_cache[cache_key] = cached_payload

    return {
        "name": name,
        "universe": universe,
        "is_universe": universe == name,
        "parent": parent,
        "members": members_out,
        "shared_terms": len(shared),
        "universe_show_name": universe_show_name,
        "candidates": candidates_out,
        "conflicts": conflicts_out,
    }


# ------------------------------------------------------------------ linking

def _ancestors(name: str) -> List[str]:
    """``name``'s parent, its parent's parent, ... (stops at a loop)."""
    out, seen = [], {name}
    parent = (storage.load_project_metadata(name) or {}).get("parent_project")
    while parent and parent not in seen:
        out.append(parent)
        seen.add(parent)
        parent = (storage.load_project_metadata(parent) or {}).get("parent_project")
    return out


def _invalidate(names: Iterable[str]) -> None:
    name_list = [n for n in names if n]
    invalidate_overview_cache(name_list)
    from utils.cache_manager import invalidate_project_cache
    for name in name_list:
        try:
            invalidate_project_cache(name)
        except Exception:
            pass


def link(universe: str, names: Iterable[str]) -> List[str]:
    """Link projects to ``universe`` (moving them from another universe if they were in one). Refuses a loop: the
    universe itself, or a project the universe is already part of. Returns the names linked."""
    _meta(universe)
    chain = set(_ancestors(universe))
    done = []
    old_parents = []
    for name in dict.fromkeys(n for n in names if n):
        meta = _meta(name)
        if name == universe:
            raise UniverseError("A universe cannot be part of itself.")
        if name in chain:
            raise UniverseError(f"{name!r} already contains {universe!r}; linking it would make a loop.")
        old_parent = meta.get("parent_project")
        if old_parent == universe:
            continue
        if old_parent:
            old_parents.append(old_parent)
        meta["parent_project"] = universe
        storage.save_project_metadata(name, meta)
        done.append(name)
    if done:
        _invalidate([universe, *done, *old_parents])
        logger.info(f"Linked to the universe {universe}: {', '.join(done)}")
    return done


def unlink(universe: str, names: Iterable[str]) -> List[str]:
    """Take projects out of ``universe``: they keep their own terms, guide and characters, and stop inheriting."""
    done = []
    for name in dict.fromkeys(n for n in names if n):
        meta = storage.load_project_metadata(name)
        if not meta or meta.get("parent_project") != universe:
            continue
        meta["parent_project"] = None
        storage.save_project_metadata(name, meta)
        done.append(name)
    if done:
        _invalidate([universe, *done])
        logger.info(f"Taken out of the universe {universe}: {', '.join(done)}")
    return done


def create(name: str, target_language: Optional[str] = None, member_names: Iterable[str] = ()) -> Dict:
    """A new universe project (``type: "parent"``) with ``member_names`` linked to it. Its target language is the one
    most members have when none is given."""
    name = " ".join(str(name or "").split())
    if not name:
        raise UniverseError("A universe needs a name.")
    if storage.load_project_metadata(name):
        raise UniverseError(f"A project named {name!r} already exists.")
    member_names = [m for m in dict.fromkeys(member_names) if m]
    for m in member_names:
        _meta(m)
    if not target_language:
        langs = [(storage.load_project_metadata(m) or {}).get("target_language") for m in member_names]
        langs = [lang for lang in langs if lang]
        target_language = max(set(langs), key=langs.count) if langs else None
    meta = {"show_name": name, "type": "parent", "glossary": {"terms": []}, "context_guide": ""}
    if target_language:
        meta["target_language"] = target_language
    storage.create_project(name, meta)
    linked = link(name, member_names) if member_names else []
    invalidate_overview_cache([name])
    return {"name": name, "target_language": target_language, "members": linked}


# ------------------------------------------------------------------ sharing terms

def share_terms(universe: str, terms: List[Dict]) -> Dict:
    """Put ``terms`` into the universe's glossary (a term it has is updated) and drop the members' own copies that now
    say the same thing, so they inherit it. A member whose copy says something else keeps it, as its own rendering.
    Returns {"shared": n, "deduplicated": {member: n}}."""
    umeta = _meta(universe)
    current = _own_terms(umeta)
    index = {_key(t["term"]): i for i, t in enumerate(current)}
    shared = 0
    keys = {}
    for raw in terms or []:
        term = " ".join(str((raw or {}).get("term") or "").split())
        if not term:
            continue
        entry = {k: raw[k] for k in TERM_FIELDS if k in raw and raw[k] is not None}
        entry["term"] = term
        entry["translation"] = str(entry.get("translation") or "").strip()
        entry.setdefault("type", "other")
        key = _key(term)
        if key in index:
            current[index[key]] = {**current[index[key]], **entry}
        else:
            index[key] = len(current)
            current.append(entry)
        keys[key] = entry["translation"]
        shared += 1
    if not shared:
        return {"shared": 0, "deduplicated": {}}
    umeta["glossary"] = {**(umeta.get("glossary") or {}), "terms": current}
    storage.save_project_metadata(universe, umeta)
    deduplicated: Dict[str, int] = {}
    for member in members(universe):
        mmeta = storage.load_project_metadata(member) or {}
        own = _own_terms(mmeta)
        keep = [t for t in own
                if not (_key(t["term"]) in keys and str(t.get("translation") or "").strip() == keys[_key(t["term"])])]
        if len(keep) != len(own):
            mmeta["glossary"] = {**(mmeta.get("glossary") or {}), "terms": keep}
            storage.save_project_metadata(member, mmeta)
            deduplicated[member] = len(own) - len(keep)
    _invalidate([universe, *members(universe)])
    logger.info(f"Shared {shared} term(s) in the universe {universe}; "
                f"{sum(deduplicated.values())} identical copies dropped from its shows.")
    return {"shared": shared, "deduplicated": deduplicated}
