"""Universes (services/universe.py, routers/universes.py): shows of one franchise that share a glossary, a context guide
and characters. Linking without loops, a universe made from a few shows, the terms worth sharing (the same name in two
or more shows) and the conflicts, and sharing, which leaves each show inheriting what it had said the same way."""

import pytest
from fastapi.testclient import TestClient

from services import universe as uv
from utils import storage


def _show(name, terms=(), parent=None, language="Greek"):
    storage.create_project(name, {"show_name": name, "target_language": language, "parent_project": parent,
                                  "glossary": {"terms": [{"term": t, "translation": tr, "type": "character"}
                                                         for t, tr in terms]}})


def _terms(name):
    return {t["term"]: t.get("translation") for t in (storage.load_project_metadata(name).get("glossary") or {}).get("terms", [])}


@pytest.fixture
def franchise():
    _show("Gundam Universe")
    storage.save_project_metadata("Gundam Universe", {**storage.load_project_metadata("Gundam Universe"), "type": "parent"})
    _show("Gundam 0079", [("Amuro", "Αμούρο"), ("Char", "Σαρ"), ("Zeon", "Ζέον")], parent="Gundam Universe")
    _show("Gundam Zeta", [("Amuro", "Αμούρο"), ("Char", "Τσαρ"), ("Kamille", "Καμίγ")], parent="Gundam Universe")
    _show("Gundam Movie", [("Zeon", "Ζέον")])
    return "Gundam Universe"


def test_members_and_the_universe_of_each_page(franchise):
    assert uv.members(franchise) == ["Gundam 0079", "Gundam Zeta"]
    assert uv.universe_of("Gundam Zeta") == franchise and uv.universe_of(franchise) == franchise
    assert uv.universe_of("Gundam Movie") is None
    assert [u["name"] for u in uv.list_universes()] == [franchise]


def test_terms_in_two_or_more_shows_are_suggested_with_who_says_what(franchise):
    view = uv.overview(franchise)
    by_term = {c["term"]: c for c in view["candidates"]}
    assert set(by_term) == {"Amuro", "Char"}        # Zeon: only one member has it; Kamille: one
    assert by_term["Amuro"]["agreed"] and by_term["Amuro"]["shows"] == 2
    assert not by_term["Char"]["agreed"]
    assert {t["translation"] for t in by_term["Char"]["translations"]} == {"Σαρ", "Τσαρ"}
    assert view["candidates"][0]["term"] == "Amuro"   # agreed ones first
    assert {m["name"]: m["own_terms"] for m in view["members"]} == {"Gundam 0079": 3, "Gundam Zeta": 3}


def test_sharing_moves_a_term_up_and_drops_the_identical_copies(franchise):
    res = uv.share_terms(franchise, [{"term": "Amuro", "translation": "Αμούρο", "type": "character"},
                                     {"term": "Char", "translation": "Σαρ", "type": "character"}])
    assert res["shared"] == 2
    assert _terms(franchise) == {"Amuro": "Αμούρο", "Char": "Σαρ"}
    assert "Amuro" not in _terms("Gundam 0079") and "Char" not in _terms("Gundam 0079")
    assert _terms("Gundam Zeta")["Char"] == "Τσαρ"     # its own rendering stays, as an override
    resolved = {t["term"]: t for t in storage.load_resolved_project_metadata("Gundam 0079")["glossary"]["terms"]}
    assert resolved["Amuro"]["inherited"] and resolved["Amuro"]["translation"] == "Αμούρο"
    view = uv.overview(franchise)
    assert view["candidates"] == []
    assert view["conflicts"] == [{"term": "Char", "universe": "Σαρ", "projects": [{"name": "Gundam Zeta", "translation": "Τσαρ"}]}]


def test_linking_moves_a_show_and_refuses_loops(franchise):
    assert uv.link(franchise, ["Gundam Movie"]) == ["Gundam Movie"]
    assert storage.load_project_metadata("Gundam Movie")["parent_project"] == franchise
    assert {c["term"] for c in uv.overview(franchise)["candidates"]} == {"Amuro", "Char", "Zeon"}
    with pytest.raises(uv.UniverseError):
        uv.link(franchise, [franchise])
    with pytest.raises(uv.UniverseError):
        uv.link("Gundam Zeta", [franchise])          # the universe would end up inside its own member
    assert uv.unlink(franchise, ["Gundam Movie"]) == ["Gundam Movie"]
    assert storage.load_project_metadata("Gundam Movie")["parent_project"] is None


def test_a_universe_made_from_a_few_shows_takes_their_language(franchise):
    _show("Code Geass", [("Lelouch", "Λελούς")], language="Spanish")
    _show("Code Geass R2", [("Lelouch", "Λελούς")], language="Spanish")
    res = uv.create("Code Geass Universe", None, ["Code Geass", "Code Geass R2"])
    assert res["target_language"] == "Spanish" and res["members"] == ["Code Geass", "Code Geass R2"]
    assert storage.load_project_metadata("Code Geass Universe")["type"] == "parent"
    with pytest.raises(uv.UniverseError):
        uv.create("Code Geass Universe")


