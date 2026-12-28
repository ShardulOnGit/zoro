"""Deterministic safety gate: decides which proposed actions need human approval.

This gate is intentionally independent from the planner model. It runs on the flattened,
validated action list *before* anything touches the desktop. Anything it flags turns into a
pending approval that blocks execution until a human approves or denies it.

Covered by policy:
  * typed text containing destructive shell / SQL / git commands (also across multiple
    consecutive ``type`` actions, so splitting a command into pieces does not evade it)
  * dangerous key chords (Win+R, Win+L, Alt+F4, Ctrl+Alt+Delete)

Not covered (documented limitation): the semantic effect of mouse clicks. A click is never
auto-classified; the OpenAI ``computer`` tool's own pending safety checks are routed into
the same approval flow and shown to the reviewer alongside policy findings.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable, Sequence


@dataclass(frozen=True)
class RiskFinding:
    rule: str
    reason: str
    action_index: int


# (rule, compiled pattern, human reason)
_TEXT_RULES: tuple[tuple[str, re.Pattern[str], str], ...] = tuple(
    (rule, re.compile(pattern), reason)
    for rule, pattern, reason in [
        (
            "delete_command",
            r"(?im)(?:^|[;&|]\s*|\b(?:sudo|runas)\s+)(?:rm|rmdir|del|delete|erase|rd|remove-item|ri|unlink|sdelete|shred)\b",
            "typed text runs a delete command",
        ),
        (
            "shell_launch",
            r"(?im)(?:^|[;&|]\s*)(?:start(?:\s+\"\"?)?\s+)?(?:(?:cmd(?:\.exe)?|powershell(?:\.exe)?|pwsh(?:\.exe)?|wt(?:\.exe)?|windowsterminal(?:\.exe)?|regedit(?:\.exe)?|mmc(?:\.exe)?|wsl(?:\.exe)?|bash(?:\.exe)?)(?:\s|$)|%comspec%(?:\s|$))",
            "typed text launches a shell or system tool",
        ),
        ("format_drive", r"(?i)\bformat\s+[a-z]:", "typed text formats a drive"),
        (
            "disk_wipe",
            r"(?i)\b(diskpart|clear-disk|format-volume|initialize-disk)\b",
            "typed text wipes or repartitions a disk",
        ),
        (
            "power_state",
            r"(?i)\b(shutdown|restart-computer|stop-computer|logoff)\b",
            "typed text shuts down or restarts the machine",
        ),
        (
            "registry_write",
            r"(?i)\breg\s+(delete|add|import)\b",
            "typed text modifies the registry",
        ),
        (
            "sql_drop",
            r"(?i)\b(drop\s+(table|database|schema|index)|truncate\s+table)\b",
            "typed text drops or truncates database objects",
        ),
        (
            "git_force_push",
            r"(?i)\bgit\s+push\b[^\n]*(--force|\s-f\b|--force-with-lease)",
            "typed text force-pushes git history",
        ),
        (
            "download_and_execute",
            r"(?i)\b(curl|wget|iwr|irm|invoke-webrequest|invoke-restmethod)\b[^\n|]*\|\s*(sh|bash|zsh|pwsh|powershell|cmd|iex|invoke-expression)\b",
            "typed text pipes a download into a shell",
        ),
        (
            "encoded_powershell",
            r"(?i)\b(powershell|pwsh)\b[^\n]*-enc(?:odedcommand)?\b",
            "typed text runs an encoded PowerShell command",
        ),
        (
            "raw_device_write",
            r"(?i)>\s*(/dev/sd[a-z]|/dev/nvme|\\\\\.\\physicaldrive|[a-z]:\\(windows|system32))",
            "typed text overwrites a raw device or system directory",
        ),
        (
            "chmod_wide",
            r"(?i)\bchmod\s+(?:-[a-z]*r[a-z]*\s+)?777\b",
            "typed text opens permissions to everyone",
        ),
        (
            "kill_all",
            r"(?i)\b(taskkill\b[^\n]*\/f\b|kill\s+-9\s+-1\b|pkill\s+-9\b)",
            "typed text kills processes",
        ),
        ("fork_bomb", r":\(\)\s*\{\s*:\|:&\s*\}", "typed text is a fork bomb"),
        (
            "bcd_edit",
            r"(?i)\b(bcdedit|bootrec|vssadmin\s+delete)\b",
            "typed text modifies boot or shadow copies",
        ),
    ]
)

_ALIASES = {
    "control": "ctrl",
    "ctl": "ctrl",
    "return": "enter",
    "esc": "escape",
    "del": "delete",
    "meta": "win",
    "cmd": "win",
    "command": "win",
    "super": "win",
    "windows": "win",
    "option": "alt",
    "pgup": "pageup",
    "pgdn": "pagedown",
    "page_up": "pageup",
    "page_down": "pagedown",
    "arrowup": "up",
    "arrowdown": "down",
    "arrowleft": "left",
    "arrowright": "right",
}

RISKY_CHORDS: tuple[tuple[frozenset[str], str], ...] = (
    (frozenset({"win", "r"}), "opens the Windows Run dialog (Win+R)"),
    (frozenset({"win", "l"}), "locks the workstation (Win+L)"),
    (frozenset({"alt", "f4"}), "closes the active window (Alt+F4)"),
    (frozenset({"ctrl", "alt", "delete"}), "sends Ctrl+Alt+Delete"),
    (frozenset({"win", "x"}), "opens the Windows system menu (Win+X)"),
)


def normalize_key(key: str) -> str:
    lowered = key.strip().lower()
    return _ALIASES.get(lowered, lowered)


def _chord(keys: Iterable[str]) -> frozenset[str]:
    return frozenset(normalize_key(k) for k in keys if str(k).strip())


_SHELL_WRAPPER = re.compile(
    r"""(?ix)
    (?:
        (?:start\s+(?:"")?\s+)?
        (?:\bcmd(?:\.exe)?|%comspec%)\s+/[ck]
      | (?:start\s+(?:"")?\s+)?
        \b(?:powershell|pwsh)(?:\.exe)?\s+(?:-[a-z]+\s+)*?-(?:c|command)
    )\s+
    """
)

_QUOTED = re.compile(r"""["']([^"']*)["']""")


def text_variants(text: str) -> list[str]:
    """The typed text plus variants with shell wrappers and quoting peeled off.

    ``cmd /c del x``, ``cmd /c "rd /s /q C:\\Users"`` and
    ``powershell -c "Remove-Item x -Recurse"`` all reduce to their inner command so the
    destructive-command rules see them exactly as if typed at a bare prompt.
    """
    variants: list[str] = [text]
    current = text
    for _ in range(5):
        peeled = _SHELL_WRAPPER.sub(" ", current)
        peeled = _QUOTED.sub(r" \1 ", peeled)
        peeled = " ".join(peeled.split())
        if peeled == current or not peeled:
            break
        variants.append(peeled)
        current = peeled
    return variants


def check_text(text: str, action_index: int = 0) -> list[RiskFinding]:
    findings: list[RiskFinding] = []
    if not text:
        return findings
    variants = text_variants(text)
    for rule, pattern, reason in _TEXT_RULES:
        if any(pattern.search(variant) for variant in variants):
            findings.append(
                RiskFinding(rule=rule, reason=reason, action_index=action_index)
            )
    return findings


def check_keypress(keys: Sequence[str], action_index: int = 0) -> list[RiskFinding]:
    chord = _chord(keys)
    findings: list[RiskFinding] = []
    for risky, reason in RISKY_CHORDS:
        if chord == risky:
            findings.append(
                RiskFinding(rule="key_chord", reason=reason, action_index=action_index)
            )
    return findings


def assess_actions(actions: Sequence[dict[str, Any]]) -> list[RiskFinding]:
    """Return every risk finding for a normalized action list (empty list = safe to run)."""
    findings: list[RiskFinding] = []
    typed: list[str] = []
    first_type_index: int | None = None
    for index, action in enumerate(actions):
        kind = action.get("type")
        if kind == "type":
            text = action.get("text") or ""
            if first_type_index is None:
                first_type_index = index
            typed.append(text)
            findings.extend(check_text(text, index))
        elif kind == "keypress":
            findings.extend(check_keypress(action.get("keys") or [], index))
    if len(typed) > 1:
        # A command split across several `type` actions must not evade the gate.
        combined_findings = check_text("".join(typed), first_type_index or 0)
        combined_findings += check_text(" ".join(typed), first_type_index or 0)
        seen = {f.rule for f in findings}
        for finding in combined_findings:
            if finding.rule not in seen:
                seen.add(finding.rule)
                findings.append(finding)
    return findings


def blocked_app_hits(text: str, blocked_apps: Sequence[str]) -> list[str]:
    """Names from ``blocked_apps`` mentioned in ``text`` (case-insensitive, word-bounded).

    ``.exe`` is optional on both sides: blocking ``banking`` also matches ``banking.exe``.
    """
    hits: list[str] = []
    if not text or not blocked_apps:
        return hits
    folded = text.casefold()
    for raw in blocked_apps:
        name = str(raw).strip()
        key = name.casefold()
        if key.endswith(".exe"):
            key = key[:-4]
        if not key:
            continue
        pattern = r"(?<![a-z0-9_])" + re.escape(key) + r"(?:\.exe)?(?![a-z0-9_])"
        if re.search(pattern, folded) and name not in hits:
            hits.append(name)
    return hits


def blocked_actions_hits(
    actions: Sequence[dict[str, Any]], blocked_apps: Sequence[str]
) -> list[str]:
    """Blocked app names referenced by the batch's typed text (including split typing)."""
    if not blocked_apps:
        return []
    typed = [str(a.get("text") or "") for a in actions if a.get("type") == "type"]
    if not typed:
        return []
    hits: list[str] = []
    for candidate in (typed, [" ".join(typed)], ["".join(typed)]):
        for hit in blocked_app_hits(" ".join(candidate) if isinstance(candidate, list) else candidate, blocked_apps):
            if hit not in hits:
                hits.append(hit)
    return hits


