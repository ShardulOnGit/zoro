"""The local setup page (/ui/setup): connections, safety policies and keyboard-accessible controls."""

from __future__ import annotations

import re

from zoro_brain.config import Settings


def test_setup_page_served_with_security_headers(client):
    for path in ("/ui/setup", "/ui/setup/"):
        response = client.get(path)
        assert response.status_code == 200, response.text
        assert response.headers["content-type"].startswith("text/html")
        assert response.headers["Cache-Control"] == "no-store"
        assert response.headers["Referrer-Policy"] == "no-referrer"
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        csp = response.headers["Content-Security-Policy"]
        assert "default-src 'none'" in csp
        assert "frame-ancestors 'none'" in csp
        assert "connect-src 'self'" in csp
        html = response.text
        assert "Zoro Setup" in html
        # Uses the real brain endpoints, never external resources.
        for endpoint in (
            "/v1/health",
            "/v1/connections",
            "/v1/policies",
            "/v1/routines",
            "/activate",
            "/probe",
        ):
            assert endpoint in html
        # No external resources: only inline CSS/JS and same-origin API calls.
        assert "src=" not in html and "<link" not in html
        assert 'href="http' not in html and 'fetch("http' not in html

    assert client.head("/ui/setup").status_code == 200
    assert client.get("/ui/journal").status_code == 200


def test_setup_page_requires_token_query_when_auth_enabled(make_client):
    settings = Settings(
        auth_token="secret-token-value", companion_url=None, openai_api_key=None
    )
    client, _ = make_client(app_settings=settings)
    assert client.get("/ui/setup").status_code == 401
    assert client.get("/ui/setup?token=wrong").status_code == 401
    ok = client.get("/ui/setup?token=secret-token-value")
    assert ok.status_code == 200 and "Zoro Setup" in ok.text
    assert client.head("/ui/setup?token=secret-token-value").status_code == 200
    # Query tokens never authorize API calls.
    assert client.get("/v1/connections?token=secret-token-value").status_code == 401
    assert (
        client.patch("/v1/policies?token=secret-token-value", json={}).status_code
        == 401
    )


def test_setup_page_accessibility_marks(client):
    html = client.get("/ui/setup").text
    # Every form control has a label/aria-label and the live regions announce changes.
    assert 'role="status"' in html and 'aria-live="polite"' in html
    assert 'role="alert"' in html
    assert ":focus-visible" in html
    assert "prefers-reduced-motion" in html
    assert "prefers-color-scheme" in html
    assert 'aria-label="Pages"' in html
    # The page strips the token from the URL and keeps it in sessionStorage only.
    assert "sessionStorage" in html and "replaceState" in html
    # No inline event handler attributes (CSP-friendly).
    assert not re.search(r"\son[a-z]+\s*=", html, re.IGNORECASE)


def test_journal_page_accessibility_marks(client):
    html = client.get("/ui/journal").text
    assert 'aria-live="polite"' in html
    assert ":focus-visible" in html
    assert "prefers-reduced-motion" in html
    assert "sessionStorage" in html and "replaceState" in html
    assert not re.search(r"\son[a-z]+\s*=", html, re.IGNORECASE)
