"""Independent verifier: checks declared success criteria against the real world state.

The planner's completion claim is never trusted on its own. Each criterion is evaluated
against the desktop plane's actual files / terminal output. No criteria means the claim is
"unverifiable" (never reported as completed), so a task can never end in a false "done".
"""

from __future__ import annotations

import fnmatch
import hashlib
from typing import Any, Sequence

from .desktop import PathOutsideWorkspace
from .filescan import normalize_text
from .models import Criterion, VerificationCheck, VerificationResult


def _normalize(text: str) -> str:
    return normalize_text(text)


def _short(text: str, limit: int = 80) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 3] + "..."


async def _check_one(driver: Any, criterion: Criterion) -> VerificationCheck:
    kind = criterion.type
    path = criterion.path or ""
    text = criterion.text if criterion.text is not None else ""
    expected = _normalize(text)
    passed = False
    detail = ""

    try:
        if kind in ("file_exists", "file_absent"):
            exists = await driver.file_exists(path)
            if kind == "file_exists":
                passed, detail = exists, ("file exists" if exists else "file not found")
            else:
                passed, detail = (
                    (not exists),
                    ("file is absent" if not exists else "file still exists"),
                )
        elif kind in (
            "file_contains",
            "file_not_contains",
            "file_equals",
            "file_sha256",
        ):
            if kind == "file_sha256":
                expected_digest = text.strip().lower()
                digest_method = getattr(driver, "file_sha256", None)
                if digest_method is not None:
                    actual = await digest_method(path)
                else:
                    raw_text = await driver.read_text(path)
                    actual = (
                        None
                        if raw_text is None
                        else hashlib.sha256(raw_text.encode("utf-8")).hexdigest()
                    )
                if actual is None:
                    passed, detail = False, "file not found"
                else:
                    passed = actual.lower() == expected_digest
                    detail = (
                        "sha256 matches"
                        if passed
                        else f"sha256 is {actual[:16]}... (expected {expected_digest[:16]}...)"
                    )
            else:
                # Prefer streaming driver methods so arbitrarily large files are checked in
                # full; fall back to read_text for third-party/test drivers that only
                # implement the original read_text protocol.
                contains_method = getattr(driver, "file_contains", None)
                equals_method = getattr(driver, "file_equals", None)
                if kind == "file_equals" and equals_method is not None:
                    matched = await equals_method(path, expected)
                    if matched is None:
                        passed, detail = False, "file not found"
                    else:
                        passed = bool(matched)
                        detail = (
                            "content matches"
                            if passed
                            else f"content differs from expected text {_short(expected)!r}"
                        )
                elif kind != "file_equals" and contains_method is not None:
                    found = await contains_method(path, expected)
                    if found is None:
                        passed, detail = False, "file not found"
                    elif kind == "file_contains":
                        passed = bool(found)
                        detail = (
                            f"contains {_short(expected)!r}"
                            if passed
                            else f"does not contain {_short(expected)!r}"
                        )
                    else:
                        passed = not bool(found)
                        detail = (
                            f"does not contain {_short(expected)!r}"
                            if passed
                            else f"unexpectedly contains {_short(expected)!r}"
                        )
                else:
                    content = await driver.read_text(path)
                    if content is None:
                        passed, detail = False, "file not found"
                    else:
                        content = _normalize(content)
                        if kind == "file_contains":
                            passed = expected in content
                            detail = (
                                f"contains {_short(expected)!r}"
                                if passed
                                else f"does not contain {_short(expected)!r}"
                            )
                        elif kind == "file_not_contains":
                            passed = expected not in content
                            detail = (
                                f"does not contain {_short(expected)!r}"
                                if passed
                                else f"unexpectedly contains {_short(expected)!r}"
                            )
                        else:
                            passed = content == expected or content.rstrip(
                                "\n"
                            ) == expected.rstrip("\n")
                            detail = (
                                "content matches"
                                if passed
                                else f"content differs from expected text {_short(expected)!r}"
                            )
        elif kind == "terminal_output_contains":
            output = await driver.terminal_text()
            if output is None:
                passed, detail = (
                    False,
                    "terminal capture is not available on this desktop driver",
                )
            else:
                passed = expected in _normalize(output)
                detail = (
                    f"output contains {_short(expected)!r}"
                    if passed
                    else f"output does not contain {_short(expected)!r}"
                )
        elif kind == "window_title_contains":
            getter = getattr(driver, "window_title", None)
            title = await getter() if getter is not None else None
            if title is None:
                passed, detail = (
                    False,
                    "the active window title is not available on this desktop driver",
                )
            else:
                passed = expected in _normalize(title)
                detail = (
                    f"window title contains {_short(text)!r}"
                    if passed
                    else f"window title is {_short(title)!r}"
                )
        elif kind == "app_running":
            probe = getattr(driver, "app_running", None)
            running = await probe(text.strip()) if probe is not None else None
            if running is None:
                passed, detail = (
                    False,
                    "process detection is not available on this desktop driver",
                )
            else:
                passed = bool(running)
                detail = (
                    f"{text.strip()} is running"
                    if passed
                    else f"{text.strip()} is not running"
                )
        elif kind == "clipboard_contains":
            getter = getattr(driver, "clipboard_text", None)
            content = await getter() if getter is not None else None
            if content is None:
                passed, detail = (
                    False,
                    "clipboard contents are not available on this desktop driver",
                )
            else:
                passed = expected in _normalize(content)
                detail = (
                    f"clipboard contains {_short(text)!r}"
                    if passed
                    else f"clipboard does not contain {_short(text)!r}"
                )
        elif kind == "dir_contains":
            lister = getattr(driver, "list_dir", None)
            if lister is None:
                passed, detail = (
                    False,
                    "directory listing is not available on this desktop driver",
                )
            else:
                entries = await lister(path)
                if entries is None:
                    passed, detail = False, f"could not list directory {path}"
                else:
                    wanted = text.strip()
                    if any(ch in wanted for ch in "*?["):
                        passed = any(
                            fnmatch.fnmatchcase(name.casefold(), wanted.casefold())
                            for name in entries
                        )
                    else:
                        passed = any(
                            name.casefold() == wanted.casefold() for name in entries
                        )
                    shown = ", ".join(entries[:8]) + (" ..." if len(entries) > 8 else "")
                    detail = (
                        f"directory {path} contains {wanted!r}"
                        if passed
                        else f"{wanted!r} not found in {path} ({shown or 'empty'})"
                    )
        else:  # pragma: no cover - CriterionType is a closed Literal
            passed, detail = False, f"unsupported criterion type: {kind}"
    except PathOutsideWorkspace:
        passed, detail = False, "path is outside the workspace"
    except Exception as exc:  # noqa: BLE001 - a broken check is a failed check, never a pass
        passed, detail = (
            False,
            f"error evaluating criterion: {type(exc).__name__}: {exc}",
        )

    return VerificationCheck(
        criterion=criterion,
        description=criterion.describe(),
        passed=passed,
        detail=detail,
    )


async def verify_criteria(
    driver: Any, criteria: Sequence[Criterion]
) -> VerificationResult:
    """Evaluate every criterion against ``driver``. Independent from the planner."""
    if not criteria:
        return VerificationResult(
            status="unverifiable",
            checks=[],
            summary="No success criteria were provided, so completion cannot be independently verified.",
        )
    checks: list[VerificationCheck] = []
    for criterion in criteria:
        checks.append(await _check_one(driver, criterion))
    total = len(checks)
    passed = sum(1 for c in checks if c.passed)
    if passed == total:
        return VerificationResult(
            status="verified", checks=checks, summary=f"All {total} criteria verified."
        )
    failed_bits = [f"{c.description} ({c.detail})" for c in checks if not c.passed]
    return VerificationResult(
        status="failed",
        checks=checks,
        summary=f"{passed}/{total} criteria verified; failed: "
        + "; ".join(failed_bits),
    )