def test_endpoints(franchise):
    from main import app
    client = TestClient(app)
    assert client.get("/api/universes").json()[0]["members"] == ["Gundam 0079", "Gundam Zeta"]
    body = client.get("/api/projects/Gundam Zeta/universe").json()
    assert body["universe"] == franchise and not body["is_universe"]
    res = client.post(f"/api/projects/{franchise}/universe/members", json={"add": ["Gundam Movie"]}).json()
    assert res["linked"] == ["Gundam Movie"] and "Gundam Movie" in res["members"]
    assert client.post(f"/api/projects/{franchise}/universe/members", json={"add": [franchise]}).status_code == 400
    res = client.post(f"/api/projects/{franchise}/universe/share-terms",
                      json={"terms": [{"term": "Zeon", "translation": "Ζέον"}]}).json()
    assert res["shared"] == 1 and res["deduplicated"] == {"Gundam 0079": 1, "Gundam Movie": 1}
    assert client.post("/api/universes", json={"name": "Gundam 0079"}).status_code == 400   # the name is taken


def test_promoting_from_a_show_also_lets_its_siblings_inherit(franchise):
    from main import app
    res = TestClient(app).post("/projects/Gundam 0079/promote-term",
                               json={"term": "Amuro", "translation": "Αμούρο", "type": "character"})
    assert res.status_code == 200 and res.json()["parent_project"] == franchise
    assert "Amuro" not in _terms("Gundam 0079") and "Amuro" not in _terms("Gundam Zeta")


def test_the_library_lists_universes_with_how_many_titles_share_them(franchise):
    lib = storage.get_library()
    assert [u["name"] for u in lib["universes"]] == [franchise]
    assert lib["universes"][0]["members_count"] == 2
    assert {e["name"] for e in lib["other"]} == {"Gundam 0079", "Gundam Zeta", "Gundam Movie"}


def test_the_settings_save_refuses_a_loop_too(franchise):
    from main import app
    client = TestClient(app)
    assert client.put(f"/projects/{franchise}", json={"parent_project": "Gundam Zeta"}).status_code == 400
    assert client.put("/projects/Gundam Zeta", json={"parent_project": "Gundam Zeta"}).status_code == 400
    assert client.put("/projects/Gundam Movie", json={"parent_project": franchise}).status_code == 200


def test_lightweight_membership_uses_index_without_member_disk_reads(franchise, monkeypatch):
    # Warm the library index once.
    storage.get_library()

    def _forbid(*_args, **_kwargs):
        raise AssertionError("lightweight membership should not read project.json or list episodes from disk")

    monkeypatch.setattr(storage, "load_project_metadata", _forbid)
    monkeypatch.setattr(storage, "list_episodes", _forbid)

    child = uv.membership("Gundam Zeta")
    assert child["universe"] == franchise
    assert child["is_universe"] is False
    assert child["universe_show_name"] == franchise
    assert child["parent"] == franchise

    parent = uv.membership(franchise)
    assert parent["universe"] == franchise
    assert parent["is_universe"] is True
    assert parent["universe_show_name"] == franchise

    standalone = uv.membership("Gundam Movie")
    assert standalone["universe"] is None
    assert standalone["is_universe"] is False
    assert standalone["universe_show_name"] is None


def test_project_detail_and_lightweight_universe_endpoint(franchise):
    from main import app
    client = TestClient(app)

    # Regular child show gets lightweight membership fields directly from GET /projects/{name}.
    child_proj = client.get("/projects/Gundam Zeta").json()
    assert child_proj["universe"] == franchise
    assert child_proj["is_universe"] is False
    assert child_proj["universe_show_name"] == franchise

    # Standalone show has no universe.
    movie_proj = client.get("/projects/Gundam Movie").json()
    assert movie_proj["universe"] is None
    assert movie_proj["is_universe"] is False

    # Parent universe has is_universe=True.
    uni_proj = client.get(f"/projects/{franchise}").json()
    assert uni_proj["universe"] == franchise
    assert uni_proj["is_universe"] is True

    # Lightweight query mode on /api/projects/{name}/universe returns membership without full overview fields.
    lw = client.get("/api/projects/Gundam Zeta/universe?lightweight=true").json()
    assert lw["universe"] == franchise
    assert lw["is_universe"] is False
    assert lw["universe_show_name"] == franchise
    assert "candidates" not in lw
    assert "conflicts" not in lw


def test_main_series_with_children_is_detected_as_universe():
    from main import app
    _show("Main Series", [("Hero", "Ήρωας")])
    _show("Spin-Off", [("Hero", "Ήρωας")], parent="Main Series")

    client = TestClient(app)
    proj = client.get("/projects/Main Series").json()
    assert proj["type"] != "parent"
    assert proj["is_universe"] is True
    assert proj["universe"] == "Main Series"

    view = client.get("/api/projects/Main Series/universe").json()
    assert view["is_universe"] is True
    assert [m["name"] for m in view["members"]] == ["Spin-Off"]


