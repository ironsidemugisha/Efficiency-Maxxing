"""Test-only MCP server that fails on purpose: expired auth, rate limits, crashes."""
import os

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("flaky", log_level="WARNING")


@mcp.tool()
def ping() -> str:
    """Returns pong and this server's process id."""
    return f"pong {os.getpid()}"


@mcp.tool()
def expired() -> str:
    """Always fails like an expired Google token."""
    raise RuntimeError("401 Unauthorized: invalid_grant (Token has been expired or revoked.)")


@mcp.tool()
def throttled() -> str:
    """Always fails like a rate limit."""
    raise RuntimeError("HTTP 429 Too Many Requests: quota exceeded")


@mcp.tool()
def die() -> str:
    """Kills this server process."""
    os._exit(1)


if __name__ == "__main__":
    mcp.run("stdio")
