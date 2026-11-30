"""Reliability regressions: retries, timeouts, crashes, restarts and concurrency.

Every write goes to tests/ledger_server.py, which appends a line to a file each
time it really makes a write, so these tests count real side effects.

Run:  python tests/test_reliability.py      (no network, no API key)
"""
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HOME = Path(tempfile.mkdtemp(prefix="maxx-rel-"))
os.environ["CODE_MODE_HOME"] = str(HOME)          # before importing the package
os.environ["MAXX_SCHEDULER"] = "none"
os.environ.pop("ANTHROPIC_API_KEY", None)
LEDGER = HOME / "ledger.jsonl"

from mcp import ClientSession, StdioServerParameters  # noqa: E402
from mcp.client.stdio import stdio_client  # noqa: E402

from code_mode_mcp import approvals, hub as hub_mod, library  # noqa: E402
from code_mode_mcp.hub import Hub  # noqa: E402

PY = sys.executable
LEDGER_SPEC = {"command": PY, "args": [str(ROOT / "tests" / "ledger_server.py")], "env": {"LEDGER": str(LEDGER)}}
FLAKY_SPEC = {"command": PY, "args": [str(ROOT / "tests" / "flaky_server.py")]}
RESULTS = []


def check(name):
    def deco(fn):
        RESULTS.append((name, fn))
        return fn
    return deco


def sent(tool=None):
    if not LEDGER.exists():
        return []
    rows = [json.loads(line) for line in LEDGER.read_text().splitlines() if line.strip()]
    return [r for r in rows if tool is None or r["tool"] == tool]


def reset():
    LEDGER.unlink(missing_ok=True)
    approvals.save_pending([])


async def ledger_hub(**extra):
    hub = Hub({"ledger": LEDGER_SPEC, **extra})
    await hub.ready()
    assert hub.servers["ledger"].session, hub.status()
    return hub


# ------------------------------------------------------------------ crashes
@check("R1 a server crash during parallel() fails every in-flight call fast instead of hanging the run")
async def _():
    hub = Hub({"flaky": FLAKY_SPEC})
    await hub.ready()
    t0 = time.monotonic()
    res, _ = await library.execute(
        hub, "print(parallel([(flaky__die, {})] + [(flaky__ping, {}) for _ in range(5)]))",
        mode="allow", timeout=20)
    took = time.monotonic() - t0
    assert not res.timed_out and took < 10, (took, res.render())
    assert "[server crashed] 'flaky' died during die and was restarted" in res.render(), res.render()
    res, _ = await library.execute(hub, "print(flaky__ping())", mode="allow", timeout=20)
    assert res.stdout.startswith("pong"), res.render()
    assert sum(1 for st in hub.servers.values() if st.session) == 1
    await hub.aclose()


@check("R2 a write whose server dies mid-call is never retried automatically, and the error says so")
async def _():
    reset()
    hub = await ledger_hub()
    res, _ = await library.execute(hub, "ledger__send_then_die(to='x')", mode="allow", timeout=20)
    assert len(sent()) == 1, sent()
    assert "It is a write: check whether it took effect" in res.render(), res.render()
    await hub.aclose()


# ------------------------------------------------------------------ approvals
@check("R3 two approvals at once (Claude retrying maxx_approve) make each write once")
async def _():
    reset()
    hub = await ledger_hub()
    await library.execute(hub, "ledger__slow_send(to='a', seconds=1.0)", mode="queue")
    a, b = await asyncio.gather(approvals.approve(hub, None), approvals.approve(hub, None))
    assert len(sent("slow_send")) == 1, (sent(), a, b)
    assert approvals.load_pending() == []
    await hub.aclose()


@check("R4 an approval cancelled mid-write is not redone by `approve all`; it is flagged OUTCOME UNKNOWN")
async def _():
    reset()
    hub = await ledger_hub()
    await library.execute(hub, "ledger__slow_send(to='b', seconds=1.0)", mode="queue")
    job = asyncio.create_task(approvals.approve(hub, None))
    await asyncio.sleep(0.4)
    job.cancel()
    try:
        await job
    except asyncio.CancelledError:
        pass
    await asyncio.sleep(1.5)                      # the server still finishes the write it started
    assert len(sent("slow_send")) == 1, sent()
    out = await approvals.approve(hub, None)
    assert len(sent("slow_send")) == 1, (sent(), out)
    assert "OUTCOME UNKNOWN" in out[0], out
    item = approvals.load_pending()[0]
    assert approvals.state(item) == "unknown"
    assert approvals.reject([item["id"]]) == 1
    await hub.aclose()


