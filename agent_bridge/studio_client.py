"""Targeted client for Roblox's installed Studio MCP server. No desktop input."""

from __future__ import annotations

import json
import os
import secrets
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path

import psutil
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from .project_settings import MAIN_PLACE
from .store import BridgeError


def _registered_install():
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Roblox\RobloxStudio") as key:
            content, _ = winreg.QueryValueEx(key, "ContentFolder")
        if isinstance(content, str) and content and Path(content).is_absolute():
            return Path(content).parent
    except (ImportError, OSError):
        return None


def _studio_candidates():
    for process in psutil.process_iter(["name"]):
        if (process.info["name"] or "").casefold() == "robloxstudiobeta.exe":
            try:
                executable = process.exe()
            except (psutil.AccessDenied, psutil.NoSuchProcess):
                continue
            if executable:
                yield Path(executable).parent

    registered = _registered_install()
    if registered:
        yield registered

    roots = [os.environ.get(name) for name in ("LOCALAPPDATA", "ProgramFiles", "ProgramFiles(x86)")]
    installed = []
    for root in filter(None, roots):
        for directory in (Path(root) / "Roblox" / "Versions").glob("version-*"):
            try:
                modified = (directory / "RobloxStudioBeta.exe").stat().st_mtime_ns
            except OSError:
                continue
            installed.append((modified, directory))
    for _, directory in sorted(installed, reverse=True):
        yield directory


def studio_install() -> Path:
    checked = set()
    for directory in _studio_candidates():
        if directory in checked:
            continue
        checked.add(directory)
        if all((directory / name).is_file() for name in ("RobloxStudioBeta.exe", "StudioMCP.exe")):
            return directory
    raise BridgeError(
        503,
        "Could not find RobloxStudioBeta.exe and StudioMCP.exe together in a "
        "running Studio installation, the Roblox Studio registry location or Roblox/Versions. "
        "Open or update Roblox Studio and retry.",
    )


@asynccontextmanager
async def connect():
    params = StdioServerParameters(
        command=str(studio_install() / "StudioMCP.exe"), args=[], env=dict(os.environ)
    )
    try:
        async with stdio_client(params) as (reader, writer):
            async with ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=55)) as session:
                await session.initialize()
                yield Studio(session)
    except ExceptionGroup as group:
        error = group
        while isinstance(error, ExceptionGroup) and len(error.exceptions) == 1:
            error = error.exceptions[0]
        raise error


class Studio:
    def __init__(self, session):
        self.session = session
        self.before_dispatch = None

    async def call(self, name, **arguments):
        if self.before_dispatch and name != "list_roblox_studios":
            self.before_dispatch()
        result = await self.session.call_tool(name, arguments)
        raw = "\n".join(block.text for block in result.content if block.type == "text")
        if result.isError:
            raise BridgeError(502, f"Studio {name}: {raw[:1400]}")
        if result.structuredContent:
            return result.structuredContent
        try:
            return json.loads(raw)
        except ValueError:
            return raw

    async def list(self):
        result = await self.call("list_roblox_studios")
        if not isinstance(result, dict) or not isinstance(result.get("studios"), list):
            raise BridgeError(502, "Studio discovery returned an unknown response")
        return result["studios"]

    async def cloud(self, studio_id=None, mode="Edit"):
        if MAIN_PLACE is None:
            raise BridgeError(409, "Set place_id in agent-bridge.json before running a cloud operation")
        matches = [
            s
            for s in await self.list()
            if s.get("persistedToCloud") is True
            and s.get("placeId") == MAIN_PLACE
            and (studio_id is None or studio_id == s["id"])
        ]
        if len(matches) != 1 or (mode and matches[0]["mode"] != mode):
            raise BridgeError(409, f"Expected exactly one matching cloud Studio in {mode or 'any'} mode")
        return matches[0]

    async def evaluate(self, studio_id, body, mode="Edit"):
        marker = "BRIDGE_" + secrets.token_hex(12) + ":"
        code = (
            "local function run()\n"
            + body
            + "\nend\nlocal ok, value = pcall(run)\n"
            + 'return "'
            + marker
            + '" .. game:GetService("HttpService"):JSONEncode('
            + "{ok=ok, value=if ok then value else tostring(value)})"
        )
        raw = await self.call("execute_luau", studio_id=studio_id, datamodel_type=mode, code=code)

        def strings(value):
            if isinstance(value, str):
                yield value
            elif isinstance(value, dict):
                for item in value.values():
                    yield from strings(item)
            elif isinstance(value, list):
                for item in value:
                    yield from strings(item)

        for line in strings(raw):
            if marker in line:
                value, _ = json.JSONDecoder().raw_decode(line.split(marker, 1)[1])
                if value.get("ok") is not True:
                    raise BridgeError(409, str(value.get("value", "Studio check failed"))[:1400])
                return value.get("value")
        raise BridgeError(502, f"Studio did not confirm the check: {str(raw)[:500]}")


