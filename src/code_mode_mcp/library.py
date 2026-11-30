"""Script library: named, saved scripts ("workflows") plus the shared run path that
applies the write gate and logs every run for the dashboard."""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

from . import approvals, runlog, sandbox
from .agent import schema_hash, used_tools
from .config import workflows_dir

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


def check_name(name: str):
    if not NAME_RE.match(name or ""):
        raise ValueError("workflow names use letters, digits, - and _ (max 64)")


def path_of(name: str) -> Path:
    check_name(name)
    return workflows_dir() / f"{name}.py"


def save(name: str, code: str, tools: dict | None = None, description: str = "") -> Path:
    p = path_of(name)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(code)
    meta = {"saved": time.time(), "description": description}
    if tools is not None:
        names = used_tools(code, tools)
        meta.update({"tools": names, "schema_hash": schema_hash(tools, names)})
    p.with_suffix(".json").write_text(json.dumps(meta))
    return p


def load(name: str) -> str:
    p = path_of(name)
    if not p.exists():
        raise FileNotFoundError(f"no workflow named {name!r} (see `maxx list`)")
    return p.read_text()


def listing() -> list[dict]:
    d = workflows_dir()
    out = []
    for p in sorted(d.glob("*.py")) if d.exists() else []:
        meta = {}
        try:
            meta = json.loads(p.with_suffix(".json").read_text())
        except (OSError, ValueError):
            pass
        first = next((l[1:].strip() for l in p.read_text().splitlines() if l.startswith("#")), "")
        out.append({"name": p.stem, "description": meta.get("description") or first,
                    "tools": meta.get("tools", [])})
    return out


def stale(name: str, tools: dict) -> list[str]:
    """Tools this workflow uses whose schema changed or that disappeared. [] = fine."""
    try:
        meta = json.loads(path_of(name).with_suffix(".json").read_text())
    except (OSError, ValueError):
        return []
    if "schema_hash" not in meta or schema_hash(tools, meta["tools"]) == meta["schema_hash"]:
        return []
    return [n for n in meta["tools"] if n not in tools] or meta["tools"]


def down_servers(hub, code: str) -> list[str]:
    """Configured servers this script calls (server__tool) that are not connected."""
    from .hub import pyident
    return [n for n, st in hub.servers.items()
            if not st.session and re.search(rf"\b{re.escape(pyident(n))}__\w", code)]


def down_message(hub, down: list[str], name: str = "") -> str:
    what = f"workflow {name!r}" if name else "this script"
    lines = [f"[server down] {what} uses {', '.join(map(repr, down))}, which is not connected, so it was not run:"]
    lines += [f"  {n}: {hub.servers[n].error or 'not connected'}" for n in down]
    lines.append("Nothing is wrong with the script. Fix the server (run `maxx check` in a terminal), then rerun.")
    return "\n".join(lines)


_NAME_ERR = re.compile(r"NameError: name '(\w+)' is not defined")


def _explain_name_error(hub, error: str) -> str:
    """A script calling a tool of a server that isn't connected gets a bare NameError.
    Say which server is down instead of leaving Claude to guess."""
    m = _NAME_ERR.search(error or "")
    if not m or "__" not in m.group(1):
        return error
    from .hub import pyident
    fn = m.group(1)
    for n, st in hub.servers.items():
        if fn.startswith(pyident(n) + "__"):
            if not st.session:
                return error + (f"\n[server down] {n!r} is not connected ({st.error or 'not connected'}), "
                                "so its tools don't exist in this run. Run `maxx check` in a terminal.")
            return error + f"\n[unknown tool] {n!r} has no tool {fn!r}. Run maxx_tools to see its tools."
    return error


async def execute(hub, code: str, *, name: str = "", source: str = "cli", mode: str = "queue",
                  timeout: float = 300, ask_fn=None):
    """Run code through the write gate, log the run, return (RunResult, gate)."""
    gate = approvals.WriteGate(hub, mode=mode, source=f"{source}:{name}" if name else source, ask_fn=ask_fn)
    res = await sandbox.run(code, list(hub.tools), gate, timeout=timeout)
    if res.error:
        res.error = _explain_name_error(hub, res.error)
    runlog.log_run(source=source, name=name, ok=not (res.error or res.timed_out), seconds=res.seconds,
                   tool_calls=res.tool_calls, cost_usd=gate.ai_cost, held_writes=len(gate.held),
                   error=res.error or ("timed out" if res.timed_out else None))
    return res, gate
