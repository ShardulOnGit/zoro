# Zoro privacy

Zoro is a **local-first** desktop assistant. This file explains exactly what data
exists, where it lives, and what leaves your machine.

## What stays on your computer

| Data | Where | Notes |
| --- | --- | --- |
| Auth token | `<data dir>\token.txt` | Generated on first run; protects the localhost API. |
| Connection settings | `<data dir>\connections.json` | Provider name, model names, and (when encrypted) API keys. |
| API keys | Windows DPAPI-encrypted vault in `<data dir>` | Keys are encrypted per user with DPAPI; they are never written to disk in plain text. |
| Task history / journal | `<data dir>\journal.jsonl` (and related files) | Goals, steps, criteria and results of tasks you ran. |
| Routines | `<data dir>\routines.json` | Scheduled tasks you created. |
| Backups | `<workspace>\.zoro\backups\...` | Snapshots of files Zoro changed, so Undo works. |
| Logs | `<data dir>\logs\` | Local rotating logs for troubleshooting. |

The default data directory is `%APPDATA%\Zoro` (or `%LOCALAPPDATA%\Zoro` when
`ZORO_DATA_DIR` is not set). You can point Zoro elsewhere with `ZORO_DATA_DIR`.

## What leaves your computer

Only when you use a feature that needs it, and only to the service you configured:

1. **Planner / criteria requests** — the goal text, the current screen description
   (window titles and app names perceived locally), and the conversation with the
   model go to the AI provider you picked in the connection picker: OpenAI
   (`api.openai.com`), Google Gemini (`generativelanguage.googleapis.com`), OpenRouter
   (`openrouter.ai`), Anthropic (`api.anthropic.com`), or a local / OpenAI-compatible
   server you name (e.g. Ollama on `localhost` — in which case nothing leaves your
   machine). Your API key is sent only to that provider. Screenshots you send are
   included in those requests.
2. **Voice transcription** — if you use voice input, the recorded audio is sent to
   the configured speech-to-text provider (OpenAI by default; Google Gemini when
    you use a Gemini connection). The audio is used only to produce the transcript.
3. **MCP tool calls** — if you configure MCP servers (`ZORO_MCP_SERVERS`), the tool
   calls the planner makes are sent to those servers. They are local processes you
   choose; review what each server can do before adding it.
4. **Nothing else.** Zoro has no telemetry, no crash reporting, no analytics, and
   no phone-home update check. Updates are checked only if you enable them, and
   release artifacts are fetched directly from the release URL you configure.

Text-to-speech (Windows SAPI) is fully local: Zoro's spoken replies are produced on
your machine and never leave it.

## Network behaviour

- The brain and the pet companion listen **only on 127.0.0.1** (loopback). They are
  not reachable from other machines on your network.
- Outbound HTTPS goes only to the providers you configure. The companion's built-in
  HTTP client disables proxies so your token cannot leak through a system proxy.

## Your controls

- **Watch mode** previews every action before it runs and asks for approval.
- **App blocklist** stops Zoro from interacting with apps you list.
- **DND (Do Not Disturb)** pauses proactive reactions.
- **Undo** restores files Zoro changed, from local backups.
- Deleting the data directory deletes all history, keys and backups.

## Third-party components

See `THIRD_PARTY_NOTICES.md` for the licences of bundled dependencies.