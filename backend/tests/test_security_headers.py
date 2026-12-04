"""Security headers on every answer, the page's Content-Security-Policy, and HEAD for uptime monitors."""
import re

from fastapi.testclient import TestClient

from main import app
from utils.spa import content_security_policy, inject_base


def test_every_answer_carries_the_security_headers():
    resp = TestClient(app).get("/api/health")
    assert resp.status_code == 200
    assert resp.headers["X-Content-Type-Options"] == "nosniff"
    assert resp.headers["X-Frame-Options"] == "DENY"
    assert resp.headers["Referrer-Policy"] == "same-origin"


def test_head_is_answered_like_get_without_a_body():
    resp = TestClient(app).head("/api/health")
    assert resp.status_code == 200 and resp.content == b""


def test_the_page_policy_allows_exactly_its_own_inline_scripts():
    page = inject_base("<html><head><script>var a=1;</script></head><body></body></html>", "/omnisub")
    csp = content_security_policy(page)
    assert len(re.findall(r"'sha256-[A-Za-z0-9+/=]+'", csp)) == 2   # the theme script and the URL base
    assert "'unsafe-inline'" not in csp.split("script-src", 1)[1].split(";", 1)[0]
    assert "frame-ancestors 'none'" in csp and "object-src 'none'" in csp
