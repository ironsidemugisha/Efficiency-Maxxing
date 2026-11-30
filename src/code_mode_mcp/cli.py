"""Command line entry point.

  maxx                 run the MCP server over stdio (what Claude launches)
  maxx check           connect to every configured server and report status
  maxx tools [query]   print the Python stubs Claude would see
  maxx run <file|name> run a script or saved workflow directly, no model needed
  maxx ask "task"      API mode: maxx writes the script itself (needs ANTHROPIC_API_KEY)
  maxx batch tasks.txt API mode, one task per line, via the Batches API at half price
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path

from . import __version__, sandbox, stubs
from .config import config_path, load_config, workflows_dir
from .hub import Hub
from .agent import LADDER


async def _with_hub(fn):
    hub = Hub(load_config())
    await hub.ready()
    try:
        return await fn(hub)
    finally:
        await hub.aclose()


def main(argv=None):
    p = argparse.ArgumentParser(prog="maxx", description="maxx: code mode for any MCP client.")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("serve", help="run the MCP server over stdio (default)")
    sub.add_parser("check", help="connect to configured servers and report status")
    t = sub.add_parser("tools", help="print tool stubs")
    t.add_argument("query", nargs="*")
    r = sub.add_parser("run", help="run a script file or saved workflow")
    r.add_argument("target")
    r.add_argument("--timeout", type=float, default=300)
    k = sub.add_parser("ask", help="API mode: write and run a script for a task")
    k.add_argument("task", nargs="+")
    k.add_argument("--no-cache", action="store_true", help="ignore the script cache")
    k.add_argument("--models", default=",".join(LADDER), help="routing ladder, cheapest first")
    k.add_argument("--show-script", action="store_true")
    b = sub.add_parser("batch", help="API mode for many tasks at 50%% price (slow: minutes to hours)")
    b.add_argument("file", help="text file, one task per line")
    b.add_argument("--models", default=",".join(LADDER))
    a = p.parse_args(argv)

    if a.cmd in (None, "serve"):
        from .server import serve
        return serve()

    logging.basicConfig(level=logging.WARNING, stream=sys.stderr, format="[maxx] %(message)s")

    if a.cmd == "check":
        async def go(hub):
            print(f"config: {config_path()}")
            if not hub.servers:
                print("no servers configured")
            for n, s in hub.status().items():
                print(f"  {n}: {s}")
            return 0 if all(st.session for st in hub.servers.values()) else 1
        return asyncio.run(_with_hub(go))

    if a.cmd == "tools":
        async def go(hub):
            q = " ".join(a.query)
            found = stubs.search(hub.tools, q, 50) if q else list(hub.tools.values())
            print("\n\n".join(stubs.stub(x) for x in found) or "no tools")
        return asyncio.run(_with_hub(go))

    if a.cmd == "run":
        path = Path(a.target)
        if not path.exists():
            path = workflows_dir() / f"{a.target}.py"
        if not path.exists():
            sys.exit(f"no such file or workflow: {a.target}")
        code = path.read_text()

        async def go(hub):
            res = await sandbox.run(code, list(hub.tools), hub.call, timeout=a.timeout)
            print(res.render())
            return 1 if res.error or res.timed_out else 0
        return asyncio.run(_with_hub(go))

    if a.cmd in ("ask", "batch"):
        try:
            import anthropic
        except ImportError:
            sys.exit('API mode needs the anthropic SDK: uv tool install "code-mode-mcp[api] @ '
                     'git+https://github.com/ironsidemugisha/Efficiency-Maxxing"')
        from . import agent
        from .config import HOME_DIR
        client = anthropic.AsyncAnthropic()
        ladder = a.models.split(",")
        cache = agent.ScriptCache(None if getattr(a, "no_cache", False) else HOME_DIR / "cache")

        def report(sol, label=""):
            print(sol.stdout.rstrip() if sol.ok else f"[failed] {sol.error}")
            how = "script cache, no model call" if sol.cache_hit else f"written by {sol.model}"
            print(f"[{label}{how} | {sol.llm_calls} model calls, {sol.tool_calls} tool calls, "
                  f"{sol.wall_seconds:.1f}s, ${sol.usage.cost_usd:.4f} | route: "
                  + " -> ".join(f"{m}: {r}" for m, r in sol.attempts) + "]", file=sys.stderr)

        if a.cmd == "ask":
            async def go(hub):
                sol = await agent.solve(client, " ".join(a.task), hub.tools, hub.call,
                                        ladder=ladder, cache=cache)
                if a.show_script and sol.script:
                    print("```python\n" + sol.script + "```", file=sys.stderr)
                report(sol)
                return 0 if sol.ok else 1
            return asyncio.run(_with_hub(go))

        tasks = {f"t{i}": line.strip() for i, line in enumerate(Path(a.file).read_text().splitlines())
                 if line.strip()}

        async def go(hub):
            sols = await agent.solve_batch(
                client, tasks, hub.tools, hub.call, ladder=ladder, cache=cache,
                on_status=lambda bt: print(f"[batch {bt.processing_status}: "
                                           f"{bt.request_counts.processing} processing]", file=sys.stderr))
            for tid, task in tasks.items():
                print(f"\n## {task}")
                report(sols[tid], "batch | ")
            return 0 if all(s.ok for s in sols.values()) else 1
        return asyncio.run(_with_hub(go))


if __name__ == "__main__":
    sys.exit(main())
