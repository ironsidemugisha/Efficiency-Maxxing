"""The MCP server that Claude connects to."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from contextlib import asynccontextmanager

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from . import approvals, library, scheduler, stubs
from .config import config_path, load_config
from .hub import Hub

log = logging.getLogger("maxx")
HUB: Hub | None = None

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
   the link or message. [server down] means a server isn't connected: tell the
   user, don't rewrite the script. [server crashed] on a write means it may have
   happened: check before running it again. Tool results are usually text or
   JSON; print a small sample first if you don't know the shape.
4. Writes (send, delete, create, update...) are held, not made. The result lists
   them. Show the user that list; call maxx_approve(ids) only after they say yes.
5. maxx(code, save_as="name") stores a script that worked; maxx_rerun("name")
   reruns it; maxx_schedule("name", "daily 8am") runs it on a schedule.
6. Built-in servers: brain__* (the user's local notes: remember, recall,
   get_note), web__* (fetch_page, extract, get_tables, fetch_json,
   get_metadata) and, when an API key is set, ai__write (draft text).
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
    await HUB.revive()   # give servers that failed earlier another chance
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


def _write_mode() -> str:
    m = os.environ.get("CODE_MODE_WRITES", "queue").strip().lower()
    return m if m in approvals.MODES and m != "ask" else "queue"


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

    WRITES (send, delete, create, update, ...) are NOT made during the run: each
    returns {"held": id} and is listed at the end. Show the user that list and
    call maxx_approve only after they say yes.

    save_as: optional name to save this script as a reusable workflow
    (then `maxx run NAME` / `maxx schedule NAME daily 8am` work from a terminal).
    """
    hub = await _hub()
    res, gate = await library.execute(hub, code, source="claude", mode=_write_mode(),
                                      timeout=max(5, min(timeout_seconds, 900)))
    text = res.render()
    if gate.held:
        text += "\n" + gate.summary()
    log.info("maxx: %d tool calls, %.1fs, error=%s", res.tool_calls, res.seconds, bool(res.error))
    if save_as:
        if not library.NAME_RE.match(save_as):
            return text + "\n[not saved: name must be letters, digits, - or _]"
        if res.error or res.timed_out:
            return text + "\n[not saved: script failed]"
        library.save(save_as, code, hub.tools)
        text += f"\n[saved as workflow {save_as!r}: `maxx run {save_as}` in a terminal, or maxx_rerun]"
    return text


@mcp.tool()
async def maxx_rerun(name: str = "", timeout_seconds: int = 300) -> str:
    """Rerun a saved workflow. Empty name lists saved workflows."""
    if not name:
        items = library.listing()
        return "Saved workflows: " + (", ".join(i["name"] for i in items) if items else "(none)")
    try:
        code = library.load(name)
    except (ValueError, FileNotFoundError) as e:
        return str(e)
    hub = await _hub()
    if down := library.down_servers(hub, code):
        return library.down_message(hub, down, name)
    if changed := library.stale(name, hub.tools):
        return (f"[stale] The tools this workflow uses changed since it was saved ({', '.join(changed)}). "
                "It was not run. Get fresh stubs with maxx_tools, rewrite it, and save it again with "
                f"maxx(code, save_as={name!r}).")
    res, gate = await library.execute(hub, code, name=name, source="claude", mode=_write_mode(),
                                      timeout=max(5, min(timeout_seconds, 900)))
    return res.render() + ("\n" + gate.summary() if gate.held else "")


@mcp.tool()
async def maxx_pending() -> str:
    """List writes waiting for the user's approval (from maxx runs and scheduled runs)."""
    items = approvals.load_pending()
    if not items:
        return "Nothing waiting for approval."
    return "\n".join(f"{i['id']}: {i['tool']}({json.dumps(i['args'], default=str)[:400]}) from {i.get('source')}"
                     f" [{approvals.describe(i)}]" for i in items)


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
async def maxx_approve(ids: list[str], reject: bool = False) -> str:
    """Make (or with reject=True, drop) held writes. ONLY call this after the user
    has seen the list of writes and said yes. ids: held ids, or ["all"]."""
    sel = None if ids == ["all"] else ids
    if reject:
        return f"Rejected {approvals.reject(sel)} write(s)."
    hub = await _hub()
    # Shielded: if the request times out or is cancelled, the approval still finishes
    # and records each result, so a retry sees "done" instead of sending again.
    job = asyncio.ensure_future(approvals.approve(hub, sel))
    return "\n".join(await asyncio.shield(job)) or "No matching held writes."


@mcp.tool()
async def maxx_schedule(name: str, when: str = "") -> str:
    """Run a saved workflow on a schedule, e.g. when="daily 8am", "weekdays 9am",
    "every 30m", "hourly", "weekly mon 9am". when="off" removes it; empty lists schedules.
    Scheduled runs hold every write for approval."""
    try:
        if not when:
            s = scheduler.list_schedules()
            return "\n".join(f"{n}: {v['spec']}" for n, v in s.items()) or "No schedules."
        if when.strip().lower() in ("off", "none", "stop"):
            return scheduler.unschedule(name)
        library.load(name)
        return scheduler.schedule(name, when)
    except (ValueError, FileNotFoundError, RuntimeError) as e:
        return f"[schedule failed] {e}"


def serve():
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="[maxx] %(message)s")
    for noisy in ("mcp", "httpx"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    mcp.run("stdio")
