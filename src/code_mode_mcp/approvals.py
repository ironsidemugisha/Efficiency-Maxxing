"""Dry-run / approve mode.

A tool call is a WRITE when its MCP annotations say destructiveHint=true, or,
when the server gives no annotations, when its name looks like a write
(send, delete, create, update, ...). Reads always run. Writes are handled by mode:

  allow    run it                        (`--yes`, or CODE_MODE_WRITES=allow)
  ask      ask on the terminal: y/N      (interactive `maxx run`)
  queue    don't run it; save it as pending and return {"held": id}
           (scheduled runs and the MCP server); approve later with
           `maxx approve <id|all>` or the maxx_approve tool
  dry-run  don't run it during the script; collect every write, then show the
           list and wait for your yes (`maxx run NAME --dry-run`); writes run only
           after you say yes
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import uuid
from pathlib import Path

from .config import HOME_DIR
from .hub import ToolInfo

WRITE_NAME = re.compile(
    r"(^|_)(send|delete|remove|trash|archive|create|update|edit|write|modify|move|rename|post|"
    r"reply|forward|manage|set|add|insert|append|share|upload|publish|cancel|respond|label|"
    r"mark|clear|drop|merge|close|approve|invite|transfer|pay|purchase|book)(_|$)", re.I)
MODES = ("allow", "ask", "queue", "dry-run")


def is_write(t: ToolInfo) -> bool:
    ann = t.annotations or {}
    if "destructiveHint" in ann or "readOnlyHint" in ann:
        if ann.get("readOnlyHint"):
            return False
        return bool(ann.get("destructiveHint", True))   # MCP default for non-read-only tools is destructive
    return bool(WRITE_NAME.search(t.name))


def pending_path() -> Path:
    return HOME_DIR / "pending.json"


def load_pending() -> list[dict]:
    p = pending_path()
    try:
        return json.loads(p.read_text()) if p.exists() else []
    except ValueError:
        return []


def save_pending(items: list[dict]):
    p = pending_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(items, indent=1, default=str))
    os.replace(tmp, p)


def _short(args: dict, n: int = 300) -> str:
    s = json.dumps(args, default=str, ensure_ascii=False)
    return s if len(s) <= n else s[:n] + "...}"


class WriteGate:
    """Wraps hub.call. Reads pass through; writes follow the mode."""

    def __init__(self, hub, mode: str = "queue", source: str = "", ask_fn=None):
        if mode not in MODES:
            raise ValueError(f"write mode must be one of {MODES}")
        self.hub, self.mode, self.source = hub, mode, source
        self.ask_fn = ask_fn or _tty_ask
        self.held: list[dict] = []
        self.allow_all = False
        self.ai_cost = 0.0     # cost of ai__write calls made by the script, for the run log

    async def _call(self, name, args):
        res = await self.hub.call(name, args)
        if isinstance(res, dict) and name.startswith("ai__"):
            self.ai_cost += float(res.get("cost_usd") or 0)
        return res

    async def __call__(self, name: str, args: dict):
        info = self.hub.tools.get(name)
        if info is None or not is_write(info) or self.mode == "allow" or self.allow_all:
            return await self._call(name, args)
        if self.mode == "ask":
            ans = self.ask_fn(name, args)
            if ans == "all":
                self.allow_all = True
            if ans in ("yes", "all"):
                return await self._call(name, args)
            raise PermissionError(f"you declined {name}")
        item = {"id": uuid.uuid4().hex[:8], "tool": name, "args": args, "source": self.source,
                "created": time.time()}
        self.held.append(item)
        if self.mode == "queue":
            save_pending(load_pending() + [item])
            return {"held": item["id"], "status": "waiting for approval", "tool": name}
        return {"dry_run": True, "would_call": name}

    def summary(self) -> str:
        if not self.held:
            return ""
        head = ("[held for approval] approve with `maxx approve all` or maxx_approve"
                if self.mode == "queue" else "[dry run] these writes were NOT made")
        return head + "\n" + "\n".join(f"- {h['id']}: {h['tool']}({_short(h['args'])})" for h in self.held)


def _tty_ask(name, args) -> str:
    if not sys.stdin or not sys.stdin.isatty():
        return "no"
    print(f"\nmaxx wants to run a WRITE: {name}({_short(args, 600)})", file=sys.stderr)
    a = input("Allow? [y]es / [n]o / [a]ll writes this run: ").strip().lower()
    return {"y": "yes", "yes": "yes", "a": "all", "all": "all"}.get(a, "no")


async def run_items(hub, items: list[dict]) -> list[str]:
    out = []
    for it in items:
        try:
            res = await hub.call(it["tool"], it["args"])
            out.append(f"{it['id']} done: {it['tool']} -> {str(res)[:200]}")
            it["done"] = True
        except Exception as e:  # noqa: BLE001
            out.append(f"{it['id']} FAILED: {it['tool']}: {e}"[:400])
    return out


def confirm_all(items: list[dict], ask_line=None) -> bool:
    """Show the writes a dry run collected and wait for yes. Non-interactive -> False."""
    print(f"\n[dry run] the script wants to make {len(items)} write(s):", file=sys.stderr)
    for it in items:
        print(f"  - {it['tool']}({_short(it['args'], 600)})", file=sys.stderr)
    if ask_line is None:
        if not sys.stdin or not sys.stdin.isatty():
            return False
        ask_line = lambda: input("Make these writes now? [y/N]: ")  # noqa: E731
    try:
        answer = ask_line()
    except (EOFError, KeyboardInterrupt):  # closed or interrupted terminal = no
        print(file=sys.stderr)
        return False
    return answer.strip().lower() in ("y", "yes")


async def approve(hub, ids: list[str] | None) -> list[str]:
    """Run held writes. ids=None means all. Returns one line per item."""
    items = load_pending()
    chosen = [i for i in items if ids is None or i["id"] in ids]
    out = await run_items(hub, chosen)
    done = {i["id"] for i in chosen if i.get("done")}
    save_pending([i for i in load_pending() if i["id"] not in done])
    return out


def reject(ids: list[str] | None) -> int:
    items = load_pending()
    keep = [i for i in items if not (ids is None or i["id"] in ids)]
    save_pending(keep)
    return len(items) - len(keep)
