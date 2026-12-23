"""
Character Voice Profiles — Per-character speech pattern tracking.

Stores and retrieves character-specific translation guidance for each project:
- Grammatical gender (masculine/feminine/neuter) — critical for Greek
- Formality level (formal/informal/mixed) — determines pronoun choices
- Speech patterns and verbal tics
- Established phrase translations (consistency across episodes)

Greek-specific motivation:
    Greek adjectives, past tenses, and articles are all gendered. "I was tired"
    translates to "Ήμουν κουρασμένος" (m) vs "Ήμουν κουρασμένη" (f). Without
    knowing the speaker's gender, the model guesses randomly. Character profiles
    solve this by injecting per-scene gender/formality context.

Storage:
    projects/{project_name}/character_profiles.json
"""

import json
import logging
import re
import threading
from dataclasses import dataclass, field, asdict, replace
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from utils import storage

logger = logging.getLogger(__name__)

# Glossary term types that name a person, and the spellings of a gender that agents and glossaries use.
PERSON_TYPES = ("person", "character")
_GENDERS = {"m": "masculine", "male": "masculine", "masculine": "masculine", "man": "masculine",
            "f": "feminine", "female": "feminine", "feminine": "feminine", "woman": "feminine",
            "n": "neuter", "neuter": "neuter", "neutral": "neuter"}


def normalize_gender(value) -> str:
    """masculine | feminine | neuter, or "" when the value says nothing usable (unknown, n/a, empty)."""
    return _GENDERS.get(str(value or "").strip().lower(), "")


# Bookkeeping fields that are never user-settable overrides.
_OVERRIDE_IGNORE_FIELDS = ("name", "inherited", "inherited_from", "overridden_fields")


@dataclass
class CharacterProfile:
    """Voice profile for a single character."""
    name: str
    gender: str = "unknown"           # masculine, feminine, neuter, unknown
    formality: str = "informal"       # formal, informal, mixed
    speech_patterns: str = ""         # Free-text description of how they talk
    verbal_tics: List[str] = field(default_factory=list)  # Catchphrases, repeated words
    established_phrases: Dict[str, str] = field(default_factory=dict)  # EN -> target lang
    episode_first_seen: str = ""      # When this character first appeared
    notes: str = ""                   # Any additional translator notes
    inherited: bool = False
    inherited_from: Optional[str] = None
    # For a child that overrides an inherited character: the field names the user
    # actually changed. Resolution overlays only these over the live parent profile,
    # so unspecified fields keep inheriting (instead of freezing a full parent copy).
    overridden_fields: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict) -> "CharacterProfile":
        return cls(
            name=data.get("name", ""),
            gender=data.get("gender", "unknown"),
            formality=data.get("formality", "informal"),
            speech_patterns=data.get("speech_patterns", ""),
            verbal_tics=data.get("verbal_tics", []),
            established_phrases=data.get("established_phrases", {}),
            episode_first_seen=data.get("episode_first_seen", ""),
            notes=data.get("notes", ""),
            inherited=data.get("inherited", False),
            inherited_from=data.get("inherited_from", None),
            overridden_fields=data.get("overridden_fields", []),
        )


class MainCast(list):
    """The main characters ``get_profiles_for_chunk`` falls back to when no name occurs in the lines: the
    prompt must not present them as the speakers of the scene."""


_FileSig = Tuple[bool, int, int]


@dataclass(frozen=True)
class _ResolvedProfileIndex:
    """Cached resolved profiles and precomputed matching/fallback structures for a project."""
    signatures: Tuple[Tuple[Path, _FileSig], ...]
    profiles: Dict[str, CharacterProfile]
    pattern: Optional[re.Pattern]
    contained_names: Dict[str, Tuple[str, ...]]
    ranked_fallback: Tuple[CharacterProfile, ...]


_RESOLVED_CACHE_LOCK = threading.Lock()
_RESOLVED_CACHE: Dict[str, _ResolvedProfileIndex] = {}


def _file_signature(path: Path) -> _FileSig:
    """Return ``(exists, st_mtime_ns, st_size)`` for ``path``."""
    try:
        st = path.stat()
        return (True, st.st_mtime_ns, st.st_size)
    except OSError:
        return (False, 0, 0)


