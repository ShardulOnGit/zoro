# Zoro

Zoro is a lightweight pixel-art desktop pet that sits on your Windows desktop and acts as the face of a Skydive-style desktop-agent backend.

- **Companion** (`zoro.exe`, native Rust, no runtime): a small cat overlay that reacts to you (hover, typing, idle) and to an agent (think, work, wait for approval, celebrate, oops), with a localhost HTTP + WebSocket API. Single 444 KB executable, system DLLs only, ~12.5 MB working set, 0 ms CPU while idle.
- **Brain** (`zoro-brain`, Python/FastAPI): a streaming task orchestrator that follows the loop **perceive → plan → safety gate → act → verify → report**. It drives the desktop through the OpenAI Responses `computer` tool (or a deterministic `sim` plane for keyless tests and demos), blocks risky actions on explicit human approval, and never reports a task as `completed` unless independent verification passes every success criterion.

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
| `src/` | Rust companion: overlay window, sprite/animation engine, local reaction rules, HTTP/WS API |
| `Cargo.toml`, `Cargo.lock` | companion build (dependencies: `windows-sys`, `serde`, `serde_json`) |
| `target/release/zoro.exe` | release build of the companion |
| `brain/zoro_brain/` | Python brain package (`config`, `models`, `events`, `companion`, `safety`, `desktop`, `verify`, `planner`, `orchestrator`, `app`, `__main__`) |
| `brain/tests/` | pytest suite (205 passed, 2 environment-skipped) |
| `brain/pyproject.toml` | brain package metadata / dependencies |

## Quick start

```powershell
# 1. Start the pet (no console window when launched alone)
E:\Projects\zoro\target\release\zoro.exe

# 2. Start the brain (another terminal)
cd E:\Projects\zoro\brain
$env:OPENAI_API_KEY = "sk-..."          # only needed for real (non-sim) tasks
python -m zoro_brain                    # http://127.0.0.1:7790  (docs at /docs)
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
cargo test                                       # 39 tests
```

## The brain (`zoro-brain`)

Requires Python ≥ 3.11 with `fastapi`, `uvicorn`, `pydantic`, `httpx`, `pillow`, `openai` (see `brain/pyproject.toml`; `pip install -e ".[dev]"` from `brain/`).

```powershell
cd brain
python -m zoro_brain [--host 127.0.0.1] [--port 7790] [--companion http://127.0.0.1:7788] [--no-pet] [--workspace DIR]
```

Environment variables:

| Variable | Default | Meaning |
| --- | --- | --- |
| `ZORO_BRAIN_HOST` / `ZORO_BRAIN_PORT` | `127.0.0.1` / `7790` | Where the brain API listens. |
| `ZORO_COMPANION_URL` | `http://127.0.0.1:7788` | Companion base URL. An explicitly empty value disables pet reactions. |
| `ZORO_NO_PET` | unset | `1` disables pet reactions (same as an empty `ZORO_COMPANION_URL` or `--no-pet`). |
| `OPENAI_API_KEY` | unset | Enables the real `openai` planner. Without it, only `sim` tasks run. |
| `OPENAI_BASE_URL` | SDK default | Optional custom API base URL. |
| `ZORO_MODEL` | `gpt-6.1-terra` | Responses model used with the `computer` tool. |
| `ZORO_PLANNER` | `auto` | Default planner when a request says `auto`: `auto`, `sim`, or `openai`. |
| `ZORO_DESKTOP` | `auto` | Default desktop when a request says `auto`: `auto`, `sim`, or `live`. |
| `ZORO_PLANNER_TIMEOUT` | `120` | Upper bound in seconds for one planner call. |
| `ZORO_MAX_VERIFY_RETRIES` | `2` | Failed completion claims tolerated before a task ends `unverified` (so up to 3 claims). |
| `ZORO_EVENT_HISTORY` | `4000` | Events kept per session for WebSocket replay. |
| `ZORO_WORKSPACE` | current dir | Root for live-desktop file criteria; paths may not escape it (`--workspace` overrides). |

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

### Task request (`POST /v1/tasks`)

Returns `201 {"task": TaskView}`; the task runs in the background.

```json
{
  "goal": "Append ' world' to notes.txt",                // required, 1..4000 chars
  "success_criteria": [ ... ],                            // up to 20; empty => claims end unverified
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
- `sim_plan` turns: `say`, `actions`, `done` (completion claim), `pending_safety_checks` (`[{id, code, message}]`), or `fail` (simulated planner error). The sim terminal supports `write <file> <text>`, `append <file> <text>`, `delete|rm <file>`, `ls`, `cat <file>`, `echo <text>` — type the command, then press `enter`.
- Action types accepted from either planner: `click` (`button`: `left|right|wheel|back|forward`), `double_click`, `move`, `drag` (2–64 points), `scroll` (`scroll_x`, `scroll_y` in ±1000), `keypress` (1–8 key names), `type` (≤ 20000 chars), `wait`, `screenshot`.

`TaskView` fields: `id`, `session_id` (equal to the task id), `goal`, `status`, `planner`, `desktop`, `created_at`, `updated_at`, `finished_at`, `steps_used`, `max_steps`, `max_seconds`, `claim`, `verification` (`status`, `checks[]`, `summary`), `pending_approval`, `error`, `error_message`, `summary`, `stats`, `metadata`, `steps[]`.

Statuses: `queued → running → (awaiting_approval → running)* → verifying → completed | failed | cancelled | unverified`.
`stats` counts: `planner_turns`, `actions_proposed`, `actions_executed`, `actions_failed`, `actions_denied`, `approvals_requested`, `approvals_granted`, `verifications`, `verify_rejections`, `pet_reactions`.

### Brain API (`http://127.0.0.1:7790`)

