"""i18n tests: catalog completeness, translation/fallback behaviour, language
resolution, and the HTML pages' integration with the injected catalog."""

from __future__ import annotations

import json
import re
from pathlib import Path

from zoro_brain import i18n

STATIC = Path(__file__).resolve().parent.parent / "zoro_brain" / "static"


# ---- catalog -----------------------------------------------------------------


def test_every_language_defines_every_key() -> None:
    reference = set(i18n.CATALOG[i18n.DEFAULT_LANGUAGE])
    assert reference, "the English catalog must not be empty"
    for lang in i18n.SUPPORTED_LANGUAGES:
        assert set(i18n.CATALOG[lang]) == reference, f"{lang} is missing keys"


def test_t_translates_and_falls_back() -> None:
    assert i18n.t("setup.conn.save", "de") == "Verbindung speichern"
    assert i18n.t("setup.conn.save", "fr") == "Enregistrer la connexion"
    assert i18n.t("setup.conn.save", "es") == "Guardar conexión"
    # Unknown language falls back to English.
    assert i18n.t("setup.conn.save", "zz") == "Save connection"
    # Unknown key returns the key itself.
    assert i18n.t("no.such.key", "de") == "no.such.key"


def test_resolve_language_prefers_query_then_header() -> None:
    assert i18n.resolve_language("de", "fr-FR") == "de"
    assert i18n.resolve_language(None, "fr-FR") == "fr"
    assert i18n.resolve_language("es-ES", None) == "es"
    assert i18n.resolve_language("xx", "yy") == i18n.DEFAULT_LANGUAGE
    assert i18n.resolve_language(None, None) == "en"
    assert i18n.resolve_language("  DE ", None) == "de"


def test_catalog_json_is_embed_safe() -> None:
    text = i18n.catalog_json()
    parsed = json.loads(text)
    assert set(parsed) == set(i18n.SUPPORTED_LANGUAGES)
    assert "</" not in text


# ---- HTML integration ----------------------------------------------------------


def _data_i18n_keys(html: str) -> set[str]:
    return set(re.findall(r'data-i18n="([^"]+)"', html))


def test_setup_page_has_i18n_hooks() -> None:
    html = (STATIC / "setup.html").read_text(encoding="utf-8")
    assert "/*ZORO_I18N*/" in html
    assert 'id="lang-select"' in html
    keys = _data_i18n_keys(html)
    assert keys, "setup page must carry data-i18n attributes"
    for key in keys:
        assert key in i18n.CATALOG[i18n.DEFAULT_LANGUAGE], f"unknown key {key}"


def test_journal_page_has_i18n_hooks() -> None:
    html = (STATIC / "journal.html").read_text(encoding="utf-8")
    assert "/*ZORO_I18N*/" in html
    assert 'id="lang-select"' in html
    keys = _data_i18n_keys(html)
    assert keys, "journal page must carry data-i18n attributes"
    for key in keys:
        assert key in i18n.CATALOG[i18n.DEFAULT_LANGUAGE], f"unknown key {key}"


def test_pages_serve_with_injected_catalog(make_client) -> None:
    client, _ = make_client()
    for path in ("/ui/setup", "/ui", "/ui/journal"):
        response = client.get(path)
        assert response.status_code == 200, path
        body = response.text
        # The placeholder must be replaced by real JSON, and every language
        # of the catalog must be present.
        assert "/*ZORO_I18N*/" not in body
        for lang in i18n.SUPPORTED_LANGUAGES:
            assert f'"{lang}"' in body
        assert 'data-i18n="setup.title"' in body or 'data-i18n="journal.title"' in body
