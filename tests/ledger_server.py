"""Test-only MCP server whose writes leave a record on disk, so tests can count
the real side effects of retries, timeouts and restarts.

LEDGER=<path> sets the file every successful write appends one JSON line to.
"""
import json
import os
import time

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("ledger", log_level="WARNING")
LEDGER = os.environ["LEDGER"]


def _record(tool, **kw):
    with open(LEDGER, "a") as f:
        f.write(json.dumps({"tool": tool, **kw}) + "\n")


@mcp.tool()
def send_message(to: str, body: str) -> str:
    """Send a message (records it in the ledger)."""
    _record("send_message", to=to, body=body)
    return f"sent to {to}"


@mcp.tool()
def slow_send(to: str, seconds: float = 2.0) -> str:
    """Send a message after a delay (the write lands at the end)."""
    time.sleep(seconds)
    _record("slow_send", to=to)
    return f"sent to {to}"


@mcp.tool()
def send_then_die(to: str) -> str:
    """Records the write, then the process dies before it can answer."""
    _record("send_then_die", to=to)
    os._exit(1)


@mcp.tool()
def list_sent() -> list:
    """Everything sent so far."""
    if not os.path.exists(LEDGER):
        return []
    with open(LEDGER) as f:
        return [json.loads(line) for line in f if line.strip()]


if __name__ == "__main__":
    mcp.run("stdio")
