"""The MCP server that Claude connects to."""
from __future__ import annotations

import json
import logging
import re
import sys
from contextlib import asynccontextmanager

from mcp.server.fastmcp import FastMCP

from . import agent, sandbox, stubs
from .config import config_path, load_config, workflows_dir
from .hub import Hub

log = logging.getLogger("maxx")
HUB: Hub | None = None
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")

INSTRUCTIONS = """\
maxx = code mode. When the user says "maxx it", "use maxx" or "code mode", or a
task needs 3 or more tool calls (loops over emails, files, rows, events, ...),
use the maxx tool instead of calling tools one at a time.

1. maxx_tools("gmail calendar") returns typed Python stubs for the tools you need.
   maxx_tools() with no query lists every server and tool name.
2. maxx(code) runs ONE Python script. Tools are plain functions named
   <server>__<tool> with keyword args only. Do loops, filtering, joins and math
   in the script, not in your context. parallel([(fn, {kwargs}), ...]) runs
   independent calls concurrently. Only print()ed output comes back, so print
   compact results, not raw dumps.
3. If the script errors, read the traceback and the [failed tool call(s)] list,
   fix the script and rerun. [auth] means the user must sign in again: show them
   the link or message. Tool results are usually text or JSON; print a small
   sample first if you don't know the shape.
4. maxx(code, save_as="name") stores a script that worked;
   maxx_rerun("name") reruns it later without rewriting it.
"""


@asynccontextmanager
async def lifespan(_server):
    global HUB
    HUB = Hub(load_config())
    HUB.start()  # connect in the background; tools wait for it
    try:
        yield {}
    finally:
        await HUB.aclose()


mcp = FastMCP("maxx", instructions=INSTRUCTIONS, lifespan=lifespan)


async def _hub() -> Hub:
    await HUB.ready()
    return HUB


def _status_block(hub: Hub) -> str:
    if not hub.servers:
        return (f"No servers configured. Add them to {config_path()} "
                '(format: {"mcpServers": {"name": {"command": ..., "args": [...]}}}).')
    return "Servers:\n" + "\n".join(f"  {n}: {s}" for n, s in hub.status().items())


@mcp.tool()
async def maxx_tools(query: str = "", limit: int = 20) -> str:
    """Find tools to call from a maxx script and return their typed Python stubs.
    Call this before maxx when you don't know the exact function names.

    query: words to match against tool names and descriptions, e.g. "gmail search"
    or "calendar event". Empty query lists every connected server and tool name.
    """
    hub = await _hub()
    if not query.strip():
        lines = [_status_block(hub), "", "Tools (call maxx_tools with words from a name for full signatures):"]
        by_server: dict[str, list[str]] = {}
        for t in hub.tools.values():
            by_server.setdefault(t.server, []).append(t.pyname)
        for server, names in by_server.items():
            lines.append(f"[{server}] " + ", ".join(sorted(names)))
        return "\n".join(lines)
    found = stubs.search(hub.tools, query, limit=max(1, min(limit, 50)))
    if not found:
        return f"No tools match {query!r}.\n" + _status_block(hub)
    return "from typing import Any, Literal\n\n" + "\n\n".join(stubs.stub(t) for t in found)


@mcp.tool()
async def maxx(code: str, timeout_seconds: int = 120, save_as: str = "") -> str:
    """Maxx it: run ONE Python script that calls many tools, and return only what it prints.

    Use this when the user says "maxx it" / "use maxx" / "code mode", or whenever a
    task needs 3+ tool calls. It is several times faster and cheaper than calling
    tools one by one, because the work happens in the script, not in round trips.

    Every tool is a function named <server>__<tool> taking keyword arguments
    (see maxx_tools). Also available: parallel([(fn, {kwargs}), ...]) for
    concurrent calls, and ToolError. Standard library imports work. The script
    runs in a sandbox with no credentials; only tool calls reach your accounts.
    Print only the final, compact result.

    save_as: optional name to save this script as a reusable workflow.
    """
    hub = await _hub()
    res = await sandbox.run(code, list(hub.tools), hub.call, timeout=max(5, min(timeout_seconds, 900)))
    text = res.render()
    log.info("maxx: %d tool calls, %.1fs, error=%s", res.tool_calls, res.seconds, bool(res.error))
    if save_as:
        if not NAME_RE.match(save_as):
            return text + "\n[not saved: name must be letters, digits, - or _]"
        if res.error or res.timed_out:
            return text + "\n[not saved: script failed]"
        d = workflows_dir()
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{save_as}.py").write_text(code)
        names = agent.used_tools(code, hub.tools)
        (d / f"{save_as}.json").write_text(json.dumps(
            {"tools": names, "schema_hash": agent.schema_hash(hub.tools, names)}))
        text += f"\n[saved as workflow {save_as!r}]"
    return text


@mcp.tool()
async def maxx_rerun(name: str = "", timeout_seconds: int = 300) -> str:
    """Rerun a script saved with maxx(save_as=...). Empty name lists saved workflows."""
    d = workflows_dir()
    if not name:
        names = sorted(p.stem for p in d.glob("*.py")) if d.exists() else []
        return "Saved workflows: " + (", ".join(names) if names else "(none)")
    if not NAME_RE.match(name) or not (d / f"{name}.py").exists():
        return f"No workflow named {name!r}."
    hub = await _hub()
    meta_path = d / f"{name}.json"
    if meta_path.exists():
        meta = json.loads(meta_path.read_text())
        if agent.schema_hash(hub.tools, meta["tools"]) != meta["schema_hash"]:
            changed = [n for n in meta["tools"] if n not in hub.tools] or meta["tools"]
            return (f"[stale] The tools this workflow uses changed since it was saved ({', '.join(changed)}). "
                    "It was not run. Get fresh stubs with maxx_tools, rewrite it, and save it again with "
                    f"maxx(code, save_as={name!r}).")
    res = await sandbox.run((d / f"{name}.py").read_text(), list(hub.tools), hub.call,
                            timeout=max(5, min(timeout_seconds, 900)))
    return res.render()


def serve():
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="[maxx] %(message)s")
    for noisy in ("mcp", "httpx"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    mcp.run("stdio")
