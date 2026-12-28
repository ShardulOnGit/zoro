"""Command-line client for a running Zoro brain.

Examples::

    zoro-cli health
    zoro-cli ask "create notes.txt with hello"
    zoro-cli status task_abc123
    zoro-cli journal --limit 20
    zoro-cli undo task_abc123
    zoro-cli block banking.exe
    zoro-cli dnd on
    zoro-cli watch on
    zoro-cli routines

Exit codes: 0 success / verified completion, 1 task not verified or failed, 2 client or
API error (unreachable brain, bad arguments, refused request).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Callable, TextIO

import httpx

from .connections import default_data_dir

DEFAULT_URL = "http://127.0.0.1:7790"
TERMINAL_STATUSES = ("completed", "failed", "cancelled", "unverified")


class CliError(Exception):
    """A user-facing CLI failure with a process exit code."""

    def __init__(
        self, message: str, code: int = 2, *, status: int | None = None
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status


class _Context:
    def __init__(
        self,
        client: httpx.Client,
        *,
        token: str | None,
        out: Callable[[str], Any],
        err: Callable[[str], Any],
        input_fn: Callable[[str], str],
        interactive: bool,
    ) -> None:
        self.client = client
        self.token = token
        self.out = out
        self.err = err
        self.input_fn = input_fn
        self.interactive = interactive

    def request(self, method: str, path: str, **kwargs: Any) -> Any:
        headers = dict(kwargs.pop("headers", None) or {})
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        try:
            response = self.client.request(method, path, headers=headers, **kwargs)
        except httpx.HTTPError as exc:
            raise CliError(
                f"Could not reach the Zoro brain ({type(exc).__name__}: {exc}). "
                "Is it running? Check --url / ZORO_BRAIN_URL."
            ) from exc
        try:
            body = response.json()
        except ValueError:
            body = None
        if response.status_code >= 400:
            error = body.get("error") if isinstance(body, dict) else None
            message = body.get("message") if isinstance(body, dict) else None
            detail = message or (
                response.text.strip() or f"HTTP {response.status_code}"
            )
            label = error or f"http_{response.status_code}"
            raise CliError(
                f"{label}: {detail} ({response.status_code})",
                status=response.status_code,
            )
        if body is None:
            raise CliError(
                f"The brain returned a non-JSON response for {method} {path}."
            )
        return body

    def dump(self, value: Any) -> None:
        self.out(json.dumps(value, indent=2, ensure_ascii=False))


# ---------------------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------------------


def _fmt_policies(body: dict[str, Any]) -> list[str]:
    lines = [
        f"Do Not Disturb: {'ON' if body['dnd']['enabled'] else 'off'}"
        f" ({body['dnd']['start']}-{body['dnd']['end']}"
        f"{'' if body['dnd'].get('days') is None else ', days ' + str(body['dnd']['days'])})"
        f"{' - active now' if body.get('dnd_active') else ''}",
        f"Watch mode: {'ON' if body['watch_mode'] else 'off'}",
        f"Takeover guard: {'on' if body['takeover_on_input'] else 'OFF'}",
        f"Undo backups: {'on' if body['backups_enabled'] else 'OFF'}",
        "Blocked apps: "
        + (", ".join(body["blocked_apps"]) if body["blocked_apps"] else "(none)"),
    ]
    return lines


def _print_step(ctx: _Context, step: dict[str, Any]) -> None:
    say = step.get("say")
    ctx.out(f"Step {step.get('index', 1)}" + (f": {say}" if say else ""))
    for item in step.get("preview") or []:
        marker = "[BLOCKED] " if item.get("blocked") else ""
        risk = (
            " (needs approval: " + "; ".join(item["risk_reasons"]) + ")"
            if item.get("risk_reasons")
            else ""
        )
        ctx.out(f"  - {marker}{item.get('summary', item.get('action'))}{risk}")
    for result in step.get("results") or []:
        status = "ok" if result.get("ok") else "failed"
        ctx.out(f"  -> {status}: {result.get('detail')}")


def _print_result(ctx: _Context, task: dict[str, Any]) -> None:
    card = task.get("result_card") or {}
    verified = bool(card.get("verified"))
    ctx.out("")
    ctx.out(
        f"Status: {task.get('status')}"
        + (f" ({task.get('error')})" if task.get("error") else "")
        + (" - independently verified" if verified else "")
    )
    headline = card.get("headline") or task.get("summary") or task.get("error_message")
    if headline:
        ctx.out(str(headline))
    proof = card.get("proof") or []
    if proof:
        ctx.out("Proof:")
        for item in proof:
            ctx.out(
                f"  [{'PASS' if item.get('passed') else 'FAIL'}] "
                f"{item.get('description')} - {item.get('detail')}"
            )
    if card.get("steps_executed") is not None:
        ctx.out(f"Steps executed: {card.get('steps_executed')}")
    if task.get("undo_available"):
        ctx.out(f"Undo: available (`zoro-cli undo {task.get('id')}`)")
    elif task.get("undone_at"):
        ctx.out(f"Undone at {task.get('undone_at')}")
    if card.get("next_action"):
        ctx.out(f"Next: {card.get('next_action')}")


def _prompt_approval(
    ctx: _Context, args: argparse.Namespace, pending: dict[str, Any]
) -> str:
    ctx.out("")
    ctx.out(
        "Approval needed: " + str(pending.get("summary") or "Run the planned actions?")
    )
    for reason in pending.get("reasons") or []:
        ctx.out(f"  ! {reason}")
    for item in pending.get("actions") or []:
        ctx.out(f"  - {item.get('summary') or item}")
    for check in pending.get("checks") or []:
        label = check.get("message") or check.get("code") or check.get("id")
        ctx.out(f"  safety check: {label}")

    if getattr(args, "approve_all", False):
        ctx.out("Auto-approving (--approve-all).")
        return "approve"
    if not ctx.interactive:
        ctx.out("No interactive terminal: denying this request.")
        return "deny"
    nonce = str(pending.get("nonce") or "").strip()
    try:
        if nonce:
            entered = ctx.input_fn(
                f'Type the phrase "{nonce}" to approve (anything else denies): '
            )
            return (
                "approve" if entered.strip().casefold() == nonce.casefold() else "deny"
            )
        entered = ctx.input_fn("Approve? [y/N]: ")
    except EOFError:
        return "deny"
    return "approve" if entered.strip().casefold() in ("y", "yes") else "deny"


# ---------------------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------------------


def cmd_health(args: argparse.Namespace, ctx: _Context) -> int:
    body = ctx.request("GET", "/v1/health")
    if args.json:
        ctx.dump(body)
        return 0
    ctx.out(f"Zoro brain {body.get('version', '?')} - {body.get('status', '?')}")
    ctx.out(f"Model: {body.get('model') or '(not configured)'}")
    connection = body.get("active_connection")
    ctx.out(
        "Connection: "
        + (
            f"{connection} ({body.get('connection_kind')})"
            if connection
            else f"environment ({body.get('connection_kind') or 'none'})"
        )
    )
    planners = body.get("planner_available") or {}
    ctx.out(
        "Planner available: "
        + ", ".join(f"{k}={'yes' if v else 'no'}" for k, v in planners.items())
    )
    ctx.out(f"Voice available: {'yes' if body.get('voice_available') else 'no'}")
    return 0


def cmd_ask(args: argparse.Namespace, ctx: _Context) -> int:
    goal = " ".join(args.goal).strip()
    if not goal:
        raise CliError(
            'Give Zoro a goal, for example: zoro-cli ask "write notes.txt with hello"'
        )
    payload: dict[str, Any] = {"goal": goal, "auto_criteria": not args.no_auto_criteria}
    if args.watch is not None:
        payload["watch"] = args.watch
    if args.planner:
        payload["planner"] = args.planner
    if args.desktop:
        payload["desktop"] = args.desktop
    if args.max_steps is not None:
        payload["max_steps"] = args.max_steps
    if args.max_seconds is not None:
        payload["max_seconds"] = args.max_seconds
    created = ctx.request("POST", "/v1/tasks", json=payload)["task"]
    task_id = created["id"]
    if not args.json:
        ctx.out(f"Task {task_id} started: {created['goal']}")
    seen_steps = 0
    handled_approvals: set[str] = set()
    deadline = time.monotonic() + args.timeout
    while True:
        task = ctx.request("GET", f"/v1/tasks/{task_id}")
        steps = task.get("steps") or []
        while seen_steps < len(steps):
            step = steps[seen_steps]
            seen_steps += 1
            if not args.json:
                _print_step(ctx, step)
        if task["status"] in TERMINAL_STATUSES:
            break
        pending = task.get("pending_approval")
        if (
            task["status"] == "awaiting_approval"
            and isinstance(pending, dict)
            and pending.get("id")
        ):
            approval_id = str(pending["id"])
            if approval_id not in handled_approvals:
                handled_approvals.add(approval_id)
                decision = _prompt_approval(ctx, args, pending)
                body: dict[str, Any] = {
                    "approval_id": approval_id,
                    "decision": decision,
                }
                if decision == "approve":
                    if pending.get("nonce"):
                        body["nonce"] = pending["nonce"]
                    if pending.get("fingerprint"):
                        body["fingerprint"] = pending["fingerprint"]
                ctx.request(
                    "POST",
                    f"/v1/sessions/{task.get('session_id') or task_id}/approve",
                    json=body,
                )
                continue
            time.sleep(args.poll)
            continue
        if time.monotonic() > deadline:
            try:
                ctx.request("POST", f"/v1/tasks/{task_id}/cancel")
            except CliError:
                pass
            raise CliError(
                f"Timed out after {args.timeout:.0f}s waiting for task {task_id}; it was cancelled.",
                1,
            )
        time.sleep(args.poll)
    if args.json:
        ctx.dump(task)
    else:
        _print_result(ctx, task)
    card = task.get("result_card") or {}
    return 0 if task["status"] == "completed" and card.get("verified") else 1


def cmd_status(args: argparse.Namespace, ctx: _Context) -> int:
    task: dict[str, Any] | None = None
    try:
        task = ctx.request("GET", f"/v1/history/{args.task_id}")
    except CliError as exc:
        if exc.status not in (404, 503):
            raise
    if task is None:
        task = ctx.request("GET", f"/v1/tasks/{args.task_id}")
    if args.json:
        ctx.dump(task)
        return 0
    ctx.out(f"Task {task.get('id')}: {task.get('goal')}")
    for step in task.get("steps") or []:
        _print_step(ctx, step)
    _print_result(ctx, task)
    return 0


def cmd_journal(args: argparse.Namespace, ctx: _Context) -> int:
    params: dict[str, Any] = {"limit": args.limit}
    if args.status:
        params["status"] = args.status
    if args.query:
        params["q"] = args.query
    body = ctx.request("GET", "/v1/history", params=params)
    items = body.get("items") or []
    if args.json:
        ctx.dump(body)
        return 0
    ctx.out(f"{len(items)} of {body.get('total', len(items))} task(s)")
    for item in items:
        finished = item.get("finished_at") or item.get("created_at") or ""
        ctx.out(
            f"{item.get('id')}  {str(item.get('status')):<10}  {finished:<24}  {item.get('goal')}"
        )
    return 0


def cmd_undo(args: argparse.Namespace, ctx: _Context) -> int:
    body = ctx.request("POST", f"/v1/tasks/{args.task_id}/undo")
    if args.json:
        ctx.dump(body)
        return 0
    ctx.out(f"Undid task {body.get('task_id')} (backup {body.get('backup_id')}).")
    if body.get("restored_files"):
        ctx.out("Restored: " + ", ".join(body["restored_files"]))
    if body.get("removed_files"):
        ctx.out("Removed: " + ", ".join(body["removed_files"]))
    card = (body.get("task") or {}).get("result_card") or {}
    if card.get("headline"):
        ctx.out(str(card["headline"]))
    return 0


def cmd_policies(args: argparse.Namespace, ctx: _Context) -> int:
    body = ctx.request("GET", "/v1/policies")
    if args.json:
        ctx.dump(body)
        return 0
    for line in _fmt_policies(body):
        ctx.out(line)
    return 0


def _patch_policies(
    args: argparse.Namespace, ctx: _Context, patch: dict[str, Any]
) -> int:
    body = ctx.request("PATCH", "/v1/policies", json=patch)
    if args.json:
        ctx.dump(body)
        return 0
    for line in _fmt_policies(body):
        ctx.out(line)
    return 0


def cmd_block(args: argparse.Namespace, ctx: _Context) -> int:
    current = ctx.request("GET", "/v1/policies")
    apps = list(current.get("blocked_apps") or [])
    for name in args.apps:
        if name not in apps:
            apps.append(name)
    return _patch_policies(args, ctx, {"blocked_apps": apps})


def cmd_unblock(args: argparse.Namespace, ctx: _Context) -> int:
    current = ctx.request("GET", "/v1/policies")
    wanted = {name.strip().casefold().removesuffix(".exe") for name in args.apps}
    keep = [
        name
        for name in (current.get("blocked_apps") or [])
        if name.strip().casefold().removesuffix(".exe") not in wanted
    ]
    return _patch_policies(args, ctx, {"blocked_apps": keep})


def cmd_dnd(args: argparse.Namespace, ctx: _Context) -> int:
    current = ctx.request("GET", "/v1/policies")
    dnd = dict(current.get("dnd") or {})
    dnd["enabled"] = args.state == "on"
    return _patch_policies(args, ctx, {"dnd": dnd})


def cmd_watch(args: argparse.Namespace, ctx: _Context) -> int:
    return _patch_policies(args, ctx, {"watch_mode": args.state == "on"})


def cmd_routines(args: argparse.Namespace, ctx: _Context) -> int:
    body = ctx.request("GET", "/v1/routines")
    routines = body.get("routines") or []
    if args.json:
        ctx.dump(body)
        return 0
    if not routines:
        ctx.out("No scheduled routines.")
        return 0
    for routine in routines:
        state = "enabled" if routine.get("enabled") else "disabled"
        ctx.out(
            f"{routine.get('id')}  {state:<8}  next {routine.get('next_run_at') or '-'}  "
            f"{routine.get('name')}: {routine.get('goal')}"
        )
    return 0


def cmd_routine_run(args: argparse.Namespace, ctx: _Context) -> int:
    body = ctx.request("POST", f"/v1/routines/{args.routine_id}/run-now")
    if args.json:
        ctx.dump(body)
    else:
        ctx.out(f"Started task {body.get('task_id')} for routine {args.routine_id}.")
    return 0


def cmd_connections(args: argparse.Namespace, ctx: _Context) -> int:
    body = ctx.request("GET", "/v1/connections")
    if args.json:
        ctx.dump(body)
        return 0
    active = body.get("active_id")
    connections = body.get("connections") or []
    if not connections:
        ctx.out(
            "No connections saved. Using OPENAI_API_KEY from the environment if set,"
        )
        ctx.out("or open the setup page (zoro-cli setup-url) to add one.")
        return 0
    for item in connections:
        marker = "*" if item.get("id") == active else " "
        key = item.get("key_hint") or ("key saved" if item.get("has_key") else "no key")
        ctx.out(
            f"{marker} {item.get('id')}  {item.get('name')} [{item.get('kind')}] "
            f"{item.get('base_url') or ''} ({key})"
        )
    return 0


def cmd_setup_url(args: argparse.Namespace, ctx: _Context) -> int:
    base = str(ctx.client.base_url).rstrip("/")
    if ctx.token:
        ctx.out(f"{base}/ui/setup?token={ctx.token}")
    else:
        ctx.out(f"{base}/ui/setup")
    return 0


# ---------------------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------------------


def _add_json(parser: argparse.ArgumentParser) -> None:
    # SUPPRESS keeps a top-level ``zoro-cli --json <cmd>`` from being reset by the subparser.
    parser.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS, help="print raw JSON"
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="zoro-cli",
        description="Talk to a running Zoro brain (tasks, journal, undo, safety policies).",
    )
    parser.add_argument(
        "--url",
        default=os.environ.get("ZORO_BRAIN_URL") or DEFAULT_URL,
        help=f"brain base URL (default {DEFAULT_URL}, or ZORO_BRAIN_URL)",
    )
    parser.add_argument(
        "--token",
        default=None,
        help="brain auth token (default: ZORO_AUTH_TOKEN, then ZORO_TOKEN_FILE)",
    )
    parser.add_argument(
        "--token-file",
        default=os.environ.get("ZORO_TOKEN_FILE"),
        help="file containing the brain auth token",
    )
    parser.add_argument(
        "--json", action="store_true", help="print raw JSON where supported"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("health", help="show brain status, model and connection")
    _add_json(p)
    p.set_defaults(func=cmd_health)

    p = sub.add_parser("ask", help="give Zoro a goal and wait for the verified result")
    _add_json(p)
    p.add_argument("goal", nargs="+")
    p.add_argument("--watch", dest="watch", action="store_true", default=None)
    p.add_argument("--no-watch", dest="watch", action="store_false")
    p.add_argument("--planner", choices=["auto", "sim", "openai"])
    p.add_argument("--desktop", choices=["auto", "sim", "live"])
    p.add_argument("--max-steps", type=int, default=None)
    p.add_argument("--max-seconds", type=float, default=None)
    p.add_argument("--no-auto-criteria", action="store_true")
    p.add_argument(
        "--approve-all",
        action="store_true",
        help="approve every pending safety request without prompting (for scripts)",
    )
    p.add_argument(
        "--timeout", type=float, default=600.0, help="overall wait limit in seconds"
    )
    p.add_argument("--poll", type=float, default=0.2, help="poll interval in seconds")
    p.set_defaults(func=cmd_ask)

    p = sub.add_parser("status", help="show one task with its steps and proof")
    _add_json(p)
    p.add_argument("task_id")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("journal", help="list finished tasks from durable history")
    _add_json(p)
    p.add_argument("--limit", type=int, default=20)
    p.add_argument(
        "--status", choices=["completed", "unverified", "failed", "cancelled"]
    )
    p.add_argument("--query", "-q", default=None)
    p.set_defaults(func=cmd_journal)

    p = sub.add_parser("undo", help="restore the workspace backup of a finished task")
    _add_json(p)
    p.add_argument("task_id")
    p.set_defaults(func=cmd_undo)

    p = sub.add_parser(
        "policies", help="show blocklist, DND, Watch mode and backup settings"
    )
    _add_json(p)
    p.set_defaults(func=cmd_policies)

    p = sub.add_parser("block", help="add apps to the blocklist (e.g. banking.exe)")
    _add_json(p)
    p.add_argument("apps", nargs="+")
    p.set_defaults(func=cmd_block)

    p = sub.add_parser("unblock", help="remove apps from the blocklist")
    _add_json(p)
    p.add_argument("apps", nargs="+")
    p.set_defaults(func=cmd_unblock)

    p = sub.add_parser("dnd", help="turn Do Not Disturb on or off (keeps the schedule)")
    _add_json(p)
    p.add_argument("state", choices=["on", "off"])
    p.set_defaults(func=cmd_dnd)

    p = sub.add_parser("watch", help="turn Watch mode on or off")
    _add_json(p)
    p.add_argument("state", choices=["on", "off"])
    p.set_defaults(func=cmd_watch)

    p = sub.add_parser("routines", help="list scheduled routines")
    _add_json(p)
    p.set_defaults(func=cmd_routines)

    p = sub.add_parser("routine-run", help="run a scheduled routine now")
    _add_json(p)
    p.add_argument("routine_id")
    p.set_defaults(func=cmd_routine_run)

    p = sub.add_parser("connections", help="list saved model connections")
    _add_json(p)
    p.set_defaults(func=cmd_connections)

    p = sub.add_parser("setup-url", help="print the browser URL for the setup page")
    p.set_defaults(func=cmd_setup_url)
    return parser


def _resolve_token(args: argparse.Namespace) -> str | None:
    for candidate in (args.token, os.environ.get("ZORO_AUTH_TOKEN")):
        if candidate and str(candidate).strip():
            return str(candidate).strip()
    token_file = args.token_file
    if not token_file:
        try:
            default_file = Path(default_data_dir()) / "token.txt"
        except Exception:  # noqa: BLE001 - no data dir guess available
            default_file = None
        if default_file is not None and default_file.is_file():
            token_file = str(default_file)
    if token_file:
        try:
            token = Path(token_file).read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise CliError(f"Could not read token file {token_file!r}: {exc}") from exc
        if token:
            return token
    return None


def main(
    argv: list[str] | None = None,
    *,
    client: httpx.Client | None = None,
    out: Callable[[str], Any] | None = None,
    err: Callable[[str], Any] | None = None,
    input_fn: Callable[[str], str] | None = None,
    interactive: bool | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    stdout = stdout or sys.stdout
    stderr = stderr or sys.stderr
    out = out or (lambda message: print(message, file=stdout, flush=True))
    err = err or (lambda message: print(message, file=stderr, flush=True))
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)
    if interactive is None:
        interactive = (
            bool(getattr(stdout, "isatty", lambda: False)()) and input_fn is None
        )
    if input_fn is None:
        input_fn = input
    owns_client = client is None
    if client is None:
        client = httpx.Client(base_url=args.url, timeout=60.0)
    try:
        token = _resolve_token(args)
        ctx = _Context(
            client,
            token=token,
            out=out,
            err=err,
            input_fn=input_fn,
            interactive=interactive,
        )
        return int(args.func(args, ctx))
    except CliError as exc:
        err(f"zoro-cli: {exc.message}")
        return exc.code
    except KeyboardInterrupt:
        err("zoro-cli: interrupted")
        return 130
    finally:
        if owns_client:
            client.close()


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
