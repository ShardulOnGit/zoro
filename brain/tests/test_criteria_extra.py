"""Tier 2 verifier criteria: window title, running app, clipboard and directory listing."""

from __future__ import annotations

import asyncio

import pytest

from helpers import done_turn, sim_body, wait_task, write_file_turn
from zoro_brain.desktop import LiveDesktop, SimDesktop
from zoro_brain.models import Criterion
from zoro_brain.verify import verify_criteria


def _verify(driver, *criteria):
    parsed = [Criterion.model_validate(item) for item in criteria]
    return asyncio.run(verify_criteria(driver, parsed))


def _driver(**attrs) -> SimDesktop:
    driver = SimDesktop(initial_files=attrs.pop("files", None))
    for key, value in attrs.items():
        setattr(driver, key, value)
    return driver


# ---------------------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------------------


def test_new_criteria_validation():
    for raw in (
        {"type": "window_title_contains"},
        {"type": "window_title_contains", "text": "   "},
        {"type": "app_running", "text": ""},
        {"type": "clipboard_contains", "text": " "},
        {"type": "dir_contains", "text": "a.txt"},
        {"type": "dir_contains", "path": "docs"},
        {"type": "dir_contains", "path": "", "text": "a.txt"},
        {"type": "terminal_output_contains", "text": "  "},
        {"type": "terminal_output_contains"},
    ):
        with pytest.raises(Exception):
            Criterion.model_validate(raw)
    criterion = Criterion.model_validate(
        {"type": "dir_contains", "path": "docs", "text": "a.txt"}
    )
    assert criterion.describe() == "directory docs contains 'a.txt'"
    assert Criterion.model_validate(
        {"type": "window_title_contains", "text": "Zoro"}
    ).describe() == ("the active window title contains 'Zoro'")
    assert Criterion.model_validate(
        {"type": "app_running", "text": "notepad"}
    ).describe() == ("app 'notepad' is running")
    assert Criterion.model_validate(
        {"type": "clipboard_contains", "text": "hi"}
    ).describe() == ("clipboard contains 'hi'")


# ---------------------------------------------------------------------------------------
# Window title
# ---------------------------------------------------------------------------------------


def test_window_title_contains():
    ok = _verify(
        _driver(window_title_text="Untitled - Notepad"),
        {"type": "window_title_contains", "text": "Notepad"},
    )
    assert ok.status == "verified"
    assert ok.checks[0].detail == "window title contains 'Notepad'"

    bad = _verify(
        _driver(window_title_text="Zoro Dashboard"),
        {"type": "window_title_contains", "text": "Notepad"},
    )
    assert bad.status == "failed"
    assert "Zoro Dashboard" in bad.checks[0].detail

    # A driver that cannot report a title fails the criterion (never a free pass).
    class _NoTitle:
        pass

    missing = _verify(_NoTitle(), {"type": "window_title_contains", "text": "x"})
    assert missing.status == "failed"
    assert "not available" in missing.checks[0].detail


# ---------------------------------------------------------------------------------------
# Running app
# ---------------------------------------------------------------------------------------


def test_app_running_matches_with_or_without_exe():
    driver = _driver(running_apps={"Notepad.EXE", "explorer"})
    for name in ("notepad", "notepad.exe", "NOTEPAD.EXE"):
        result = _verify(driver, {"type": "app_running", "text": name})
        assert result.status == "verified", (name, result)
        assert result.checks[0].detail == f"{name} is running"
    missing = _verify(driver, {"type": "app_running", "text": "chrome"})
    assert missing.status == "failed"
    assert missing.checks[0].detail == "chrome is not running"

    class _NoProbe:
        pass

    assert _verify(_NoProbe(), {"type": "app_running", "text": "x"}).status == "failed"


# ---------------------------------------------------------------------------------------
# Clipboard
# ---------------------------------------------------------------------------------------


def test_clipboard_contains():
    driver = _driver(clipboard="Order #12345 confirmed")
    assert (
        _verify(driver, {"type": "clipboard_contains", "text": "12345"}).status
        == "verified"
    )
    failed = _verify(driver, {"type": "clipboard_contains", "text": "99999"})
    assert failed.status == "failed"
    # Matching is literal and case-sensitive, exactly like file_contains.
    assert (
        _verify(driver, {"type": "clipboard_contains", "text": "Order #12345"}).status
        == "verified"
    )
    assert (
        _verify(driver, {"type": "clipboard_contains", "text": "order #12345"}).status
        == "failed"
    )

    class _NoClipboard:
        async def clipboard_text(self):
            return None

    assert (
        _verify(_NoClipboard(), {"type": "clipboard_contains", "text": "x"}).status
        == "failed"
    )


