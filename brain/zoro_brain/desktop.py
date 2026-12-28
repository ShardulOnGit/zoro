"""Desktop planes: action validation, the deterministic simulation driver, and the live
Windows driver (screenshots via Pillow, input via Win32 ``SendInput``/``mouse_event``).

Both drivers expose the same small surface used by the orchestrator and the verifier:

    execute(action) -> ActionResult
    screenshot() -> bytes (PNG)
    file_exists(path) -> bool          (raises PathOutsideWorkspace for escaping paths)
    read_text(path) -> str | None
    terminal_text() -> str | None      (None when the plane has no terminal)
    describe() -> str
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import os
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .backups import apply_snapshot, snapshot_tree
from .filescan import normalize_text, stream_contains, stream_equals, stream_sha256
from .models import ALLOWED_ACTION_TYPES
from .safety import normalize_key

MAX_COORD = 100_000
MAX_TEXT_CHARS = 20_000
MAX_KEYS = 8
MAX_DRAG_POINTS = 64


class DesktopError(RuntimeError):
    """Raised when the desktop plane cannot perform an operation at all."""


class _ActionCancelled(Exception):
    """Internal: the action was stopped by cancel()/emergency stop."""


class PathOutsideWorkspace(Exception):
    """A file criterion pointed outside the workspace root."""


@dataclass
class ActionResult:
    ok: bool
    detail: str


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _coord(raw: dict[str, Any], name: str) -> tuple[int | None, str | None]:
    value = raw.get(name)
    if not _is_int(value):
        return None, f"`{name}` must be an integer"
    if abs(value) > MAX_COORD:
        return None, f"`{name}` is out of range"
    return int(value), None


def _keys_opt(raw: dict[str, Any]) -> tuple[list[str] | None, str | None]:
    keys = raw.get("keys")
    if keys is None:
        return None, None
    if (
        not isinstance(keys, list)
        or len(keys) > MAX_KEYS
        or not all(isinstance(k, str) and k.strip() for k in keys)
    ):
        return None, "`keys` must be a list of non-empty key names"
    return [k.strip() for k in keys], None


def validate_action(raw: Any) -> tuple[dict[str, Any] | None, str | None]:
    """Validate one raw action from a planner. Returns ``(normalized, None)`` or ``(None, error)``."""
    if not isinstance(raw, dict):
        return None, "action must be a JSON object"
    kind = raw.get("type")
    if not isinstance(kind, str) or kind not in ALLOWED_ACTION_TYPES:
        return None, f"unsupported action type: {kind!r}"

    if kind in ("click", "double_click", "move"):
        out: dict[str, Any] = {"type": kind}
        for axis in ("x", "y"):
            value, err = _coord(raw, axis)
            if err:
                return None, err
            out[axis] = value
        if kind == "click":
            button = raw.get("button", "left")
            if button not in ("left", "right", "wheel", "back", "forward"):
                return None, f"unsupported mouse button: {button!r}"
            out["button"] = "left" if button == "wheel" else button
        keys, err = _keys_opt(raw)
        if err:
            return None, err
        if keys:
            out["keys"] = keys
        return out, None

    if kind == "drag":
        path = raw.get("path")
        if not isinstance(path, list) or not (2 <= len(path) <= MAX_DRAG_POINTS):
            return None, f"`path` must be a list of 2..{MAX_DRAG_POINTS} points"
        points: list[dict[str, int]] = []
        for point in path:
            if (
                not isinstance(point, dict)
                or not _is_int(point.get("x"))
                or not _is_int(point.get("y"))
            ):
                return (
                    None,
                    "every drag point must be an object with integer `x` and `y`",
                )
            if abs(point["x"]) > MAX_COORD or abs(point["y"]) > MAX_COORD:
                return None, "drag point is out of range"
            points.append({"x": int(point["x"]), "y": int(point["y"])})
        out = {"type": "drag", "path": points}
        keys, err = _keys_opt(raw)
        if err:
            return None, err
        if keys:
            out["keys"] = keys
        return out, None

    if kind == "scroll":
        out = {"type": "scroll"}
        for axis in ("x", "y"):
            value, err = _coord(raw, axis)
            if err:
                return None, err
            out[axis] = value
        for axis in ("scroll_x", "scroll_y"):
            value = raw.get(axis, 0)
            if not _is_int(value) or abs(value) > 1000:
                return None, f"`{axis}` must be an integer between -1000 and 1000"
            out[axis] = int(value)
        keys, err = _keys_opt(raw)
        if err:
            return None, err
        if keys:
            out["keys"] = keys
        return out, None

    if kind == "keypress":
        keys = raw.get("keys")
        if (
            not isinstance(keys, list)
            or not (1 <= len(keys) <= MAX_KEYS)
            or not all(isinstance(k, str) and 0 < len(k.strip()) <= 32 for k in keys)
        ):
            return None, f"`keys` must be a list of 1..{MAX_KEYS} non-empty key names"
        return {"type": "keypress", "keys": [k.strip() for k in keys]}, None

    if kind == "type":
        text = raw.get("text")
        if not isinstance(text, str):
            return None, "`text` must be a string"
        if len(text) > MAX_TEXT_CHARS:
            return None, f"`text` exceeds {MAX_TEXT_CHARS} characters"
        return {"type": "type", "text": text}, None

    # wait, screenshot
    return {"type": kind}, None


# --------------------------------------------------------------------------------------
# Simulation plane
# --------------------------------------------------------------------------------------

_SIM_NAME_RE = re.compile(r"^[^/\\:*?\"<>|\x00]+$")
_SIM_WRITE_RE = re.compile(r"^write\s+(\S+)(?:\s(.*))?$", re.IGNORECASE | re.DOTALL)
_SIM_APPEND_RE = re.compile(r"^append\s+(\S+)(?:\s(.*))?$", re.IGNORECASE | re.DOTALL)
_SIM_DELETE_RE = re.compile(r"^(?:delete|rm)\s+(\S+)\s*$", re.IGNORECASE)
_SIM_CAT_RE = re.compile(r"^cat\s+(\S+)\s*$", re.IGNORECASE)
_SIM_ECHO_RE = re.compile(r"^echo(?:\s(.*))?$", re.IGNORECASE | re.DOTALL)

SIM_COMMAND_HELP = (
    "simulated Windows desktop with a terminal; supported terminal commands: "
    "`write <file> <text>` (replace file), `append <file> <text>` (append text), "
    "`delete <file>`, `ls`, `cat <file>`, `echo <text>`. Type a command then press Enter."
)


def _sim_name_ok(name: str) -> bool:
    return (
        bool(name)
        and len(name) <= 64
        and name not in (".", "..")
        and bool(_SIM_NAME_RE.match(name))
    )


class SimDesktop:
    """Deterministic in-memory desktop used for tests and scripted (``sim``) tasks.

    File changes only happen through the terminal: typing a command and pressing Enter
    (``keypress`` with ``enter``/``return`` as the final key). Coordinates and the pointer are
    tracked but have no semantic effect.
    """

    name = "sim"

    def __init__(self, initial_files: dict[str, str] | None = None) -> None:
        self.files: dict[str, str] = dict(initial_files or {})
        self.terminal: list[str] = []
        self.input_buffer = ""
        self.cursor: tuple[int, int] = (0, 0)
        self.clicks: list[tuple[str, int, int]] = []
        self.action_log: list[dict[str, Any]] = []
        # Observation surface used by policies and the newer verifier criteria.
        self.foreground_app = "sim"
        self.window_title_text = "Sim Desktop"
        self.running_apps: set[str] = {"sim"}
        self.clipboard = ""
        self._takeover = False

    # ---- helpers -----------------------------------------------------------------
    def _out(self, text: str) -> None:
        if text == "":
            return
        for line in text.split("\n"):
            self.terminal.append(line)

    def _run_command(self, line: str) -> str:
        command = line.lstrip()
        self.terminal.append("$ " + command)
        if not command:
            return "empty command"
        match = _SIM_WRITE_RE.match(command)
        if match:
            name, content = match.group(1), match.group(2) or ""
            if not _sim_name_ok(name):
                self._out(f"invalid file name: {name}")
                return f"invalid file name: {name}"
            self.files[name] = content
            self._out(f"wrote {name}")
            return f"wrote {name}"
        match = _SIM_APPEND_RE.match(command)
        if match:
            name, content = match.group(1), match.group(2) or ""
            if not _sim_name_ok(name):
                self._out(f"invalid file name: {name}")
                return f"invalid file name: {name}"
            self.files[name] = self.files.get(name, "") + content
            self._out(f"appended to {name}")
            return f"appended to {name}"
        match = _SIM_DELETE_RE.match(command)
        if match:
            name = match.group(1)
            if name in self.files:
                del self.files[name]
                self._out(f"deleted {name}")
                return f"deleted {name}"
            self._out(f"no such file: {name}")
            return f"no such file: {name}"
        if command.strip().lower() == "ls":
            listing = " ".join(sorted(self.files)) or "(empty)"
            self._out(listing)
            return listing
        match = _SIM_CAT_RE.match(command)
        if match:
            name = match.group(1)
            if name not in self.files:
                self._out(f"no such file: {name}")
                return f"no such file: {name}"
            self._out(self.files[name])
            return self.files[name]
        match = _SIM_ECHO_RE.match(command)
        if match:
            text = match.group(1) or ""
            self._out(text)
            return text
        self._out(f"unknown command: {command.split()[0]}")
        return f"unknown command: {command.split()[0]}"

    # ---- desktop surface ---------------------------------------------------------
    def describe(self) -> str:
        return SIM_COMMAND_HELP

    async def execute(self, action: dict[str, Any]) -> ActionResult:
        kind = action.get("type")
        self.action_log.append(dict(action))
        if kind == "type":
            text = action.get("text") or ""
            self.input_buffer += text
            return ActionResult(
                True, f"typed {len(text)} chars into the terminal input"
            )
        if kind == "keypress":
            keys = action.get("keys") or []
            last = normalize_key(keys[-1]) if keys else ""
            if last == "enter":
                command = self.input_buffer
                self.input_buffer = ""
                output = self._run_command(command)
                flat = " ".join(output.split())
                if len(flat) > 60:
                    flat = flat[:57] + "..."
                return ActionResult(True, f"ran `{command}` -> {flat}")
            if last == "escape":
                cleared = len(self.input_buffer)
                self.input_buffer = ""
                return ActionResult(True, f"cleared {cleared} chars of terminal input")
            if last == "backspace":
                self.input_buffer = self.input_buffer[:-1]
                return ActionResult(True, "pressed backspace")
            typed = "".join(k for k in keys if len(k) == 1)
            self.input_buffer += typed
            return ActionResult(True, "pressed " + "+".join(keys))
        if kind == "click":
            x, y = int(action["x"]), int(action["y"])
            self.cursor = (x, y)
            self.clicks.append((action.get("button", "left"), x, y))
            return ActionResult(
                True,
                f"clicked {action.get('button', 'left')} at ({x}, {y}) on the simulated desktop",
            )
        if kind == "double_click":
            x, y = int(action["x"]), int(action["y"])
            self.cursor = (x, y)
            self.clicks.extend([("left", x, y), ("left", x, y)])
            return ActionResult(
                True, f"double-clicked at ({x}, {y}) on the simulated desktop"
            )
        if kind == "move":
            x, y = int(action["x"]), int(action["y"])
            self.cursor = (x, y)
            return ActionResult(True, f"moved pointer to ({x}, {y})")
        if kind == "drag":
            last = action["path"][-1]
            self.cursor = (int(last["x"]), int(last["y"]))
            first = action["path"][0]
            return ActionResult(
                True,
                f"dragged from ({first['x']}, {first['y']}) to ({last['x']}, {last['y']}) on the simulated desktop",
            )
        if kind == "scroll":
            return ActionResult(
                True,
                f"scrolled ({action.get('scroll_x', 0)}, {action.get('scroll_y', 0)})",
            )
        if kind == "wait":
            await asyncio.sleep(0)
            return ActionResult(True, "waited")
        if kind == "screenshot":
            return ActionResult(True, "captured the simulated screen")
        return ActionResult(False, f"unsupported action type: {kind!r}")

    def _paint(self) -> bytes:
        from PIL import Image, ImageDraw

        image = Image.new("RGB", (800, 480), (18, 20, 28))
        draw = ImageDraw.Draw(image)
        draw.text((16, 12), "ZORO SIMULATED DESKTOP", fill=(120, 200, 255))
        lines = self.terminal[-22:]
        prompt = "$ " + self.input_buffer + "_"
        body = "\n".join(lines + [prompt])
        draw.text((16, 44), body, fill=(230, 232, 238))
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        return buffer.getvalue()

    async def screenshot(self) -> bytes:
        try:
            return await asyncio.to_thread(self._paint)
        except ImportError as exc:  # pragma: no cover - Pillow is a declared dependency
            raise DesktopError(
                f"Pillow is required to render sim screenshots: {exc}"
            ) from exc

    def _sim_file(self, path: str) -> str | None:
        if not _sim_name_ok(path):
            return None
        return self.files.get(path)

    async def file_exists(self, path: str) -> bool:
        return self._sim_file(path) is not None

    async def read_text(self, path: str) -> str | None:
        return self._sim_file(path)

    async def file_contains(self, path: str, text: str) -> bool | None:
        content = self._sim_file(path)
        if content is None:
            return None
        return normalize_text(text) in normalize_text(content)

    async def file_equals(self, path: str, text: str) -> bool | None:
        content = self._sim_file(path)
        if content is None:
            return None
        actual = normalize_text(content)
        expected = normalize_text(text)
        return actual == expected or actual.rstrip("\n") == expected.rstrip("\n")

    async def file_sha256(self, path: str) -> str | None:
        content = self._sim_file(path)
        if content is None:
            return None
        return hashlib.sha256(content.encode("utf-8")).hexdigest()

    async def terminal_text(self) -> str | None:
        return "\n".join(self.terminal)

    # ---- observation + takeover simulation (tests) -------------------------------
    def simulate_user_input(self) -> None:
        """Simulate the human moving the mouse / typing while a task is running."""
        self._takeover = True

    # ---- workspace snapshots (Undo) ---------------------------------------------
    def snapshot_workspace(self) -> dict[str, bytes]:
        return {name: value.encode("utf-8") for name, value in self.files.items()}

    def restore_workspace(self, files: dict[str, bytes]) -> tuple[list[str], list[str]]:
        restored = {
            name: data.decode("utf-8", errors="replace") for name, data in files.items()
        }
        removed = sorted(name for name in self.files if name not in restored)
        self.files = dict(restored)
        return sorted(restored), removed

    def takeover_detected(self) -> bool:
        return self._takeover

    def foreground_app_name(self) -> str | None:
        return self.foreground_app

    async def window_title(self) -> str | None:
        return self.window_title_text

    async def app_running(self, name: str) -> bool | None:
        key = name.strip().casefold()
        if key.endswith(".exe"):
            key = key[:-4]
        return any(
            str(app).strip().casefold().removesuffix(".exe") == key
            for app in self.running_apps
        )

    async def clipboard_text(self) -> str | None:
        return self.clipboard

    async def list_dir(self, path: str) -> list[str] | None:
        base = (path or "").strip().strip("/\\")
        prefix = "" if base in ("", ".") else base + "/"
        names: set[str] = set()
        for name in self.files:
            if prefix:
                if name.startswith(prefix):
                    names.add(name[len(prefix):].split("/")[0])
            else:
                names.add(name.split("/")[0])
        return sorted(names)


# --------------------------------------------------------------------------------------
# Live Windows plane
# --------------------------------------------------------------------------------------

_NAMED_VK: dict[str, int] = {
    "enter": 0x0D,
    "tab": 0x09,
    "space": 0x20,
    "escape": 0x1B,
    "backspace": 0x08,
    "delete": 0x2E,
    "insert": 0x2D,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pagedown": 0x22,
    "up": 0x26,
    "down": 0x28,
    "left": 0x25,
    "right": 0x27,
    "ctrl": 0x11,
    "shift": 0x10,
    "alt": 0x12,
    "win": 0x5B,
    "capslock": 0x14,
    "printscreen": 0x2C,
}
for _i in range(1, 13):
    _NAMED_VK[f"f{_i}"] = 0x6F + _i
_PUNCT_VK: dict[str, tuple[int, bool]] = {
    "-": (0xBD, False),
    "=": (0xBB, False),
    ",": (0xBC, False),
    ".": (0xBE, False),
    "/": (0xBF, False),
    "`": (0xC0, False),
    "[": (0xDB, False),
    "\\": (0xDC, False),
    "]": (0xDD, False),
    ";": (0xBA, False),
    "'": (0xDE, False),
    "_": (0xBD, True),
    "+": (0xBB, True),
    "<": (0xBC, True),
    ">": (0xBE, True),
    "?": (0xBF, True),
    "~": (0xC0, True),
    "{": (0xDB, True),
    "|": (0xDC, True),
    "}": (0xDD, True),
    ":": (0xBA, True),
    '"': (0xDE, True),
    "!": (0x31, True),
    "@": (0x32, True),
    "#": (0x33, True),
    "$": (0x34, True),
    "%": (0x35, True),
    "^": (0x36, True),
    "&": (0x37, True),
    "*": (0x38, True),
    "(": (0x39, True),
    ")": (0x30, True),
}
_EXTENDED_VK = {0x2E, 0x2D, 0x24, 0x23, 0x21, 0x22, 0x26, 0x28, 0x25, 0x27, 0x5B, 0x2C}

_MOUSE_FLAGS = {
    "left": (0x0002, 0x0004),
    "right": (0x0008, 0x0010),
    "back": (0x0080, 0x0100),
    "forward": (0x0080, 0x0100),
}
_KEYEVENTF_KEYUP = 0x0002
_KEYEVENTF_EXTENDEDKEY = 0x0001
_KEYEVENTF_UNICODE = 0x0004
_MOUSEEVENTF_WHEEL = 0x0800
_MOUSEEVENTF_HWHEEL = 0x1000
_SM_XVIRTUALSCREEN, _SM_YVIRTUALSCREEN, _SM_CXVIRTUALSCREEN, _SM_CYVIRTUALSCREEN = (
    76,
    77,
    78,
    79,
)


def resolve_key(key: str) -> tuple[int, bool]:
    """Map a key name (``"Enter"``, ``"ctrl"``, ``"a"``, ``"?"``) to ``(virtual_key, needs_shift)``."""
    name = normalize_key(key)
    if name in _NAMED_VK:
        return _NAMED_VK[name], False
    if len(key) == 1:
        ch = key.upper()
        if "A" <= ch <= "Z":
            return ord(ch), key.islower()
        if "0" <= ch <= "9":
            return ord(ch), False
        if key in _PUNCT_VK:
            return _PUNCT_VK[key]
    raise ValueError(f"unsupported key: {key!r}")


class LiveDesktop:
    """Real Windows desktop: Pillow screenshots and Win32 synthetic input.

    Coordinates from the planner are in screenshot pixel space. Screenshots wider than
    ``max_width`` are downscaled, and action coordinates are mapped back to real screen
    pixels using the geometry of the most recent screenshot.
    """

    name = "live"

    def __init__(
        self, workspace: str | os.PathLike[str] | None = None, *, max_width: int = 1600
    ) -> None:
        self.workspace = Path(workspace or os.getcwd())
        self.max_width = max_width
        # (virtual_x, virtual_y, real_w, real_h, img_w, img_h) of the last screenshot
        self._geom: tuple[int, int, int, int, int, int] | None = None
        self._user32: Any = None
        # Cooperative cancellation: works even while a worker thread is mid-action.
        self._cancel_event = threading.Event()
        self._held_keys: list[tuple[int, bool]] = []
        self._held_buttons: list[str] = []
        self._input_lock = threading.Lock()
        # Last-input tick right after Zoro's own most recent action (None until it acts).
        self._input_baseline: int | None = None

    # ---- cancellation -------------------------------------------------------------
    def cancel(self) -> None:
        """Request an immediate stop and release any keys/buttons still held down."""
        self._cancel_event.set()
        with self._input_lock:
            held_keys = list(self._held_keys)
            held_buttons = list(self._held_buttons)
        try:
            self._release_inputs(held_keys, held_buttons)
        except Exception:  # noqa: BLE001 - best effort (e.g. non-Windows test hosts)
            pass

    @property
    def cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def reset_cancel(self) -> None:
        self._cancel_event.clear()

    def _release_inputs(
        self, held_keys: list[tuple[int, bool]], held_buttons: list[str]
    ) -> None:
        if sys.platform != "win32" and self._user32 is None:
            return
        user32 = self._u32()
        for key in held_keys:
            self._key_up([key])
        for button in held_buttons:
            self._mouse_button(button, False)

    def _check_cancel(self) -> None:
        if self._cancel_event.is_set():
            raise _ActionCancelled()

    def _sleep(self, seconds: float) -> None:
        """Interruptible sleep in small slices so cancel takes effect within ~10 ms."""
        deadline = time.monotonic() + max(0.0, seconds)
        while True:
            self._check_cancel()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(0.01, remaining))
            self._check_cancel()

    # ---- Win32 helpers -----------------------------------------------------------
    def _require_windows(self) -> None:
        if sys.platform != "win32":
            raise DesktopError("the live desktop driver is only supported on Windows")

    def _u32(self) -> Any:
        self._require_windows()
        if self._user32 is None:
            import ctypes

            self._user32 = ctypes.windll.user32
        return self._user32

    def _virtual_metrics(self) -> tuple[int, int, int, int]:
        user32 = self._u32()
        return (
            int(user32.GetSystemMetrics(_SM_XVIRTUALSCREEN)),
            int(user32.GetSystemMetrics(_SM_YVIRTUALSCREEN)),
            int(user32.GetSystemMetrics(_SM_CXVIRTUALSCREEN)),
            int(user32.GetSystemMetrics(_SM_CYVIRTUALSCREEN)),
        )

    def describe(self) -> str:
        if sys.platform != "win32":
            return "Windows desktop (live plane unavailable on this platform)"
        try:
            vx, vy, vw, vh = self._virtual_metrics()
        except Exception:  # noqa: BLE001
            return "Windows desktop"
        return (
            f"Windows desktop, virtual screen {vw}x{vh} at ({vx},{vy}); screenshots are at most "
            f"{self.max_width}px wide and click coordinates are mapped back to real pixels automatically. "
            "The task's success criteria are checked on the local file system relative to the workspace "
            "and must be satisfied by what is actually on disk, not by what is on screen."
        )

    def _map_xy(self, x: int, y: int) -> tuple[int, int]:
        if self._geom is None:
            ux, uy = x, y
        else:
            vx, vy, real_w, real_h, img_w, img_h = self._geom
            ux = vx + int(round(x * real_w / img_w))
            uy = vy + int(round(y * real_h / img_h))
        # Clamp into the virtual screen so a bad coordinate cannot park the pointer off-screen.
        vx, vy, vw, vh = self._virtual_metrics()
        ux = max(vx, min(vx + vw - 1, ux))
        uy = max(vy, min(vy + vh - 1, uy))
        return ux, uy

    def _key_down(self, key: str) -> list[tuple[int, bool]]:
        """Press one key; returns the (vk, shift) pairs to release later."""
        vk, shift = resolve_key(key)
        user32 = self._u32()
        extended = vk in _EXTENDED_VK
        if shift:
            user32.keybd_event(0x10, 0, 0, 0)
        user32.keybd_event(vk, 0, _KEYEVENTF_EXTENDEDKEY if extended else 0, 0)
        with self._input_lock:
            self._held_keys.append((vk, shift))
        return [(vk, shift)]

    def _key_up(self, pressed: list[tuple[int, bool]]) -> None:
        user32 = self._u32()
        for vk, shift in reversed(pressed):
            extended = vk in _EXTENDED_VK
            user32.keybd_event(
                vk, 0, _KEYEVENTF_KEYUP | (_KEYEVENTF_EXTENDEDKEY if extended else 0), 0
            )
            if shift:
                user32.keybd_event(0x10, 0, _KEYEVENTF_KEYUP, 0)
            with self._input_lock:
                try:
                    self._held_keys.remove((vk, shift))
                except ValueError:
                    pass

    def _tap_key(self, key: str) -> None:
        pressed = self._key_down(key)
        self._sleep(0.01)
        self._key_up(pressed)

    def _mouse_button(self, button: str, down: bool) -> None:
        down_flag, up_flag = _MOUSE_FLAGS[button]
        data = 0
        if button in ("back", "forward"):
            data = 1 if button == "back" else 2
        self._u32().mouse_event(down_flag if down else up_flag, 0, 0, data, 0)
        with self._input_lock:
            if down:
                if button not in self._held_buttons:
                    self._held_buttons.append(button)
            else:
                try:
                    self._held_buttons.remove(button)
                except ValueError:
                    pass

    def _send_unicode(self, unit: int) -> None:
        import ctypes
        from ctypes import wintypes

        class KEYBDINPUT(ctypes.Structure):
            _fields_ = [
                ("wVk", wintypes.WORD),
                ("wScan", wintypes.WORD),
                ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.c_size_t),
            ]

        class MOUSEINPUT(ctypes.Structure):
            _fields_ = [
                ("dx", wintypes.LONG),
                ("dy", wintypes.LONG),
                ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.c_size_t),
            ]

        class _INPUTUNION(ctypes.Union):
            _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT)]

        class INPUT(ctypes.Structure):
            _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]

        def make(flags: int) -> INPUT:
            item = INPUT()
            item.type = 1  # INPUT_KEYBOARD
            item.u.ki.wVk = 0
            item.u.ki.wScan = unit
            item.u.ki.dwFlags = flags
            item.u.ki.time = 0
            item.u.ki.dwExtraInfo = 0
            return item

        array = (INPUT * 2)(
            make(_KEYEVENTF_UNICODE), make(_KEYEVENTF_UNICODE | _KEYEVENTF_KEYUP)
        )
        sent = self._u32().SendInput(2, ctypes.byref(array), ctypes.sizeof(INPUT))
        if sent != 2:
            raise DesktopError("SendInput did not accept the unicode keystroke")

    def _type_text(self, text: str) -> None:
        for ch in text:
            self._check_cancel()
            if ch == "\r":
                continue
            if ch in ("\n", "\t"):
                self._tap_key("enter" if ch == "\n" else "tab")
                continue
            raw = ch.encode("utf-16-le")
            for i in range(0, len(raw), 2):
                unit = raw[i] | (raw[i + 1] << 8)
                self._send_unicode(unit)
            self._sleep(0.003)

    # ---- actions -----------------------------------------------------------------
    def _execute_sync(self, action: dict[str, Any]) -> ActionResult:
        """Run one action on a worker thread; cooperatively cancellable within ~10 ms."""
        self._require_windows()
        if self._cancel_event.is_set():
            return ActionResult(False, "cancelled")
        try:
            return self._execute_action(action)
        except _ActionCancelled:
            return ActionResult(False, "cancelled")
        finally:
            # Always release anything still held, even if an action raised midway.
            with self._input_lock:
                held_keys = list(self._held_keys)
                held_buttons = list(self._held_buttons)
            if held_keys or held_buttons:
                try:
                    self._release_inputs(held_keys, held_buttons)
                except Exception:  # noqa: BLE001
                    pass

    def _execute_action(self, action: dict[str, Any]) -> ActionResult:
        user32 = self._u32()
        kind = action["type"]
        if kind == "move":
            ux, uy = self._map_xy(action["x"], action["y"])
            user32.SetCursorPos(ux, uy)
            return ActionResult(True, f"moved pointer to ({ux}, {uy})")
        if kind == "click":
            ux, uy = self._map_xy(action["x"], action["y"])
            user32.SetCursorPos(ux, uy)
            self._sleep(0.02)
            held: list[tuple[int, bool]] = []
            for key in action.get("keys") or []:
                held.extend(self._key_down(key))
            button = action.get("button", "left")
            self._mouse_button(button, True)
            self._sleep(0.02)
            self._mouse_button(button, False)
            if held:
                self._key_up(held)
            return ActionResult(True, f"clicked {button} at ({ux}, {uy})")
        if kind == "double_click":
            ux, uy = self._map_xy(action["x"], action["y"])
            user32.SetCursorPos(ux, uy)
            self._sleep(0.02)
            held = []
            for key in action.get("keys") or []:
                held.extend(self._key_down(key))
            for _ in range(2):
                self._mouse_button("left", True)
                self._sleep(0.02)
                self._mouse_button("left", False)
                self._sleep(0.06)
            if held:
                self._key_up(held)
            return ActionResult(True, f"double-clicked at ({ux}, {uy})")
        if kind == "drag":
            points = [self._map_xy(p["x"], p["y"]) for p in action["path"]]
            held = []
            for key in action.get("keys") or []:
                held.extend(self._key_down(key))
            user32.SetCursorPos(*points[0])
            self._sleep(0.03)
            self._mouse_button("left", True)
            self._sleep(0.03)
            for (x0, y0), (x1, y1) in zip(points, points[1:]):
                steps = 8
                for step in range(1, steps + 1):
                    user32.SetCursorPos(
                        int(x0 + (x1 - x0) * step / steps),
                        int(y0 + (y1 - y0) * step / steps),
                    )
                    self._sleep(0.012)
            self._mouse_button("left", False)
            if held:
                self._key_up(held)
            return ActionResult(True, f"dragged from {points[0]} to {points[-1]}")
        if kind == "scroll":
            ux, uy = self._map_xy(action["x"], action["y"])
            user32.SetCursorPos(ux, uy)
            self._sleep(0.02)
            import ctypes

            sx, sy = int(action.get("scroll_x", 0)), int(action.get("scroll_y", 0))
            held = []
            for key in action.get("keys") or []:
                held.extend(self._key_down(key))
            if sy:
                # Model convention: positive scroll_y scrolls down; the wheel delta is opposite.
                user32.mouse_event(
                    _MOUSEEVENTF_WHEEL,
                    0,
                    0,
                    ctypes.c_uint32((-sy * 120) & 0xFFFFFFFF).value,
                    0,
                )
            if sx:
                user32.mouse_event(
                    _MOUSEEVENTF_HWHEEL,
                    0,
                    0,
                    ctypes.c_uint32((sx * 120) & 0xFFFFFFFF).value,
                    0,
                )
            if held:
                self._key_up(held)
            return ActionResult(True, f"scrolled ({sx}, {sy}) at ({ux}, {uy})")
        if kind == "keypress":
            keys = action["keys"]
            for key in keys:
                resolve_key(key)  # fail before pressing anything if any key is unknown
            held = []
            for key in keys:
                held.extend(self._key_down(key))
                self._sleep(0.015)
            self._sleep(0.02)
            self._key_up(held)
            return ActionResult(True, "pressed " + "+".join(keys))
        if kind == "type":
            text = action.get("text") or ""
            self._type_text(text)
            return ActionResult(True, f"typed {len(text)} chars")
        if kind == "wait":
            self._sleep(0.3)
            return ActionResult(True, "waited 300 ms")
        if kind == "screenshot":
            return ActionResult(True, "screenshot requested")
        return ActionResult(False, f"unsupported action type: {kind!r}")

    async def execute(self, action: dict[str, Any]) -> ActionResult:
        if sys.platform != "win32":
            return ActionResult(
                False, "the live desktop driver is only supported on Windows"
            )
        try:
            result = await asyncio.to_thread(self._execute_sync, action)
        except Exception as exc:  # noqa: BLE001 - a failed action is data, not a crash
            result = ActionResult(False, f"{type(exc).__name__}: {exc}")
        # Snapshot the system's last-input tick right after our own synthetic input, so any
        # change observed later (between steps) can only come from the human.
        try:
            self._input_baseline = await asyncio.to_thread(self._input_tick)
        except Exception:  # noqa: BLE001
            pass
        return result

    # ---- observation: takeover, foreground app, verifier probes --------------------
    @staticmethod
    def _input_tick() -> int:
        if sys.platform != "win32":
            return 0
        import ctypes
        from ctypes import wintypes

        class _LASTINPUTINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

        info = _LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(_LASTINPUTINFO)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
            return 0
        return int(info.dwTime)

    def takeover_detected(self) -> bool:
        """True when the human typed / moved the mouse since Zoro's own last action.

        Detection uses the system last-input tick refreshed immediately after every Zoro
        action; input that happens *during* a single Zoro action is not distinguishable and
        is not reported. Until Zoro has acted at least once this returns False.
        """
        baseline = self._input_baseline
        if baseline is None or sys.platform != "win32":
            return False
        try:
            return self._input_tick() != baseline
        except Exception:  # noqa: BLE001
            return False

    @staticmethod
    def _win32_handles() -> tuple[Any, Any]:
        import ctypes

        return (
            ctypes.WinDLL("user32", use_last_error=True),
            ctypes.WinDLL("kernel32", use_last_error=True),
        )

    def _foreground_title_sync(self) -> str | None:
        if sys.platform != "win32":
            return None
        import ctypes
        from ctypes import wintypes

        try:
            user32, _kernel32 = self._win32_handles()
            user32.GetForegroundWindow.restype = wintypes.HWND
            hwnd = user32.GetForegroundWindow()
            if not hwnd:
                return None
            user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
            length = int(user32.GetWindowTextLengthW(hwnd))
            buf = ctypes.create_unicode_buffer(max(1, length + 1))
            user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
            user32.GetWindowTextW(hwnd, buf, len(buf))
            return buf.value
        except Exception:  # noqa: BLE001
            return None

    def _foreground_app_sync(self) -> str | None:
        if sys.platform != "win32":
            return None
        import ctypes
        from ctypes import wintypes

        try:
            user32, kernel32 = self._win32_handles()
            user32.GetForegroundWindow.restype = wintypes.HWND
            hwnd = user32.GetForegroundWindow()
            if not hwnd:
                return None
            user32.GetWindowThreadProcessId.argtypes = [
                wintypes.HWND,
                ctypes.POINTER(wintypes.DWORD),
            ]
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if not pid.value:
                return None
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            handle = kernel32.OpenProcess(0x1000, False, pid.value)  # QUERY_LIMITED_INFORMATION
            if not handle:
                return None
            try:
                buf = ctypes.create_unicode_buffer(32768)
                size = wintypes.DWORD(len(buf))
                kernel32.QueryFullProcessImageNameW.argtypes = [
                    wintypes.HANDLE,
                    wintypes.DWORD,
                    wintypes.LPWSTR,
                    ctypes.POINTER(wintypes.DWORD),
                ]
                kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
                if not kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                    return None
                return Path(buf.value).name
            finally:
                kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
                kernel32.CloseHandle(handle)
        except Exception:  # noqa: BLE001
            return None

    def foreground_app(self) -> str | None:
        """Executable file name of the foreground window (e.g. ``notepad.exe``)."""
        return self._foreground_app_sync()

    async def window_title(self) -> str | None:
        return await asyncio.to_thread(self._foreground_title_sync)

    async def clipboard_text(self) -> str | None:
        if sys.platform != "win32":
            return None
        return await asyncio.to_thread(self._clipboard_text_sync)

    @staticmethod
    def _clipboard_text_sync() -> str | None:
        import ctypes
        from ctypes import wintypes

        try:
            user32, kernel32 = LiveDesktop._win32_handles()
            user32.OpenClipboard.argtypes = [wintypes.HWND]
            user32.OpenClipboard.restype = wintypes.BOOL
            user32.GetClipboardData.argtypes = [wintypes.UINT]
            user32.GetClipboardData.restype = wintypes.HANDLE
            kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
            kernel32.GlobalLock.restype = wintypes.LPVOID
            kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
            kernel32.GlobalUnlock.restype = wintypes.BOOL
            user32.CloseClipboard.restype = wintypes.BOOL
            opened = False
            for _ in range(10):
                if user32.OpenClipboard(None):
                    opened = True
                    break
                time.sleep(0.02)
            if not opened:
                return None
            try:
                handle = user32.GetClipboardData(13)  # CF_UNICODETEXT
                if not handle:
                    return None
                pointer = kernel32.GlobalLock(handle)
                if not pointer:
                    return None
                try:
                    return ctypes.wstring_at(pointer)
                finally:
                    kernel32.GlobalUnlock(handle)
            finally:
                user32.CloseClipboard()
        except Exception:  # noqa: BLE001
            return None

    async def app_running(self, name: str) -> bool | None:
        if sys.platform != "win32":
            return None
        exe = name.strip().replace("/", "\\").split("\\")[-1]
        if not exe:
            return None
        if not exe.casefold().endswith(".exe"):
            exe += ".exe"
        if any(ch in exe for ch in ' "&|<>\r\n'):
            return None

        def _probe() -> bool | None:
            try:
                completed = subprocess.run(
                    ["tasklist", "/FI", f"IMAGENAME eq {exe}", "/NH", "/FO", "CSV"],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except Exception:  # noqa: BLE001
                return None
            if completed.returncode != 0:
                return None
            return f'"{exe.casefold()}"' in completed.stdout.casefold()

        return await asyncio.to_thread(_probe)

    async def list_dir(self, path: str) -> list[str] | None:
        target = self._resolve((path or ".").strip() or ".")

        def _list() -> list[str]:
            try:
                return sorted(entry.name for entry in target.iterdir())
            except (FileNotFoundError, NotADirectoryError):
                return []
            except OSError:
                return []

        return await asyncio.to_thread(_list)

    # ---- screenshots -------------------------------------------------------------
    def _capture_sync(self) -> bytes:
        self._require_windows()
        try:
            from PIL import ImageGrab
        except ImportError as exc:  # pragma: no cover
            raise DesktopError(f"Pillow is required for screenshots: {exc}") from exc
        try:
            image = ImageGrab.grab(all_screens=True)
        except Exception as exc:  # noqa: BLE001
            raise DesktopError(
                f"screen capture failed: {type(exc).__name__}: {exc}"
            ) from exc
        image = image.convert("RGB")
        real_w, real_h = image.size
        vx, vy, _, _ = self._virtual_metrics()
        img_w, img_h = real_w, real_h
        if real_w > self.max_width:
            img_w = self.max_width
            img_h = max(1, int(round(real_h * self.max_width / real_w)))
            image = image.resize((img_w, img_h), self._resample())
        self._geom = (vx, vy, real_w, real_h, img_w, img_h)
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        return buffer.getvalue()

    @staticmethod
    def _resample() -> Any:
        from PIL import Image

        return getattr(Image, "Resampling", Image).LANCZOS

    async def screenshot(self) -> bytes:
        if sys.platform != "win32":
            raise DesktopError("the live desktop driver is only supported on Windows")
        return await asyncio.to_thread(self._capture_sync)

    # ---- files -------------------------------------------------------------------
    def _resolve(self, rel: str) -> Path:
        root = self.workspace.resolve()
        candidate = (root / rel).resolve()
        try:
            candidate.relative_to(root)
        except ValueError as exc:
            raise PathOutsideWorkspace(rel) from exc
        return candidate

    async def file_exists(self, path: str) -> bool:
        target = self._resolve(path)
        return await asyncio.to_thread(target.is_file)

    async def read_text(self, path: str) -> str | None:
        target = self._resolve(path)

        def _read() -> str | None:
            if not target.is_file():
                return None
            with target.open("rb") as handle:
                data = handle.read()
            return data.decode("utf-8", errors="replace")

        return await asyncio.to_thread(_read)

    async def file_contains(self, path: str, text: str) -> bool | None:
        """Stream the whole file; None when it does not exist. Never truncates."""
        target = self._resolve(path)

        def _run() -> bool | None:
            if not target.is_file():
                return None
            return stream_contains(target, text)

        return await asyncio.to_thread(_run)

    async def file_equals(self, path: str, text: str) -> bool | None:
        target = self._resolve(path)

        def _run() -> bool | None:
            if not target.is_file():
                return None
            return stream_equals(target, text)

        return await asyncio.to_thread(_run)

    async def file_sha256(self, path: str) -> str | None:
        target = self._resolve(path)

        def _run() -> str | None:
            if not target.is_file():
                return None
            return stream_sha256(target)

        return await asyncio.to_thread(_run)

    async def terminal_text(self) -> str | None:
        return None

    # ---- workspace snapshots (Undo) ---------------------------------------------
    def snapshot_workspace(self) -> dict[str, bytes]:
        return snapshot_tree(self.workspace)

    def restore_workspace(self, files: dict[str, bytes]) -> tuple[list[str], list[str]]:
        return apply_snapshot(self.workspace, files)
