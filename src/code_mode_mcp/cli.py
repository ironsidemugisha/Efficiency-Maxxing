"""Command line entry point.

  maxx                 run the MCP server over stdio (what Claude launches)
  maxx check           connect to every configured server and report status
  maxx tools [query]   print the Python stubs Claude would see
  maxx run <file|name> run a script or saved workflow directly, no model needed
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


if __name__ == "__main__":
    sys.exit(main())
