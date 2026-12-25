"""Run by the MCP server's interpreter: call its tools over stdio.

Usage: mcp_calls.py MCP_DIR, CRM_URL and CRM_KEY in the environment, the calls
``[[tool, arguments], ...]`` on stdin; the last line of the output is the list of answers.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def answers(folder: str, calls: list[list[Any]]) -> list[Any]:
    """One session, the calls in order."""
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "crm_mcp"], cwd=folder,
        env={name: os.environ[name] for name in ("CRM_URL", "CRM_KEY", "PATH")})
    async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as mcp:
        await mcp.initialize()
        out = []
        for tool, arguments in calls:
            result = await mcp.call_tool(tool, arguments)
            text = result.content[0].text if result.content else "{}"  # type: ignore[union-attr]
            out.append(result.structuredContent or json.loads(text))
        return out


def main() -> None:
    """Print the answers as one line of JSON."""
    logging.disable(logging.CRITICAL)
    calls = json.loads(sys.stdin.read())
    sys.stdout.write(json.dumps(asyncio.run(answers(sys.argv[1], calls)), ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
