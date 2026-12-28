"""Multi-language support for the Zoro brain UI pages.

A tiny catalog (English, German, French, Spanish) keyed by ``data-i18n``
attributes used in ``static/setup.html`` and ``static/journal.html``. The
server injects the catalog into the pages as JSON; a small inline script picks
the language from ``?lang=`` > saved preference > browser language and swaps
the visible strings. Python code uses :func:`t` for the same strings.
"""

from __future__ import annotations

import json
from typing import Any

SUPPORTED_LANGUAGES: tuple[str, ...] = ("en", "de", "fr", "es")
DEFAULT_LANGUAGE = "en"

# Shared UI strings. Every language must define every key (enforced by tests).
CATALOG: dict[str, dict[str, str]] = {
    "en": {
        "setup.title": "Zoro Setup",
        "journal.title": "Activity journal",
        "nav.journal": "Activity journal",
        "lang.label": "Language",
        "setup.conn.title": "Model connection",
        "setup.conn.hint": (
            "Bring your own key. Keys are encrypted with Windows DPAPI for your "
            "user account and are never shown again after saving."
        ),
        "setup.conn.add": "Add a connection",
        "setup.conn.type": "Type",
        "setup.conn.name": "Display name",
        "setup.conn.save": "Save connection",
        "setup.safety.title": "Safety & privacy",
        "setup.safety.blocklist": "App blocklist",
        "setup.safety.blocklist.hint": (
            "Zoro never sends input while one of these apps is in the foreground "
            "or when a planned action mentions them. No approval can override the "
            "blocklist."
        ),
        "setup.safety.dnd": "Do Not Disturb",
        "setup.safety.tasks": "Task safety",
        "setup.safety.watch": "Watch mode",
        "setup.routines.title": "Scheduled routines",
        "journal.filter": "Filter",
        "journal.refresh": "Refresh",
        "journal.status.running": "Running",
        "journal.status.completed": "Completed",
        "journal.status.failed": "Failed",
    },
    "de": {
        "setup.title": "Zoro Einrichtung",
        "journal.title": "Aktivitätsjournal",
        "nav.journal": "Aktivitätsjournal",
        "lang.label": "Sprache",
        "setup.conn.title": "Modellverbindung",
        "setup.conn.hint": (
            "Bring deinen eigenen Schlüssel mit. Schlüssel werden mit Windows "
            "DPAPI für dein Benutzerkonto verschlüsselt und nach dem Speichern "
            "nie wieder angezeigt."
        ),
        "setup.conn.add": "Verbindung hinzufügen",
        "setup.conn.type": "Typ",
        "setup.conn.name": "Anzeigename",
        "setup.conn.save": "Verbindung speichern",
        "setup.safety.title": "Sicherheit & Datenschutz",
        "setup.safety.blocklist": "App-Blocklist",
        "setup.safety.blocklist.hint": (
            "Zoro sendet keine Eingaben, während eine dieser Apps im Vordergrund "
            "ist oder eine geplante Aktion sie erwähnt. Keine Freigabe kann die "
            "Blocklist außer Kraft setzen."
        ),
        "setup.safety.dnd": "Nicht stören",
        "setup.safety.tasks": "Aufgabensicherheit",
        "setup.safety.watch": "Watch-Modus",
        "setup.routines.title": "Geplante Routinen",
        "journal.filter": "Filtern",
        "journal.refresh": "Aktualisieren",
        "journal.status.running": "Läuft",
        "journal.status.completed": "Abgeschlossen",
        "journal.status.failed": "Fehlgeschlagen",
    },
    "fr": {
        "setup.title": "Configuration de Zoro",
        "journal.title": "Journal d'activité",
        "nav.journal": "Journal d'activité",
        "lang.label": "Langue",
        "setup.conn.title": "Connexion au modèle",
        "setup.conn.hint": (
            "Apportez votre propre clé. Les clés sont chiffrées avec DPAPI "
            "Windows pour votre compte utilisateur et ne sont plus jamais "
            "affichées après l'enregistrement."
        ),
        "setup.conn.add": "Ajouter une connexion",
        "setup.conn.type": "Type",
        "setup.conn.name": "Nom affiché",
        "setup.conn.save": "Enregistrer la connexion",
        "setup.safety.title": "Sécurité et confidentialité",
        "setup.safety.blocklist": "Liste d'applications bloquées",
        "setup.safety.blocklist.hint": (
            "Zoro n'envoie jamais d'entrée tant que l'une de ces applications "
            "est au premier plan ou qu'une action prévue la mentionne. Aucune "
            "approbation ne peut remplacer la liste bloquée."
        ),
        "setup.safety.dnd": "Ne pas déranger",
        "setup.safety.tasks": "Sécurité des tâches",
        "setup.safety.watch": "Mode observation",
        "setup.routines.title": "Routines programmées",
        "journal.filter": "Filtrer",
        "journal.refresh": "Actualiser",
        "journal.status.running": "En cours",
        "journal.status.completed": "Terminé",
        "journal.status.failed": "Échec",
    },
    "es": {
        "setup.title": "Configuración de Zoro",
        "journal.title": "Diario de actividad",
        "nav.journal": "Diario de actividad",
        "lang.label": "Idioma",
        "setup.conn.title": "Conexión del modelo",
        "setup.conn.hint": (
            "Trae tu propia clave. Las claves se cifran con DPAPI de Windows "
            "para tu cuenta de usuario y nunca vuelven a mostrarse después de "
            "guardar."
        ),
        "setup.conn.add": "Añadir una conexión",
        "setup.conn.type": "Tipo",
        "setup.conn.name": "Nombre visible",
        "setup.conn.save": "Guardar conexión",
        "setup.safety.title": "Seguridad y privacidad",
        "setup.safety.blocklist": "Lista de apps bloqueadas",
        "setup.safety.blocklist.hint": (
            "Zoro nunca envía entrada mientras una de estas apps está en primer "
            "plano o cuando una acción planificada las menciona. Ninguna "
            "aprobación puede anular la lista bloqueada."
        ),
        "setup.safety.dnd": "No molestar",
        "setup.safety.tasks": "Seguridad de tareas",
        "setup.safety.watch": "Modo vigilancia",
        "setup.routines.title": "Rutinas programadas",
        "journal.filter": "Filtrar",
        "journal.refresh": "Actualizar",
        "journal.status.running": "En ejecución",
        "journal.status.completed": "Completado",
        "journal.status.failed": "Fallido",
    },
}


def resolve_language(
    query_lang: str | None = None, accept_language: str | None = None
) -> str:
    """Pick a language: explicit ``?lang=`` first, then the browser header.

    Falls back to :data:`DEFAULT_LANGUAGE`. Unknown or empty values are ignored.
    """
    for candidate in (query_lang, accept_language):
        if not candidate:
            continue
        code = candidate.strip().lower().replace("_", "-")
        base = code.split("-")[0]
        if base in SUPPORTED_LANGUAGES:
            return base
    return DEFAULT_LANGUAGE


def t(key: str, lang: str | None = None) -> str:
    """Translate ``key``; unknown keys fall back to English, then the key."""
    code = lang if lang in CATALOG else DEFAULT_LANGUAGE
    table = CATALOG[code]
    if key in table:
        return table[key]
    if key in CATALOG[DEFAULT_LANGUAGE]:
        return CATALOG[DEFAULT_LANGUAGE][key]
    return key


def catalog_json() -> str:
    """JSON of the whole catalog, safe to embed inside a ``<script>`` tag."""
    payload: dict[str, Any] = CATALOG
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    # Escape "</" so a value can never close the script tag early.
    return text.replace("</", "<\\/")
