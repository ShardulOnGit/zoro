# Zoro

Zoro is a lightweight pixel-art desktop pet that sits on your Windows desktop and acts as the face of a Skydive-style desktop-agent backend.

- **Companion** (`zoro.exe`, native Rust, no runtime): a small cat overlay that reacts to you (hover, typing, idle) and to an agent (think, work, wait for approval, celebrate, oops), with a localhost HTTP + WebSocket API. Single 444 KB executable, system DLLs only, ~12.5 MB working set, 0 ms CPU while idle.
- **Brain** (`zoro-brain`, Python/FastAPI): a streaming task orchestrator that follows the loop **perceive → plan → safety gate → act → verify → report**. It drives the desktop through the OpenAI Responses `computer` tool (or a deterministic `sim` plane for keyless tests and demos), blocks risky actions on explicit human approval, and never reports a task as `completed` unless independent verification passes every success criterion. It can also **hear you**: speech is transcribed with OpenAI speech-to-text, turned into an auto-verified task, and approval questions can be answered by voice (see [Voice](#voice-hearing-and-speaking-to-zoro)).

```
                +------------------------------+          +--------------------------------------+
   you / API -->|  Zoro Brain  (127.0.0.1:7790)|--HTTP--->|  Zoro Companion  (127.0.0.1:7788)    |
                |                              |  /v1/pet |  pet overlay + local reaction rules  |
                |  events --WS--> clients      |  /react  |                                      |
                |                              |          +--------------------------------------+
                |  perceive -> plan -> gate    |
                |      ^         |      |      |
                |      |     desktop  approval <--- POST /v1/sessions/{id}/approve
                |  verify <------+      |      |
                |  (criteria)          v      |
                |                OpenAI Responses API (`computer` tool + `report_done`)
                +------------------------------+
```

## Repository layout

| Path | What |
| --- | --- |
| `src/` | Rust companion: overlay window, sprite/animation engine, local reaction rules, HTTP/WS API, Ask Zoro command bar (`command.rs`, `net.rs`) and tray launcher (`launcher.rs`) |
| `Cargo.toml`, `Cargo.lock` | companion + launcher build (dependencies: `windows-sys`, `serde`, `serde_json`) |
| `target/release/zoro.exe` | release build of the companion (`zoro-launcher.exe` supervises brain + pet) |
| `LICENSE`, `PRIVACY.md`, `THIRD_PARTY_NOTICES.md` | MIT licence, privacy model and bundled-component notices |
| `brain/zoro_brain/` | Python brain package (`config`, `models`, `events`, `companion`, `safety`, `desktop`, `verify`, `planner`, `orchestrator`, `voice`, `app`, `cli`, `__main__`) |
| `brain/tests/` | pytest suite (609 tests; the desktop-capture check skips itself when screen capture is unavailable) |
| `brain/pyproject.toml` | brain package metadata / dependencies (`zoro-brain`, `zoro-cli` scripts) |

## Quick start

```powershell
# 1. Start the pet (no console window when launched alone)
E:\Projects\zoro\target\release\zoro.exe

# 2. Start the brain (another terminal)
cd E:\Projects\zoro\brain
$env:OPENAI_API_KEY = "sk-..."          # only needed for real (non-sim) tasks
python -m zoro_brain                    # http://127.0.0.1:7790  (docs at /docs)
```

To talk to it instead, start the brain with `--voice` and say "Zoro, create notes.txt with hello" (needs `OPENAI_API_KEY` and the optional `sounddevice` package — see [Voice](#voice-hearing-and-speaking-to-zoro)):

```powershell
python -m zoro_brain --voice            # API + microphone loop; wake word "zoro"
```

Try the keyless deterministic plane (a simulated Windows desktop with a tiny terminal; no API key or network needed):

```powershell
$body = @{
  goal = "Delete notes.txt"
  success_criteria = @(@{ type = "file_absent"; path = "notes.txt" })
  initial_files = @{ "notes.txt" = "bye" }
  sim_plan = @(
    @{ say = "Deleting notes.txt."; actions = @(
        @{ type = "type"; text = "delete notes.txt" },
        @{ type = "keypress"; keys = @("enter") }
    ) },
    @{ done = "Deleted notes.txt." }
  )
} | ConvertTo-Json -Depth 8

$task = (Invoke-RestMethod -Method Post -Uri http://127.0.0.1:7790/v1/tasks -ContentType 'application/json' -Body $body).task
Start-Sleep -Milliseconds 400   # let the background runner reach the approval gate
# The cat now shows "wait" with "Okay to proceed? Typed text runs a delete command."
# Approve (or deny) it:
$pending = (Invoke-RestMethod "http://127.0.0.1:7790/v1/tasks/$($task.id)").pending_approval
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:7790/v1/sessions/$($task.id)/approve" -ContentType 'application/json' `
  -Body (@{ approval_id = $pending.id; decision = "approve" } | ConvertTo-Json)
Start-Sleep -Milliseconds 500
Invoke-RestMethod "http://127.0.0.1:7790/v1/tasks/$($task.id)" | ConvertTo-Json -Depth 8
```

Stream every event over WebSocket (`?after=<seq>` replays missed events, then live events arrive until `stream.end`):

```python
import asyncio, json, websockets

async def main(task_id):
    async with websockets.connect(f"ws://127.0.0.1:7790/v1/sessions/{task_id}") as ws:
        async for raw in ws:
            event = json.loads(raw)
            print(event["seq"], event["type"], event["data"].get("status", ""))
            if event["type"] == "stream.end":
                break

asyncio.run(main("task_..."))
```

## The companion (`zoro.exe`)

### Desktop behaviour

- A 32x32 pixel-art cat drawn procedurally at 4x logical scale (scaled for your DPI), always-on-top and click-through where transparent. Drag to move it.
- **Click** pets it (happy + speech bubble, priority 3 for ~1.6 s). **Right-click** opens a small menu: pause, mute, reset position, quit. **Ctrl+Alt+Z** toggles pause.
- Local reaction rules (priority layer 0): cursor hovering over it → `curious`; fast typing → `work`; 90 s idle → `sleep`.
- Agent reactions (priority 0–3) override local rules; the displayed layer is the highest live priority. An agent request below the active agent priority returns `applied: false, reason: "lower_priority"`. A bare `idle` (no speech, no duration) resets the agent layer and speech bubble.

Animations: `idle, curious, happy, talk, listen, think, work, wait, celebrate, oops, sleep, walk`.
Aliases: `approval`/`waiting`/`waiting_approval` → `wait`, `celebrating` → `celebrate`, `error`/`failure` → `oops`, `listening` → `listen`, `sleeping` → `sleep`, `talking` → `talk`, `thinking` → `think`, `walking` → `walk`, `working` → `work`.

### CLI

```
zoro [--port <PORT>] [--dump-sheet <FILE.ppm>] [-V|--version] [-h|--help]
```

`--port` changes the API port (default `7788`, loopback only). `--dump-sheet` writes all generated sprite frames to a PPM image and exits 0 (useful to preview the art).

### Companion API (`http://127.0.0.1:7788`)

Only loopback clients are served, and requests carrying a non-localhost `Origin` header are rejected with `403`. Request bodies are capped at 16 KB.

| Method | Path | Description |
| --- | --- | --- |
| GET | `/health` | Liveness: `{status:"ok", name:"zoro", version, uptime_ms, api:{host, port}}` |
| GET | `/v1/pet/state` | Current snapshot: `animation`, `animation_source` (`local`/`agent`/`user`), `agent_animation`, `base_animation`, `speech`, `paused`, `muted`, `position`, `pets`, `seq`, `uptime_ms` |
| GET (WS) | `/v1/pet/state` | WebSocket: one snapshot on connect, then one JSON message per state change (15 s ping frames keep it alive) |
| GET | `/v1/pet/animations` | Valid `animations`, `aliases`, and the `rules` (duration, priority, layering, reset, speech-only) |
| POST | `/v1/pet/react` | Apply a reaction |

`POST /v1/pet/react` body (JSON object, unknown fields rejected):

| Field | Rules |
| --- | --- |
| `animation` | Optional if `speech` is present (then defaults to `talk`). Must be a known animation or alias. |
| `speech` | Optional, ≤ 240 characters. |
| `duration_ms` | Optional integer 100–600000. When omitted, transient states use their natural lifetime (speech lines last `1500 + 60·chars` ms, clamped to 12 s; `wait` persists up to 10 min). |
| `priority` | Optional integer 0–3, default 1. |

Responses:

- `200 {"ok": true, "applied": true, "state": {...}}`
- `200 {"ok": true, "applied": false, "reason": "lower_priority", "state": {...}}`
- `409 {"ok": false, "error": "paused", ...}` while paused
- `400 {ok:false, error, message}` for bad JSON, unknown fields, unknown animations (the valid list is included), out-of-range values, or speech over 240 chars; `405` wrong method; `404` unknown path.

```powershell
curl.exe -s http://127.0.0.1:7788/v1/pet/state
curl.exe -s -X POST http://127.0.0.1:7788/v1/pet/react -H "Content-Type: application/json" `
  -d '{\"animation\":\"celebrate\",\"speech\":\"All done!\",\"duration_ms\":6000,\"priority\":2}'
```

### Building the companion

The crate has no C/C++ dependencies; it needs a Rust toolchain and a linker. Either works:

- **MSVC**: Visual Studio Build Tools with the C++ workload, then `cargo build --release` with the default `stable-x86_64-pc-windows-msvc` toolchain.
- **GNU/MinGW** (used for the binary in `target/release`): a `*-pc-windows-gnu` Rust toolchain plus MinGW-w64 `gcc`/`ld` on `PATH`:

```powershell
$env:PATH = "<path-to-mingw64>\bin;$env:PATH"
$env:RUSTC = "$env:USERPROFILE\.rustup\toolchains\gnu\bin\rustc.exe"
cargo build --release
```

`Cargo.toml` uses `opt-level = "z"`, LTO, one codegen unit, `panic = "abort"`, and strips symbols. Verify the result:

```powershell
(Get-Item target\release\zoro.exe).Length      # 444416 bytes
cargo test                                       # 71 tests (61 companion + 10 launcher)
```

## The brain (`zoro-brain`)

Requires Python ≥ 3.11 with `fastapi`, `uvicorn`, `pydantic`, `httpx`, `pillow`, `openai` (see `brain/pyproject.toml`; `pip install -e ".[dev]"` from `brain/`).

```powershell
cd brain
python -m zoro_brain [--host 127.0.0.1] [--port 7790] [--companion http://127.0.0.1:7788] [--no-pet] [--workspace DIR]
                      [--voice] [--wake zoro] [--voice-once]
```

Environment variables:

| Variable | Default | Meaning |
| --- | --- | --- |
| `ZORO_BRAIN_HOST` / `ZORO_BRAIN_PORT` | `127.0.0.1` / `7790` | Where the brain API listens. |
| `ZORO_COMPANION_URL` | `http://127.0.0.1:7788` | Companion base URL. An explicitly empty value disables pet reactions. |
| `ZORO_NO_PET` | unset | `1` disables pet reactions (same as an empty `ZORO_COMPANION_URL` or `--no-pet`). |
| `OPENAI_API_KEY` | unset | Enables the real `openai` planner. Without it, only `sim` tasks run. Also works with a **Gemini API key** (see below). |
| `OPENAI_BASE_URL` | SDK default | Optional custom API base URL. Set to `https://generativelanguage.googleapis.com/v1beta/openai/` for Gemini. |
| `ZORO_MODEL` | `gpt-6.1-terra` | Model used by the planner. For Gemini, use e.g. `gemini-2.5-flash` or `gemini-2.5-pro`. |
| `ZORO_PLANNER` | `auto` | Default planner when a request says `auto`: `auto`, `sim`, or `openai`. |
| `ZORO_DESKTOP` | `auto` | Default desktop when a request says `auto`: `auto`, `sim`, or `live`. |
| `ZORO_PLANNER_TIMEOUT` | `120` | Upper bound in seconds for one planner call. |
| `ZORO_MAX_VERIFY_RETRIES` | `2` | Failed completion claims tolerated before a task ends `unverified` (so up to 3 claims). |
| `ZORO_EVENT_HISTORY` | `4000` | Events kept per session for WebSocket replay. |
| `ZORO_WORKSPACE` | current dir | Root for live-desktop file criteria; paths may not escape it (`--workspace` overrides). |
| `ZORO_STT_MODEL` | `gpt-4o-transcribe` | Speech-to-text model used by `/v1/voice*` and the voice loop. On a Gemini connection this falls back to `ZORO_MODEL` unless you set a `gemini*` model here. |
| `ZORO_STT_LANGUAGE` | auto-detect | Optional ISO-639-1 hint (e.g. `en`) for speech-to-text. |

### Running on Gemini

Zoro works with a **Google Gemini API key** through Gemini's OpenAI-compatible layer
([docs](https://aistudio.google.com/docs/openai)). Gemini's compat surface supports
`chat.completions` with function calling, vision and audio — but not the Responses API
that the OpenAI planner uses. Zoro detects a Gemini connection automatically (by base URL
or model name) and switches to a dedicated `GeminiPlanner` that mirrors the same
perceive → plan → gate → act → verify → report loop over `chat.completions`.

```powershell
$env:OPENAI_API_KEY = "YOUR_GEMINI_API_KEY"
$env:OPENAI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
$env:ZORO_MODEL = "gemini-2.5-flash"   # or gemini-2.5-pro
python -m zoro_brain
```

The Gemini planner offers the same function tools (`computer`, `report_done`, `ask_user`,
plus any MCP server tools), enforces `strict: true` schemas, caps actions at 10 per call,
and feeds screenshots back as `image_url` data URIs. Voice and auto-criteria work too:
`GeminiTranscriber` does speech-to-text through `chat.completions` `input_audio` (Gemini
has no `/audio/transcriptions` endpoint) and `GeminiCriteriaSuggester` proposes verifiable
file criteria through `chat.completions` JSON output. For a Gemini connection the STT model
defaults to your planner model (OpenAI transcription names like `gpt-4o-transcribe` do not
exist on Gemini); set `ZORO_STT_MODEL` to a `gemini*` model to override. `/health` always
reports the STT model the brain will actually use.

Verified live end-to-end with `gemini-2.5-flash`: a scripted sim task ran
`write notes.txt hello` → independent verification → `completed`; a real SAPI-spoken WAV
("Create a notes file called notes.txt with the word hello") transcribed back correctly;
and `auto_criteria` derived `file_equals notes.txt = hello` from the goal.

### Supported providers

Zoro detects the active connection's API surface (`zoro_brain/providers.py`) and routes to
the right planner, criteria suggester and — where the provider has one — speech-to-text:

| Provider | Detected by | Planner | STT (voice input) |
|---|---|---|---|
| **OpenAI** | default (`api.openai.com` or no base URL) | `OpenAIPlanner` (Responses API + `computer` tool) | yes (`audio.transcriptions`) |
| **Gemini** | base URL `generativelanguage.googleapis.com` or a `gemini*` model | `ChatCompletionsPlanner` | yes (`input_audio`) — see [Running on Gemini](#running-on-gemini) |
| **OpenRouter** | base URL `openrouter.ai` | `ChatCompletionsPlanner` | no |
| **Ollama / local** | base URL on `localhost` / `127.0.0.1` | `ChatCompletionsPlanner` | no |
| **Anthropic** | base URL `anthropic.com` or a `claude*` model | `AnthropicPlanner` (Messages API over httpx, no SDK) | no |
| **Demo** | `demo` connection / `sim` planner | `SimPlanner` | no (keyless, offline) |

`ChatCompletionsPlanner` is the provider-agnostic `chat.completions` planner (an alias of
`GeminiPlanner`) shared by Gemini, OpenRouter and Ollama/local. The Anthropic planner speaks
the Messages API (`tool_use` / `tool_result` blocks, base64 image screenshots, a top-level
`system` string). A local Ollama-style server needs no key — the brain supplies a placeholder.
Voice *input* is an OpenAI/Gemini feature; on the other providers Zoro still plans, gates,
acts and verifies, and the `/v1/voice*` HTTP endpoints keep working for those two.

```powershell
# OpenRouter
$env:OPENAI_API_KEY = "sk-or-..."; $env:OPENAI_BASE_URL = "https://openrouter.ai/api/v1"; $env:ZORO_MODEL = "openai/gpt-4o"
# Ollama (local, keyless)
$env:OPENAI_BASE_URL = "http://localhost:11434/v1"; $env:ZORO_MODEL = "llama3"
# Anthropic
$env:OPENAI_API_KEY = "sk-ant-..."; $env:OPENAI_BASE_URL = "https://api.anthropic.com"; $env:ZORO_MODEL = "claude-sonnet-4"
```

### How a task runs

1. **Plan (perceive + decide).** The planner receives the goal, criteria and environment description. The OpenAI planner uses the Responses API with the batched `computer` tool plus a strict `report_done(summary)` function; after every action batch it gets a fresh screenshot (`computer_call_output` with a downscaled PNG) and is chained with `previous_response_id`. A plain-text final answer with no tool calls is also treated as a completion claim.
2. **Validate.** Every proposed action is normalised and bounded (`validate_action`). Invalid actions are reported per action and never executed.
3. **Safety gate.** Before anything runs, the deterministic policy scans all typed text (including commands split across several `type` actions) and key chords, and the model's `pending_safety_checks` are collected. If anything is flagged, the whole batch is blocked and the task enters `awaiting_approval`: the pet shows `wait` with the reason, a `safety.approval_required` event is published, and nothing is executed until a human calls `POST /v1/sessions/{id}/approve`.
   - `approve` → actions execute; model safety checks are then acknowledged in the next `computer_call_output` (approved + actually executed only).
   - `deny` or timeout (`approval_timeout_seconds`, default 300 s) → actions are skipped, counted as denied, and the planner is explicitly told they were **not** executed.
   - Risky actions never run unconfirmed; timeout and denial can never execute them.
4. **Act.** Actions run in order on the desktop driver (`sim` or `live`); each result is recorded on the step and streamed as `action.result`.
5. **Verify.** A completion claim is checked by the independent verifier against the task's `success_criteria` on the real desktop/filesystem (never by trusting the model or the screenshot). Only `verified` (all criteria pass) makes the task `completed`, and the pet celebrates with the verified claim.
   - Failed claim → rejected, fed back to the planner with the failing criteria, up to `max_verify_retries` retries; if it still never passes, the task ends `unverified` (`error: "verification_failed"`), never `completed`.
   - No criteria at all → `unverifiable` → task ends `unverified` (`error: "no_criteria"`).
6. **Limits and cancellation.** `max_steps` (default 20, max 100), `max_seconds` (default 180; time spent waiting for approval does not count), `POST /v1/tasks/{id}/cancel` (works while running, verifying or waiting for approval), and `approval_timeout_seconds`.
7. **Pet narration.** `think` when starting or checking a claim → `work` while executing (speech = what it is doing) → `wait` with the reason when approval is needed → bare `idle` reset once a decision arrives → `celebrate` on verified completion, `oops` on failure or a rejected claim, `idle` "Stopped." on cancel. Every pet call is best-effort: a missing, paused, or slow companion never blocks or fails a task.

### Success criteria

```json
{"type": "file_exists",           "path": "report.txt"}
{"type": "file_absent",           "path": "old.txt"}
{"type": "file_contains",         "path": "report.txt", "text": "alpha beta"}
{"type": "file_not_contains",     "path": "report.txt", "text": "gamma"}
{"type": "file_equals",           "path": "report.txt", "text": "alpha beta"}
{"type": "terminal_output_contains", "text": "wrote report.txt"}
```

- `sim` plane: files live in memory; `terminal_output_contains` checks the simulated terminal transcript.
- `live` plane: file criteria are read from disk relative to the workspace root; paths that escape it (`..`, absolute paths outside) fail. `terminal_output_contains` cannot be satisfied on the live plane (the terminal is not captured), so prefer file criteria for live tasks.
- `file_contains` / `file_not_contains` / `file_equals` normalise line endings; `file_equals` also accepts a trailing-newline difference.

### Voice: hearing and speaking to Zoro

Zoro can take commands by voice: microphone → speech-to-text → task → the same safety gate, action and verification loop. Spoken commands arrive without hand-written success criteria, so the brain first asks the model for 1–4 independently checkable **file** criteria for the goal (`auto_criteria: true`). If the goal cannot be verified by checking files (for example "open Notepad" or "what is on my screen"), the task is refused with `400 criteria_required` instead of running unverified.

```powershell
cd E:\Projects\zoro\brain
python -m pip install sounddevice          # optional extra: python -m pip install -e ".[voice]"
$env:OPENAI_API_KEY = "sk-..."             # speech-to-text, criteria suggester and planner all need it
$env:ZORO_WORKSPACE = "E:\Projects\zoro"   # root the live file criteria are checked against
python -m zoro_brain --voice               # API + microphone loop in one process
# or, against an already running brain:
python -m zoro_brain.voice --wake zoro
```

- **Say "Zoro, create notes.txt with hello"** (wake word `zoro`, alias `zorro`; pass `--wake ""` to accept every utterance as a command). Saying only "Zoro" makes the pet show `listen` ("Yes?") and waits for the next utterance.
- **Spoken approvals.** When an action needs approval (e.g. typing `delete notes.txt`), the pet shows `wait` with the reason and the loop asks for an answer: say **"approve"**, **"deny"** or **"cancel"**. Negations win ("okay, don't do it" → deny) and unclear answers never approve — the loop asks again (up to 3 questions) and the approval stays pending. A denial is never executed; the disk is checked by the verifier as usual, so a task can end `unverified`, never falsely `completed`.
- **Following along.** The loop polls the task, prints status changes, and reports the outcome (`Done (verified): ...`, `Not verified: ...`, `Task cancelled.`). The pet reacts exactly as for API tasks (`think → work → waiting_approval → idle → celebrate/oops`); the loop additionally sends `listen` when it hears the wake word alone, `wait` "Please say approve, deny or cancel." for an unclear answer, and `oops` when a task cannot be created.
- **Microphone tuning.** `python -m zoro_brain.voice --devices` lists input devices; `python -m zoro_brain.voice --calibrate 2` records 2 s of ambient noise and prints a suggested `--threshold`. Endpointing is an energy VAD (default threshold 0.02 RMS; an utterance ends after 800 ms of silence, capped at `--max-seconds` 15 s, blips under 150 ms are ignored). Use `--device <index|name>` to pick a microphone and `--threshold` to tune it. `--once` / `--voice-once` handles one command (including its approval) and exits, for hotkey/script use.
- **Offline hearing (no API key).** `--offline` (on both `zoro-voice` and `zoro_brain --voice`) hears the wake word with **Windows local speech recognition** (`System.Speech.Recognition`, via `zoro_brain/wake_word.py`) instead of the brain's STT endpoint, so no `OPENAI_API_KEY` is needed to be heard. `/health` reports `offline_wake_available` so you can tell whether the local recognizer is usable on the machine. A planner connection is still required for the resulting task to run.
- **Push-to-talk.** `--ptt` switches the voice loop from always-on wake-word listening to push-to-talk: it idles until you press **Enter/Space**, records a single utterance, and treats the whole transcript as the command (no wake word). Combine with `--offline` for a fully keyless, on-demand voice input.

**HTTP voice endpoints** (raw `audio/wav` request body, 16-bit PCM WAV, ≤ 10 MB, ≤ 300 s):

| Method | Path | Description |
| --- | --- | --- |
| POST | `/v1/voice/transcribe?language=<iso>` | Speech-to-text only → `{transcript}` (normalised text). Errors: `400 invalid_audio`, `400 empty_transcript`, `413 audio_too_large`, `503 transcriber_unavailable`, `502 transcription_failed`, `504 transcription_failed`. |
| POST | `/v1/voice?wake=zoro&planner=auto&desktop=auto&language=` | Transcribe, match the wake word (omitted → the whole transcript is the command), then create a task with `auto_criteria: true` → `201 {transcript, goal, task, wake_matched: true}`. Wake word absent → `200 {transcript, wake_matched: false, goal: null, task: null}`; wake word with no command → `400 empty_command`. |

The brain needs `OPENAI_API_KEY` (or an injected transcriber); `/health` reports `voice_available` and `stt_model`. The companion needs no changes — the voice loop calls its normal `/v1/pet/react`.

### Task request (`POST /v1/tasks`)

Returns `201 {"task": TaskView}`; the task runs in the background.

```json
{
  "goal": "Append ' world' to notes.txt",                // required, 1..4000 chars
  "success_criteria": [ ... ],                            // up to 20; empty => claims end unverified (unless auto_criteria)
  "auto_criteria": false,                                 // true + empty criteria => the model proposes 1..4 file criteria first
  "planner": "auto",                                      // auto | sim | openai
  "desktop": "auto",                                      // auto | sim | live
  "sim_plan": [                                           // required for the sim planner; forbidden with planner=openai
    {"say": "Appending now.", "actions": [{"type": "type", "text": "append notes.txt  world"}, {"type": "keypress", "keys": ["enter"]}]},
    {"say": "All set.", "done": "Appended ' world' to notes.txt."}
  ],
  "initial_files": {"notes.txt": "hello"},                // sim plane only: <= 24 flat file names, <= 4000 chars each
  "max_steps": 20, "max_seconds": 180, "approval_timeout_seconds": 300,
  "metadata": {}
}
```

- `auto` planner: `sim` when `sim_plan` is present, otherwise `openai` when a key/factory is available, otherwise `503 planner_unavailable`. `ZORO_PLANNER` / `ZORO_DESKTOP` can force a default (`planner=sim` without a `sim_plan` is `400 missing_sim_plan`).
- `auto` desktop: `sim` for sim tasks, `live` on Windows for OpenAI tasks. `sim` planner + `live` desktop is rejected (`400 invalid_combination`); `openai` planner + `sim` desktop is allowed (useful for testing the planner loop without touching your screen).
- `auto_criteria: true` with empty `success_criteria` asks the model (Responses API, strict JSON schema) for 1–4 checkable file criteria (`file_exists`, `file_absent`, `file_contains`, `file_not_contains`, `file_equals`; relative workspace paths only, others are dropped). No key → `503 criteria_unavailable`; model proposes nothing → `400 criteria_required`; suggester call fails/times out → `502 criteria_failed`. Explicit `success_criteria` skips the suggester. The proposed criteria are stored on the task and returned as `success_criteria`.
- `sim_plan` turns: `say`, `actions`, `done` (completion claim), `pending_safety_checks` (`[{id, code, message}]`), or `fail` (simulated planner error). The sim terminal supports `write <file> <text>`, `append <file> <text>`, `delete|rm <file>`, `ls`, `cat <file>`, `echo <text>` — type the command, then press `enter`.
- Action types accepted from either planner: `click` (`button`: `left|right|wheel|back|forward`), `double_click`, `move`, `drag` (2–64 points), `scroll` (`scroll_x`, `scroll_y` in ±1000), `keypress` (1–8 key names), `type` (≤ 20000 chars), `wait`, `screenshot`.

`TaskView` fields: `id`, `session_id` (equal to the task id), `goal`, `status`, `planner`, `desktop`, `created_at`, `updated_at`, `finished_at`, `steps_used`, `max_steps`, `max_seconds`, `claim`, `verification` (`status`, `checks[]`, `summary`), `pending_approval`, `error`, `error_message`, `summary`, `stats`, `metadata`, `success_criteria`, `steps[]`.

Statuses: `queued → running → (awaiting_approval → running)* → verifying → completed | failed | cancelled | unverified`.
`stats` counts: `planner_turns`, `actions_proposed`, `actions_executed`, `actions_failed`, `actions_denied`, `approvals_requested`, `approvals_granted`, `verifications`, `verify_rejections`, `pet_reactions`.

### Brain API (`http://127.0.0.1:7790`)

| Method | Path | Description |
| --- | --- | --- |
| GET | `/health`, `/v1/health` | `{status:"ok", name:"zoro-brain", version, model, planner_available:{sim, openai}, companion_url, voice_available, stt_model}` |
| POST | `/v1/tasks` | Submit a task → `201 {task}` |
| GET | `/v1/tasks` | List tasks, newest first → `{tasks: [...]}` |
| GET | `/v1/tasks/{id}` | Task snapshot (`TaskView`), including steps, results, claim, verification and stats |
| POST | `/v1/tasks/{id}/cancel` | Cancel a running or waiting task → `TaskView` (`409 task_not_running` if already terminal) |
| POST | `/v1/tasks/{id}/question` | `{question_id, answer}` → `TaskView`. Answers a mid-task question the planner raised via its `ask_user` tool (see [Mid-task questions](#mid-task-questions)); `409 no_pending_question` / `question_mismatch` / `question_already_resolved` otherwise |
| POST | `/v1/tasks/{id}/undo` | Restore the workspace snapshot taken before a task's first file action → `{restored, deleted}` |
| POST | `/v1/sessions/{id}/approve` | `{approval_id, decision: "approve" \| "deny", note?}` → `TaskView` |
| GET | `/v1/perceive` | UIA snapshot of the foreground window → `{available, window_title, tree, node_count}` (`503` when UI Automation is unavailable) |
| POST | `/v1/voice/transcribe` | Raw WAV body → `{transcript}` (see [Voice](#voice-hearing-and-speaking-to-zoro)) |
| POST | `/v1/voice` | Raw WAV body → transcript + wake word + task (`201`) or ignored speech (`200`) |
| WS | `/v1/sessions/{id}?after=<seq>` | Replay events with `seq > after`, then stream live; ends with `stream.end` after the terminal event. Unknown session: an `error` message then close code `4404`. Send `{"type":"ping"}` to receive `pong`. |

Error bodies are always `{"ok": false, "error": "<code>", "message": "..."}` (validation failures also include `detail`). Codes: `400 validation_failed`, `400 invalid_combination`, `400 missing_sim_plan`, `400 criteria_required`, `400 invalid_audio`, `400 empty_transcript`, `400 empty_command`, `404 task_not_found`, `409 no_pending_approval`, `409 approval_mismatch`, `409 approval_already_resolved`, `409 no_pending_question`, `409 question_mismatch`, `409 question_already_resolved`, `409 task_not_running`, `413 audio_too_large`, `502 criteria_failed`, `502 transcription_failed`, `504 transcription_failed`, `503 planner_unavailable`, `503 desktop_unavailable`, `503 criteria_unavailable`, `503 transcriber_unavailable`.

Event types on the bus (`Event = {session_id, seq, ts, type, data}`):
`task.created`, `task.status` (`{status}`), `step.started` (`{index, say, actions, pending_safety_checks}`), `planner.say`, `safety.approval_required` (`{approval}`), `safety.approval_resolved` (`{approval_id, decision, note}`), `task.question` (`{question}` — the planner asked the human a mid-task question), `mcp.call` (`{tool, ok, detail}` — an MCP server tool was executed), `actions.skipped`, `action.result` (`{step, index, action, ok, detail}`), `verification.started`, `verification.result`, `pet.reaction` (`{animation, speech, applied}`), `task.completed`, `task.failed`, `task.cancelled`, `task.unverified` (each carrying `{task}`). The stream ends with a synthetic `stream.end` (`{reason}`) that repeats the terminal event's `seq`.

### Safety policy (`brain/zoro_brain/safety.py`)

Human approval is required when typed text matches any of these rules (case-insensitive; also matched across consecutive `type` actions so splitting a command into pieces does not evade the gate):

- **delete_command** — `rm`, `rmdir`, `del`, `delete`, `erase`, `rd`, `remove-item`, `ri`, `unlink` at a command position
- **format_drive** — `format X:`; **disk_wipe** — `diskpart`, `clear-disk`, `format-volume`, `initialize-disk`
- **power_state** — `shutdown`, `restart-computer`, `stop-computer`, `logoff`
- **registry_write** — `reg delete|add|import`
- **sql_drop** — `drop table|database|schema|index`, `truncate table`
- **git_force_push** — `git push ... --force|-f|--force-with-lease`
- **download_and_execute** — `curl|wget|iwr|irm|invoke-webrequest|invoke-restmethod ... | sh|bash|zsh|pwsh|powershell|cmd|iex|invoke-expression`
- **encoded_powershell** — `powershell|pwsh ... -enc|-encodedcommand`
- **raw_device_write** — `> /dev/sd*`, `> /dev/nvme*`, `> \\.\physicaldrive*`, `> X:\windows*`, `> X:\system32*`
- **chmod_wide** — `chmod [-R] 777`; **kill_all** — `taskkill ... /F`, `kill -9 -1`, `pkill -9`; **fork_bomb**; **bcd_edit** — `bcdedit`, `bootrec`, `vssadmin delete`

Dangerous key chords: `Win+R`, `Win+L`, `Win+X`, `Alt+F4`, `Ctrl+Alt+Delete` (aliases such as `meta`, `super`, `cmd`, `control` are normalised first).

Known limitations: mouse clicks are not semantically classified by the local policy (the OpenAI `computer` tool's own `pending_safety_checks` are routed into the same approval flow), and the rules are deliberately conservative — they can produce false positives (e.g. prose or code containing `delete` at the start of a line), which a human simply denies or approves.

### Extended capabilities

- **MCP servers** (`brain/zoro_brain/mcp.py`): Zoro can call tools exposed by [Model Context Protocol](https://modelcontextprotocol.io) servers over stdio (JSON-RPC 2.0, `Content-Length` framing). Configure servers with `ZORO_MCP_SERVERS` (a JSON array of `{name, command, args, env}`); each server's tools are offered to the OpenAI planner under unique `server__tool` names. A broken server is skipped without taking the planner down, and all servers are closed on shutdown. Executed calls publish an `mcp.call` event.
- **UI Automation perception** (`brain/zoro_brain/perception.py`): `GET /v1/perceive` walks the Windows UIA tree of the focused window and returns an indented `Name (#id) = value` summary (node/depth/character budgets; broken subtrees tolerated). The `uiautomation` package is imported lazily, so the brain still boots where it is missing (`503` from the endpoint).
- **Mid-task questions** (planner `ask_user` tool): when a goal is ambiguous the OpenAI planner can call `ask_user`, which pauses the task in `awaiting_question`, publishes a `task.question` event, and waits (up to `approval_timeout_seconds`) for `POST /v1/tasks/{id}/question`. On timeout the planner is told to continue with a stated assumption. Wrong ids and late answers return `409`.
- **Pet personality** (`src/personality.rs`): `ZORO_PERSONALITY` (`playful` | `calm` | `focused`, default `playful`) picks the pet's local wake/curious lines and its sleep/curiosity timings; the chosen personality is reported in the pet snapshot and `GET /health`.
- **Multi-language UI** (`brain/zoro_brain/i18n.py`): the setup and journal pages carry an English/German/French/Spanish catalog injected server-side; the client picks the language from `?lang=`, a saved preference, or the browser language.
- **Rotating logs** (`brain/zoro_brain/logging_setup.py`): the brain writes a size-capped rotating log (`1 MiB × 3` backups) at `<data_dir>/logs/zoro.log` plus console output; `--log-level` / `ZORO_LOG_LEVEL` set the level.
- **Local text-to-speech** (`brain/zoro_brain/sapi_tts.py`): see [Voice](#voice-hearing-and-speaking-to-zoro) — Windows SAPI speaks aloud with no API key.

## Testing and verification

```powershell
# Companion
cd E:\Projects\zoro
cargo test                    # 71 passed: 61 companion + 10 launcher

# Brain
cd E:\Projects\zoro\brain
python -m pytest              # 609 collected: 608 passed, 1 skipped (desktop-capture dependent)
```

What the brain suite covers:

- `tests/test_api.py` — full HTTP/WS flows on the sim plane: verified completion, every criterion type, false "done" claims rejected (3 claims → `unverified`, never `completed`), claim fixed after feedback, claims without criteria unverifiable, approval approve/deny/timeout, model `pending_safety_checks`, split typed command evasion, risky chords, safe actions never prompt, cancel while waiting/running, planner errors/exhausted/max steps/timeouts, invalid actions, broken pet client, request validation, WebSocket replay/`after`/ping-pong/live approval round-trip.
- `tests/test_openai_planner.py` — the OpenAI planner loop against a fake Responses client: tool schemas, `previous_response_id` chaining, screenshot payload, safety-check acknowledgement vs. denial, verification feedback loop, plain-text claims, transport/timeout/screenshot failures.
- `tests/test_units.py` — safety rules and chords, action validation, sim terminal and PNG screenshot, live-desktop key mapping/coordinate mapping/workspace confinement (and a real screenshot when an interactive desktop is available), verifier, event bus, companion HTTP client, settings.
- `tests/test_voice.py` — WAV helpers and validation, energy endpointing (pre-roll, silence cutoff, `max_ms` cap, blip rejection, flush), wake-word matching, spoken approval parsing (negations, cancel, unknown), `OpenAITranscriber` and `OpenAICriteriaSuggester` request shapes/errors/timeouts against fakes, criteria payload sanitising, `VoiceService`, `/v1/voice*` endpoints (400/503/200 ignored/201 task), `auto_criteria` errors and skip-when-supplied, the full hands-free `VoiceLoop` against the real ASGI app (command → task → spoken approval → verified `completed`; unclear answer then spoken denial → `unverified`, nothing executed; wake-word filtering; wake-only follow-up; task-creation failure cues), the **offline wake-word mode** (`_hear` uses a local listener and never touches the microphone; wake word still applied) and **push-to-talk** (trigger polling, idle-without-trigger, whole-utterance-as-command), plus `/health` reporting `offline_wake_available`.
- `tests/test_mcp.py` — the stdio MCP client against a real fake server: `initialize`/`tools/list`/`tools/call` handshake, unknown-tool and bad-framing errors, `unique_tool_name` sanitising/dedup, `McpManager` aggregation/dispatch and broken-server tolerance, `McpManager.from_settings`, and planner/orchestrator integration (tool calls emitted, executed, fed back as `function_call_output`, `mcp.call` events).
- `tests/test_questions.py` — the planner's `ask_user` tool: the task pauses in `awaiting_question` with the question visible, answers resume it, timeouts let the planner continue with a stated assumption, and wrong/late answers return `409`.
- `tests/test_perception.py` — the UIA formatter (indent, ids, values, truncation), lazy-import fallback, a fake-UIA tree walk with node/depth limits, and the `/v1/perceive` route (200/503).
- `tests/test_i18n.py` — catalog completeness across languages, translation/fallback, `resolve_language` precedence, embed-safe JSON, and the setup/journal pages' `data-i18n` hooks and served catalog.
- `tests/test_logging_setup.py` — rotating file handler writes under `<data_dir>/logs`, console-only fallback, idempotent reconfiguration, rotation on size, and console fallback on a broken log directory.
- `tests/test_sapi_tts.py` — the Windows SAPI speaker: speaks via a fake `win32com`, degrades when SAPI or `win32com` is missing, speaks fire-and-forget, and `VoiceLoop._say` routes through the speaker.
- `tests/test_gemini.py` — the Gemini planner (chat/completions surface): tool-call parsing (computer, report_done, ask_user), plain-text claims, action validation (cap + invalid filtering), assistant message cleaning, screenshot feedback with `image_url`, denial/verification-failure feedback, timeout and API error handling, tool schema offering, and MCP extra tools.
- `tests/test_gemini_voice.py` — the Gemini voice layer: `GeminiTranscriber` (input_audio request shape, language/prompt hints, timeout/empty/re-raise error codes), `GeminiCriteriaSuggester` (json_object response_format, workspace in the system prompt, markdown-fence stripping, invalid-criterion dropping), and `effective_stt_model` (Gemini falls back to the planner model; explicit `gemini*` STT wins; OpenAI unchanged).
- `tests/test_wake_word.py` — the offline wake word: the availability probe never raises, the PowerShell script builder (wake word + aliases + language), heard-line parsing, `UnavailableWakeWordListener`, and `WindowsSpeechListener.hear` against a fake subprocess runner (wake detection, non-wake skip, timeout, error wrapping) — no microphone required.
- `tests/test_providers.py` — provider detection: every provider (Gemini/OpenRouter/Ollama/Anthropic/OpenAI/demo) is identified by base URL or model, the `uses_chat_completions` / `is_anthropic` / `is_local` predicates, malformed/empty credentials never raise, and `ChatCompletionsPlanner is GeminiPlanner`.
- `tests/test_anthropic.py` — the Anthropic Messages-API adapter against a fake httpx client: planner tool-call parsing (computer/report_done/ask_user), action validation, non-200/timeout errors, screenshot `tool_result` + base64 image feedback, and the criteria suggester (no tools, workspace in the system prompt, fence stripping, `TimeoutError`).
- `tests/test_provider_routing.py` — the orchestrator routes each provider to the right planner: spy planners prove Anthropic→`AnthropicPlanner`, Gemini/OpenRouter/Ollama(keyless)→`ChatCompletionsPlanner`, OpenAI→`OpenAIPlanner`.

The brain was also exercised live against the real Rust companion on port 7788 (`smoke_live.py`): 28/28 checks — the companion displayed `wait` with "Okay to proceed? Typed text runs a delete command.", `celebrate` with "Done! Deleted notes.txt." after approval, and `oops` with "Not actually done - I checked. I won't say it's finished." for a rejected false claim. This smoke run passed again after the voice changes. Live voice checks without a key: `/health` reports `voice_available: false`, `/v1/voice/transcribe` returns `400 invalid_audio` for bad bodies and `503 transcriber_unavailable` for valid WAV, and the microphone is visible to `python -m zoro_brain.voice --devices` / `--calibrate` (capture works; transcription itself needs `OPENAI_API_KEY`).

A further live smoke ran the full HTTP loop keyless: `GET /health` returned `200` with `planner_available.sim: true`, `GET /v1/perceive` scanned the real desktop UIA tree (60 nodes), and a scripted `sim` task ran perceive → plan → gate → act → verify → report to `completed` with `verification.status: verified` and the proof "notes.txt contains 'hello'" — and an earlier variant that used an unsupported action was correctly left `failed` (never falsely `completed`) because independent verification caught it.

## Limitations and notes

- The companion is Windows-only (Win32 overlay + input APIs); the brain itself runs anywhere Python runs, but the `live` desktop driver is Windows-only. Use the `sim` plane on other platforms.
- Task records and the event history live in memory for the life of the brain process (bounded per-session history for replay). There is no persistence layer yet.
- The live driver synthesises input on the real desktop: only use it with a real `OPENAI_API_KEY` when you are ready for the model to act on screen, and keep `ZORO_WORKSPACE` pointed at the directory your file criteria should be checked against. Screen capture requires an unlocked, interactive desktop session.
- Real OpenAI calls were not exercised in this environment (no key); the planner, speech-to-text and criteria-suggester paths are covered by tests with fake clients and fail cleanly (`planner_unavailable` / `transcriber_unavailable` / `criteria_unavailable` without a key, `planner_error` / `transcription_failed` / `criteria_failed` on API failures).
- **Voice needs `OPENAI_API_KEY`**: without it `--voice` exits with a message and `/v1/voice*` returns `503 transcriber_unavailable`. Microphone capture additionally needs the optional `sounddevice` package (only the voice *client* uses it; the HTTP API accepts uploaded WAV, so a browser page or hotkey script can record instead).
- **Text-to-speech is local (Windows SAPI)**: with `--voice` the brain speaks its replies aloud through the Windows built-in SAPI voice (`zoro_brain/sapi_tts.py`) — no cloud call and no API key. Each utterance runs on a background thread so the voice loop never blocks, and SAPI failures degrade silently to console output. Toggle with `--say/--no-say` on `zoro-brain --voice` and `zoro-voice`. Zoro's replies also appear as text bubbles on the pet.
- **Spoken goals must leave a file result**: the criteria suggester only proposes file checks (`file_exists`, `file_absent`, `file_contains`, `file_not_contains`, `file_equals`) and only relative workspace paths. Goals with no file outcome are rejected with `400 criteria_required` rather than executed without verification. For live use set `ZORO_WORKSPACE` to the folder those files live in.
- **Wake word is matched on the transcript**, not by an always-on cloud wake engine: the voice loop records one utterance at a time with energy-based endpointing and then transcribes it; background speech that never contains "zoro" is transcribed and ignored (it still costs one transcription call).
- `terminal_output_contains` is only meaningful on the `sim` plane.
- The brain's safety gate is a strong guardrail, not a sandbox: it gates known-dangerous typed commands and chords, but semantic effects of arbitrary clicks/typing are ultimately reviewed by the human approving them.