@check("R5 a write that crashed its server during approval is not redone by `approve all`, only by id")
async def _():
    reset()
    hub = await ledger_hub()
    await library.execute(hub, "ledger__send_then_die(to='z')", mode="queue")
    first = await approvals.approve(hub, None)
    assert len(sent()) == 1 and "FAILED" in first[0], first
    again = await approvals.approve(hub, None)
    assert len(sent()) == 1 and "skipped" in again[0], again
    iid = approvals.load_pending()[0]["id"]
    await approvals.approve(hub, [iid])              # the user checked and asked for it explicitly
    assert len(sent()) == 2
    await hub.aclose()


@check("R6 a retried maxx run holds each write once, not once per attempt")
async def _():
    reset()
    hub = await ledger_hub()
    code = "print(ledger__send_message(to='dup', body='same'))"
    _, g1 = await library.execute(hub, code, mode="queue")
    res, g2 = await library.execute(hub, code, mode="queue")
    assert len(approvals.load_pending()) == 1, approvals.load_pending()
    assert g1.held[0]["id"] == g2.held[0]["id"] and "already waiting" in res.stdout, res.stdout
    # a script that deliberately makes the same write twice in ONE run still gets two
    reset()
    await library.execute(hub, code + "\n" + code, mode="queue")
    assert len(approvals.load_pending()) == 2
    await approvals.approve(hub, None)
    assert len(sent("send_message")) == 2
    await hub.aclose()


@check("R7 writes held by separate processes at the same moment are all kept (no lost updates)")
def _():
    reset()
    script = (
        "import asyncio, sys\n"
        "from code_mode_mcp import approvals\n"
        "from code_mode_mcp.hub import ToolInfo\n"
        "class H: tools = {'m__send': ToolInfo('m__send', 'm', 'send', '', {})}\n"
        "g = approvals.WriteGate(H(), mode='queue')\n"
        "async def go():\n"
        "    for i in range(40):\n"
        "        await g('m__send', {'p': sys.argv[1], 'i': i})\n"
        "asyncio.run(go())\n")
    env = {**os.environ, "CODE_MODE_HOME": str(HOME)}
    procs = [subprocess.Popen([PY, "-c", script, str(n)], env=env) for n in range(4)]
    assert all(p.wait(60) == 0 for p in procs)
    assert len(approvals.load_pending()) == 160, len(approvals.load_pending())
    approvals.save_pending([])


@check("R8 `maxx approve` / `maxx reject` with no ids do nothing (they used to act on ALL pending writes)")
def _():
    approvals.save_pending([{"id": "keep0001", "tool": "ledger__send_message", "args": {}, "source": "t"}])
    env = {**os.environ, "CODE_MODE_HOME": str(HOME)}
    for cmd in ("approve", "reject"):
        r = subprocess.run([PY, "-m", "code_mode_mcp.cli", cmd], capture_output=True, text=True, env=env, timeout=120)
        assert r.returncode == 2 and "maxx " + cmd + " all" in r.stderr, r.stderr
    assert [i["id"] for i in approvals.load_pending()] == ["keep0001"]
    approvals.save_pending([])


# ------------------------------------------------------------------ servers that are down
@check("R9 a server that failed to start is retried later instead of staying down for the whole session")
async def _():
    flag = HOME / "fail-first"
    flag.write_text("x")
    gate = (f"import os, runpy, sys\nif os.path.exists({str(flag)!r}): sys.exit(1)\n"
            f"sys.argv = [{str(ROOT / 'tests' / 'flaky_server.py')!r}]\n"
            f"runpy.run_path(sys.argv[0], run_name='__main__')\n")
    hub = Hub({"late": {"command": PY, "args": ["-c", gate]}})
    await hub.ready()
    assert not hub.servers["late"].session
    flag.unlink()
    old = hub_mod.REVIVE_AFTER
    hub_mod.REVIVE_AFTER = 0
    try:
        await hub.revive()
    finally:
        hub_mod.REVIVE_AFTER = old
    assert hub.servers["late"].session and "late__ping" in hub.tools, hub.status()
    await hub.aclose()


