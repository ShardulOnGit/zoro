"""UIA perception: summarise the accessibility tree of the foreground window.

The live desktop plane already gives the planner screenshots; this module adds
a text view of what the planner is looking at, built from the Windows UI
Automation tree via the ``uiautomation`` package (comtypes COM wrapper).

Public surface::

    UiNode                       one accessibility node
    format_tree(nodes)           indent/sanitise nodes for the planner prompt
    scan_foreground(...)         walk the real UIA tree (None when unavailable)
    describe_foreground(...)     same, JSON-friendly dict for the API

The ``uiautomation`` import is lazy so the brain still boots (and the unit
tests still run) on machines where the package is missing.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

MAX_NODES = 60
MAX_DEPTH = 4
MAX_TEXT_CHARS = 4_000
MAX_NAME_CHARS = 120
MAX_VALUE_CHARS = 200

# UIA control types that carry no information for the planner when unnamed.
# Real UIA reports names like "PaneControl" / "GroupControl"; bare names cover
# the pywinauto/COM variants.
_NOISE_CONTROL_TYPES = frozenset(
    {
        "Pane",
        "PaneControl",
        "Group",
        "GroupControl",
        "Custom",
        "Thumb",
    }
)


@dataclass(frozen=True)
class UiNode:
    """One accessibility node from the UIA tree."""

    name: str
    control_type: str
    automation_id: str | None = None
    value: str | None = None
    children: tuple["UiNode", ...] = field(default_factory=tuple)


def _load_uia() -> Any | None:
    """Import ``uiautomation`` lazily; None when it is not installed."""
    try:
        import uiautomation  # type: ignore[import-not-found]
    except Exception:  # pragma: no cover - depends on the host machine
        return None
    return uiautomation


def _clean(text: str | None, limit: int) -> str | None:
    if text is None:
        return None
    cleaned = " ".join(str(text).split())
    if not cleaned:
        return None
    return cleaned[:limit]


def format_tree(nodes: list[UiNode], *, max_chars: int = MAX_TEXT_CHARS) -> str:
    """Render nodes as indented ``Name (#id) = value`` lines.

    Pure function: unit tested without any UIA dependency. Empty-name nodes of
    noisy control types are skipped; the rendered text is truncated to the
    character budget so the planner prompt stays sane.
    """
    lines: list[str] = []

    def walk(nodes: list[UiNode], depth: int) -> None:
        for node in nodes:
            show = bool(node.name) or node.control_type not in _NOISE_CONTROL_TYPES
            if show:
                parts: list[str] = []
                if node.name:
                    parts.append(node.name)
                else:
                    parts.append(f"[{node.control_type}]")
                if node.automation_id:
                    parts.append(f"(#{node.automation_id})")
                if node.value:
                    parts.append(f"= {node.value}")
                lines.append("  " * depth + " ".join(parts))
            walk(list(node.children), depth + 1)

    walk(nodes, 0)
    text = "\n".join(lines)
    if len(text) > max_chars:
        text = text[: max_chars - 3].rstrip() + "..."
    return text


def _build_node(
    control: Any,
    *,
    depth: int,
    max_depth: int,
    max_nodes: int,
    counter: list[int],
) -> UiNode | None:
    """Convert one ``uiautomation.Control`` into a :class:`UiNode`."""
    if counter[0] >= max_nodes:
        return None
    counter[0] += 1
    name = _clean(getattr(control, "Name", None), MAX_NAME_CHARS) or ""
    control_type = _clean(getattr(control, "ControlTypeName", None), 40) or "Control"
    automation_id = _clean(getattr(control, "AutomationId", None), 80)
    value: str | None = None
    try:
        raw = control.GetValue()
        if isinstance(raw, str):
            value = _clean(raw, MAX_VALUE_CHARS)
    except Exception:
        value = None
    children: list[UiNode] = []
    if depth < max_depth:
        try:
            for child in control.GetChildren():
                if counter[0] >= max_nodes:
                    break
                node = _build_node(
                    child,
                    depth=depth + 1,
                    max_depth=max_depth,
                    max_nodes=max_nodes,
                    counter=counter,
                )
                if node is not None:
                    children.append(node)
        except Exception:
            pass  # a broken subtree must not kill the whole scan
    return UiNode(
        name=name,
        control_type=control_type,
        automation_id=automation_id,
        value=value,
        children=tuple(children),
    )


def _foreground_window_title(uia: Any) -> str | None:
    """Top-level window title of the focused control, if UIA can climb to one."""
    try:
        focused = uia.GetFocusedControl()
    except Exception:
        return None
    if focused is None:
        return None
    control = focused
    for _ in range(10):
        try:
            parent = control.GetParentControl()
        except Exception:
            break
        if parent is None:
            break
        control = parent
    try:
        if control.ControlTypeName in ("Window", "Pane") and _clean(
            control.Name, MAX_NAME_CHARS
        ):
            return _clean(control.Name, MAX_NAME_CHARS)
    except Exception:
        return None
    return None


def scan_foreground(
    *,
    max_nodes: int = MAX_NODES,
    max_depth: int = MAX_DEPTH,
    uia: Any | None = None,
) -> dict[str, Any] | None:
    """Walk the real UIA tree of the focused window.

    Returns ``{"window_title": str | None, "tree": str, "node_count": int}`` or
    None when UIA is unavailable (package missing / no accessible desktop).
    """
    if uia is None:
        uia = _load_uia()
    if uia is None:
        return None
    try:
        focused = uia.GetFocusedControl()
    except Exception:
        return None
    if focused is None:
        return None
    counter = [0]
    root = _build_node(
        focused, depth=0, max_depth=max_depth, max_nodes=max_nodes, counter=counter
    )
    if root is None:
        return None
    tree = format_tree([root])
    return {
        "window_title": _foreground_window_title(uia),
        "tree": tree,
        "node_count": counter[0],
    }


def describe_foreground(**kwargs: Any) -> dict[str, Any] | None:
    """API-shaped wrapper: always a dict (or a clear error payload) for routes."""
    report = scan_foreground(**kwargs)
    if report is None:
        return {
            "available": False,
            "window_title": None,
            "tree": "",
            "node_count": 0,
            "message": (
                "UI Automation is unavailable (the uiautomation package is not "
                "installed, or the desktop has no accessible window)."
            ),
        }
    return {"available": True, **report}
