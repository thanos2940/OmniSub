"""Unit and regression tests for module-level character profile and regex caching."""

import json
import os
import threading
import pytest

from utils import storage
from utils.character_profiles import (
    CharacterProfile,
    CharacterProfileManager,
    MainCast,
    _RESOLVED_CACHE,
    _RESOLVED_CACHE_LOCK,
)


@pytest.fixture
def isolated_projects_dir(tmp_path, monkeypatch):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)
    return projects_dir


def test_zero_json_reloads_across_chunks_and_fresh_managers(isolated_projects_dir, monkeypatch):
    """After the first chunk, subsequent chunks and fresh manager instances do zero JSON reads."""
    storage.create_project("ParentShow", {"target_language": "Greek", "type": "parent"})
    parent_mgr = CharacterProfileManager("ParentShow")
    parent_mgr.update_profile("Frieren", {
        "gender": "feminine",
        "formality": "informal",
        "speech_patterns": "Calm and understated",
    })
    parent_mgr.update_profile("Himmel", {
        "gender": "masculine",
        "formality": "informal",
        "speech_patterns": "Heroic and warm",
    })

    storage.create_project("ChildShow", {
        "target_language": "Greek",
        "parent_project": "ParentShow",
        "settings": {"inherit_characters": True},
    })
    child_mgr = CharacterProfileManager("ChildShow")
    child_mgr.update_profile("Fern", {
        "gender": "feminine",
        "formality": "mixed",
        "speech_patterns": "Polite but direct",
    })

    real_json_load = json.load
    load_count = 0

    def counting_json_load(*args, **kwargs):
        nonlocal load_count
        load_count += 1
        return real_json_load(*args, **kwargs)

    monkeypatch.setattr(json, "load", counting_json_load)

    # Cold call: reads child character_profiles.json, child project.json,
    # parent character_profiles.json, parent project.json (4 JSON loads).
    first = child_mgr.get_profiles_for_chunk(["Frieren, look at this!"], glossary={"terms": []})
    assert [p.name for p in first] == ["Frieren"]
    assert load_count == 4

    # Warm calls across 24 more chunks, including fresh CharacterProfileManager instances.
    load_count = 0
    for i in range(24):
        mgr = CharacterProfileManager("ChildShow")
        if i % 3 == 0:
            res = mgr.get_profiles_for_chunk(["Fern spoke quietly."])
            assert [p.name for p in res] == ["Fern"]
        elif i % 3 == 1:
            res = mgr.get_profiles_for_chunk(["Himmel smiled at Frieren."])
            assert [p.name for p in res] == ["Frieren", "Himmel"]
        else:
            res = mgr.get_profiles_for_chunk(["The wind blows across the valley."])
            assert isinstance(res, MainCast)
            assert len(res) == 3

    assert load_count == 0