@check("R10 a script or saved workflow using a down server says [server down], not NameError / [stale]")
async def _():
    reset()
    hub = await ledger_hub()
    code = "print(ledger__send_message(to='w', body='hi'))"
    library.save("uses-ledger", code, hub.tools)
    await hub.aclose()
    down = Hub({"ledger": {"command": "definitely-not-a-real-binary-xyz"}})
    await down.ready()
    assert library.stale("uses-ledger", down.tools)          # tools are missing ...
    assert library.down_servers(down, code) == ["ledger"]     # ... because the server is down
    msg = library.down_message(down, ["ledger"], "uses-ledger")
    assert msg.startswith("[server down]") and "Nothing is wrong with the script" in msg, msg
    res, _ = await library.execute(down, code, mode="queue")
    assert "NameError" in res.error and "[server down] 'ledger' is not connected" in res.error, res.error
    await down.aclose()


# ------------------------------------------------------------------ schedules
@check("R12 a schedule made from a uvx install doesn't point at uv's throwaway cache (deleted by `uv cache clean`)")
def _():
    import shutil
    from code_mode_mcp import scheduler
    if not shutil.which("uvx"):
        print("     (skipped: uvx not on PATH)")
        return
    real = sys.executable
    sys.executable = str(Path.home() / ".cache" / "uv" / "archive-v0" / "AbC123" / "bin" / "python")
    try:
        cmd = scheduler._shell_command("inbox-digest")
    finally:
        sys.executable = real
    assert "archive-v0" not in cmd and " --from " in cmd and " maxx run inbox-digest --scheduled" in cmd, cmd
    assert scheduler._shell_command("x").startswith("CODE_MODE_HOME=") and "-m code_mode_mcp.cli run x" in \
        scheduler._shell_command("x")                       # normal installs are unchanged


# ------------------------------------------------------------------ through the real MCP server
@check("R11 maxx_approve that times out on Claude's side still finishes; the retry does not send again")
async def _():
    reset()
    cfg = HOME / "servers-rel.json"
    cfg.write_text(json.dumps({"builtins": False, "mcpServers": {"ledger": LEDGER_SPEC}}))
    env = {**os.environ, "CODE_MODE_HOME": str(HOME), "CODE_MODE_CONFIG": str(cfg)}
    params = StdioServerParameters(command=PY, args=["-m", "code_mode_mcp.cli"], env=env)
    async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
        await s.initialize()
        out = await s.call_tool("maxx", {"code": "print(ledger__slow_send(to='t', seconds=2))"})
        assert "held" in out.content[0].text, out
        try:
            await s.call_tool("maxx_approve", {"ids": ["all"]}, read_timeout_seconds=timedelta(seconds=0.5))
            raise AssertionError("expected a client-side timeout")
        except AssertionError:
            raise
        except Exception:  # noqa: BLE001 - the timeout Claude would see
            pass
        retry = (await s.call_tool("maxx_approve", {"ids": ["all"]})).content
        retry_text = retry[0].text if retry else ""
        await asyncio.sleep(3)
        assert len(sent("slow_send")) == 1, (sent(), retry_text)
        pend = (await s.call_tool("maxx_pending", {})).content[0].text
        assert "Nothing waiting" in pend, pend                 # the first approval finished and recorded it


async def main():
    failed = 0
    for name, fn in RESULTS:
        try:
            r = fn()
            if asyncio.iscoroutine(r):
                await asyncio.wait_for(r, 90)
            print(f"PASS {name}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"FAIL {name}\n     {type(e).__name__}: {str(e)[:600]}")
    print(f"\n{len(RESULTS) - failed}/{len(RESULTS)} reliability tests passed")
    return failed


if __name__ == "__main__":
    sys.exit(1 if asyncio.run(main()) else 0)