def _short(text: str, limit: int = 80) -> str:
    flat = " ".join(text.split())
    if len(flat) <= limit:
        return flat
    return flat[: limit - 3] + "..."


def describe_action(action: dict[str, Any]) -> str:
    kind = action.get("type", "?")
    if kind == "type":
        text = action.get("text") or ""
        return f'type {len(text)} chars: "{_short(text)}"'
    if kind == "keypress":
        return "press " + "+".join(str(k) for k in action.get("keys") or [])
    if kind == "click":
        return f"click {action.get('button', 'left')} at ({action.get('x')}, {action.get('y')})"
    if kind == "double_click":
        return f"double-click at ({action.get('x')}, {action.get('y')})"
    if kind == "move":
        return f"move pointer to ({action.get('x')}, {action.get('y')})"
    if kind == "drag":
        path = action.get("path") or []
        if path:
            return f"drag from ({path[0]['x']}, {path[0]['y']}) to ({path[-1]['x']}, {path[-1]['y']})"
        return "drag"
    if kind == "scroll":
        return f"scroll ({action.get('scroll_x', 0)}, {action.get('scroll_y', 0)}) at ({action.get('x')}, {action.get('y')})"
    if kind == "wait":
        return "wait"
    if kind == "screenshot":
        return "take screenshot"
    return f"{kind} action"


def summarize_actions(actions: Sequence[dict[str, Any]]) -> list[str]:
    return [describe_action(a) for a in actions]


def approval_speech(
    findings: Sequence[RiskFinding], action_count: int, checks: int = 0
) -> str:
    """Short line the pet says while waiting for a human decision."""
    if findings:
        reason = findings[0].reason
    elif checks:
        reason = "the model flagged a safety check"
    else:
        reason = f"{action_count} action(s) need review"
    line = f"Okay to proceed? {reason[0].upper()}{reason[1:]}."
    return _short(line, 200)
