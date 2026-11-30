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

Held writes live in ~/.config/maxx/pending.json. Approving one marks it "running"
before the call and removes it after, so a retried or overlapping approval never
makes the same write twice, and a write whose outcome is unknown (server died,
approval interrupted) is never redone by "all", only by its id.
"""
from __future__ import annotations

import asyncio
import contextlib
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
    tmp = p.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(items, indent=1, default=str))
    os.replace(tmp, p)


@contextlib.contextmanager
def locked():
    """Exclusive lock around a read-modify-write of pending.json, across processes
    (the MCP server, `maxx run`, a scheduled run). Never held across an await."""
    p = HOME_DIR / "pending.lock"
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a") as f:
        try:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX)
        except ImportError:  # Windows: no cross-process lock
            pass
        yield


def _key(tool: str, args: dict) -> str:
    return json.dumps([tool, args], sort_keys=True, default=str)


def _alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except PermissionError:
        return True
    except (OSError, TypeError, ValueError):
        return False


def state(item: dict) -> str:
    """waiting | running (an approval is making it now) | unknown (may or may not have been made)"""
    st = item.get("status")
    if st == "running" and not (item.get("pid") == os.getpid() or _alive(item.get("pid"))):
        return "unknown"   # the process making it stopped before recording the result
    return st or "waiting"


def describe(item: dict) -> str:
    st = state(item)
    if st == "running":
        return "being made right now by another approval"
    if st == "unknown":
        why = item.get("note") or "the approval stopped before it recorded a result"
        return (f"OUTCOME UNKNOWN: {why}. Check whether it was made, then approve it by id "
                "to try again or reject it")
    return "waiting" + (f" (last attempt failed: {item['note']})" if item.get("note") else "")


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
        if self.mode == "queue":
            mine = {h["id"] for h in self.held}
            with locked():
                items = load_pending()
                # A retried run (e.g. after a timeout) holds the same write again: reuse the
                # earlier id instead of queueing a duplicate that "approve all" would send twice.
                same = next((i for i in items if i["id"] not in mine
                             and _key(i["tool"], i["args"]) == _key(name, args)), None)
                if same is None:
                    save_pending(items + [item])
            if same is not None:
                self.held.append(same)
                return {"held": same["id"], "status": "already waiting for approval (held by an earlier run)",
                        "tool": name}
            self.held.append(item)
            return {"held": item["id"], "status": "waiting for approval", "tool": name}
        self.held.append(item)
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


def _settle(item_id: str, outcome: str, note: str = ""):
    """Record how an approved write ended: done (removed), unknown, or waiting again."""
    with locked():
        items = load_pending()
        for i in items:
            if i["id"] == item_id:
                for k in ("status", "pid", "started"):
                    i.pop(k, None)
                if outcome == "unknown":
                    i["status"] = "unknown"
                if note:
                    i["note"] = note[:300]
        save_pending([i for i in items if not (i["id"] == item_id and outcome == "done")])


async def approve(hub, ids: list[str] | None) -> list[str]:
    """Run held writes. ids=None means all. Returns one line per item.

    Each write is claimed (marked running) under the lock before it is made, so
    two approvals at once, or a retry of one that timed out, can't both make it."""
    out, chosen = [], []
    with locked():
        items = load_pending()
        for i in items:
            if ids is not None and i["id"] not in ids:
                continue
            st = state(i)
            if st == "running":
                out.append(f"{i['id']} skipped: {describe(i)}")
                continue
            if st == "unknown" and ids is None:
                out.append(f"{i['id']} skipped ({i['tool']}): {describe(i)}")
                continue
            i.update(status="running", pid=os.getpid(), started=time.time())
            chosen.append(dict(i))
        save_pending(items)
    for it in chosen:
        try:
            res = await hub.call(it["tool"], it["args"])
        except asyncio.CancelledError:
            _settle(it["id"], "unknown", "the approval was cancelled while this write was being made")
            raise
        except Exception as e:  # noqa: BLE001
            msg = str(e)
            # the server died mid-call: the write may have happened, so never redo it automatically
            _settle(it["id"], "unknown" if "[server crashed]" in msg else "waiting", msg.splitlines()[0])
            out.append(f"{it['id']} FAILED: {it['tool']}: {msg}"[:400])
            continue
        _settle(it["id"], "done")
        out.append(f"{it['id']} done: {it['tool']} -> {str(res)[:200]}")
    return out


def reject(ids: list[str] | None) -> int:
    with locked():
        items = load_pending()
        keep = [i for i in items if not (ids is None or i["id"] in ids)]
        save_pending(keep)
    return len(items) - len(keep)
