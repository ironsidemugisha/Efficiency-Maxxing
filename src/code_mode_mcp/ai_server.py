"""A small text-generation tool for maxx scripts, so one script can do work that
needs writing (tailoring, summarizing, drafting) without a round trip to you.
Enabled automatically when ANTHROPIC_API_KEY is set. Defaults to Claude Haiku 5.5.

  python -m code_mode_mcp.ai_server    # stdio MCP server (maxx starts it for you)
"""
from __future__ import annotations

from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from .agent import PRICES

mcp = FastMCP("ai", log_level="WARNING")
_client = None


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
async def write(prompt: str, system: str = "", max_tokens: int = 1500,
                model: str = "claude-haiku-5-5", effort: str = "low") -> dict[str, Any]:
    """Generate text with Claude (default Haiku 5.5, the cheapest). Use for tailoring,
    summarizing or drafting inside a script. Returns {text, model, cost_usd, truncated?}; raise max_tokens if truncated.
    Call many in parallel() for batches of drafts."""
    global _client
    import anthropic
    _client = _client or anthropic.AsyncAnthropic()
    kw = {"system": system} if system else {}
    r = await _client.messages.create(model=model, max_tokens=max(64, min(max_tokens, 16000)),
                                      output_config={"effort": effort},
                                      messages=[{"role": "user", "content": prompt}], **kw)
    if r.stop_reason == "refusal":
        raise RuntimeError("the model declined this request")
    pin, pout, pread, pwrite = PRICES.get(model, (0, 0, 0, 0))
    u = r.usage
    cost = ((u.input_tokens or 0) * pin + (u.output_tokens or 0) * pout
            + (getattr(u, "cache_read_input_tokens", 0) or 0) * pread
            + (getattr(u, "cache_creation_input_tokens", 0) or 0) * pwrite) / 1e6
    text = "".join(b.text for b in r.content if getattr(b, "type", "") == "text")
    out = {"text": text, "model": model, "cost_usd": round(cost, 6)}
    if r.stop_reason == "max_tokens":   # thinking + text ran out of room: say so instead of a silent cut
        out["truncated"] = True
    return out


if __name__ == "__main__":
    mcp.run("stdio")
