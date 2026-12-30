"""Multi-language support for the Zoro brain UI pages.

A tiny catalog (English, German, French, Spanish) keyed by ``data-i18n``
attributes (and ``t()`` calls for dynamic content) used in ``static/setup.html``
and ``static/journal.html``. The server injects the catalog into the pages as
JSON; a small inline script picks the language from ``?lang=`` > saved
preference > browser language and swaps the visible strings. Python code uses
:func:`t` for the same strings.

Placeholders use ``{name}`` syntax and are filled by the tiny ``window.zoroT``
helper in the pages.
"""

from __future__ import annotations

import json
from typing import Any

SUPPORTED_LANGUAGES: tuple[str, ...] = ("en", "de", "fr", "es")
DEFAULT_LANGUAGE = "en"

# Shared UI strings. Every language must define every key (enforced by tests).
CATALOG: dict[str, dict[str, str]] = {
    "en": {
        # ---- shared ------------------------------------------------------------
        "nav.journal": "Activity journal",
        "nav.setup": "Setup",
        "lang.label": "Language",
        "common.on": "On",
        "common.off": "Off",
        "common.cancel": "Cancel",
        "common.retry": "Try again",
        # ---- journal -----------------------------------------------------------
        "journal.title": "Activity journal",
        "journal.eyebrow": "Zoro",
        "journal.subtitle": (
            "Every task Zoro ran, what it changed, and the proof it left behind."
        ),
        "journal.filter": "Filter",
        "journal.search": "Search tasks",
        "journal.search.placeholder": "Search goals and summaries\u2026",
        "journal.status.label": "Filter by status",
        "journal.status.all": "All statuses",
        "journal.status.running": "Running",
        "journal.status.queued": "Queued",
        "journal.status.verifying": "Verifying",
        "journal.status.awaiting_approval": "Awaiting approval",
        "journal.status.completed": "Completed",
        "journal.status.unverified": "Unverified",
        "journal.status.failed": "Failed",
        "journal.status.cancelled": "Cancelled",
        "journal.refresh": "Refresh",
        "journal.refreshing": "Refreshing\u2026",
        "journal.stats.total": "Tasks recorded",
        "journal.stats.completed": "Completed with proof",
        "journal.stats.attention": "Needs attention",
        "journal.stats.active": "In progress",
        "journal.tasks.label": "Tasks",
        "journal.count": "Showing {shown} of {total} tasks",
        "journal.loading": "Loading your tasks\u2026",
        "journal.empty.title": "No tasks yet",
        "journal.empty.body": (
            "Ask Zoro to do something \u2014 finished tasks show up here with "
            "their verification proof."
        ),
        "journal.nomatch.title": "No matching tasks",
        "journal.nomatch.body": "Try a different search or status filter.",
        "journal.error.title": "Could not load the journal",
        "journal.error.unreachable": (
            "Could not reach the Zoro brain. Make sure Zoro is running."
        ),
        "journal.proof.label": "Verification proof",
        "journal.proof.none": "No proof was recorded for this task.",
        "journal.steps": "{count} step(s) executed",
        "journal.backup": "Backup {id}",
        "journal.undone": "Undone {time}",
        "journal.undo": "Undo this task",
        "journal.undo.aria": "Undo changes made by: {goal}",
        "journal.undo.busy": "Undoing\u2026",
        "journal.undo.failed": "Undo failed: {message}",
        "journal.chip.label": "Safety status",
        "journal.chip.dnd": "Do Not Disturb",
        "journal.chip.watch": "Watch mode",
        "journal.chip.blocked": "Blocked apps",
        "journal.chip.takeover": "Takeover guard",
        "journal.chip.backups": "Undo backups",
        "journal.chip.routines": "Scheduled routines",
        "journal.chip.unavailable": "Policies unavailable",
        "journal.footer": (
            "Zoro runs on your PC. This page talks only to your local brain."
        ),
        "journal.setupCta": "Open setup",
        # ---- setup: page + health ------------------------------------------------
        "setup.title": "Zoro Setup",
        "setup.eyebrow": "Zoro",
        "setup.subtitle": (
            "Connect a model provider, set the limits Zoro must respect, and "
            "schedule recurring work."
        ),
        "setup.health.checking": "Checking brain\u2026",
        "setup.health.online": "Brain online",
        "setup.health.offline": "Brain offline",
        "setup.health.detail": "v{version} \u00b7 {model} \u00b7 {connection}",
        "setup.health.connection.active": "{name} ({kind})",
        "setup.health.connection.env": "Environment credentials ({kind})",
        "setup.health.connection.none": "No active connection",
        "setup.health.connection.demo": "Demo brain (scripted tasks only)",
        "setup.health.plannerReady": "Tasks ready",
        "setup.health.plannerMissing": "Add a provider to run tasks",
        "setup.welcome": (
            "Welcome! Add a model connection below \u2014 or choose Demo brain to "
            "try scripted tasks without a key."
        ),
        "setup.footer": (
            "Keys stay encrypted on this PC and are sent only to the provider you choose."
        ),
        "setup.error.unreachable": (
            "Could not reach the Zoro brain. Make sure Zoro is running."
        ),
        # ---- setup: connections --------------------------------------------------
        "setup.conn.title": "Model connection",
        "setup.conn.hint": (
            "Bring your own key. Keys are encrypted with Windows DPAPI for your "
            "user account and are never shown again after saving."
        ),
        "setup.conn.saved.title": "Saved connections",
        "setup.conn.none": (
            "No connections yet. Pick a provider below to add your first one."
        ),
        "setup.conn.add": "Add a connection",
        "setup.conn.type": "Type",
        "setup.conn.name": "Display name",
        "setup.conn.name.placeholder": "e.g. Work OpenAI",
        "setup.conn.preset.title": "Provider",
        "setup.conn.base": "Base URL",
        "setup.conn.key": "API key",
        "setup.conn.key.optional": "API key (optional for local servers)",
        "setup.conn.key.placeholder": "Paste your key",
        "setup.conn.key.placeholder.local": "Leave empty for local Ollama",
        "setup.conn.key.hint": (
            "Encrypted with Windows DPAPI for your account and never shown again "
            "after saving."
        ),
        "setup.conn.key.hint.local": (
            "Optional here. Leave empty for Ollama; saved keys stay encrypted with "
            "Windows DPAPI."
        ),
        "setup.conn.models.title": "Models",
        "setup.conn.planner": "Planner model",
        "setup.conn.criteria": "Criteria model (optional)",
        "setup.conn.criteria.placeholder": "Same as planner",
        "setup.conn.stt": "Speech-to-text model (optional)",
        "setup.conn.save": "Save connection",
        "setup.conn.saving": "Saving\u2026",
        "setup.conn.saved": (
            "Saved \u201c{name}\u201d. Select \u201cUse this connection\u201d to activate it."
        ),
        "setup.conn.active": "Active",
        "setup.conn.inactive": "Inactive",
        "setup.conn.use": "Use this connection",
        "setup.conn.use.aria": "Use connection {name}",
        "setup.conn.activated": "Active connection: {name}",
        "setup.conn.test": "Test",
        "setup.conn.testing": "Testing\u2026",
        "setup.conn.test.ok": "Connection works: {message}",
        "setup.conn.test.fail": "Connection test failed: {message}",
        "setup.conn.test.latency": " ({ms} ms)",
        "setup.conn.delete": "Delete",
        "setup.conn.delete.confirm": (
            "Delete connection \u201c{name}\u201d and its saved key?"
        ),
        "setup.conn.deleted": "Deleted connection {name}",
        "setup.conn.keySaved": "key {hint}",
        "setup.conn.model.planner": "planner: {model}",
        "setup.conn.model.criteria": "criteria: {model}",
        "setup.conn.model.stt": "stt: {model}",
        "setup.preset.openai": "OpenAI",
        "setup.preset.gemini": "Google Gemini",
        "setup.preset.anthropic": "Anthropic Claude",
        "setup.preset.openrouter": "OpenRouter",
        "setup.preset.ollama": "Ollama (local)",
        "setup.preset.custom": "Custom endpoint",
        "setup.preset.demo": "Demo brain",
        "setup.preset.openai.hint": (
            "Official OpenAI API. Uses the Responses API with the computer tool; "
            "requires an API key."
        ),
        "setup.preset.gemini.hint": (
            "Gemini's OpenAI-compatible layer (chat completions). Requires a "
            "Google AI Studio key."
        ),
        "setup.preset.anthropic.hint": (
            "Anthropic Messages API. Requires an Anthropic API key."
        ),
        "setup.preset.openrouter.hint": (
            "One key for many models through OpenRouter's chat completions API."
        ),
        "setup.preset.ollama.hint": (
            "A local Ollama server on this PC. No API key is needed \u2014 the "
            "model must already be pulled."
        ),
        "setup.preset.custom.hint": (
            "Any endpoint that speaks the OpenAI Responses API with the computer "
            "tool. Plain http:// is only allowed for localhost."
        ),
        "setup.preset.demo.hint": (
            "Built-in simulated desktop with scripted tasks \u2014 no key, no "
            "network. Real Ask Zoro goals need a model provider."
        ),
        "setup.err.nameRequired": "Give this connection a display name.",
        "setup.err.baseRequired": "Enter the base URL for this provider.",
        "setup.err.keyRequired": "An API key is required for this provider.",
        "setup.err.plannerRequired": "Enter a planner model name.",
        # ---- setup: safety -------------------------------------------------------
        "setup.safety.title": "Safety & privacy",
        "setup.safety.subtitle": (
            "Zoro stops at the limits you set here. No approval can override the "
            "blocklist."
        ),
        "setup.safety.blocklist": "App blocklist",
        "setup.safety.blocklist.hint": (
            "Zoro never sends input while one of these apps is in the foreground "
            "or when a planned action mentions them. No approval can override the "
            "blocklist."
        ),
        "setup.safety.blocklist.placeholder": "e.g. banking.exe",
        "setup.safety.blocklist.add": "Add app",
        "setup.safety.blocklist.empty": "No apps are blocked.",
        "setup.safety.blocklist.remove": "Remove {name} from the blocklist",
        "setup.safety.blocklist.added": "Blocked {name}",
        "setup.safety.blocklist.removed": "Removed {name} from the blocklist",
        "setup.safety.blocklist.duplicate": "{name} is already blocked.",
        "setup.safety.dnd": "Do Not Disturb",
        "setup.safety.dnd.enabled": "Quiet hours enabled",
        "setup.safety.dnd.from": "From",
        "setup.safety.dnd.to": "To",
        "setup.safety.dnd.save": "Save quiet hours",
        "setup.safety.dnd.active": "Quiet hours are active right now.",
        "setup.safety.dnd.saved": "Quiet hours saved.",
        "setup.safety.tasks": "Task safety",
        "setup.safety.watch": "Watch mode",
        "setup.safety.watch.desc": (
            "Preview every step in plain English and approve it before Zoro acts, "
            "even for safe actions."
        ),
        "setup.safety.takeover": "Take control back on input",
        "setup.safety.takeover.desc": (
            "If you move the mouse or type while Zoro is working, it stops immediately."
        ),
        "setup.safety.backups": "Undo backups",
        "setup.safety.backups.desc": (
            "Snapshot the workspace before the first action so a finished task can "
            "be undone."
        ),
        "setup.safety.saved": "Setting saved.",
        # ---- setup: routines -----------------------------------------------------
        "setup.routines.title": "Scheduled routines",
        "setup.routines.subtitle": (
            "Run a goal on a schedule \u2014 once, every few minutes, daily, or on "
            "chosen weekdays."
        ),
        "setup.routines.empty": "No scheduled routines yet.",
        "setup.routines.new": "New routine",
        "setup.routines.name": "Name",
        "setup.routines.name.placeholder": "e.g. Morning tidy",
        "setup.routines.goal": "Goal",
        "setup.routines.goal.placeholder": "What should Zoro do each time?",
        "setup.routines.schedule": "Schedule",
        "setup.routines.kind.once": "Once",
        "setup.routines.kind.interval": "Every N minutes",
        "setup.routines.kind.daily": "Daily",
        "setup.routines.kind.weekly": "Weekly",
        "setup.routines.at": "Date & time",
        "setup.routines.minutes": "Interval (minutes)",
        "setup.routines.time": "Time (24h)",
        "setup.routines.days": "Days",
        "setup.routines.save": "Add routine",
        "setup.routines.saving": "Adding\u2026",
        "setup.routines.saved": "Routine \u201c{name}\u201d added.",
        "setup.routines.enabled": "Enabled",
        "setup.routines.disabled": "Disabled",
        "setup.routines.enable": "Enable",
        "setup.routines.disable": "Disable",
        "setup.routines.run": "Run now",
        "setup.routines.running": "Starting\u2026",
        "setup.routines.started": "Routine started task {id}",
        "setup.routines.startedNoTask": "Routine run requested.",
        "setup.routines.delete": "Delete",
        "setup.routines.delete.confirm": "Delete routine \u201c{name}\u201d?",
        "setup.routines.deleted": "Deleted routine {name}",
        "setup.routines.toggledOn": "Enabled {name}",
        "setup.routines.toggledOff": "Disabled {name}",
        "setup.routines.next": "Next run: {time}",
        "setup.routines.nextNone": "No future run",
        "setup.routines.last": "Last run: {time}",
        "setup.routines.lastError": "Last error: {error}",
        "setup.routines.desc.once": "Once at {at}",
        "setup.routines.desc.interval": "Every {minutes} min",
        "setup.routines.desc.daily": "Daily at {time}",
        "setup.routines.desc.weekly": "Weekly on {days} at {time}",
        "setup.routines.err.name": "Give the routine a name.",
        "setup.routines.err.goal": "Describe what Zoro should do.",
        "setup.routines.err.days": "Pick at least one weekday.",
        "setup.routines.err.minutes": "Enter a whole number of minutes between 1 and 10080.",
        "setup.routines.err.at": "Pick a date and time.",
        "weekday.mon": "Mon",
        "weekday.tue": "Tue",
        "weekday.wed": "Wed",
        "weekday.thu": "Thu",
        "weekday.fri": "Fri",
        "weekday.sat": "Sat",
        "weekday.sun": "Sun",
    },
    "de": {
        "nav.journal": "Aktivitätsjournal",
        "nav.setup": "Einrichtung",
        "lang.label": "Sprache",
        "common.on": "An",
        "common.off": "Aus",
        "common.cancel": "Abbrechen",
        "common.retry": "Erneut versuchen",
        "journal.title": "Aktivitätsjournal",
        "journal.eyebrow": "Zoro",
        "journal.subtitle": (
            "Jede Aufgabe, die Zoro ausgeführt hat, was sie geändert hat und "
            "welchen Nachweis sie hinterlassen hat."
        ),
        "journal.filter": "Filtern",
        "journal.search": "Aufgaben durchsuchen",
        "journal.search.placeholder": "Ziele und Zusammenfassungen durchsuchen\u2026",
        "journal.status.label": "Nach Status filtern",
        "journal.status.all": "Alle Status",
        "journal.status.running": "Läuft",
        "journal.status.queued": "In Warteschlange",
        "journal.status.verifying": "Wird geprüft",
        "journal.status.awaiting_approval": "Wartet auf Freigabe",
        "journal.status.completed": "Abgeschlossen",
        "journal.status.unverified": "Unbestätigt",
        "journal.status.failed": "Fehlgeschlagen",
        "journal.status.cancelled": "Abgebrochen",
        "journal.refresh": "Aktualisieren",
        "journal.refreshing": "Wird aktualisiert\u2026",
        "journal.stats.total": "Erfasste Aufgaben",
        "journal.stats.completed": "Mit Nachweis erledigt",
        "journal.stats.attention": "Benötigt Aufmerksamkeit",
        "journal.stats.active": "In Bearbeitung",
        "journal.tasks.label": "Aufgaben",
        "journal.count": "{shown} von {total} Aufgaben werden angezeigt",
        "journal.loading": "Aufgaben werden geladen\u2026",
        "journal.empty.title": "Noch keine Aufgaben",
        "journal.empty.body": (
            "Gib Zoro eine Aufgabe \u2014 erledigte Aufgaben erscheinen hier mit "
            "ihrem Prüfnachweis."
        ),
        "journal.nomatch.title": "Keine passenden Aufgaben",
        "journal.nomatch.body": "Versuche eine andere Suche oder einen anderen Statusfilter.",
        "journal.error.title": "Journal konnte nicht geladen werden",
        "journal.error.unreachable": (
            "Das Zoro-Brain ist nicht erreichbar. Stelle sicher, dass Zoro läuft."
        ),
        "journal.proof.label": "Prüfnachweis",
        "journal.proof.none": "Für diese Aufgabe wurde kein Nachweis aufgezeichnet.",
        "journal.steps": "{count} Schritt(e) ausgeführt",
        "journal.backup": "Sicherung {id}",
        "journal.undone": "Rückgängig gemacht {time}",
        "journal.undo": "Diese Aufgabe rückgängig machen",
        "journal.undo.aria": "Änderungen rückgängig machen von: {goal}",
        "journal.undo.busy": "Wird rückgängig gemacht\u2026",
        "journal.undo.failed": "Rückgängig machen fehlgeschlagen: {message}",
        "journal.chip.label": "Sicherheitsstatus",
        "journal.chip.dnd": "Nicht stören",
        "journal.chip.watch": "Watch-Modus",
        "journal.chip.blocked": "Blockierte Apps",
        "journal.chip.takeover": "Übernahme-Schutz",
        "journal.chip.backups": "Undo-Sicherungen",
        "journal.chip.routines": "Geplante Routinen",
        "journal.chip.unavailable": "Richtlinien nicht verfügbar",
        "journal.footer": (
            "Zoro läuft auf deinem PC. Diese Seite spricht nur mit deinem lokalen Brain."
        ),
        "journal.setupCta": "Einrichtung öffnen",
        "setup.title": "Zoro Einrichtung",
        "setup.eyebrow": "Zoro",
        "setup.subtitle": (
            "Verbinde einen Modellanbieter, lege die Grenzen für Zoro fest und "
            "plane wiederkehrende Aufgaben."
        ),
        "setup.health.checking": "Brain wird geprüft\u2026",
        "setup.health.online": "Brain online",
        "setup.health.offline": "Brain offline",
        "setup.health.detail": "v{version} \u00b7 {model} \u00b7 {connection}",
        "setup.health.connection.active": "{name} ({kind})",
        "setup.health.connection.env": "Umgebungs-Zugangsdaten ({kind})",
        "setup.health.connection.none": "Keine aktive Verbindung",
        "setup.health.connection.demo": "Demo-Brain (nur Skriptaufgaben)",
        "setup.health.plannerReady": "Aufgaben bereit",
        "setup.health.plannerMissing": "Anbieter hinzufügen, um Aufgaben auszuführen",
        "setup.welcome": (
            "Willkommen! Füge unten eine Modellverbindung hinzu \u2014 oder wähle "
            "Demo-Brain, um Skriptaufgaben ohne Schlüssel zu testen."
        ),
        "setup.footer": (
            "Schlüssel bleiben auf diesem PC verschlüsselt und werden nur an den "
            "gewählten Anbieter gesendet."
        ),
        "setup.error.unreachable": (
            "Das Zoro-Brain ist nicht erreichbar. Stelle sicher, dass Zoro läuft."
        ),
        "setup.conn.title": "Modellverbindung",
        "setup.conn.hint": (
            "Bring deinen eigenen Schlüssel mit. Schlüssel werden mit Windows "
            "DPAPI für dein Benutzerkonto verschlüsselt und nach dem Speichern "
            "nie wieder angezeigt."
        ),
        "setup.conn.saved.title": "Gespeicherte Verbindungen",
        "setup.conn.none": (
            "Noch keine Verbindungen. Wähle unten einen Anbieter, um die erste "
            "hinzuzufügen."
        ),
        "setup.conn.add": "Verbindung hinzufügen",
        "setup.conn.type": "Typ",
        "setup.conn.name": "Anzeigename",
        "setup.conn.name.placeholder": "z. B. Arbeit OpenAI",
        "setup.conn.preset.title": "Anbieter",
        "setup.conn.base": "Basis-URL",
        "setup.conn.key": "API-Schlüssel",
        "setup.conn.key.optional": "API-Schlüssel (bei lokalen Servern optional)",
        "setup.conn.key.placeholder": "Schlüssel einfügen",
        "setup.conn.key.placeholder.local": "Für lokales Ollama leer lassen",
        "setup.conn.key.hint": (
            "Mit Windows DPAPI für dein Konto verschlüsselt und nach dem Speichern "
            "nie wieder angezeigt."
        ),
        "setup.conn.key.hint.local": (
            "Hier optional. Für Ollama leer lassen; gespeicherte Schlüssel bleiben "
            "mit Windows DPAPI verschlüsselt."
        ),
        "setup.conn.models.title": "Modelle",
        "setup.conn.planner": "Planer-Modell",
        "setup.conn.criteria": "Kriterien-Modell (optional)",
        "setup.conn.criteria.placeholder": "Wie Planer",
        "setup.conn.stt": "Sprache-zu-Text-Modell (optional)",
        "setup.conn.save": "Verbindung speichern",
        "setup.conn.saving": "Wird gespeichert\u2026",
        "setup.conn.saved": (
            "„{name}“ gespeichert. Wähle „Diese Verbindung verwenden“, um sie zu aktivieren."
        ),
        "setup.conn.active": "Aktiv",
        "setup.conn.inactive": "Inaktiv",
        "setup.conn.use": "Diese Verbindung verwenden",
        "setup.conn.use.aria": "Verbindung {name} verwenden",
        "setup.conn.activated": "Aktive Verbindung: {name}",
        "setup.conn.test": "Testen",
        "setup.conn.testing": "Wird getestet\u2026",
        "setup.conn.test.ok": "Verbindung funktioniert: {message}",
        "setup.conn.test.fail": "Verbindungstest fehlgeschlagen: {message}",
        "setup.conn.test.latency": " ({ms} ms)",
        "setup.conn.delete": "Löschen",
        "setup.conn.delete.confirm": (
            "Verbindung „{name}“ und ihren gespeicherten Schlüssel löschen?"
        ),
        "setup.conn.deleted": "Verbindung {name} gelöscht",
        "setup.conn.keySaved": "Schlüssel {hint}",
        "setup.conn.model.planner": "Planer: {model}",
        "setup.conn.model.criteria": "Kriterien: {model}",
        "setup.conn.model.stt": "STT: {model}",
        "setup.preset.openai": "OpenAI",
        "setup.preset.gemini": "Google Gemini",
        "setup.preset.anthropic": "Anthropic Claude",
        "setup.preset.openrouter": "OpenRouter",
        "setup.preset.ollama": "Ollama (lokal)",
        "setup.preset.custom": "Eigener Endpunkt",
        "setup.preset.demo": "Demo-Brain",
        "setup.preset.openai.hint": (
            "Offizielle OpenAI-API. Nutzt die Responses-API mit dem Computer-Tool; "
            "erfordert einen API-Schlüssel."
        ),
        "setup.preset.gemini.hint": (
            "Geminis OpenAI-kompatible Ebene (Chat Completions). Erfordert einen "
            "Google-AI-Studio-Schlüssel."
        ),
        "setup.preset.anthropic.hint": (
            "Anthropic Messages API. Erfordert einen Anthropic-API-Schlüssel."
        ),
        "setup.preset.openrouter.hint": (
            "Ein Schlüssel für viele Modelle über die Chat-Completions-API von OpenRouter."
        ),
        "setup.preset.ollama.hint": (
            "Ein lokaler Ollama-Server auf diesem PC. Kein API-Schlüssel nötig \u2014 "
            "das Modell muss bereits geladen sein."
        ),
        "setup.preset.custom.hint": (
            "Jeder Endpunkt, der die OpenAI Responses API mit dem Computer-Tool "
            "spricht. Reines http:// ist nur für localhost erlaubt."
        ),
        "setup.preset.demo.hint": (
            "Eingebauter simulierter Desktop mit Skriptaufgaben \u2014 kein "
            "Schlüssel, kein Netzwerk. Echte Ask-Zoro-Ziele brauchen einen Modellanbieter."
        ),
        "setup.err.nameRequired": "Gib dieser Verbindung einen Anzeigenamen.",
        "setup.err.baseRequired": "Gib die Basis-URL für diesen Anbieter ein.",
        "setup.err.keyRequired": "Für diesen Anbieter ist ein API-Schlüssel erforderlich.",
        "setup.err.plannerRequired": "Gib einen Namen für das Planer-Modell ein.",
        "setup.safety.title": "Sicherheit & Datenschutz",
        "setup.safety.subtitle": (
            "Zoro hält sich an die Grenzen, die du hier setzt. Keine Freigabe kann "
            "die Blocklist außer Kraft setzen."
        ),
        "setup.safety.blocklist": "App-Blocklist",
        "setup.safety.blocklist.hint": (
            "Zoro sendet keine Eingaben, während eine dieser Apps im Vordergrund "
            "ist oder eine geplante Aktion sie erwähnt. Keine Freigabe kann die "
            "Blocklist außer Kraft setzen."
        ),
        "setup.safety.blocklist.placeholder": "z. B. banking.exe",
        "setup.safety.blocklist.add": "App hinzufügen",
        "setup.safety.blocklist.empty": "Keine Apps blockiert.",
        "setup.safety.blocklist.remove": "{name} von der Blocklist entfernen",
        "setup.safety.blocklist.added": "{name} blockiert",
        "setup.safety.blocklist.removed": "{name} von der Blocklist entfernt",
        "setup.safety.blocklist.duplicate": "{name} ist bereits blockiert.",
        "setup.safety.dnd": "Nicht stören",
        "setup.safety.dnd.enabled": "Ruhezeiten aktiviert",
        "setup.safety.dnd.from": "Von",
        "setup.safety.dnd.to": "Bis",
        "setup.safety.dnd.save": "Ruhezeiten speichern",
        "setup.safety.dnd.active": "Ruhezeiten sind gerade aktiv.",
        "setup.safety.dnd.saved": "Ruhezeiten gespeichert.",
        "setup.safety.tasks": "Aufgabensicherheit",
        "setup.safety.watch": "Watch-Modus",
        "setup.safety.watch.desc": (
            "Jeden Schritt in klarem Deutsch als Vorschau anzeigen und vor Zoros "
            "Handeln freigeben, selbst bei sicheren Aktionen."
        ),
        "setup.safety.takeover": "Kontrolle bei Eingabe zurückholen",
        "setup.safety.takeover.desc": (
            "Wenn du die Maus bewegst oder tippst, während Zoro arbeitet, stoppt es sofort."
        ),
        "setup.safety.backups": "Undo-Sicherungen",
        "setup.safety.backups.desc": (
            "Den Arbeitsbereich vor der ersten Aktion sichern, damit eine erledigte "
            "Aufgabe rückgängig gemacht werden kann."
        ),
        "setup.safety.saved": "Einstellung gespeichert.",
        "setup.routines.title": "Geplante Routinen",
        "setup.routines.subtitle": (
            "Führe ein Ziel nach Zeitplan aus \u2014 einmalig, alle paar Minuten, "
            "täglich oder an gewählten Wochentagen."
        ),
        "setup.routines.empty": "Noch keine geplanten Routinen.",
        "setup.routines.new": "Neue Routine",
        "setup.routines.name": "Name",
        "setup.routines.name.placeholder": "z. B. Morgen-Aufräumen",
        "setup.routines.goal": "Ziel",
        "setup.routines.goal.placeholder": "Was soll Zoro jedes Mal tun?",
        "setup.routines.schedule": "Zeitplan",
        "setup.routines.kind.once": "Einmalig",
        "setup.routines.kind.interval": "Alle N Minuten",
        "setup.routines.kind.daily": "Täglich",
        "setup.routines.kind.weekly": "Wöchentlich",
        "setup.routines.at": "Datum & Uhrzeit",
        "setup.routines.minutes": "Intervall (Minuten)",
        "setup.routines.time": "Uhrzeit (24 h)",
        "setup.routines.days": "Tage",
        "setup.routines.save": "Routine hinzufügen",
        "setup.routines.saving": "Wird hinzugefügt\u2026",
        "setup.routines.saved": "Routine „{name}“ hinzugefügt.",
        "setup.routines.enabled": "Aktiviert",
        "setup.routines.disabled": "Deaktiviert",
        "setup.routines.enable": "Aktivieren",
        "setup.routines.disable": "Deaktivieren",
        "setup.routines.run": "Jetzt ausführen",
        "setup.routines.running": "Wird gestartet\u2026",
        "setup.routines.started": "Routine hat Aufgabe {id} gestartet",
        "setup.routines.startedNoTask": "Routinenlauf angefordert.",
        "setup.routines.delete": "Löschen",
        "setup.routines.delete.confirm": "Routine „{name}“ löschen?",
        "setup.routines.deleted": "Routine {name} gelöscht",
        "setup.routines.toggledOn": "{name} aktiviert",
        "setup.routines.toggledOff": "{name} deaktiviert",
        "setup.routines.next": "Nächster Lauf: {time}",
        "setup.routines.nextNone": "Kein zukünftiger Lauf",
        "setup.routines.last": "Letzter Lauf: {time}",
        "setup.routines.lastError": "Letzter Fehler: {error}",
        "setup.routines.desc.once": "Einmalig am {at}",
        "setup.routines.desc.interval": "Alle {minutes} Min.",
        "setup.routines.desc.daily": "Täglich um {time}",
        "setup.routines.desc.weekly": "Wöchentlich am {days} um {time}",
        "setup.routines.err.name": "Gib der Routine einen Namen.",
        "setup.routines.err.goal": "Beschreibe, was Zoro tun soll.",
        "setup.routines.err.days": "Wähle mindestens einen Wochentag.",
        "setup.routines.err.minutes": "Gib eine ganze Zahl Minuten zwischen 1 und 10080 ein.",
        "setup.routines.err.at": "Wähle ein Datum und eine Uhrzeit.",
        "weekday.mon": "Mo",
        "weekday.tue": "Di",
        "weekday.wed": "Mi",
        "weekday.thu": "Do",
        "weekday.fri": "Fr",
        "weekday.sat": "Sa",
        "weekday.sun": "So",
    },
    "fr": {
        "nav.journal": "Journal d'activité",
        "nav.setup": "Configuration",
        "lang.label": "Langue",
        "common.on": "Activé",
        "common.off": "Désactivé",
        "common.cancel": "Annuler",
        "common.retry": "Réessayer",
        "journal.title": "Journal d'activité",
        "journal.eyebrow": "Zoro",
        "journal.subtitle": (
            "Chaque tâche exécutée par Zoro, ce qu'elle a modifié et la preuve "
            "qu'elle a laissée."
        ),
        "journal.filter": "Filtrer",
        "journal.search": "Rechercher des tâches",
        "journal.search.placeholder": "Rechercher dans les objectifs et résumés\u2026",
        "journal.status.label": "Filtrer par statut",
        "journal.status.all": "Tous les statuts",
        "journal.status.running": "En cours",
        "journal.status.queued": "En file d'attente",
        "journal.status.verifying": "Vérification",
        "journal.status.awaiting_approval": "En attente d'approbation",
        "journal.status.completed": "Terminé",
        "journal.status.unverified": "Non vérifié",
        "journal.status.failed": "Échec",
        "journal.status.cancelled": "Annulé",
        "journal.refresh": "Actualiser",
        "journal.refreshing": "Actualisation\u2026",
        "journal.stats.total": "Tâches enregistrées",
        "journal.stats.completed": "Terminées avec preuve",
        "journal.stats.attention": "À vérifier",
        "journal.stats.active": "En cours",
        "journal.tasks.label": "Tâches",
        "journal.count": "Affichage de {shown} tâches sur {total}",
        "journal.loading": "Chargement de vos tâches\u2026",
        "journal.empty.title": "Aucune tâche pour l'instant",
        "journal.empty.body": (
            "Demandez quelque chose à Zoro \u2014 les tâches terminées apparaissent "
            "ici avec leur preuve de vérification."
        ),
        "journal.nomatch.title": "Aucune tâche correspondante",
        "journal.nomatch.body": "Essayez une autre recherche ou un autre filtre de statut.",
        "journal.error.title": "Impossible de charger le journal",
        "journal.error.unreachable": (
            "Impossible de joindre le cerveau Zoro. Vérifiez que Zoro est démarré."
        ),
        "journal.proof.label": "Preuve de vérification",
        "journal.proof.none": "Aucune preuve n'a été enregistrée pour cette tâche.",
        "journal.steps": "{count} étape(s) exécutée(s)",
        "journal.backup": "Sauvegarde {id}",
        "journal.undone": "Annulée {time}",
        "journal.undo": "Annuler cette tâche",
        "journal.undo.aria": "Annuler les modifications de : {goal}",
        "journal.undo.busy": "Annulation\u2026",
        "journal.undo.failed": "Échec de l'annulation : {message}",
        "journal.chip.label": "État de sécurité",
        "journal.chip.dnd": "Ne pas déranger",
        "journal.chip.watch": "Mode observation",
        "journal.chip.blocked": "Apps bloquées",
        "journal.chip.takeover": "Garde de reprise",
        "journal.chip.backups": "Sauvegardes d'annulation",
        "journal.chip.routines": "Routines programmées",
        "journal.chip.unavailable": "Règles indisponibles",
        "journal.footer": (
            "Zoro s'exécute sur votre PC. Cette page ne parle qu'à votre cerveau local."
        ),
        "journal.setupCta": "Ouvrir la configuration",
        "setup.title": "Configuration de Zoro",
        "setup.eyebrow": "Zoro",
        "setup.subtitle": (
            "Connectez un fournisseur de modèle, fixez les limites que Zoro doit "
            "respecter et planifiez des tâches récurrentes."
        ),
        "setup.health.checking": "Vérification du cerveau\u2026",
        "setup.health.online": "Cerveau en ligne",
        "setup.health.offline": "Cerveau hors ligne",
        "setup.health.detail": "v{version} \u00b7 {model} \u00b7 {connection}",
        "setup.health.connection.active": "{name} ({kind})",
        "setup.health.connection.env": "Identifiants d'environnement ({kind})",
        "setup.health.connection.none": "Aucune connexion active",
        "setup.health.connection.demo": "Cerveau démo (tâches scriptées uniquement)",
        "setup.health.plannerReady": "Prêt pour les tâches",
        "setup.health.plannerMissing": "Ajoutez un fournisseur pour exécuter des tâches",
        "setup.welcome": (
            "Bienvenue ! Ajoutez une connexion de modèle ci-dessous \u2014 ou "
            "choisissez Cerveau démo pour essayer des tâches scriptées sans clé."
        ),
        "setup.footer": (
            "Les clés restent chiffrées sur ce PC et ne sont envoyées qu'au "
            "fournisseur que vous choisissez."
        ),
        "setup.error.unreachable": (
            "Impossible de joindre le cerveau Zoro. Vérifiez que Zoro est démarré."
        ),
        "setup.conn.title": "Connexion au modèle",
        "setup.conn.hint": (
            "Apportez votre propre clé. Les clés sont chiffrées avec DPAPI "
            "Windows pour votre compte utilisateur et ne sont plus jamais "
            "affichées après l'enregistrement."
        ),
        "setup.conn.saved.title": "Connexions enregistrées",
        "setup.conn.none": (
            "Aucune connexion pour l'instant. Choisissez un fournisseur "
            "ci-dessous pour ajouter la première."
        ),
        "setup.conn.add": "Ajouter une connexion",
        "setup.conn.type": "Type",
        "setup.conn.name": "Nom affiché",
        "setup.conn.name.placeholder": "ex. OpenAI travail",
        "setup.conn.preset.title": "Fournisseur",
        "setup.conn.base": "URL de base",
        "setup.conn.key": "Clé API",
        "setup.conn.key.optional": "Clé API (facultative pour les serveurs locaux)",
        "setup.conn.key.placeholder": "Collez votre clé",
        "setup.conn.key.placeholder.local": "Laisser vide pour Ollama local",
        "setup.conn.key.hint": (
            "Chiffrée avec DPAPI Windows pour votre compte et jamais réaffichée "
            "après l'enregistrement."
        ),
        "setup.conn.key.hint.local": (
            "Facultative ici. Laissez vide pour Ollama ; les clés enregistrées "
            "restent chiffrées avec DPAPI Windows."
        ),
        "setup.conn.models.title": "Modèles",
        "setup.conn.planner": "Modèle de planification",
        "setup.conn.criteria": "Modèle de critères (facultatif)",
        "setup.conn.criteria.placeholder": "Identique au planificateur",
        "setup.conn.stt": "Modèle parole-texte (facultatif)",
        "setup.conn.save": "Enregistrer la connexion",
        "setup.conn.saving": "Enregistrement\u2026",
        "setup.conn.saved": (
            "« {name} » enregistrée. Sélectionnez « Utiliser cette connexion » pour l'activer."
        ),
        "setup.conn.active": "Active",
        "setup.conn.inactive": "Inactive",
        "setup.conn.use": "Utiliser cette connexion",
        "setup.conn.use.aria": "Utiliser la connexion {name}",
        "setup.conn.activated": "Connexion active : {name}",
        "setup.conn.test": "Tester",
        "setup.conn.testing": "Test en cours\u2026",
        "setup.conn.test.ok": "La connexion fonctionne : {message}",
        "setup.conn.test.fail": "Échec du test de connexion : {message}",
        "setup.conn.test.latency": " ({ms} ms)",
        "setup.conn.delete": "Supprimer",
        "setup.conn.delete.confirm": (
            "Supprimer la connexion « {name} » et sa clé enregistrée ?"
        ),
        "setup.conn.deleted": "Connexion {name} supprimée",
        "setup.conn.keySaved": "clé {hint}",
        "setup.conn.model.planner": "planificateur : {model}",
        "setup.conn.model.criteria": "critères : {model}",
        "setup.conn.model.stt": "STT : {model}",
        "setup.preset.openai": "OpenAI",
        "setup.preset.gemini": "Google Gemini",
        "setup.preset.anthropic": "Anthropic Claude",
        "setup.preset.openrouter": "OpenRouter",
        "setup.preset.ollama": "Ollama (local)",
        "setup.preset.custom": "Point de terminaison personnalisé",
        "setup.preset.demo": "Cerveau démo",
        "setup.preset.openai.hint": (
            "API OpenAI officielle. Utilise l'API Responses avec l'outil "
            "ordinateur ; nécessite une clé API."
        ),
        "setup.preset.gemini.hint": (
            "Couche compatible OpenAI de Gemini (chat completions). Nécessite une "
            "clé Google AI Studio."
        ),
        "setup.preset.anthropic.hint": (
            "API Messages d'Anthropic. Nécessite une clé API Anthropic."
        ),
        "setup.preset.openrouter.hint": (
            "Une seule clé pour de nombreux modèles via l'API chat completions d'OpenRouter."
        ),
        "setup.preset.ollama.hint": (
            "Un serveur Ollama local sur ce PC. Aucune clé API requise \u2014 le "
            "modèle doit déjà être téléchargé."
        ),
        "setup.preset.custom.hint": (
            "Tout point de terminaison qui parle l'API OpenAI Responses avec "
            "l'outil ordinateur. Le http:// simple n'est autorisé que pour localhost."
        ),
        "setup.preset.demo.hint": (
            "Bureau simulé intégré avec des tâches scriptées \u2014 aucune clé, "
            "aucun réseau. Les vrais objectifs Ask Zoro nécessitent un fournisseur."
        ),
        "setup.err.nameRequired": "Donnez un nom d'affichage à cette connexion.",
        "setup.err.baseRequired": "Saisissez l'URL de base de ce fournisseur.",
        "setup.err.keyRequired": "Une clé API est requise pour ce fournisseur.",
        "setup.err.plannerRequired": "Saisissez un nom de modèle de planification.",
        "setup.safety.title": "Sécurité et confidentialité",
        "setup.safety.subtitle": (
            "Zoro s'arrête aux limites que vous fixez ici. Aucune approbation ne "
            "peut remplacer la liste bloquée."
        ),
        "setup.safety.blocklist": "Liste d'applications bloquées",
        "setup.safety.blocklist.hint": (
            "Zoro n'envoie jamais d'entrée tant que l'une de ces applications "
            "est au premier plan ou qu'une action prévue la mentionne. Aucune "
            "approbation ne peut remplacer la liste bloquée."
        ),
        "setup.safety.blocklist.placeholder": "ex. banking.exe",
        "setup.safety.blocklist.add": "Ajouter l'app",
        "setup.safety.blocklist.empty": "Aucune application bloquée.",
        "setup.safety.blocklist.remove": "Retirer {name} de la liste bloquée",
        "setup.safety.blocklist.added": "{name} bloquée",
        "setup.safety.blocklist.removed": "{name} retirée de la liste bloquée",
        "setup.safety.blocklist.duplicate": "{name} est déjà bloquée.",
        "setup.safety.dnd": "Ne pas déranger",
        "setup.safety.dnd.enabled": "Heures calmes activées",
        "setup.safety.dnd.from": "De",
        "setup.safety.dnd.to": "À",
        "setup.safety.dnd.save": "Enregistrer les heures calmes",
        "setup.safety.dnd.active": "Les heures calmes sont actives en ce moment.",
        "setup.safety.dnd.saved": "Heures calmes enregistrées.",
        "setup.safety.tasks": "Sécurité des tâches",
        "setup.safety.watch": "Mode observation",
        "setup.safety.watch.desc": (
            "Afficher chaque étape en langage clair et l'approuver avant que Zoro "
            "agisse, même pour les actions sûres."
        ),
        "setup.safety.takeover": "Reprendre la main à la moindre entrée",
        "setup.safety.takeover.desc": (
            "Si vous bougez la souris ou tapez pendant que Zoro travaille, il s'arrête immédiatement."
        ),
        "setup.safety.backups": "Sauvegardes d'annulation",
        "setup.safety.backups.desc": (
            "Instantané de l'espace de travail avant la première action pour "
            "pouvoir annuler une tâche terminée."
        ),
        "setup.safety.saved": "Paramètre enregistré.",
        "setup.routines.title": "Routines programmées",
        "setup.routines.subtitle": (
            "Exécutez un objectif selon un horaire \u2014 une fois, toutes les "
            "quelques minutes, chaque jour ou certains jours de la semaine."
        ),
        "setup.routines.empty": "Aucune routine programmée pour l'instant.",
        "setup.routines.new": "Nouvelle routine",
        "setup.routines.name": "Nom",
        "setup.routines.name.placeholder": "ex. Rangement du matin",
        "setup.routines.goal": "Objectif",
        "setup.routines.goal.placeholder": "Que doit faire Zoro à chaque fois ?",
        "setup.routines.schedule": "Planification",
        "setup.routines.kind.once": "Une fois",
        "setup.routines.kind.interval": "Toutes les N minutes",
        "setup.routines.kind.daily": "Chaque jour",
        "setup.routines.kind.weekly": "Chaque semaine",
        "setup.routines.at": "Date et heure",
        "setup.routines.minutes": "Intervalle (minutes)",
        "setup.routines.time": "Heure (24 h)",
        "setup.routines.days": "Jours",
        "setup.routines.save": "Ajouter la routine",
        "setup.routines.saving": "Ajout\u2026",
        "setup.routines.saved": "Routine « {name} » ajoutée.",
        "setup.routines.enabled": "Activée",
        "setup.routines.disabled": "Désactivée",
        "setup.routines.enable": "Activer",
        "setup.routines.disable": "Désactiver",
        "setup.routines.run": "Exécuter maintenant",
        "setup.routines.running": "Démarrage\u2026",
        "setup.routines.started": "La routine a démarré la tâche {id}",
        "setup.routines.startedNoTask": "Exécution de la routine demandée.",
        "setup.routines.delete": "Supprimer",
        "setup.routines.delete.confirm": "Supprimer la routine « {name} » ?",
        "setup.routines.deleted": "Routine {name} supprimée",
        "setup.routines.toggledOn": "{name} activée",
        "setup.routines.toggledOff": "{name} désactivée",
        "setup.routines.next": "Prochaine exécution : {time}",
        "setup.routines.nextNone": "Aucune exécution future",
        "setup.routines.last": "Dernière exécution : {time}",
        "setup.routines.lastError": "Dernière erreur : {error}",
        "setup.routines.desc.once": "Une fois le {at}",
        "setup.routines.desc.interval": "Toutes les {minutes} min",
        "setup.routines.desc.daily": "Chaque jour à {time}",
        "setup.routines.desc.weekly": "Chaque semaine le {days} à {time}",
        "setup.routines.err.name": "Donnez un nom à la routine.",
        "setup.routines.err.goal": "Décrivez ce que Zoro doit faire.",
        "setup.routines.err.days": "Choisissez au moins un jour de la semaine.",
        "setup.routines.err.minutes": "Saisissez un nombre entier de minutes entre 1 et 10080.",
        "setup.routines.err.at": "Choisissez une date et une heure.",
        "weekday.mon": "lun.",
        "weekday.tue": "mar.",
        "weekday.wed": "mer.",
        "weekday.thu": "jeu.",
        "weekday.fri": "ven.",
        "weekday.sat": "sam.",
        "weekday.sun": "dim.",
    },
    "es": {
        "nav.journal": "Diario de actividad",
        "nav.setup": "Configuración",
        "lang.label": "Idioma",
        "common.on": "Activado",
        "common.off": "Desactivado",
        "common.cancel": "Cancelar",
        "common.retry": "Reintentar",
        "journal.title": "Diario de actividad",
        "journal.eyebrow": "Zoro",
        "journal.subtitle": (
            "Cada tarea que Zoro ejecutó, lo que cambió y la prueba que dejó."
        ),
        "journal.filter": "Filtrar",
        "journal.search": "Buscar tareas",
        "journal.search.placeholder": "Buscar objetivos y resúmenes\u2026",
        "journal.status.label": "Filtrar por estado",
        "journal.status.all": "Todos los estados",
        "journal.status.running": "En ejecución",
        "journal.status.queued": "En cola",
        "journal.status.verifying": "Verificando",
        "journal.status.awaiting_approval": "Esperando aprobación",
        "journal.status.completed": "Completado",
        "journal.status.unverified": "Sin verificar",
        "journal.status.failed": "Fallido",
        "journal.status.cancelled": "Cancelado",
        "journal.refresh": "Actualizar",
        "journal.refreshing": "Actualizando\u2026",
        "journal.stats.total": "Tareas registradas",
        "journal.stats.completed": "Completadas con prueba",
        "journal.stats.attention": "Necesitan atención",
        "journal.stats.active": "En progreso",
        "journal.tasks.label": "Tareas",
        "journal.count": "Mostrando {shown} de {total} tareas",
        "journal.loading": "Cargando tus tareas\u2026",
        "journal.empty.title": "Aún no hay tareas",
        "journal.empty.body": (
            "Pídele algo a Zoro \u2014 las tareas terminadas aparecen aquí con su "
            "prueba de verificación."
        ),
        "journal.nomatch.title": "No hay tareas coincidentes",
        "journal.nomatch.body": "Prueba otra búsqueda u otro filtro de estado.",
        "journal.error.title": "No se pudo cargar el diario",
        "journal.error.unreachable": (
            "No se pudo conectar con el cerebro de Zoro. Asegúrate de que Zoro esté en marcha."
        ),
        "journal.proof.label": "Prueba de verificación",
        "journal.proof.none": "No se registró ninguna prueba para esta tarea.",
        "journal.steps": "{count} paso(s) ejecutado(s)",
        "journal.backup": "Copia {id}",
        "journal.undone": "Deshecho {time}",
        "journal.undo": "Deshacer esta tarea",
        "journal.undo.aria": "Deshacer los cambios de: {goal}",
        "journal.undo.busy": "Deshaciendo\u2026",
        "journal.undo.failed": "Error al deshacer: {message}",
        "journal.chip.label": "Estado de seguridad",
        "journal.chip.dnd": "No molestar",
        "journal.chip.watch": "Modo vigilancia",
        "journal.chip.blocked": "Apps bloqueadas",
        "journal.chip.takeover": "Protección de toma de control",
        "journal.chip.backups": "Copias para deshacer",
        "journal.chip.routines": "Rutinas programadas",
        "journal.chip.unavailable": "Políticas no disponibles",
        "journal.footer": (
            "Zoro se ejecuta en tu PC. Esta página solo habla con tu cerebro local."
        ),
        "journal.setupCta": "Abrir configuración",
        "setup.title": "Configuración de Zoro",
        "setup.eyebrow": "Zoro",
        "setup.subtitle": (
            "Conecta un proveedor de modelos, fija los límites que Zoro debe "
            "respetar y programa tareas recurrentes."
        ),
        "setup.health.checking": "Comprobando cerebro\u2026",
        "setup.health.online": "Cerebro en línea",
        "setup.health.offline": "Cerebro desconectado",
        "setup.health.detail": "v{version} \u00b7 {model} \u00b7 {connection}",
        "setup.health.connection.active": "{name} ({kind})",
        "setup.health.connection.env": "Credenciales de entorno ({kind})",
        "setup.health.connection.none": "Sin conexión activa",
        "setup.health.connection.demo": "Cerebro demo (solo tareas programadas)",
        "setup.health.plannerReady": "Listo para tareas",
        "setup.health.plannerMissing": "Añade un proveedor para ejecutar tareas",
        "setup.welcome": (
            "¡Bienvenido! Añade una conexión de modelo abajo \u2014 o elige Cerebro "
            "demo para probar tareas programadas sin clave."
        ),
        "setup.footer": (
            "Las claves permanecen cifradas en este PC y solo se envían al "
            "proveedor que elijas."
        ),
        "setup.error.unreachable": (
            "No se pudo conectar con el cerebro de Zoro. Asegúrate de que Zoro esté en marcha."
        ),
        "setup.conn.title": "Conexión del modelo",
        "setup.conn.hint": (
            "Trae tu propia clave. Las claves se cifran con DPAPI de Windows "
            "para tu cuenta de usuario y nunca vuelven a mostrarse después de "
            "guardar."
        ),
        "setup.conn.saved.title": "Conexiones guardadas",
        "setup.conn.none": (
            "Aún no hay conexiones. Elige un proveedor abajo para añadir la primera."
        ),
        "setup.conn.add": "Añadir una conexión",
        "setup.conn.type": "Tipo",
        "setup.conn.name": "Nombre visible",
        "setup.conn.name.placeholder": "p. ej. OpenAI trabajo",
        "setup.conn.preset.title": "Proveedor",
        "setup.conn.base": "URL base",
        "setup.conn.key": "Clave API",
        "setup.conn.key.optional": "Clave API (opcional para servidores locales)",
        "setup.conn.key.placeholder": "Pega tu clave",
        "setup.conn.key.placeholder.local": "Déjala vacía para Ollama local",
        "setup.conn.key.hint": (
            "Cifrada con DPAPI de Windows para tu cuenta y nunca se vuelve a "
            "mostrar tras guardar."
        ),
        "setup.conn.key.hint.local": (
            "Opcional aquí. Déjala vacía para Ollama; las claves guardadas siguen "
            "cifradas con DPAPI de Windows."
        ),
        "setup.conn.models.title": "Modelos",
        "setup.conn.planner": "Modelo planificador",
        "setup.conn.criteria": "Modelo de criterios (opcional)",
        "setup.conn.criteria.placeholder": "Igual que el planificador",
        "setup.conn.stt": "Modelo de voz a texto (opcional)",
        "setup.conn.save": "Guardar conexión",
        "setup.conn.saving": "Guardando\u2026",
        "setup.conn.saved": (
            "«{name}» guardada. Selecciona «Usar esta conexión» para activarla."
        ),
        "setup.conn.active": "Activa",
        "setup.conn.inactive": "Inactiva",
        "setup.conn.use": "Usar esta conexión",
        "setup.conn.use.aria": "Usar la conexión {name}",
        "setup.conn.activated": "Conexión activa: {name}",
        "setup.conn.test": "Probar",
        "setup.conn.testing": "Probando\u2026",
        "setup.conn.test.ok": "La conexión funciona: {message}",
        "setup.conn.test.fail": "Falló la prueba de conexión: {message}",
        "setup.conn.test.latency": " ({ms} ms)",
        "setup.conn.delete": "Eliminar",
        "setup.conn.delete.confirm": (
            "¿Eliminar la conexión «{name}» y su clave guardada?"
        ),
        "setup.conn.deleted": "Conexión {name} eliminada",
        "setup.conn.keySaved": "clave {hint}",
        "setup.conn.model.planner": "planificador: {model}",
        "setup.conn.model.criteria": "criterios: {model}",
        "setup.conn.model.stt": "STT: {model}",
        "setup.preset.openai": "OpenAI",
        "setup.preset.gemini": "Google Gemini",
        "setup.preset.anthropic": "Anthropic Claude",
        "setup.preset.openrouter": "OpenRouter",
        "setup.preset.ollama": "Ollama (local)",
        "setup.preset.custom": "Punto de conexión personalizado",
        "setup.preset.demo": "Cerebro demo",
        "setup.preset.openai.hint": (
            "API oficial de OpenAI. Usa la API Responses con la herramienta de "
            "equipo; requiere una clave API."
        ),
        "setup.preset.gemini.hint": (
            "Capa compatible con OpenAI de Gemini (chat completions). Requiere una "
            "clave de Google AI Studio."
        ),
        "setup.preset.anthropic.hint": (
            "API Messages de Anthropic. Requiere una clave API de Anthropic."
        ),
        "setup.preset.openrouter.hint": (
            "Una clave para muchos modelos mediante la API chat completions de OpenRouter."
        ),
        "setup.preset.ollama.hint": (
            "Un servidor Ollama local en este PC. No hace falta clave API \u2014 el "
            "modelo ya debe estar descargado."
        ),
        "setup.preset.custom.hint": (
            "Cualquier endpoint que hable la API Responses de OpenAI con la "
            "herramienta de equipo. http:// simple solo se permite en localhost."
        ),
        "setup.preset.demo.hint": (
            "Escritorio simulado integrado con tareas programadas \u2014 sin clave "
            "ni red. Los objetivos reales de Ask Zoro necesitan un proveedor de modelos."
        ),
        "setup.err.nameRequired": "Dale un nombre visible a esta conexión.",
        "setup.err.baseRequired": "Introduce la URL base de este proveedor.",
        "setup.err.keyRequired": "Se requiere una clave API para este proveedor.",
        "setup.err.plannerRequired": "Introduce un nombre de modelo planificador.",
        "setup.safety.title": "Seguridad y privacidad",
        "setup.safety.subtitle": (
            "Zoro se detiene en los límites que fijes aquí. Ninguna aprobación "
            "puede anular la lista bloqueada."
        ),
        "setup.safety.blocklist": "Lista de apps bloqueadas",
        "setup.safety.blocklist.hint": (
            "Zoro nunca envía entrada mientras una de estas apps está en primer "
            "plano o cuando una acción planificada las menciona. Ninguna "
            "aprobación puede anular la lista bloqueada."
        ),
        "setup.safety.blocklist.placeholder": "p. ej. banking.exe",
        "setup.safety.blocklist.add": "Añadir app",
        "setup.safety.blocklist.empty": "No hay apps bloqueadas.",
        "setup.safety.blocklist.remove": "Quitar {name} de la lista bloqueada",
        "setup.safety.blocklist.added": "{name} bloqueada",
        "setup.safety.blocklist.removed": "{name} quitada de la lista bloqueada",
        "setup.safety.blocklist.duplicate": "{name} ya está bloqueada.",
        "setup.safety.dnd": "No molestar",
        "setup.safety.dnd.enabled": "Horas tranquilas activadas",
        "setup.safety.dnd.from": "Desde",
        "setup.safety.dnd.to": "Hasta",
        "setup.safety.dnd.save": "Guardar horas tranquilas",
        "setup.safety.dnd.active": "Las horas tranquilas están activas ahora mismo.",
        "setup.safety.dnd.saved": "Horas tranquilas guardadas.",
        "setup.safety.tasks": "Seguridad de tareas",
        "setup.safety.watch": "Modo vigilancia",
        "setup.safety.watch.desc": (
            "Muestra cada paso en lenguaje claro y apruébalo antes de que Zoro "
            "actúe, incluso en acciones seguras."
        ),
        "setup.safety.takeover": "Recuperar el control con cualquier entrada",
        "setup.safety.takeover.desc": (
            "Si mueves el ratón o escribes mientras Zoro trabaja, se detiene de inmediato."
        ),
        "setup.safety.backups": "Copias para deshacer",
        "setup.safety.backups.desc": (
            "Instantánea del espacio de trabajo antes de la primera acción para "
            "poder deshacer una tarea terminada."
        ),
        "setup.safety.saved": "Ajuste guardado.",
        "setup.routines.title": "Rutinas programadas",
        "setup.routines.subtitle": (
            "Ejecuta un objetivo con un horario \u2014 una vez, cada pocos minutos, "
            "a diario o en días concretos."
        ),
        "setup.routines.empty": "Aún no hay rutinas programadas.",
        "setup.routines.new": "Nueva rutina",
        "setup.routines.name": "Nombre",
        "setup.routines.name.placeholder": "p. ej. Orden matutino",
        "setup.routines.goal": "Objetivo",
        "setup.routines.goal.placeholder": "¿Qué debe hacer Zoro cada vez?",
        "setup.routines.schedule": "Horario",
        "setup.routines.kind.once": "Una vez",
        "setup.routines.kind.interval": "Cada N minutos",
        "setup.routines.kind.daily": "Diario",
        "setup.routines.kind.weekly": "Semanal",
        "setup.routines.at": "Fecha y hora",
        "setup.routines.minutes": "Intervalo (minutos)",
        "setup.routines.time": "Hora (24 h)",
        "setup.routines.days": "Días",
        "setup.routines.save": "Añadir rutina",
        "setup.routines.saving": "Añadiendo\u2026",
        "setup.routines.saved": "Rutina «{name}» añadida.",
        "setup.routines.enabled": "Activada",
        "setup.routines.disabled": "Desactivada",
        "setup.routines.enable": "Activar",
        "setup.routines.disable": "Desactivar",
        "setup.routines.run": "Ejecutar ahora",
        "setup.routines.running": "Iniciando\u2026",
        "setup.routines.started": "La rutina inició la tarea {id}",
        "setup.routines.startedNoTask": "Ejecución de rutina solicitada.",
        "setup.routines.delete": "Eliminar",
        "setup.routines.delete.confirm": "¿Eliminar la rutina «{name}»?",
        "setup.routines.deleted": "Rutina {name} eliminada",
        "setup.routines.toggledOn": "{name} activada",
        "setup.routines.toggledOff": "{name} desactivada",
        "setup.routines.next": "Próxima ejecución: {time}",
        "setup.routines.nextNone": "Sin ejecución futura",
        "setup.routines.last": "Última ejecución: {time}",
        "setup.routines.lastError": "Último error: {error}",
        "setup.routines.desc.once": "Una vez el {at}",
        "setup.routines.desc.interval": "Cada {minutes} min",
        "setup.routines.desc.daily": "Diario a las {time}",
        "setup.routines.desc.weekly": "Semanal los {days} a las {time}",
        "setup.routines.err.name": "Dale un nombre a la rutina.",
        "setup.routines.err.goal": "Describe qué debe hacer Zoro.",
        "setup.routines.err.days": "Elige al menos un día de la semana.",
        "setup.routines.err.minutes": "Introduce un número entero de minutos entre 1 y 10080.",
        "setup.routines.err.at": "Elige una fecha y una hora.",
        "weekday.mon": "lun",
        "weekday.tue": "mar",
        "weekday.wed": "mié",
        "weekday.thu": "jue",
        "weekday.fri": "vie",
        "weekday.sat": "sáb",
        "weekday.sun": "dom",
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