# ---------------------------------------------------------------------------------------
# Directory listing
# ---------------------------------------------------------------------------------------


def test_dir_contains_exact_and_wildcard():
    driver = _driver(files={"notes.txt": "hi", "report.pdf": "pdf", "docs/a.txt": "a"})
    assert (
        _verify(
            driver, {"type": "dir_contains", "path": ".", "text": "notes.txt"}
        ).status
        == "verified"
    )
    # Wildcards match names in the directory.
    assert (
        _verify(driver, {"type": "dir_contains", "path": ".", "text": "*.pdf"}).status
        == "verified"
    )
    assert (
        _verify(driver, {"type": "dir_contains", "path": ".", "text": "*.docx"}).status
        == "failed"
    )
    # Nested directories list their own children, not the root.
    assert (
        _verify(
            driver, {"type": "dir_contains", "path": "docs", "text": "a.txt"}
        ).status
        == "verified"
    )
    assert (
        _verify(
            driver, {"type": "dir_contains", "path": "docs", "text": "notes.txt"}
        ).status
        == "failed"
    )
    # Partial names do not match (unless a wildcard is used).
    assert (
        _verify(driver, {"type": "dir_contains", "path": ".", "text": "note"}).status
        == "failed"
    )

    class _NoList:
        pass

    assert (
        _verify(_NoList(), {"type": "dir_contains", "path": ".", "text": "x"}).status
        == "failed"
    )


def test_live_desktop_list_dir_stays_inside_workspace(tmp_path):
    (tmp_path / "a.txt").write_text("a", encoding="utf-8")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "b.txt").write_text("b", encoding="utf-8")
    driver = LiveDesktop(workspace=tmp_path)
    entries = asyncio.run(driver.list_dir("."))
    assert sorted(entries) == ["a.txt", "sub"]
    nested = asyncio.run(driver.list_dir("sub"))
    assert nested == ["b.txt"]
    # Missing directories list as empty; escaping paths are rejected by the workspace guard.
    assert asyncio.run(driver.list_dir("nope")) == []
    from zoro_brain.desktop import PathOutsideWorkspace

    with pytest.raises(PathOutsideWorkspace):
        asyncio.run(driver.list_dir(".."))


# ---------------------------------------------------------------------------------------
# End-to-end through the orchestrator
# ---------------------------------------------------------------------------------------


def test_task_completes_with_window_title_criterion(make_client):
    client, _orch = make_client()
    body = sim_body(
        "Check the window",
        [done_turn("Looked at the window.")],
        success_criteria=[{"type": "window_title_contains", "text": "Sim Desktop"}],
    )
    created = client.post("/v1/tasks", json=body)
    assert created.status_code == 201, created.text
    task = wait_task(client, created.json()["task"]["id"])
    assert task["status"] == "completed"
    assert (
        task["verification"]["checks"][0]["detail"]
        == "window title contains 'Sim Desktop'"
    )


def test_task_unverified_when_new_criterion_fails(make_client):
    client, _orch = make_client()
    body = sim_body(
        "Check the window",
        [done_turn("Looked at the window.")],
        success_criteria=[{"type": "window_title_contains", "text": "Notepad"}],
        max_steps=1,
    )
    created = client.post("/v1/tasks", json=body)
    assert created.status_code == 201
    task = wait_task(client, created.json()["task"]["id"])
    # The single scripted turn claimed done; verification rejected it and there is no
    # further turn, so the task definitely must NOT be reported completed.
    assert task["status"] != "completed"
    assert task["verification"]["status"] == "failed"
    assert task["verification"]["checks"][0]["passed"] is False


def test_dir_contains_task_end_to_end(make_client):
    client, _orch = make_client()
    body = sim_body(
        "Write files",
        [write_file_turn("Writing", "write a.txt hi"), done_turn("Wrote a.txt.")],
        success_criteria=[{"type": "dir_contains", "path": ".", "text": "*.txt"}],
    )
    created = client.post("/v1/tasks", json=body)
    assert created.status_code == 201
    task = wait_task(client, created.json()["task"]["id"])
    assert task["status"] == "completed"
    assert task["verification"]["checks"][0]["passed"] is True
