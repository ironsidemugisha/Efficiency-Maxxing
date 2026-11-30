"""End-to-end: launch code-mode-mcp as a real MCP server (stdio), point it at
the demo Gmail/Calendar server, and drive it the way Claude would.

Run:  python tests/test_e2e.py     (no network, no API key, no Google account)
"""
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parents[1]
SECRET = "sk-test-DO-NOT-LEAK-123"


def text(res):
    return "\n".join(c.text for c in res.content if c.type == "text")


async def main():
    home = Path(tempfile.mkdtemp())
    cfg = home / "servers.json"
    cfg.write_text(json.dumps({"mcpServers": {
        "google": {"command": sys.executable, "args": [str(ROOT / "examples" / "demo_google_server.py")]},
        "broken": {"command": "definitely-not-a-real-binary-xyz"},
        "flaky": {"command": sys.executable, "args": [str(ROOT / "tests" / "flaky_server.py")]},
        "needs_env": {"command": "x", "env": {"K": "${UNSET_VAR_FOR_TEST}"}},
    }}))
    env = {**os.environ, "CODE_MODE_HOME": str(home), "ANTHROPIC_API_KEY": SECRET}
    params = StdioServerParameters(command=sys.executable, args=["-m", "code_mode_mcp.cli"], env=env)
    async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
        init = await s.initialize()
        assert "maxx it" in (init.instructions or "")
        names = {t.name for t in (await s.list_tools()).tools}
        assert names == {"maxx", "maxx_tools", "maxx_rerun", "maxx_pending", "maxx_approve", "maxx_schedule"}, names

        listing = text(await s.call_tool("maxx_tools", {}))
        assert "google: ok (4 tools)" in listing and "flaky: ok (4 tools)" in listing, listing
        assert "broken: error" in listing and "needs_env: error: RuntimeError: missing environment variables: UNSET_VAR_FOR_TEST" in listing, listing

        stubs = text(await s.call_tool("maxx_tools", {"query": "calendar event"}))
        assert "def google__manage_event(*, user_google_email: str, action: str, summary: str | None = None" in stubs, stubs

        # 1. inbox digest workflow, unchanged from examples/
        digest = (ROOT / "examples/workflows/inbox_digest.py").read_text()
        out = text(await s.call_tool("maxx", {"code": digest, "save_as": "inbox"}))
        assert "UNREAD (5)" in out and "Dr. Patel" in out and "Gym" in out, out
        assert "[3 tool calls" in out and "saved as workflow 'inbox'" in out, out

        # 2. add events, with duplicate skipping
        add = (ROOT / "examples/workflows/add_events.py").read_text().replace(
            'EVENTS = [', 'EVENTS = [("Gym", "2026-11-30T07:00", "2026-11-30T08:00", ""),\n'
            '    ("Dentist", "2026-12-03T15:30", "2026-12-03T16:30", "cleaning"),')
        # writes are held for approval, not made
        out = text(await s.call_tool("maxx", {"code": add}))
        assert "[held for approval]" in out and "google__manage_event" in out, out
        assert "skipped (already on calendar) Gym" in out, out
        pend = text(await s.call_tool("maxx_pending", {}))
        assert pend.count("google__manage_event") == 2 and "Dentist" in pend, pend
        out = text(await s.call_tool("maxx_approve", {"ids": ["all"]}))
        assert out.count(" done: google__manage_event") == 2, out
        assert "Nothing waiting" in text(await s.call_tool("maxx_pending", {}))
        out = text(await s.call_tool("maxx", {"code": "print(google__get_events(user_google_email='x', time_min='2026-12-03T00:00', time_max='2026-12-04T00:00'))"}))
        assert "Dentist" in out, out
        # built-in brain server is reachable from scripts
        out = text(await s.call_tool("maxx", {"code": "brain__remember(title='t', body='hello brain')\nprint(brain__recall(query='hello')[0]['title'])"}))
        assert out.startswith("t"), out

        # 3. saved workflow reruns without the model
        assert "inbox" in text(await s.call_tool("maxx_rerun", {}))
        assert "UNREAD (5)" in text(await s.call_tool("maxx_rerun", {"name": "inbox"}))

        # 3b. a saved workflow whose tools changed schema is refused, not run
        meta = home / "workflows" / "inbox.json"
        m = json.loads(meta.read_text())
        m["schema_hash"] = "0000"
        meta.write_text(json.dumps(m))
        out = text(await s.call_tool("maxx_rerun", {"name": "inbox"}))
        assert out.startswith("[stale]") and "not run" in out, out

        # 4. secrets: env is empty in the sandbox, and the key is not in any output
        out = text(await s.call_tool("maxx", {"code":
            "import os\nprint(sorted(os.environ))\nprint(os.environ.get('ANTHROPIC_API_KEY'))"}))
        assert SECRET not in out and "ANTHROPIC_API_KEY" not in out.split("\n")[0], out

        # 5. errors come back as tracebacks; tool errors are catchable
        out = text(await s.call_tool("maxx", {"code":
            "try:\n    google__search_gmail_messages(user_google_email='x')\n"
            "except ToolError as e:\n    print('caught', 'query' in str(e))\n1/0"}))
        assert "caught True" in out and "ZeroDivisionError" in out, out

        # 6. stray writes to fd 1 cannot corrupt the protocol; timeouts are enforced
        out = text(await s.call_tool("maxx", {"code": "import os\nos.write(1, b'garbage\\n')\nprint('fine')"}))
        assert "fine" in out, out
        out = text(await s.call_tool("maxx", {"code": "while True: pass", "timeout_seconds": 5}))
        assert "timed out" in out, out

        # 7. failures are labelled: auth, rate limit, unknown tool
        out = text(await s.call_tool("maxx", {"code":
            "for f in (flaky__expired, flaky__throttled):\n"
            "    try:\n        f()\n    except ToolError as e:\n        print(str(e).splitlines()[0][:40])\n"
            "flaky__expired()"}))
        assert "[auth] 'flaky' needs you to sign in again" in out, out
        assert "[rate limit] 'flaky'" in out and "[3 failed tool call(s)]" in out, out
        out = text(await s.call_tool("maxx", {"code": "print(parallel([(flaky__ping, {}), (flaky__expired, {})]))"}))
        assert "pong" in out and "[1 failed tool call(s)]" in out, out

        # 8. a crashed server is restarted automatically
        before = text(await s.call_tool("maxx", {"code": "print(flaky__ping())"})).split()[1]
        out = text(await s.call_tool("maxx", {"code": "flaky__die()"}))
        assert "[server crashed] 'flaky' died during die and was restarted" in out, out
        out = text(await s.call_tool("maxx", {"code": "print(flaky__ping())"}))
        assert out.startswith("pong") and out.split()[1] != before, out

        # 9. no subprocess spawning from scripts (POSIX)
        if sys.platform.startswith("linux") and os.geteuid() != 0:
            out = text(await s.call_tool("maxx", {"code": "import subprocess\nsubprocess.run(['true'])"}))
            assert "error" in out.lower(), out
    print("all e2e checks passed")


if __name__ == "__main__":
    asyncio.run(main())