def _is_entry_valid(entry: _ResolvedProfileIndex) -> bool:
    """Return True if every tracked file in the inheritance chain still matches its signature."""
    return all(_file_signature(path) == sig for path, sig in entry.signatures)


def _invalidate_cache_for_file(path: Path) -> None:
    """Evict all cache entries keyed by or tracking ``path`` (handles coarse mtime filesystems)."""
    target = path.resolve()
    target_key = str(target)
    with _RESOLVED_CACHE_LOCK:
        stale_keys = [
            key for key, entry in _RESOLVED_CACHE.items()
            if key == target_key or any(tracked_path == target for tracked_path, _ in entry.signatures)
        ]
        for key in stale_keys:
            _RESOLVED_CACHE.pop(key, None)


def _rank_profile(p: CharacterProfile) -> int:
    score = 0
    if p.gender in ("masculine", "feminine"):
        score += 2
    if p.speech_patterns:
        score += 2
    if p.established_phrases:
        score += len(p.established_phrases)
    if p.verbal_tics:
        score += len(p.verbal_tics)
    if p.formality in ("formal", "mixed"):
        score += 1
    return score


def _compile_name_matcher(
    profiles: Dict[str, CharacterProfile],
) -> Tuple[Optional[re.Pattern], Dict[str, Tuple[str, ...]]]:
    """Compile one longest-first whole-word regex and a whole-word sub-name containment map."""
    names = sorted((n for n in profiles if n), key=lambda s: (-len(s), s))
    if not names:
        return None, {}

    pattern = re.compile(r"(?<!\w)(?:" + "|".join(re.escape(n) for n in names) + r")(?!\w)")
    contained_names: Dict[str, Tuple[str, ...]] = {}
    for idx, outer in enumerate(names):
        outer_len = len(outer)
        sub_matches = []
        for inner in names[idx + 1:]:
            if len(inner) < outer_len and inner in outer and re.search(
                rf"(?<!\w){re.escape(inner)}(?!\w)", outer
            ):
                sub_matches.append(inner)
        if sub_matches:
            contained_names[outer] = tuple(sub_matches)
    return pattern, contained_names


def _build_resolved_index(
    profiles: Dict[str, CharacterProfile],
    signatures: Tuple[Tuple[Path, _FileSig], ...] = (),
) -> _ResolvedProfileIndex:
    pattern, contained_names = _compile_name_matcher(profiles)
    ranked_fallback = tuple(sorted(profiles.values(), key=_rank_profile, reverse=True))
    return _ResolvedProfileIndex(
        signatures=signatures,
        profiles=profiles,
        pattern=pattern,
        contained_names=contained_names,
        ranked_fallback=ranked_fallback,
    )


def _match_profiles_from_index(
    entry: _ResolvedProfileIndex,
    source_lines: List[str],
    fallback_to_main_cast: bool,
    max_fallback: int,
) -> List[CharacterProfile]:
    if not entry.profiles:
        return []

    if entry.pattern is not None:
        source_text = " ".join(source_lines)
        found = set(entry.pattern.findall(source_text))
        if found:
            matched_names = set(found)
            for name in found:
                sub = entry.contained_names.get(name)
                if sub:
                    matched_names.update(sub)
            return [entry.profiles[name] for name in sorted(matched_names)]

    if fallback_to_main_cast and entry.ranked_fallback:
        return MainCast(entry.ranked_fallback[:max_fallback])

    return []