def test_overview_uses_indexed_episode_count_and_caches_results(franchise, monkeypatch, tmp_path):
    from utils import metadata_index
    monkeypatch.setattr(metadata_index, "DB_FILE", tmp_path / "idx.db")
    metadata_index._init()

    storage.save_episode("Gundam 0079", "E01", [{"id": 1, "original": "Hi", "translated": ""}], update_stats=False)
    storage.save_episode("Gundam 0079", "E02", [{"id": 1, "original": "Hi", "translated": ""}], update_stats=False)
    storage.get_library()  # warm library cache with indexed counts

    def _forbid_list_episodes(_name):
        raise AssertionError("overview() must use indexed episode_count instead of storage.list_episodes()")

    monkeypatch.setattr(storage, "list_episodes", _forbid_list_episodes)

    first = uv.overview(franchise)
    ep_counts = {m["name"]: m["episodes"] for m in first["members"]}
    assert ep_counts["Gundam 0079"] == 2
    assert ep_counts["Gundam Zeta"] == 0

    # Second call should serve from cache without reading member project.json files from disk.
    load_calls = []
    real_load = storage.load_project_metadata

    def _spy_load(name):
        load_calls.append(name)
        return real_load(name)

    monkeypatch.setattr(storage, "load_project_metadata", _spy_load)

    second = uv.overview(franchise)
    assert second["members"] == first["members"]
    assert second["candidates"] == first["candidates"]
    assert load_calls == []

    # Querying via a child show also hits the same universe cache entry.
    child_view = uv.overview("Gundam Zeta")
    assert child_view["is_universe"] is False
    assert child_view["universe"] == franchise
    assert child_view["members"] == first["members"]
    assert load_calls == []


def test_overview_cache_invalidates_on_all_mutations(franchise, monkeypatch, tmp_path):
    from utils import metadata_index
    monkeypatch.setattr(metadata_index, "DB_FILE", tmp_path / "idx.db")
    metadata_index._init()

    # 1. Warm cache
    v0 = uv.overview(franchise)
    assert {c["term"] for c in v0["candidates"]} == {"Amuro", "Char"}

    # 2. Glossary edit via save_project_metadata invalidates cache
    m0079 = storage.load_project_metadata("Gundam 0079")
    m0079["glossary"]["terms"].append({"term": "Kamille", "translation": "Καμίγ", "type": "character"})
    storage.save_project_metadata("Gundam 0079", m0079)
    v1 = uv.overview(franchise)
    assert "Kamille" in {c["term"] for c in v1["candidates"]}

    # 3. Metadata update via update_project_metadata invalidates cache
    mzeta = storage.load_project_metadata("Gundam Zeta")
    new_terms = [t for t in mzeta["glossary"]["terms"] if t["term"] != "Kamille"]
    storage.update_project_metadata("Gundam Zeta", {"glossary": {"terms": new_terms}})
    v2 = uv.overview(franchise)
    assert "Kamille" not in {c["term"] for c in v2["candidates"]}

    # 4. Episode upload (update_stats=False -> refresh_library_cache_for_project) invalidates cache
    storage.save_episode("Gundam 0079", "E01", [{"id": 1, "original": "Hi", "translated": ""}], update_stats=False)
    v3 = uv.overview(franchise)
    assert {m["name"]: m["episodes"] for m in v3["members"]}["Gundam 0079"] == 1

    # 5. Episode delete invalidates cache
    storage.delete_episode("Gundam 0079", "E01")
    v4 = uv.overview(franchise)
    assert {m["name"]: m["episodes"] for m in v4["members"]}["Gundam 0079"] == 0

    # 6. Link and unlink invalidate cache
    uv.link(franchise, ["Gundam Movie"])
    v5 = uv.overview(franchise)
    assert "Gundam Movie" in {m["name"] for m in v5["members"]}
    assert "Zeon" in {c["term"] for c in v5["candidates"]}

    uv.unlink(franchise, ["Gundam Movie"])
    v6 = uv.overview(franchise)
    assert "Gundam Movie" not in {m["name"] for m in v6["members"]}

    # 7. Share terms invalidates cache
    uv.share_terms(franchise, [{"term": "Amuro", "translation": "Αμούρο", "type": "character"}])
    v7 = uv.overview(franchise)
    assert "Amuro" not in {c["term"] for c in v7["candidates"]}
    assert v7["shared_terms"] == 1

    # 8. Deleting a member project invalidates cache
    storage.delete_project("Gundam Zeta")
    v8 = uv.overview(franchise)
    assert [m["name"] for m in v8["members"]] == ["Gundam 0079"]


def test_overview_reports_inherit_tm_flag(franchise):
    view = uv.overview(franchise)
    by_name = {m["name"]: m["inherits"] for m in view["members"]}
    assert by_name["Gundam 0079"]["tm"] is True
    assert by_name["Gundam Zeta"]["tm"] is True

    storage.update_project_metadata("Gundam Zeta", {"settings": {"inherit_tm": False}})
    updated = uv.overview(franchise)
    by_name_updated = {m["name"]: m["inherits"] for m in updated["members"]}
    assert by_name_updated["Gundam 0079"]["tm"] is True
    assert by_name_updated["Gundam Zeta"]["tm"] is False


