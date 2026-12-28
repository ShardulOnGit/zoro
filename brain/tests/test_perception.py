"""UIA perception tests: pure formatter, lazy import fallback, fake UIA walk,
and the /v1/perceive route. No dependency on the real desktop."""

from __future__ import annotations

from zoro_brain import perception
from zoro_brain.perception import UiNode, format_tree


# ---- pure formatter -------------------------------------------------------------


def test_format_tree_indents_and_includes_ids_and_values() -> None:
    tree = [
        UiNode(
            name="Notes - Notepad",
            control_type="Window",
            children=(
                UiNode(
                    name="Text Editor",
                    control_type="Edit",
                    automation_id="1",
                    value="hello",
                ),
                UiNode(
                    name="Save",
                    control_type="Button",
                    automation_id="btnSave",
                ),
                UiNode(name="", control_type="Pane"),  # noise: unnamed Pane
            ),
        )
    ]
    text = format_tree(tree)
    lines = text.splitlines()
    assert lines[0] == "Notes - Notepad"
    assert "  Text Editor (#1) = hello" in text
    assert "  Save (#btnSave)" in text
    # An unnamed Pane is dropped, but a named one would be kept.
    assert not any(line.strip() == "Pane" for line in lines)


def test_format_tree_unnamed_noisy_nodes_get_bracketed_type() -> None:
    tree = [UiNode(name="", control_type="Edit", automation_id="x")]
    assert format_tree(tree) == "[Edit] (#x)"


def test_format_tree_truncates_long_output() -> None:
    nodes = [
        UiNode(name=f"Button number {i}", control_type="Button") for i in range(50)
    ]
    text = format_tree(nodes, max_chars=100)
    assert len(text) <= 100
    assert text.endswith("...")


# ---- lazy import / unavailable UIA ----------------------------------------------


def test_scan_returns_none_when_uia_missing(monkeypatch) -> None:
    monkeypatch.setattr(perception, "_load_uia", lambda: None)
    report = perception.scan_foreground()
    assert report is None
    described = perception.describe_foreground()
    assert described["available"] is False
    assert "uiautomation" in described["message"]


# ---- fake UIA module ---------------------------------------------------------------


class FakeControl:
    def __init__(
        self,
        name: str,
        control_type: str,
        automation_id: str | None = None,
        value: object = None,
        children: tuple["FakeControl", ...] = (),
        raises_on_value: bool = False,
    ) -> None:
        self.Name = name
        self.ControlTypeName = control_type
        self.AutomationId = automation_id
        self._value = value
        self._children = children
        self._raises_on_value = raises_on_value

    def GetValue(self):  # noqa: N802 - mirrors the uiautomation API
        if self._raises_on_value:
            raise RuntimeError("no value pattern")
        return self._value

    def GetChildren(self):  # noqa: N802
        return iter(self._children)

    def GetParentControl(self):  # noqa: N802
        return None


class FakeUia:
    def __init__(self, root: FakeControl) -> None:
        self._root = root

    def GetFocusedControl(self) -> FakeControl:
        return self._root


def test_scan_walks_fake_uia_tree_and_respects_limits() -> None:
    root = FakeControl(
        "My App",
        "Window",
        children=(
            FakeControl(
                "Main panel",
                "Pane",
                children=(
                    FakeControl("OK", "Button", automation_id="ok", value="OK"),
                    FakeControl(
                        "Crashy",
                        "Text",
                        raises_on_value=True,
                        children=(FakeControl("Deep", "Text"),),
                    ),
                ),
            ),
            FakeControl("Cancel", "Button"),
        ),
    )
    report = perception.scan_foreground(uia=FakeUia(root))
    assert report is not None
    assert report["window_title"] == "My App"
    assert "My App" in report["tree"]
    assert "OK (#ok) = OK" in report["tree"]
    assert "Crashy" in report["tree"]  # broken GetValue did not kill the walk
    assert "Deep" in report["tree"]
    assert "Cancel" in report["tree"]

    # Node cap is honoured: 3 nodes allowed -> at most 3 counted.
    tight = perception.scan_foreground(uia=FakeUia(root), max_nodes=3)
    assert tight is not None
    assert tight["node_count"] <= 3

    # Depth cap: depth 1 stops before grandchildren.
    shallow = perception.scan_foreground(uia=FakeUia(root), max_depth=1)
    assert shallow is not None
    assert "Deep Text" not in shallow["tree"]


def test_scan_returns_none_when_no_focused_control() -> None:
    class EmptyUia:
        def GetFocusedControl(self):
            return None

    assert perception.scan_foreground(uia=EmptyUia()) is None


# ---- API route -----------------------------------------------------------------------


def test_perceive_route_returns_report(make_client, monkeypatch) -> None:
    client, _ = make_client()
    fake_report = {
        "available": True,
        "window_title": "Demo Window",
        "tree": "Demo Window\n  Hello Button (#hello)",
        "node_count": 2,
    }
    monkeypatch.setattr(perception, "describe_foreground", lambda **_: fake_report)
    response = client.get("/v1/perceive")
    assert response.status_code == 200
    body = response.json()
    assert body["window_title"] == "Demo Window"
    assert body["node_count"] == 2
    assert "Hello Button" in body["tree"]


def test_perceive_route_503_when_unavailable(make_client, monkeypatch) -> None:
    client, _ = make_client()
    monkeypatch.setattr(
        perception,
        "describe_foreground",
        lambda **_: {
            "available": False,
            "window_title": None,
            "tree": "",
            "node_count": 0,
            "message": "UIA is unavailable.",
        },
    )
    response = client.get("/v1/perceive")
    assert response.status_code == 503
    assert response.json()["available"] is False