READ_ONLY = frozenset(
    {
        "list_roblox_studios",
        "get_studio_state",
        "list_roblox_skills",
        "get_roblox_skill",
        "get_console_output",
        "inspect_instance",
        "script_grep",
        "script_read",
        "script_search",
        "list_plugin_actions",
        "search_game_tree",
        "http_get",
        "search_asset",
    }
)


async def authorize_target(work, studio, name, args, agent, request_id):
    if name in READ_ONLY:
        return
    sid = args.get("studio_id")
    targets = [s for s in await studio.list() if s["id"] == sid]
    if len(targets) != 1:
        raise BridgeError(409, "Rediscover the intended Studio before sending this command")
    target = targets[0]
    if target.get("persistedToCloud") is False:
        with work.store._transaction() as db:
            filename = Path(target.get("file", "")).name.casefold()
            owner = next(
                (
                    r
                    for r in db.execute(
                        "SELECT agent,studio_id,file FROM private_sessions WHERE state<>'closed'"
                    )
                    if r["studio_id"] == sid or Path(r["file"]).name.casefold() == filename
                ),
                None,
            )
        if owner:
            if name == "save_place":
                raise BridgeError(409, "This is a disposable test. Save through cloud integration.")
            if owner[0] != agent:
                raise BridgeError(403, "Set bridge_agent to the registered owner of this private test")
        return
    if MAIN_PLACE is None or target.get("placeId") != MAIN_PLACE:
        raise BridgeError(409, "This checkout only integrates into its configured main cloud place")
    play_probe = target.get("mode") == "Play" and args.get("datamodel_type") in {"Client", "Server"}
    if name in {"save_place", "multi_edit", "subagent"} or (name == "execute_luau" and not play_probe):
        raise BridgeError(
            409,
            "Use AgentBridge request_cloud_turn and integrate_cloud_change for main-place code and saves",
        )
    with work.store._transaction() as db:
        work.held(db, agent, request_id)
        if db.execute("SELECT 1 FROM integrations WHERE status IN ('running','uncertain')").fetchone():
            raise BridgeError(409, "The cloud integration must finish or be reconciled first")
    return True


async def run_proxy(work):
    """Keep Roblox tool names and media intact; guard the configured project's cloud entry point."""
    from mcp.server import Server
    from mcp.server.stdio import stdio_server
    from mcp.types import CallToolResult, TextContent

    proxy = Server("Roblox_Studio")
    async with connect() as studio:

        @proxy.list_tools()
        async def list_tools():
            native = (await studio.session.list_tools()).tools
            for tool in native:
                if tool.name not in READ_ONLY:
                    props = tool.inputSchema.setdefault("properties", {})
                    props["bridge_agent"] = {
                        "type": "string",
                        "description": "Your Agent Bridge worker ID for an owned private test or shared turn.",
                    }
                    props["bridge_request"] = {
                        "type": "integer",
                        "description": "Held shared Studio request ID for main-place commands.",
                    }
            return native

        @proxy.call_tool()
        async def invoke(name, arguments):
            args = dict(arguments)
            agent = args.pop("bridge_agent", None)
            rid = args.pop("bridge_request", None)
            try:
                shared = await authorize_target(work, studio, name, args, agent, rid)
                if shared:
                    with work.cloud_lock():
                        with work.store._transaction() as db:
                            work.held(db, agent, rid)
                            if db.execute(
                                "SELECT 1 FROM integrations WHERE status IN ('running','uncertain')"
                            ).fetchone():
                                raise BridgeError(409, "Cloud operation awaits reconciliation")
                        return await studio.session.call_tool(name, args)
            except (BridgeError, TimeoutError) as exc:
                return CallToolResult(isError=True, content=[TextContent(type="text", text=str(exc))])
            return await studio.session.call_tool(name, args)

        async with stdio_server() as (reader, writer):
            await proxy.run(reader, writer, proxy.create_initialization_options())
