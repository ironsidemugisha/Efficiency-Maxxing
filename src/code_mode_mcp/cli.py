"""maxx command line.

  maxx                          run the MCP server over stdio (what Claude launches)
  maxx check                    connect to every server and show status
  maxx tools [query]            print the Python stubs Claude sees

Script library + scheduler
  maxx save NAME FILE           save a script as a named workflow
  maxx list                     list saved workflows
  maxx run NAME|FILE            run it (asks before each write; --dry-run shows all writes then asks once; --yes)
  maxx schedule NAME daily 8am  run it on a schedule (hourly | every 30m | weekdays 9am | weekly mon 9am)
  maxx schedules                list schedules        maxx unschedule NAME
  maxx fire NAME                trigger a scheduled job right now through the scheduler

Approvals
  maxx pending                  writes waiting for approval
  maxx approve ID|all           run them               maxx reject ID|all

Dashboard + second brain
  maxx dashboard                open the usage dashboard in your browser
  maxx brain add TITLE FILE     save a file as a note  (e.g. maxx brain add resume ~/resume.md)
  maxx brain search WORDS       search notes

API mode (needs ANTHROPIC_API_KEY)
  maxx ask "task"               maxx writes and runs the script itself
  maxx batch tasks.txt          many tasks via the Batches API at half price
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from pathlib import Path

from . import __version__, approvals, library, runlog, scheduler, stubs
from .agent import LADDER
from .config import HOME_DIR, config_path, load_config
from .hub import Hub


async def _with_hub(fn):
    hub = Hub(load_config())
    await hub.ready()
    try:
        return await fn(hub)
    finally:
        await hub.aclose()


def _hub_run(fn):
    return asyncio.run(_with_hub(fn))


def _ids(xs):
    return None if xs == ["all"] else xs


def build_parser():
    p = argparse.ArgumentParser(prog="maxx", description="maxx: code mode for Claude.",
                                formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("serve")
    sub.add_parser("check")
    t = sub.add_parser("tools")
    t.add_argument("query", nargs="*")

    s = sub.add_parser("save")
    s.add_argument("name")
    s.add_argument("file")
    s.add_argument("-d", "--description", default="")
    sub.add_parser("list")
    r = sub.add_parser("run")
    r.add_argument("target")
    r.add_argument("--timeout", type=float, default=600)
    g = r.add_mutually_exclusive_group()
    g.add_argument("--yes", action="store_true", help="allow writes without asking")
    g.add_argument("--dry-run", action="store_true", help="run reads, collect writes, show them, wait for your yes")
    g.add_argument("--queue", action="store_true", help="hold writes for `maxx approve`")
    r.add_argument("--scheduled", action="store_true", help=argparse.SUPPRESS)

    sc = sub.add_parser("schedule")
    sc.add_argument("name")
    sc.add_argument("when", nargs="+")
    sub.add_parser("schedules")
    u = sub.add_parser("unschedule")
    u.add_argument("name")
    f = sub.add_parser("fire")
    f.add_argument("name")

    sub.add_parser("pending")
    ap = sub.add_parser("approve")
    ap.add_argument("ids", nargs="*")
    rj = sub.add_parser("reject")
    rj.add_argument("ids", nargs="*")

    d = sub.add_parser("dashboard")
    d.add_argument("--no-open", action="store_true")
    br = sub.add_parser("brain")
    bsub = br.add_subparsers(dest="bcmd", required=True)
    ba = bsub.add_parser("add")
    ba.add_argument("title")
    ba.add_argument("file")
    ba.add_argument("--tags", default="")
    bs = bsub.add_parser("search")
    bs.add_argument("words", nargs="*")

    k = sub.add_parser("ask")
    k.add_argument("task", nargs="+")
    k.add_argument("--no-cache", action="store_true")
    k.add_argument("--models", default=",".join(LADDER))
    k.add_argument("--show-script", action="store_true")
    b = sub.add_parser("batch")
    b.add_argument("file")
    b.add_argument("--models", default=",".join(LADDER))
    return p


def main(argv=None):
    a = build_parser().parse_args(argv)
    if a.cmd in (None, "serve"):
        from .server import serve
        return serve()
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr, format="[maxx] %(message)s")
    try:
        return _dispatch(a)
    except (ValueError, FileNotFoundError, RuntimeError) as e:
        print(f"maxx: {e}", file=sys.stderr)
        return 2


def _dispatch(a):  # noqa: C901 - one branch per command, flat on purpose
    if a.cmd == "check":
        async def go(hub):
            print(f"config: {config_path()}")
            for n, s in hub.status().items():
                print(f"  {n}: {s}")
            return 0 if all(st.session for st in hub.servers.values()) else 1
        return _hub_run(go)

    if a.cmd == "tools":
        async def go(hub):
            q = " ".join(a.query)
            found = stubs.search(hub.tools, q, 50) if q else list(hub.tools.values())
            print("\n\n".join(stubs.stub(x) for x in found) or "no tools")
        return _hub_run(go)

    # ---------------------------------------------------------------- library
    if a.cmd == "save":
        code = Path(a.file).expanduser().read_text()
        compile(code, a.file, "exec")  # syntax check before saving

        async def go(hub):
            p = library.save(a.name, code, hub.tools, a.description)
            print(f"saved {a.name!r} -> {p}\nrun it:      maxx run {a.name}\nschedule it: maxx schedule {a.name} daily 8am")
        return _hub_run(go)

    if a.cmd == "list":
        items = library.listing()
        sched = scheduler.list_schedules()
        if not items:
            print("no saved workflows. Save one: maxx save NAME script.py")
        for w in items:
            when = f"  [{sched[w['name']]['spec']}]" if w["name"] in sched else ""
            print(f"{w['name']}{when}  {w['description']}")
        return 0

    if a.cmd == "run":
        path = Path(a.target).expanduser()
        name = ""
        if path.suffix == ".py" and path.exists():
            code = path.read_text()
        else:
            name = a.target
            code = library.load(name)
        if a.scheduled or a.queue:
            mode = "queue"
        elif a.yes:
            mode = "allow"
        elif a.dry_run:
            mode = "dry-run"
        else:
            mode = "ask" if sys.stdin.isatty() else "queue"
        source = "schedule" if a.scheduled else "cli"

        async def go(hub):
            if down := library.down_servers(hub, code):
                print(library.down_message(hub, down, name))
                return 4
            if name and (changed := library.stale(name, hub.tools)):
                print(f"[stale] tools used by {name!r} changed since it was saved: {', '.join(changed)}. "
                      f"Not run. Update the script and `maxx save {name} FILE` again.")
                return 3
            down = [n for n, st in hub.servers.items() if not st.session]
            res, gate = await library.execute(hub, code, name=name, source=source, mode=mode, timeout=a.timeout)
            if a.scheduled:
                import time as _t
                print(f"=== {name} {_t.strftime('%Y-%m-%d %H:%M:%S')} ===")
            print(res.render())
            if mode == "dry-run" and gate.held:
                if approvals.confirm_all(gate.held):
                    print("\n".join(await approvals.run_items(hub, gate.held)))
                else:
                    with approvals.locked():
                        approvals.save_pending(approvals.load_pending() + gate.held)
                    print(f"[dry run] {len(gate.held)} write(s) NOT made. Saved as pending: "
                          "`maxx approve all` to make them, `maxx reject all` to drop them.")
            elif gate.held:
                print(gate.summary())
            if down and res.error:
                print(f"[note] not connected: {', '.join(down)} (run `maxx check`)")
            return 1 if res.error or res.timed_out else 0
        return _hub_run(go)

    # ---------------------------------------------------------------- scheduler
    if a.cmd == "schedule":
        library.load(a.name)  # must exist
        print(scheduler.schedule(a.name, " ".join(a.when)))
        print(f"logs: {scheduler.logs_dir() / (a.name + '.log')}\nwrites from scheduled runs wait for `maxx approve`")
        return 0
    if a.cmd == "schedules":
        s = scheduler.list_schedules()
        print("\n".join(f"{n}: {v['spec']} ({v['backend']})" for n, v in s.items()) or "no schedules")
        return 0
    if a.cmd == "unschedule":
        print(scheduler.unschedule(a.name))
        return 0
    if a.cmd == "fire":
        print(scheduler.fire_now(a.name))
        return 0

    # ---------------------------------------------------------------- approvals
    if a.cmd == "pending":
        items = approvals.load_pending()
        if not items:
            print("nothing waiting for approval")
        for i in items:
            print(f"{i['id']}  {i['tool']}  from {i.get('source') or '?'}  [{approvals.describe(i)}]\n"
                  f"    {json.dumps(i['args'], default=str)[:500]}")
        return 0
    if a.cmd in ("approve", "reject") and not a.ids:
        print(f"say which writes: `maxx {a.cmd} ID [ID...]` or `maxx {a.cmd} all` (see `maxx pending`)",
              file=sys.stderr)
        return 2
    if a.cmd == "approve":
        if not approvals.load_pending():
            print("nothing waiting for approval")
            return 0

        async def go(hub):
            print("\n".join(await approvals.approve(hub, _ids(a.ids))) or "no matching ids")
        return _hub_run(go)
    if a.cmd == "reject":
        print(f"rejected {approvals.reject(_ids(a.ids))} write(s)")
        return 0

    # ---------------------------------------------------------------- dashboard / brain
    if a.cmd == "dashboard":
        from . import dashboard
        p = dashboard.build(open_browser=not a.no_open)
        print(f"dashboard: {p}")
        return 0
    if a.cmd == "brain":
        os.environ.setdefault("CODE_MODE_HOME", str(HOME_DIR))
        from .brain import Brain
        br = Brain()
        if a.bcmd == "add":
            body = Path(a.file).expanduser().read_text()
            r = br.remember(a.title, body, [t for t in a.tags.split(",") if t], replace=True)
            print(f"{r['status']} note {r['id']}: {a.title!r} ({len(body):,} chars)")
        else:
            for n in br.recall(" ".join(a.words), limit=20):
                print(f"{n['id']:>4}  {n['title']}  [{', '.join(n['tags'])}]  {n['updated']}\n      {n['body'][:160]}")
        return 0

    # ---------------------------------------------------------------- API mode
    if a.cmd in ("ask", "batch"):
        try:
            import anthropic
        except ImportError:
            sys.exit('API mode needs the anthropic SDK: pip install "code-mode-mcp[api] @ '
                     'git+https://github.com/ironsidemugisha/Efficiency-Maxxing"')
        from . import agent
        client = anthropic.AsyncAnthropic()
        ladder = a.models.split(",")
        cache = agent.ScriptCache(None if getattr(a, "no_cache", False) else HOME_DIR / "cache")

        def report(sol, label=""):
            print(sol.stdout.rstrip() if sol.ok else f"[failed] {sol.error}")
            how = "script cache, no model call" if sol.cache_hit else f"written by {sol.model}"
            print(f"[{label}{how} | {sol.llm_calls} model calls, {sol.tool_calls} tool calls, "
                  f"{sol.wall_seconds:.1f}s, ${sol.usage.cost_usd:.4f} | route: "
                  + " -> ".join(f"{m}: {r}" for m, r in sol.attempts) + "]", file=sys.stderr)
            runlog.log_run(source="ask" if not label else "batch", name="", ok=sol.ok, seconds=sol.wall_seconds,
                           tool_calls=sol.tool_calls, llm_calls=sol.llm_calls, cost_usd=sol.usage.cost_usd,
                           model=sol.model or "", cache_hit=sol.cache_hit, error=sol.error)

        def gate(hub):
            return approvals.WriteGate(hub, mode="ask" if sys.stdin.isatty() else "queue", source="ask")

        if a.cmd == "ask":
            async def go(hub):
                sol = await agent.solve(client, " ".join(a.task), hub.tools, gate(hub), ladder=ladder, cache=cache)
                if a.show_script and sol.script:
                    print("```python\n" + sol.script + "```", file=sys.stderr)
                report(sol)
                return 0 if sol.ok else 1
            return _hub_run(go)

        tasks = {f"t{i}": line.strip() for i, line in enumerate(Path(a.file).read_text().splitlines()) if line.strip()}

        async def go(hub):
            sols = await agent.solve_batch(
                client, tasks, hub.tools, approvals.WriteGate(hub, mode="queue", source="batch"),
                ladder=ladder, cache=cache,
                on_status=lambda bt: print(f"[batch {bt.processing_status}: "
                                           f"{bt.request_counts.processing} processing]", file=sys.stderr))
            for tid, task in tasks.items():
                print(f"\n## {task}")
                report(sols[tid], "batch | ")
            return 0 if all(s.ok for s in sols.values()) else 1
        return _hub_run(go)
    return 0


if __name__ == "__main__":
    sys.exit(main())
