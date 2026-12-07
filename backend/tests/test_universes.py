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
