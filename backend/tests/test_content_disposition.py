"""Regression tests for safe RFC 5987 Content-Disposition headers on download endpoints."""
from urllib.parse import quote, unquote

from fastapi.testclient import TestClient

from main import app
from routers.episodes import _content_disposition_attachment
from utils import storage

SAMPLE_SRT = "1\n00:00:01,000 --> 00:00:02,000\nHello world.\n"


def _setup_episode(project_name: str, episode_name: str, original_filename: str, target_lang: str = "Greek"):
    storage.create_project(project_name, {"target_language": target_lang})
    storage.save_episode(
        project_name,
        episode_name,
        [{"id": 1, "start": "00:00:01,000", "end": "00:00:02,000", "original": "Hello", "translated": "Γεια"}],
    )
    storage.save_episode_metadata(
        project_name,
        episode_name,
        {"original_filename": original_filename, "has_source_sub": True},
    )


def test_helper_normal_ascii_filename():
    cd = _content_disposition_attachment("Show.S01E01.el.srt")
    assert cd == 'attachment; filename="Show.S01E01.el.srt"; filename*=UTF-8\'\'Show.S01E01.el.srt'


def test_helper_strips_quotes_semicolons_backslashes_and_controls():
    cd = _content_disposition_attachment('dir\\sample"part;extra=val\r\nX-Evil: 1.srt')
    assert "\r" not in cd
    assert "\n" not in cd
    assert "\\" not in cd
    assert 'filename="sample"part;extra=val' not in cd
    assert 'filename="sample_part_extra=valX-Evil: 1.srt"' in cd
    assert "filename*=UTF-8''" in cd
    # Must be pure ASCII / latin-1 safe
    cd.encode("ascii")


def test_helper_unicode_and_empty_fallbacks():
    cd_unicode = _content_disposition_attachment("日本語.el.srt")
    assert 'filename="subtitle.srt"' in cd_unicode
    assert f"filename*=UTF-8''{quote('日本語.el.srt', safe='')}" in cd_unicode
    cd_unicode.encode("ascii")

    cd_only_stripped = _content_disposition_attachment('"""\r\n')
    assert 'filename="subtitle.srt"' in cd_only_stripped
    assert "filename*=UTF-8''" in cd_only_stripped

    cd_empty_zip = _content_disposition_attachment("///", fallback="export.zip")
    assert cd_empty_zip == 'attachment; filename="export.zip"; filename*=UTF-8\'\'export.zip'


def test_single_download_escapes_quote_and_semicolon_from_multipart_upload():
    """Key verification check: multipart upload with literal quote and semicolon."""
    project = "cd-test-proj"
    storage.create_project(project, {"target_language": "Greek"})
    client = TestClient(app)

    # Craft raw multipart payload with literal escaped quote and semicolon in filename
    boundary = "----OmniSubTestBoundary"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="sample\\"part;extra=val.srt"\r\n'
        f"Content-Type: application/x-subrip\r\n"
        f"\r\n"
        f"{SAMPLE_SRT}\r\n"
        f"--{boundary}--\r\n"
    ).encode("utf-8")

    upload = client.post(
        f"/projects/{project}/episodes/ep01/upload",
        content=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    assert upload.status_code == 200, upload.text

    r = client.get(f"/projects/{project}/episodes/ep01/download")
    assert r.status_code == 200, r.text
    cd = r.headers.get("content-disposition", "")
    assert 'filename="sample"part;extra=val' not in cd
    assert "filename*=UTF-8''" in cd
    # Ensure no unescaped quote or injected extra=val parameter exists in the header
    parts = [p.strip() for p in cd.split(";")]
    assert len(parts) == 3
    assert parts[0] == "attachment"
    assert parts[1].startswith('filename="') and parts[1].endswith('"')
    assert parts[2].startswith("filename*=UTF-8''")


def test_single_download_handles_backslash_and_non_latin1_unicode():
    client = TestClient(app)

    _setup_episode("cd-backslash-proj", "ep01", 'folder\\bad"name;x=1.en.srt')
    r1 = client.get("/projects/cd-backslash-proj/episodes/ep01/download")
    assert r1.status_code == 200, r1.text
    cd1 = r1.headers.get("content-disposition", "")
    assert "\\" not in cd1
    assert 'filename="bad_name_x=1.el.srt"' in cd1
    expected_encoded = quote('bad"name;x=1.el.srt', safe="")
    assert f"filename*=UTF-8''{expected_encoded}" in cd1

    _setup_episode("cd-unicode-proj", "ep01", "Επεισόδιο_日本語.en.srt")
    r2 = client.get("/projects/cd-unicode-proj/episodes/ep01/download")
    assert r2.status_code == 200, r2.text
    cd2 = r2.headers.get("content-disposition", "")
    assert 'filename="subtitle.srt"' in cd2
    encoded_part = cd2.split("filename*=UTF-8''", 1)[1]
    assert unquote(encoded_part) == "Επεισόδιο_日本語.el.srt"


def test_batch_download_escapes_special_chars_and_unicode_project_names():
    client = TestClient(app)

    # Project name with semicolon (allowed by storage safe_name, breaks unescaped header params)
    special_proj = "proj;extra=val"
    _setup_episode(special_proj, "ep01", "ep01.en.srt")
    r1 = client.post(
        f"/projects/{quote(special_proj, safe='')}/batch-download",
        json={"episodes": ["ep01"]},
    )
    assert r1.status_code == 200, r1.text
    cd1 = r1.headers.get("content-disposition", "")
    assert 'filename="proj;extra=val' not in cd1
    assert 'filename="proj_extra=val_export.zip"' in cd1
    assert f"filename*=UTF-8''{quote(f'{special_proj}_export.zip', safe='')}" in cd1
    parts1 = [p.strip() for p in cd1.split(";")]
    assert len(parts1) == 3

    # Non-Latin-1 Unicode project name
    unicode_proj = "Ελληνική_Σειρά"
    _setup_episode(unicode_proj, "ep01", "ep01.en.srt")
    r2 = client.post(
        f"/projects/{quote(unicode_proj, safe='')}/batch-download",
        json={"episodes": ["ep01"]},
    )
    assert r2.status_code == 200, r2.text
    cd2 = r2.headers.get("content-disposition", "")
    assert "filename*=UTF-8''" in cd2
    encoded_part = cd2.split("filename*=UTF-8''", 1)[1]
    assert unquote(encoded_part) == f"{unicode_proj}_export.zip"
    cd2.encode("ascii")
