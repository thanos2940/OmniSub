"""Regression tests for shared target-language resolution across routes and workers (Solution #576)."""

import json
from types import SimpleNamespace

import pytest

from routers.schemas import TranslateRequest
from services.batch_translator import _resolve_item_routing
from utils import storage


@pytest.fixture
def isolated_projects(tmp_path, monkeypatch):
    proj_dir = tmp_path / "projects"
    proj_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(storage, "PROJECTS_DIR", proj_dir)
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    from utils import paths
    monkeypatch.setattr(paths, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(storage, "load_global_config", lambda: {"temperature": 0.2})
    return proj_dir


@pytest.mark.parametrize(
    "req_kwargs,expected_lang,expected_name",
    [
        ({"lang": "es"}, "es", "Spanish"),
        ({"lang": "pt-BR"}, "pt-BR", "Portuguese (Brazil)"),
        ({"lang": "es-419"}, "es-419", "Spanish (Latin America)"),
        ({"lang": "tlh"}, "tlh", "tlh"),
        ({"lang": "es", "target_language_name": "Castilian Spanish"}, "es", "Castilian Spanish"),
        ({"target_language_name": "French"}, "fr", "French"),
        ({}, "", "Greek"),
        ({"lang": "el"}, "", "Greek"),
    ],
)
def test_pipeline_translate_episode_sync_resolves_target_language(
    isolated_projects, monkeypatch, req_kwargs, expected_lang, expected_name
):
    from routers import pipeline as pipeline_mod

    project_name = "PipelineLangShow"
    storage.create_project(
        project_name,
        {"show_name": project_name, "target_language": "Greek"},
    )
    monkeypatch.setattr(pipeline_mod, "validate_api_key", lambda: None)

    enqueued = []

    def fake_enqueue(proj, ep, prio, opts=None, lang=""):
        enqueued.append((proj, ep, prio, opts, lang))
        return "item-1"

    monkeypatch.setattr("services.queue_service.enqueue_translation", fake_enqueue)

    req = TranslateRequest(**req_kwargs)
    res = pipeline_mod._translate_episode_sync(project_name, "S01E01", req)

    assert res == {"job_id": "bg_item-1", "item_id": "item-1"}
    assert len(enqueued) == 1
    _proj, _ep, _prio, opts, lang_param = enqueued[0]
    assert lang_param == expected_lang
    assert opts["target_language_name"] == expected_name


@pytest.mark.parametrize(
    "req_kwargs,expected_lang,expected_name",
    [
        ({"lang": "es"}, "es", "Spanish"),
        ({"lang": "pt-BR"}, "pt-BR", "Portuguese (Brazil)"),
        ({"lang": "es-419"}, "es-419", "Spanish (Latin America)"),
        ({"lang": "tlh"}, "tlh", "tlh"),
        ({"lang": "es", "target_language_name": "Castilian Spanish"}, "es", "Castilian Spanish"),
        ({}, "", "Greek"),
        ({"lang": "el"}, "", "Greek"),
    ],
)
def test_episodes_retranslate_episode_sync_resolves_target_language(
    isolated_projects, monkeypatch, req_kwargs, expected_lang, expected_name
):
    from routers import episodes as episodes_mod

    project_name = "RetranslateLangShow"
    storage.create_project(
        project_name,
        {"show_name": project_name, "target_language": "Greek"},
    )
    monkeypatch.setattr(episodes_mod, "validate_api_key", lambda: None)

    enqueued = []

    def fake_enqueue(proj, ep, prio, opts=None, lang=""):
        enqueued.append((proj, ep, prio, opts, lang))
        return "retrans-1"

    monkeypatch.setattr("services.queue_service.enqueue_translation", fake_enqueue)

    req = TranslateRequest(**req_kwargs)
    res = episodes_mod._retranslate_episode_sync(project_name, "S01E01", req)

    assert res["item_id"] == "retrans-1"
    assert len(enqueued) == 1
    _proj, _ep, _prio, opts, lang_param = enqueued[0]
    assert lang_param == expected_lang
    assert opts["target_language_name"] == expected_name
    assert opts["comparison_mode"] is True


@pytest.mark.parametrize(
    "item,expected_code,expected_name,expected_primary",
    [
        ({"lang": "es", "options": ""}, "es", "Spanish", False),
        ({"lang": "pt-BR", "options": "{}"}, "pt-BR", "Portuguese (Brazil)", False),
        ({"lang": "es-419"}, "es-419", "Spanish (Latin America)", False),
        ({"lang": "tlh", "options": "{}"}, "tlh", "tlh", False),
        (
            {"lang": "es", "options": json.dumps({"target_language_name": "Castilian"})},
            "es",
            "Castilian",
            False,
        ),
        ({"lang": "", "options": "{}"}, "el", "Greek", True),
        ({"lang": "el", "options": "{}"}, "el", "Greek", True),
    ],
)
def test_batch_translator_resolve_item_routing(
    item, expected_code, expected_name, expected_primary
):
    proj_meta = {"show_name": "GreekShow", "target_language": "Greek"}
    cfg = {"default_translation_model": "gemini-2.5-flash"}
    _opts, target_code, target_name, is_primary, _model = _resolve_item_routing(
        item, proj_meta, cfg
    )
    assert (target_code, target_name, is_primary) == (
        expected_code,
        expected_name,
        expected_primary,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "item_lang,options_dict,expected_target_name,expected_lang_suffix",
    [
        ("es", {}, "Spanish", "es"),
        ("pt-BR", {}, "Portuguese (Brazil)", "pt-BR"),
        ("es-419", {}, "Spanish (Latin America)", "es-419"),
        ("tlh", {}, "tlh", "tlh"),
        ("es", {"target_language_name": "Castilian"}, "Castilian", "es"),
        ("", {}, "Greek", ""),
        ("el", {}, "Greek", ""),
    ],
)
async def test_live_worker_resolves_target_language_when_options_omit_name(
    isolated_projects,
    monkeypatch,
    item_lang,
    options_dict,
    expected_target_name,
    expected_lang_suffix,
):
    from services.worker import translation_item_worker as worker_mod

    project_name = "LiveWorkerLangShow"
    episode_name = "S01E01"
    storage.create_project(
        project_name,
        {
            "show_name": project_name,
            "target_language": "Greek",
            "glossary": {"terms": []},
            "context_guide": "",
        },
    )
    storage.save_episode(
        project_name,
        episode_name,
        [{"index": 1, "timecode": "00:00:01,000 --> 00:00:03,000", "original": "Hello"}],
    )
    storage.save_episode_metadata(
        project_name,
        episode_name,
        {"has_source_sub": True, "line_count": 1, "translated": False},
    )

    captured_pipeline = {}
    captured_atomic = {}

    def fake_create_pipeline(**kwargs):
        captured_pipeline.update(kwargs)
        return SimpleNamespace()

    async def fake_translate_atomic(**kwargs):
        captured_atomic.update(kwargs)
        return False  # Stop before export/glossary harvest

    monkeypatch.setattr(worker_mod, "create_translation_pipeline", fake_create_pipeline)
    monkeypatch.setattr(worker_mod, "translate_episode_atomic", fake_translate_atomic)
    monkeypatch.setattr(
        "services.translation.export_formatter.auto_export_translated_subtitle",
        lambda *a, **kw: None,
    )

    class DummyQueue:
        def __init__(self):
            self.statuses = []

        def is_cancelled(self, item_id):
            return False

        def update_status(self, item_id, **kwargs):
            self.statuses.append((item_id, kwargs))

        def get_item(self, item_id):
            return {"id": item_id, "status": "running"}

    item = {
        "id": f"worker-item-{item_lang or 'primary'}",
        "project_name": project_name,
        "episode_name": episode_name,
        "lang": item_lang,
        "options": json.dumps({"model": "gemini-2.5-flash", "force": True, **options_dict}),
    }

    await worker_mod.process_translation_item(queue=DummyQueue(), item=item, global_config={"temperature": 0.2})

    assert captured_pipeline["target_language"] == expected_target_name
    assert captured_atomic["target_lang"] == expected_target_name
    assert captured_atomic["lang_suffix"] == expected_lang_suffix
