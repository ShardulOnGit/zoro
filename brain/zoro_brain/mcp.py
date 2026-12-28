"""Minimal Model Context Protocol (MCP) client for the Zoro brain.

Zoro can connect to external MCP servers (stdio transport) and expose their
tools to the planner alongside the built-in `computer` tool and `report_done`.
This module implements just enough of MCP for that:

- JSON-RPC 2.0 messages over stdio with `Content-Length` framing,
- the `initialize` handshake,
- `tools/list` and `tools/call`.

`McpManager` aggregates several servers, gives every tool a unique,
OpenAI-function-safe name (`server__tool`) and dispatches calls to the right
server. Everything is lazy: servers are only spawned when their tools are
first requested, and `close_all` shuts them down.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from dataclasses import dataclass, field
from typing import Any

MCP_PROTOCOL_VERSION = "2024-11-05"

_CLIENT_INFO = {"name": "zoro-brain", "version": "0.1.0"}

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9_-]")


class McpError(Exception):
    """A server-side or transport failure while talking to an MCP server."""


@dataclass
class McpServerSpec:
    """One configured MCP server: a command line plus optional environment."""

    name: str
    command: str
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "McpServerSpec":
        name = str(data.get("name") or "").strip()
        command = str(data.get("command") or "").strip()
        if not name:
            raise ValueError("MCP server entry needs a non-empty `name`")
        if not command:
            raise ValueError(f"MCP server {name!r} needs a non-empty `command`")
        args = data.get("args") or []
        if not isinstance(args, list) or any(not isinstance(a, str) for a in args):
            raise ValueError(f"MCP server {name!r} `args` must be a list of strings")
        env = data.get("env") or {}
        if not isinstance(env, dict) or any(
            not isinstance(k, str) or not isinstance(v, str) for k, v in env.items()
        ):
            raise ValueError(f"MCP server {name!r} `env` must be a string map")
        return cls(name=name, command=command, args=list(args), env=dict(env))


@dataclass
class McpToolResult:
    """Normalized outcome of one `tools/call`."""

    ok: bool
    detail: str
    is_error: bool = False


class McpClient:
    """A connected stdio MCP server speaking JSON-RPC 2.0."""

    def __init__(self, spec: McpServerSpec, *, timeout: float = 30.0) -> None:
        self.spec = spec
        self.timeout = timeout
        self._process: asyncio.subprocess.Process | None = None
        self._next_id = 0
        self._initialized = False

    # ---- lifecycle ----------------------------------------------------------------

    async def start(self) -> None:
        if self._process is not None:
            return
        env = dict(os.environ)
        env.update(self.spec.env)
        try:
            self._process = await asyncio.create_subprocess_exec(
                self.spec.command,
                *self.spec.args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
        except OSError as exc:
            raise McpError(
                f"could not start MCP server {self.spec.name!r}: {exc}"
            ) from exc

    async def initialize(self) -> dict[str, Any]:
        """Run the MCP handshake; safe to call more than once."""
        if self._initialized:
            return {}
        if self._process is None:
            await self.start()
        result = await self._request(
            "initialize",
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": dict(_CLIENT_INFO),
            },
        )
        await self._notify("notifications/initialized", {})
        self._initialized = True
        return result if isinstance(result, dict) else {}

    async def close(self) -> None:
        process = self._process
        self._process = None
        self._initialized = False
        if process is None:
            return
        try:
            if process.stdin and not process.stdin.is_closing():
                process.stdin.close()
            try:
                await asyncio.wait_for(process.wait(), timeout=3.0)
            except asyncio.TimeoutError:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    process.kill()
        except ProcessLookupError:
            pass

    # ---- protocol -----------------------------------------------------------------

    async def list_tools(self) -> list[dict[str, Any]]:
        await self.initialize()
        assert self._process is not None
        result = await self._request("tools/list", {})
        tools = result.get("tools") if isinstance(result, dict) else None
        if not isinstance(tools, list):
            raise McpError(f"MCP server {self.spec.name!r} returned no tool list")
        return [tool for tool in tools if isinstance(tool, dict)]

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> McpToolResult:
        await self.initialize()
        result = await self._request(
            "tools/call", {"name": name, "arguments": arguments or {}}
        )
        if not isinstance(result, dict):
            return McpToolResult(ok=True, detail=str(result), is_error=False)
        is_error = bool(result.get("isError"))
        parts: list[str] = []
        for item in result.get("content") or []:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
            elif isinstance(item, dict):
                parts.append(json.dumps(item, ensure_ascii=False))
        detail = "\n".join(p for p in parts if p).strip() or "(empty result)"
        return McpToolResult(ok=not is_error, detail=detail, is_error=is_error)

    async def _request(self, method: str, params: dict[str, Any]) -> Any:
        if self._process is None or self._process.stdout is None:
            raise McpError(f"MCP server {self.spec.name!r} is not running")
        self._next_id += 1
        request_id = self._next_id
        await self._send(
            {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        )
        while True:
            message = await self._recv()
            if message.get("id") != request_id:
                # Notifications or stale responses: skip and keep waiting.
                continue
            if "error" in message:
                error = message["error"]
                if isinstance(error, dict):
                    code = error.get("code", "?")
                    text = str(error.get("message") or "unknown error")
                else:
                    code, text = "?", str(error)
                raise McpError(
                    f"MCP server {self.spec.name!r} failed {method}: [{code}] {text}"
                )
            return message.get("result")

    async def _notify(self, method: str, params: dict[str, Any]) -> None:
        await self._send({"jsonrpc": "2.0", "method": method, "params": params})

    async def _send(self, payload: dict[str, Any]) -> None:
        assert self._process is not None and self._process.stdin is not None
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
        self._process.stdin.write(header + body)
        await self._process.stdin.drain()

    async def _recv(self) -> dict[str, Any]:
        assert self._process is not None and self._process.stdout is not None
        headers: dict[str, str] = {}
        while True:
            try:
                line = await asyncio.wait_for(
                    self._process.stdout.readline(), timeout=self.timeout
                )
            except asyncio.TimeoutError as exc:
                raise McpError(
                    f"MCP server {self.spec.name!r} timed out waiting for a response"
                ) from exc
            if not line:
                raise McpError(f"MCP server {self.spec.name!r} closed the connection")
            text = line.decode("utf-8", errors="replace").strip()
            if not text:
                break
            if ":" in text:
                key, _, value = text.partition(":")
                headers[key.strip().lower()] = value.strip()
        try:
            length = int(headers.get("content-length", "0"))
        except ValueError as exc:
            raise McpError(
                f"MCP server {self.spec.name!r} sent a bad Content-Length"
            ) from exc
        if length <= 0 or length > 4 * 1024 * 1024:
            raise McpError(
                f"MCP server {self.spec.name!r} sent an implausible Content-Length ({length})"
            )
        try:
            body = await asyncio.wait_for(
                self._process.stdout.readexactly(length), timeout=self.timeout
            )
        except asyncio.IncompleteReadError as exc:
            raise McpError(f"MCP server {self.spec.name!r} closed mid-message") from exc
        except asyncio.TimeoutError as exc:
            raise McpError(
                f"MCP server {self.spec.name!r} timed out reading a message body"
            ) from exc
        try:
            message = json.loads(body.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise McpError(f"MCP server {self.spec.name!r} sent invalid JSON") from exc
        if not isinstance(message, dict):
            raise McpError(f"MCP server {self.spec.name!r} sent a non-object message")
        return message


def unique_tool_name(server: str, tool: str, taken: set[str]) -> str:
    """Build a unique OpenAI-function-safe name for a server tool."""
    base = _SAFE_NAME_RE.sub("_", f"{server}__{tool}")
    if not base or base[0].isdigit():
        base = f"m_{base}"
    name = base
    suffix = 2
    while name in taken:
        name = f"{base}_{suffix}"
        suffix += 1
    taken.add(name)
    return name


class McpManager:
    """Aggregates configured MCP servers and dispatches tool calls to them."""

    def __init__(self, specs: list[McpServerSpec], *, timeout: float = 30.0) -> None:
        self._specs = list(specs)
        self._timeout = timeout
        self._clients: dict[str, McpClient] = {}
        self._tool_map: dict[str, tuple[str, str]] = {}  # unique name -> (server, tool)
        self._closed = False

    @classmethod
    def from_settings(cls, settings: Any) -> "McpManager | None":
        """Build a manager from `settings.mcp_servers` (None when empty/invalid)."""
        raw = getattr(settings, "mcp_servers", None) or []
        specs: list[McpServerSpec] = []
        for item in raw:
            try:
                specs.append(McpServerSpec.from_dict(item))
            except ValueError:
                continue
        if not specs:
            return None
        return cls(specs)

    async def _client(self, server_name: str) -> McpClient:
        client = self._clients.get(server_name)
        if client is not None:
            return client
        spec = next((s for s in self._specs if s.name == server_name), None)
        if spec is None:
            raise McpError(f"unknown MCP server {server_name!r}")
        client = McpClient(spec, timeout=self._timeout)
        await client.start()
        self._clients[server_name] = client
        return client

    async def tools(self) -> list[dict[str, Any]]:
        """OpenAI-style function tools for every connected server's tools."""
        if self._closed:
            return []
        tools: list[dict[str, Any]] = []
        taken: set[str] = set()
        for spec in self._specs:
            try:
                client = await self._client(spec.name)
                server_tools = await client.list_tools()
            except McpError:
                # A broken server must not take the whole planner down.
                continue
            for tool in server_tools:
                name = str(tool.get("name") or "").strip()
                if not name:
                    continue
                unique = unique_tool_name(spec.name, name, taken)
                self._tool_map[unique] = (spec.name, name)
                schema = tool.get("inputSchema")
                if not isinstance(schema, dict):
                    schema = {"type": "object", "properties": {}}
                description = str(tool.get("description") or "").strip() or (
                    f"MCP tool {name} from server {spec.name}"
                )
                tools.append(
                    {
                        "type": "function",
                        "name": unique,
                        "description": description,
                        "parameters": schema,
                    }
                )
        return tools

    async def call(self, unique_name: str, arguments: dict[str, Any]) -> McpToolResult:
        pair = self._tool_map.get(unique_name)
        if pair is None:
            # The planner may invent a name we have not seen (e.g. before the first
            # tools() call or after a reconnect): fall back sensibly.
            if len(self._specs) == 1:
                server = self._specs[0].name
                prefix = f"{server}__"
                tool_name = (
                    unique_name[len(prefix) :]
                    if unique_name.startswith(prefix)
                    else unique_name
                )
                pair = (server, tool_name)
            else:
                raise McpError(f"unknown MCP tool {unique_name!r}")
        server_name, tool_name = pair
        client = await self._client(server_name)
        return await client.call_tool(tool_name, arguments)

    async def close_all(self) -> None:
        self._closed = True
        clients = list(self._clients.values())
        self._clients.clear()
        self._tool_map.clear()
        for client in clients:
            try:
                await client.close()
            except Exception:  # noqa: BLE001 - shutdown must not raise
                pass