| Method | Path | Description |
| --- | --- | --- |
| GET | `/health`, `/v1/health` | `{status:"ok", name:"zoro-brain", version, model, planner_available:{sim, openai}, companion_url}` |
| POST | `/v1/tasks` | Submit a task → `201 {task}` |
| GET | `/v1/tasks` | List tasks, newest first → `{tasks: [...]}` |
| GET | `/v1/tasks/{id}` | Task snapshot (`TaskView`), including steps, results, claim, verification and stats |
| POST | `/v1/tasks/{id}/cancel` | Cancel a running or waiting task → `TaskView` (`409 task_not_running` if already terminal) |
| POST | `/v1/sessions/{id}/approve` | `{approval_id, decision: "approve" \| "deny", note?}` → `TaskView` |
| WS | `/v1/sessions/{id}?after=<seq>` | Replay events with `seq > after`, then stream live; ends with `stream.end` after the terminal event. Unknown session: an `error` message then close code `4404`. Send `{"type":"ping"}` to receive `pong`. |

Error bodies are always `{"ok": false, "error": "<code>", "message": "..."}` (validation failures also include `detail`). Codes: `400 validation_failed`, `400 invalid_combination`, `400 missing_sim_plan`, `404 task_not_found`, `409 no_pending_approval`, `409 approval_mismatch`, `409 approval_already_resolved`, `409 task_not_running`, `503 planner_unavailable`, `503 desktop_unavailable`.

Event types on the bus (`Event = {session_id, seq, ts, type, data}`):
`task.created`, `task.status` (`{status}`), `step.started` (`{index, say, actions, pending_safety_checks}`), `planner.say`, `safety.approval_required` (`{approval}`), `safety.approval_resolved` (`{approval_id, decision, note}`), `actions.skipped`, `action.result` (`{step, index, action, ok, detail}`), `verification.started`, `verification.result`, `pet.reaction` (`{animation, speech, applied}`), `task.completed`, `task.failed`, `task.cancelled`, `task.unverified` (each carrying `{task}`). The stream ends with a synthetic `stream.end` (`{reason}`) that repeats the terminal event's `seq`.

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

## Testing and verification

```powershell
# Companion
cd E:\Projects\zoro
cargo test                    # 39 passed

# Brain
cd E:\Projects\zoro\brain
python -m pytest              # 205 passed, 2 skipped (platform/desktop-dependent checks)
```

What the brain suite covers:

- `tests/test_api.py` — full HTTP/WS flows on the sim plane: verified completion, every criterion type, false "done" claims rejected (3 claims → `unverified`, never `completed`), claim fixed after feedback, claims without criteria unverifiable, approval approve/deny/timeout, model `pending_safety_checks`, split typed command evasion, risky chords, safe actions never prompt, cancel while waiting/running, planner errors/exhausted/max steps/timeouts, invalid actions, broken pet client, request validation, WebSocket replay/`after`/ping-pong/live approval round-trip.
- `tests/test_openai_planner.py` — the OpenAI planner loop against a fake Responses client: tool schemas, `previous_response_id` chaining, screenshot payload, safety-check acknowledgement vs. denial, verification feedback loop, plain-text claims, transport/timeout/screenshot failures.
- `tests/test_units.py` — safety rules and chords, action validation, sim terminal and PNG screenshot, live-desktop key mapping/coordinate mapping/workspace confinement (and a real screenshot when an interactive desktop is available), verifier, event bus, companion HTTP client, settings.

The brain was also exercised live against the real Rust companion on port 7788 (`smoke_live.py`): 28/28 checks — the companion displayed `wait` with "Okay to proceed? Typed text runs a delete command.", `celebrate` with "Done! Deleted notes.txt." after approval, and `oops` with "Not actually done - I checked. I won't say it's finished." for a rejected false claim.

## Limitations and notes

- The companion is Windows-only (Win32 overlay + input APIs); the brain itself runs anywhere Python runs, but the `live` desktop driver is Windows-only. Use the `sim` plane on other platforms.
- Task records and the event history live in memory for the life of the brain process (bounded per-session history for replay). There is no persistence layer yet.
- The live driver synthesises input on the real desktop: only use it with a real `OPENAI_API_KEY` when you are ready for the model to act on screen, and keep `ZORO_WORKSPACE` pointed at the directory your file criteria should be checked against. Screen capture requires an unlocked, interactive desktop session.
- Real OpenAI calls were not exercised in this environment (no key); that path is covered by tests with a fake Responses client and fails cleanly (`planner_unavailable` without a key, `planner_error` on API failures).
- `terminal_output_contains` is only meaningful on the `sim` plane.
- The brain's safety gate is a strong guardrail, not a sandbox: it gates known-dangerous typed commands and chords, but semantic effects of arbitrary clicks/typing are ultimately reviewed by the human approving them.