def test_child_and_parent_invalidation_on_save_and_external_edit(isolated_projects_dir):
    """Cache invalidates when child profiles, parent profiles, or project metadata change."""
    storage.create_project("GrandParent", {"target_language": "Greek", "type": "parent"})
    gp_mgr = CharacterProfileManager("GrandParent")
    gp_mgr.update_profile("Eisen", {"gender": "masculine", "speech_patterns": "Stoic"})

    storage.create_project("Parent", {
        "target_language": "Greek",
        "parent_project": "GrandParent",
        "settings": {"inherit_characters": True},
    })
    parent_mgr = CharacterProfileManager("Parent")
    parent_mgr.update_profile("Frieren", {"gender": "feminine", "speech_patterns": "Quiet"})

    storage.create_project("Child", {
        "target_language": "Greek",
        "parent_project": "Parent",
        "settings": {"inherit_characters": True},
    })
    child_mgr = CharacterProfileManager("Child")
    child_mgr.update_profile("Fern", {"gender": "feminine", "formality": "mixed"})

    # Warm cache
    resolved = child_mgr.load_all_resolved()
    assert set(resolved.keys()) == {"Eisen", "Frieren", "Fern"}
    assert resolved["Frieren"].speech_patterns == "Quiet"

    # 1. Parent edit via update_profile -> invalidates child cache
    parent_mgr.update_profile("Frieren", {"speech_patterns": "Aloof"})
    assert child_mgr.load_all_resolved()["Frieren"].speech_patterns == "Aloof"

    # 2. Grandparent edit via update_profile -> invalidates child cache
    gp_mgr.update_profile("Eisen", {"speech_patterns": "Brief"})
    assert child_mgr.load_all_resolved()["Eisen"].speech_patterns == "Brief"

    # 3. Child edit via update_profile and delete_profile -> invalidates child cache
    child_mgr.update_profile("Stark", {"gender": "masculine"})
    assert "Stark" in child_mgr.load_all_resolved()
    assert [p.name for p in child_mgr.get_profiles_for_chunk(["Stark ran ahead."])] == ["Stark"]

    child_mgr.delete_profile("Stark")
    assert "Stark" not in child_mgr.load_all_resolved()
    assert child_mgr.get_profiles_for_chunk(["Stark ran ahead."], fallback_to_main_cast=False) == []

    # 4. Coarse timestamp / same-size save_all invalidation on parent
    parent_file = parent_mgr._file
    old_stat = parent_file.stat()
    # Replace "Aloof" (5 chars) with "Brief" (5 chars) via save_all and restore exact mtime
    parent_profiles = parent_mgr.load_all()
    parent_profiles["Frieren"].speech_patterns = "Brief"
    parent_mgr.save_all(parent_profiles)
    os.utime(parent_file, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
    assert child_mgr.load_all_resolved()["Frieren"].speech_patterns == "Brief"

    # 5. External file edit on parent character_profiles.json (different size/mtime)
    raw = json.loads(parent_file.read_text(encoding="utf-8"))
    raw["Heiter"] = {"gender": "masculine", "formality": "informal"}
    parent_file.write_text(json.dumps(raw, indent=2), encoding="utf-8")
    assert "Heiter" in child_mgr.load_all_resolved()

    # 6. Metadata edit: disable inherit_characters in child's project.json
    meta = storage.load_project_metadata("Child")
    meta["settings"]["inherit_characters"] = False
    storage.save_project_metadata("Child", meta)
    assert set(child_mgr.load_all_resolved().keys()) == {"Fern"}

    # Re-enable inherit_characters
    meta["settings"]["inherit_characters"] = True
    storage.save_project_metadata("Child", meta)
    assert "Frieren" in child_mgr.load_all_resolved()


def test_whole_word_boundaries_and_overlapping_names(isolated_projects_dir):
    """Whole-word matching and sub-name containment expansion preserve exact per-name parity."""
    storage.create_project("OverlapShow", {"target_language": "Greek"})
    mgr = CharacterProfileManager("OverlapShow")
    mgr.save_all({
        "Captain Levi": CharacterProfile(name="Captain Levi", gender="masculine", formality="informal"),
        "Levi": CharacterProfile(name="Levi", gender="masculine", formality="informal"),
        "Captain": CharacterProfile(name="Captain", gender="masculine", formality="formal"),
        "Leviathan": CharacterProfile(name="Leviathan", gender="neuter", formality="formal"),
        "Ren": CharacterProfile(name="Ren", gender="masculine"),
        "Ren-san": CharacterProfile(name="Ren-san", gender="masculine"),
        "Dr. Smith": CharacterProfile(name="Dr. Smith", gender="masculine"),
    })

    # Contained names expand when outer name matches, returned sorted by name
    res = mgr.get_profiles_for_chunk(["Captain Levi ordered the squad forward."])
    assert [p.name for p in res] == ["Captain", "Captain Levi", "Levi"]

    # Substring inside a longer word must NOT match
    assert mgr.get_profiles_for_chunk(["The current is strong."], fallback_to_main_cast=False) == []
    assert mgr.get_profiles_for_chunk(["Renato arrived early."], fallback_to_main_cast=False) == []

    # "Leviathan" must NOT expand to "Levi" because "Levi" is not a whole word inside "Leviathan"
    res_lev = mgr.get_profiles_for_chunk(["The Leviathan awoke."])
    assert [p.name for p in res_lev] == ["Leviathan"]

    # Standalone "Levi" matches only "Levi"
    res_only_levi = mgr.get_profiles_for_chunk(["Levi, watch out!"])
    assert [p.name for p in res_only_levi] == ["Levi"]

    # Hyphenated name expands to contained whole-word sub-name ("Ren-san" contains whole word "Ren")
    res_ren_san = mgr.get_profiles_for_chunk(["Excuse me, Ren-san!"])
    assert [p.name for p in res_ren_san] == ["Ren", "Ren-san"]

    # Punctuation in name respects word boundaries
    res_doc = mgr.get_profiles_for_chunk(["Ask Dr. Smith about the results."])
    assert [p.name for p in res_doc] == ["Dr. Smith"]
    assert mgr.get_profiles_for_chunk(["Ask Dr. Smithson."], fallback_to_main_cast=False) == []


def test_main_cast_fallback_ranking_and_immutability(isolated_projects_dir):
    """Nameless chunks return pre-ranked MainCast slices and resist caller list mutation."""
    storage.create_project("RankShow", {"target_language": "Greek"})
    mgr = CharacterProfileManager("RankShow")
    mgr.save_all({
        "Low": CharacterProfile(name="Low", gender="unknown", formality="informal"),
        "Mid": CharacterProfile(name="Mid", gender="feminine", formality="informal", speech_patterns="Direct"),
        "High": CharacterProfile(
            name="High",
            gender="masculine",
            formality="formal",
            speech_patterns="Authoritative",
            verbal_tics=["Indeed", "Quite"],
            established_phrases={"Hold on": "Περίμενε"},
        ),
        "Second": CharacterProfile(
            name="Second",
            gender="feminine",
            formality="mixed",
            speech_patterns="Polite",
            verbal_tics=["Hmm"],
        ),
    })

    fallback = mgr.get_profiles_for_chunk(["Nothing specific happened today."], max_fallback=2)
    assert isinstance(fallback, MainCast)
    assert [p.name for p in fallback] == ["High", "Second"]

    # Mutating returned MainCast must not mutate the cached ranked_fallback
    fallback.clear()
    fallback_again = mgr.get_profiles_for_chunk(["Still no names."], max_fallback=3)
    assert isinstance(fallback_again, MainCast)
    assert [p.name for p in fallback_again] == ["High", "Second", "Mid"]

    # Disabled fallback returns plain empty list
    no_fb = mgr.get_profiles_for_chunk(["Still no names."], fallback_to_main_cast=False)
    assert no_fb == []
    assert not isinstance(no_fb, MainCast)


def test_load_all_resolved_returns_shallow_copy_protecting_cache(isolated_projects_dir):
    """Mutating the dict returned by load_all_resolved() must not corrupt cached state."""
    storage.create_project("CopyShow", {"target_language": "Greek"})
    mgr = CharacterProfileManager("CopyShow")
    mgr.update_profile("Mira", {"gender": "feminine"})

    d1 = mgr.load_all_resolved()
    d1["Injected"] = CharacterProfile(name="Injected", gender="masculine")
    del d1["Mira"]

    d2 = mgr.load_all_resolved()
    assert list(d2.keys()) == ["Mira"]
    assert [p.name for p in mgr.get_profiles_for_chunk(["Injected spoke."], fallback_to_main_cast=False)] == []

    # seed_from_glossary mutates its local dict and saves; cache should reflect newly seeded profile
    added = mgr.seed_from_glossary([{"term": "Boris", "type": "person", "gender": "male"}])
    assert added == 1
    assert set(mgr.load_all_resolved().keys()) == {"Mira", "Boris"}


def test_monkeypatched_and_subclassed_load_all_resolved_bypasses_cache(isolated_projects_dir, monkeypatch):
    """Overriding load_all_resolved on an instance or subclass bypasses the module cache."""
    storage.create_project("PatchShow", {"target_language": "Greek"})
    mgr = CharacterProfileManager("PatchShow")
    mgr.update_profile("DiskChar", {"gender": "masculine"})
    # Populate cache
    assert [p.name for p in mgr.get_profiles_for_chunk(["DiskChar is here."])] == ["DiskChar"]

    # Instance monkeypatch
    monkeypatch.setattr(
        mgr,
        "load_all_resolved",
        lambda: {"MockChar": CharacterProfile(name="MockChar", gender="feminine")},
    )
    assert [p.name for p in mgr.get_profiles_for_chunk(["MockChar is here."])] == ["MockChar"]
    assert mgr.get_profiles_for_chunk(["DiskChar is here."], fallback_to_main_cast=False) == []

    # Subclass override
    class SubManager(CharacterProfileManager):
        def load_all_resolved(self, _seen=None):
            return {"SubChar": CharacterProfile(name="SubChar", gender="masculine")}

    sub_mgr = SubManager("PatchShow")
    assert [p.name for p in sub_mgr.get_profiles_for_chunk(["SubChar is here."])] == ["SubChar"]


def test_projects_dir_switch_isolates_cache_keys(tmp_path, monkeypatch):
    """Switching storage.PROJECTS_DIR with the same project name does not collide in cache."""
    dir_a = tmp_path / "dir_a"
    dir_b = tmp_path / "dir_b"
    dir_a.mkdir()
    dir_b.mkdir()

    monkeypatch.setattr(storage, "PROJECTS_DIR", dir_a)
    storage.create_project("SharedName", {"target_language": "Greek"})
    CharacterProfileManager("SharedName").update_profile("Alice", {"gender": "feminine"})
    assert list(CharacterProfileManager("SharedName").load_all_resolved().keys()) == ["Alice"]

    monkeypatch.setattr(storage, "PROJECTS_DIR", dir_b)
    storage.create_project("SharedName", {"target_language": "Greek"})
    CharacterProfileManager("SharedName").update_profile("Bob", {"gender": "masculine"})
    assert list(CharacterProfileManager("SharedName").load_all_resolved().keys()) == ["Bob"]

    # Switching back still sees Alice
    monkeypatch.setattr(storage, "PROJECTS_DIR", dir_a)
    assert list(CharacterProfileManager("SharedName").load_all_resolved().keys()) == ["Alice"]


def test_parent_cycle_caches_without_recursing(isolated_projects_dir):
    """Self-parent and A <-> B cycles terminate cleanly and cache without error."""
    storage.create_project("LoopA", {"target_language": "Greek", "parent_project": "LoopA"})
    CharacterProfileManager("LoopA").update_profile("Alpha", {"gender": "masculine"})
    assert list(CharacterProfileManager("LoopA").load_all_resolved().keys()) == ["Alpha"]

    storage.create_project("LoopB", {"target_language": "Greek", "parent_project": "LoopA"})
    CharacterProfileManager("LoopB").update_profile("Beta", {"gender": "feminine"})
    meta_a = storage.load_project_metadata("LoopA")
    meta_a["parent_project"] = "LoopB"
    storage.save_project_metadata("LoopA", meta_a)

    resolved_a = CharacterProfileManager("LoopA").load_all_resolved()
    resolved_b = CharacterProfileManager("LoopB").load_all_resolved()
    assert set(resolved_a.keys()) == {"Alpha", "Beta"}
    assert set(resolved_b.keys()) == {"Alpha", "Beta"}


def test_concurrent_reads_and_writes_are_thread_safe(isolated_projects_dir):
    """Concurrent get_profiles_for_chunk and update_profile calls do not raise or corrupt cache."""
    storage.create_project("ThreadShow", {"target_language": "Greek"})
    mgr = CharacterProfileManager("ThreadShow")
    mgr.update_profile("Hero", {"gender": "masculine", "speech_patterns": "Bold"})

    errors = []

    def reader():
        try:
            for _ in range(50):
                res = CharacterProfileManager("ThreadShow").get_profiles_for_chunk(["Hero advances!"])
                assert any(p.name == "Hero" for p in res)
        except Exception as exc:
            errors.append(exc)

    def writer():
        try:
            for i in range(10):
                CharacterProfileManager("ThreadShow").update_profile(f"Sidekick{i}", {"gender": "feminine"})
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=reader) for _ in range(4)] + [threading.Thread(target=writer)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    final = CharacterProfileManager("ThreadShow").load_all_resolved()
    assert "Hero" in final
    assert "Sidekick9" in final