class CharacterProfileManager:
    """Manage character profiles for a project.

    Profiles are stored as a single JSON file per project. The manager
    handles CRUD operations and provides methods to inject relevant
    profile context into translation prompts.
    """

    def __init__(self, project_name: str):
        self._project = project_name
        self._file = storage.project_dir(project_name) / "character_profiles.json"

    def load_all(self) -> Dict[str, CharacterProfile]:
        """Load all character profiles. Returns {name: CharacterProfile}."""
        if not self._file.exists():
            return {}
        try:
            with open(self._file, "r", encoding="utf-8") as f:
                raw = json.load(f)
            return {
                name: CharacterProfile.from_dict({**data, "name": name})
                for name, data in raw.items()
            }
        except Exception as e:
            logger.warning(f"Failed to load character profiles for {self._project}: {e}")
            return {}

    @staticmethod
    def _apply_updates(profile: "CharacterProfile", updates: Dict,
                       merge_collections: bool = True) -> List[str]:
        """Apply ``updates`` onto ``profile`` in place; return the changed field names.

        ``merge_collections`` merges established_phrases (dict) / verbal_tics (list)
        into the existing values rather than replacing them. Single place that knows
        the per-field merge rules — shared by update_profile and _overlay_override.
        """
        changed = []
        for key, value in updates.items():
            if key == "established_phrases" and isinstance(value, dict):
                if merge_collections:
                    profile.established_phrases.update(value)
                else:
                    profile.established_phrases = dict(value)
                changed.append("established_phrases")
            elif key == "verbal_tics" and isinstance(value, list):
                base_tics = profile.verbal_tics if merge_collections else []
                profile.verbal_tics = list(dict.fromkeys((base_tics or []) + value))
                changed.append("verbal_tics")
            elif hasattr(profile, key) and key not in _OVERRIDE_IGNORE_FIELDS:
                setattr(profile, key, value)
                changed.append(key)
        return changed

    @staticmethod
    def _overlay_override(parent: "CharacterProfile", child: "CharacterProfile",
                          parent_name: str) -> "CharacterProfile":
        """Overlay a child's explicit field overrides onto the live parent profile.

        Only the fields in ``child.overridden_fields`` win; everything else keeps
        inheriting from the parent, so a one-field edit no longer freezes a full
        copy of the parent. Legacy child entries (no ``overridden_fields``) fully
        replace the parent, preserving the old behavior.
        """
        overridden = [f for f in (child.overridden_fields or []) if f not in _OVERRIDE_IGNORE_FIELDS]
        if not overridden:
            child.inherited = False
            return child
        # Cheap independent copy of the parent: replace() shallow-copies, and we hand
        # it fresh mutable containers so merges can't leak back into the parent.
        base = replace(parent,
                       established_phrases=dict(parent.established_phrases),
                       verbal_tics=list(parent.verbal_tics))
        child_values = {f: getattr(child, f) for f in overridden if hasattr(child, f)}
        CharacterProfileManager._apply_updates(base, child_values, merge_collections=True)
        base.name = child.name
        base.inherited = False
        base.inherited_from = parent_name
        base.overridden_fields = list(overridden)
        return base

    def _uses_default_load_all(self) -> bool:
        if "load_all" in self.__dict__:
            return False
        return type(self).load_all is _DEFAULT_LOAD_ALL

    def _uses_default_load_all_resolved(self) -> bool:
        if "load_all_resolved" in self.__dict__:
            return False
        return type(self).load_all_resolved is _DEFAULT_LOAD_ALL_RESOLVED

    def _resolve_uncached(
        self,
        _seen: Optional[set] = None,
        _tracked_sigs: Optional[Dict[Path, _FileSig]] = None,
    ) -> Dict[str, CharacterProfile]:
        """Resolve child + parent profiles directly from disk while collecting tracked file signatures."""
        if _tracked_sigs is not None:
            char_path = self._file.resolve()
            meta_path = (self._file.parent / "project.json").resolve()
            if char_path not in _tracked_sigs:
                _tracked_sigs[char_path] = _file_signature(char_path)
            if meta_path not in _tracked_sigs:
                _tracked_sigs[meta_path] = _file_signature(meta_path)

        local_profiles = self.load_all()
        for p in local_profiles.values():
            p.inherited = False

        from utils import storage
        meta = storage.load_project_metadata(self._project)
        if not meta:
            return local_profiles

        parent_name = meta.get("parent_project")
        settings = meta.get("settings", {})
        inherit_chars = settings.get("inherit_characters", True)

        # Cycle guard: a self-parent or a parent loop would otherwise recurse forever.
        if _seen is None:
            _seen = set()
        if parent_name and parent_name in _seen:
            parent_name = None
        _seen.add(self._project)

        if parent_name and inherit_chars:
            parent_mgr = CharacterProfileManager(parent_name)
            parent_profiles = parent_mgr._resolve_uncached(_seen=_seen, _tracked_sigs=_tracked_sigs)

            merged = {}
            for name, profile in parent_profiles.items():
                profile.inherited = True
                if not profile.inherited_from:
                    profile.inherited_from = parent_name
                merged[name] = profile

            for name, profile in local_profiles.items():
                if name in merged:
                    # Child exists alongside an inherited parent character — overlay
                    # only the explicitly-overridden fields onto the parent.
                    merged[name] = self._overlay_override(merged[name], profile, parent_name)
                else:
                    profile.inherited = False
                    merged[name] = profile

            return merged

        return local_profiles

    def _get_resolved_index(self) -> _ResolvedProfileIndex:
        """Return a validated module-cached index for this project, rebuilding on miss or change."""
        cache_key = str(self._file.resolve())
        with _RESOLVED_CACHE_LOCK:
            entry = _RESOLVED_CACHE.get(cache_key)
        if entry is not None and _is_entry_valid(entry):
            return entry

        tracked_sigs: Dict[Path, _FileSig] = {}
        profiles = self._resolve_uncached(_seen=None, _tracked_sigs=tracked_sigs)
        new_entry = _build_resolved_index(profiles, signatures=tuple(tracked_sigs.items()))
        with _RESOLVED_CACHE_LOCK:
            _RESOLVED_CACHE[cache_key] = new_entry
        return new_entry

    def load_all_resolved(self, _seen: Optional[set] = None) -> Dict[str, CharacterProfile]:
        """Load child profiles merged with parent profiles if parent_project is defined."""
        if _seen is not None or not self._uses_default_load_all():
            return self._resolve_uncached(_seen=_seen, _tracked_sigs=None)
        return dict(self._get_resolved_index().profiles)

    def save_all(self, profiles: Dict[str, CharacterProfile]):
        """Save all character profiles."""
        self._file.parent.mkdir(parents=True, exist_ok=True)
        raw = {}
        for name, profile in profiles.items():
            if getattr(profile, "inherited", False):
                continue
            d = profile.to_dict()
            d.pop("name", None)  # Name is the key, don't duplicate
            d.pop("inherited", None)
            d.pop("inherited_from", None)
            # Keep overridden_fields only when it carries an actual override, so
            # plain local characters don't accumulate empty bookkeeping.
            if not d.get("overridden_fields"):
                d.pop("overridden_fields", None)
            raw[name] = d
        storage.write_json_atomic(self._file, raw)
        _invalidate_cache_for_file(self._file)

    def get_profile(self, name: str) -> Optional[CharacterProfile]:
        """Get a single character's profile."""
        profiles = self.load_all_resolved()
        return profiles.get(name)

    def update_profile(self, name: str, updates: Dict):
        """Update a character's profile (merge, not replace).

        Creates the profile if it doesn't exist.
        """
        profiles = self.load_all()
        if name in profiles:
            existing = profiles[name]
            changed = self._apply_updates(existing, updates, merge_collections=True)
            # Track the override so an inherited character only diverges on edited
            # fields (no-op for a plain local character — it has no parent twin).
            existing.overridden_fields = list(dict.fromkeys((existing.overridden_fields or []) + changed))
        elif name in self.load_all_resolved():
            # Override of an inherited character: store ONLY the changed fields so
            # everything else keeps inheriting live from the parent.
            new_profile = CharacterProfile(name=name)
            new_profile.overridden_fields = self._apply_updates(new_profile, updates, merge_collections=False)
            profiles[name] = new_profile
        else:
            clean = {k: v for k, v in updates.items() if k not in _OVERRIDE_IGNORE_FIELDS}
            profiles[name] = CharacterProfile(name=name, **clean)
        self.save_all(profiles)

    def delete_profile(self, name: str) -> bool:
        """Delete a character profile. Returns True if it existed."""
        profiles = self.load_all()
        if name in profiles:
            del profiles[name]
            self.save_all(profiles)
            return True
        return False

    def seed_from_glossary(self, terms) -> int:
        """Give every character term with a known gender a profile of its own (existing and inherited
        profiles are left alone), so the speaker's gender reaches the prompts that read profiles.
        Returns how many were created."""
        known = self.load_all_resolved()
        local = self.load_all()
        added = 0
        for term in terms or []:
            name = str(term.get("term") or "").strip()
            gender = normalize_gender(term.get("gender"))
            if term.get("type") not in PERSON_TYPES or not name or not gender or name in known:
                continue
            note = str(term.get("notes") or term.get("description") or "").strip()[:200]
            local[name] = known[name] = CharacterProfile(name=name, gender=gender, notes=note)
            added += 1
        if added:
            self.save_all(local)
        return added

    def get_profiles_for_chunk(
        self,
        source_lines: List[str],
        glossary: Optional[Dict] = None,
        fallback_to_main_cast: bool = True,
        max_fallback: int = 3,
    ) -> List[CharacterProfile]:
        """Return profiles for characters that appear in these source lines, or
        main cast profiles as a baseline fallback when character names are not explicitly mentioned.

        Detection strategy:
        1. Load resolved character profiles (from the mtime-validated module cache)
        2. Match profile names as whole words in a single compiled regex pass
        3. Expand any contained shorter profile names and return matches sorted by name
        4. Fallback: If no characters matched in dialogue cues and fallback_to_main_cast is True,
           return top primary / main cast profiles so the model has baseline gender,
           formality (formal πληθυντικός vs familiar ενικός), and voice traits.
        """
        if not self._uses_default_load_all_resolved() or not self._uses_default_load_all():
            profiles = self.load_all_resolved()
            if not profiles:
                return []
            entry = _build_resolved_index(profiles)
        else:
            entry = self._get_resolved_index()

        return _match_profiles_from_index(
            entry,
            source_lines,
            fallback_to_main_cast=fallback_to_main_cast,
            max_fallback=max_fallback,
        )

    def build_profile_context(self, profiles: List[CharacterProfile], is_fallback: Optional[bool] = None) -> str:
        """Format relevant profiles as a compact prompt section.

        Output format:
            Characters named in these lines:
            - Frieren (f, informal): calm, understated. "That takes me back" -> "..."
            - Fern (f, mixed): formal with elders, direct.

        Designed to be concise — one line per character with the essential
        translation-relevant info only.
        """
        if not profiles:
            return ""

        if is_fallback is None:   # get_profiles_for_chunk returns its main-cast fallback as a MainCast
            is_fallback = isinstance(profiles, MainCast)
        header = ("Main characters (none of them is named in these lines; they may or may not speak here — use "
                  "them only for gender and forms of address):" if is_fallback else "Characters named in these lines:")
        lines = [header]
        for p in profiles:
            gender_tag = {"masculine": "m", "feminine": "f", "neuter": "n"}.get(
                p.gender, "?"
            )
            parts = [f"{p.name} ({gender_tag}, {p.formality})"]

            if p.speech_patterns:
                # Truncate to keep prompt compact
                pattern_text = p.speech_patterns[:80]
                parts.append(pattern_text)

            if p.verbal_tics:
                tics = ", ".join(p.verbal_tics[:3])
                parts.append(f"tics: {tics}")

            # Include up to 2 established phrases as examples
            if p.established_phrases:
                phrase_examples = list(p.established_phrases.items())[:2]
                for src, tgt in phrase_examples:
                    parts.append(f'"{src}" -> "{tgt}"')

            lines.append("- " + ": ".join(parts[:2]) + (". " + ". ".join(parts[2:]) if len(parts) > 2 else ""))

        return "\n".join(lines)

    def get_all_as_dicts(self) -> Dict[str, Dict]:
        """Return all profiles as plain dicts (for API responses)."""
        return {name: p.to_dict() for name, p in self.load_all_resolved().items()}


_DEFAULT_LOAD_ALL = CharacterProfileManager.load_all
_DEFAULT_LOAD_ALL_RESOLVED = CharacterProfileManager.load_all_resolved
