"""Targeted client for Roblox's installed Studio MCP server. No desktop input."""

from __future__ import annotations

import json
import os
import secrets
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from store import BridgeError

MAIN_PLACE = 123456789


def studio_install() -> Path:
    import winreg

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Roblox\RobloxStudio") as key:
        content, _ = winreg.QueryValueEx(key, "ContentFolder")
    return Path(content).resolve().parent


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
