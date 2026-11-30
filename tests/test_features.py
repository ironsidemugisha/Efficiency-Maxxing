"""Tests for the v0.3 features (offline, no API key, no Google account):

  1 script library + scheduler    2 dry-run / approve     3 usage dashboard
  4 second-brain MCP               5 web-scrape MCP        6 job-hunt workflow

Run:  python tests/test_features.py
"""
import asyncio
import http.server
import json
import os
import plistlib
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

HOME = Path(tempfile.mkdtemp(prefix="maxx-test-"))
os.environ["CODE_MODE_HOME"] = str(HOME)          # before importing the package
os.environ["MAXX_SCHEDULER"] = "none"             # never touch the real crontab / launchd
os.environ.pop("ANTHROPIC_API_KEY", None)
ROOT = Path(__file__).resolve().parents[1]
SECRET = "sk-test-NEVER-IN-A-PLIST"

from code_mode_mcp import approvals, dashboard, library, runlog, scheduler  # noqa: E402
from code_mode_mcp.brain import Brain  # noqa: E402
from code_mode_mcp.hub import ToolInfo  # noqa: E402

PASSED = []


def check(name):
    def deco(fn):
        def run():
            r = fn()
            if asyncio.iscoroutine(r):
                asyncio.run(r)
            PASSED.append(name)
            print("PASS", name)
        run.__name__ = fn.__name__
        TESTS.append(run)
        return run
    return deco


TESTS = []


class FakeHub:
    """Stands in for Hub: tools + call(), records every call that really ran."""

    def __init__(self, handlers: dict, annotations: dict | None = None):
        self.handlers = handlers
        self.calls = []
        self.tools = {n: ToolInfo(n, n.split("__")[0], n.split("__", 1)[1], "", {"properties": {}},
                                  (annotations or {}).get(n, {})) for n in handlers}

    async def call(self, name, args):
        self.calls.append((name, args))
        return self.handlers[name](**args)


def cli(*args, stdin=None, env=None):
    e = {**os.environ, "CODE_MODE_HOME": str(HOME), "MAXX_SCHEDULER": "none", **(env or {})}
    e.pop("CODE_MODE_CONFIG", None)
    return subprocess.run([sys.executable, "-m", "code_mode_mcp.cli", *args], capture_output=True, text=True,
                          env=e, input=stdin, timeout=180)


# ------------------------------------------------------------------ 1. library + scheduler
@check("1a schedule specs parse (daily 8am, weekdays, weekly, every 30m, hourly) and bad ones fail")
def _():
    assert scheduler.parse("daily 8am") == {"calendar": [{"Hour": 8, "Minute": 0}]}
    assert scheduler.parse("daily 18:30") == {"calendar": [{"Hour": 18, "Minute": 30}]}
    assert scheduler.parse("daily 12am") == {"calendar": [{"Hour": 0, "Minute": 0}]}
    assert len(scheduler.parse("weekdays 9am")["calendar"]) == 5
    assert scheduler.parse("weekly mon 9:15am") == {"calendar": [{"Weekday": 1, "Hour": 9, "Minute": 15}]}
    assert scheduler.parse("every 30m") == {"interval": 1800}
    assert scheduler.parse("every 2h") == {"interval": 7200}
    assert scheduler.parse("hourly") == {"calendar": [{"Minute": 0}]}
    assert scheduler.cron_lines(scheduler.parse("daily 8am")) == ["0 8 * * *"]
    for bad in ("daily 25:00", "every 1m", "sometimes", "daily", "weekly funday 9am"):
        try:
            scheduler.parse(bad)
            raise AssertionError(f"{bad!r} should fail")
        except ValueError:
            pass


@check("1b launchd plist runs `maxx run NAME --scheduled` via the login shell and holds no secrets")
def _():
    os.environ["ANTHROPIC_API_KEY"] = SECRET
    try:
        pl = scheduler.plist_for("inbox-digest", scheduler.parse("daily 8am"))
    finally:
        os.environ.pop("ANTHROPIC_API_KEY")
    raw = plistlib.dumps(pl).decode()
    assert pl["Label"] == "com.maxx.inbox-digest" and pl["StartCalendarInterval"] == {"Hour": 8, "Minute": 0}
    assert pl["ProgramArguments"][1] == "-lic"
    assert "code_mode_mcp.cli run inbox-digest --scheduled" in pl["ProgramArguments"][2]
    assert SECRET not in raw and "ANTHROPIC" not in raw
    assert pl["StandardOutPath"].endswith("logs/inbox-digest.log")


@check("1c save -> list -> run NAME -> schedule daily 8am -> fire: the scheduled run is logged as source=schedule")
def _():
    (HOME / "servers.json").write_text(json.dumps({"mcpServers": {
        "google": {"command": sys.executable, "args": [str(ROOT / "examples" / "demo_google_server.py")]}}}))
    r = cli("save", "inbox-digest", str(ROOT / "examples/workflows/inbox_digest.py"))
    assert r.returncode == 0 and "saved 'inbox-digest'" in r.stdout, r.stdout + r.stderr
    assert "inbox-digest" in cli("list").stdout
    r = cli("run", "inbox-digest")
    assert r.returncode == 0 and "UNREAD (5)" in r.stdout, r.stdout + r.stderr
    r = cli("schedule", "inbox-digest", "daily", "8am")
    assert r.returncode == 0 and "scheduled 'inbox-digest': daily 8am" in r.stdout, r.stdout + r.stderr
    assert "inbox-digest: daily 8am" in cli("schedules").stdout
    r = cli("fire", "inbox-digest")
    assert "UNREAD (5)" in r.stdout, r.stdout + r.stderr
    runs = runlog.read_runs()
    assert [x["source"] for x in runs if x["name"] == "inbox-digest"] == ["cli", "schedule"], runs
    assert "unscheduled" in cli("unschedule", "inbox-digest").stdout
    cli("schedule", "inbox-digest", "daily", "8am")  # keep it for the dashboard test


@check("1d bad names, missing workflows and stale schemas are refused with clear messages")
def _():
    for bad in ("../x", "a b", ""):
        try:
            library.check_name(bad)
            raise AssertionError(bad)
        except ValueError:
            pass
    r = cli("run", "nope")
    assert r.returncode == 2 and "no workflow named 'nope'" in r.stderr, r.stderr
    hub = FakeHub({"g__read": lambda: 1})
    library.save("stale-test", "print(g__read())", hub.tools)
    assert library.stale("stale-test", hub.tools) == []
    hub.tools["g__read"].schema = {"properties": {"x": {"type": "string"}}}
    assert library.stale("stale-test", hub.tools) == ["g__read"]


# ------------------------------------------------------------------ 2. dry-run / approve
def _write_hub():
    return FakeHub({"mail__search": lambda q="": ["m1", "m2"],
                    "mail__send_message": lambda to, body: {"sent": to},
                    "notes__remember": lambda title: {"ok": title},
                    "cal__get_events": lambda: []},
                   annotations={"notes__remember": {"destructiveHint": False},
                                "cal__get_events": {"readOnlyHint": True}})


SCRIPT = "ids = mail__search(q='x')\nfor i in ids:\n    print(mail__send_message(to=i, body='hi'))\nprint(notes__remember(title='t'))"


@check("2a writes are detected from annotations first, then from the tool name")
def _():
    t = _write_hub().tools
    assert approvals.is_write(t["mail__send_message"]) and not approvals.is_write(t["mail__search"])
    assert not approvals.is_write(t["notes__remember"])            # destructiveHint=False wins over the name
    assert not approvals.is_write(t["cal__get_events"])
    assert approvals.is_write(ToolInfo("x", "s", "anything", "", {}, {"readOnlyHint": False}))


@check("2b dry-run: reads run, writes are only collected; nothing is sent until you say yes")
async def _():
    hub = _write_hub()
    res, gate = await library.execute(hub, SCRIPT, mode="dry-run")
    sent = [c for c in hub.calls if c[0] == "mail__send_message"]
    assert not res.error and sent == [] and len(gate.held) == 2, (res.render(), hub.calls)
    assert ("notes__remember", {"title": "t"}) in hub.calls       # safe local write still ran
    assert approvals.confirm_all(gate.held, ask_line=lambda: "n") is False
    assert [c for c in hub.calls if c[0] == "mail__send_message"] == []
    assert approvals.confirm_all(gate.held, ask_line=lambda: "y") is True
    out = await approvals.run_items(hub, gate.held)
    assert len([c for c in hub.calls if c[0] == "mail__send_message"]) == 2 and all("done" in o for o in out)


@check("2c queue: writes are saved as pending; approve runs them, reject drops them")
async def _():
    approvals.save_pending([])
    hub = _write_hub()
    res, gate = await library.execute(hub, SCRIPT, mode="queue", name="mailer")
    assert "'held'" in res.stdout and len(approvals.load_pending()) == 2
    assert [c for c in hub.calls if c[0] == "mail__send_message"] == []
    first = approvals.load_pending()[0]["id"]
    out = await approvals.approve(hub, [first])
    assert len(out) == 1 and "done" in out[0] and len(approvals.load_pending()) == 1
    assert approvals.reject(None) == 1 and approvals.load_pending() == []


@check("2d ask mode: declining a write stops it; 'all' allows the rest of the run")
async def _():
    hub = _write_hub()
    res, _ = await library.execute(hub, SCRIPT, mode="ask", ask_fn=lambda n, a: "no")
    assert "PermissionError" in (res.error or "") and not [c for c in hub.calls if c[0] == "mail__send_message"]
    hub = _write_hub()
    res, _ = await library.execute(hub, SCRIPT, mode="ask", ask_fn=lambda n, a: "all")
    assert not res.error and len([c for c in hub.calls if c[0] == "mail__send_message"]) == 2


@check("2e `maxx run --dry-run` from the CLI shows the writes and waits; 'n' (or no terminal) makes none")
def _():
    approvals.save_pending([])
    add = (ROOT / "examples/workflows/add_events.py")
    r = cli("run", str(add), "--dry-run", stdin="n\n")
    assert "[dry run] the script wants to make" in r.stderr and "google__manage_event" in r.stderr, r.stderr
    assert "NOT made" in r.stdout and len(approvals.load_pending()) >= 1, r.stdout
    r = cli("approve", "all")
    assert "done: google__manage_event" in r.stdout, r.stdout + r.stderr
    assert approvals.load_pending() == []


# ------------------------------------------------------------------ 3. dashboard
@check("3a run log records cost and estimated savings; dashboard shows runs, the schedule and pending writes")
def _():
    rec = runlog.log_run(source="cli", name="x", ok=True, seconds=1.0, tool_calls=10, cost_usd=0.001,
                         path=HOME / "tmp-runs.jsonl")
    assert rec["baseline_cost_usd"] == round(0.0034 + 0.0123, 6) and rec["saved_usd"] > 0
    assert runlog.baseline_estimate(0) == (0.0, 0.0)
    approvals.save_pending([{"id": "abc12345", "tool": "mail__send_message", "args": {}, "source": "schedule"}])
    page = dashboard.render()
    for needle in ("maxx dashboard", "inbox-digest", "daily 8am", "abc12345", "schedule", "<svg", "Saved (est.)"):
        assert needle in page, needle
    approvals.save_pending([])
    r = cli("dashboard", "--no-open")
    assert r.returncode == 0 and (HOME / "dashboard.html").exists(), r.stderr
    html = (HOME / "dashboard.html").read_text()
    assert "<script" not in html.lower()                         # static page, no JS, nothing loaded remotely
    assert "http://" not in html and "https://" not in html


@check("3b dashboard escapes workflow names and errors")
def _():
    page = dashboard.render([{"ts": 0, "name": "<img src=x>", "source": "cli", "ok": False,
                              "error": "<script>alert(1)</script>"}])
    assert "<img src=x>" not in page and "<script>alert" not in page


# ------------------------------------------------------------------ 4. second brain
@check("4a brain: remember / recall (full-text) / replace / get / tags / forget / stats")
def _():
    b = Brain(HOME / "brain-test.db")
    a = b.remember("resume", "Led payments product at Acme. SQL, A/B testing.", ["me"])
    b.remember("trip", "Lisbon in May, book flights", ["travel"])
    assert b.recall("payments")[0]["title"] == "resume"
    assert b.recall(tag="travel")[0]["title"] == "trip"
    r = b.remember("resume", "Senior PM. Payments, growth.", ["me"], replace=True)
    assert r == {"id": a["id"], "status": "updated"} and "growth" in b.get(title="resume")["body"]
    assert b.stats()["notes"] == 2
    b.forget(a["id"])
    assert b.stats()["notes"] == 1 and b.recall("payments") == []


@check("4b brain MCP server: scripts can write and read notes; CLI `brain add/search` uses the same store")
def _():
    note = HOME / "resume.md"
    note.write_text("# Me\n- Led checkout redesign, +12% conversion\n- Ran pricing experiments in SQL\n")
    r = cli("brain", "add", "resume", str(note), "--tags", "me")
    assert r.returncode == 0 and "note" in r.stdout, r.stderr
    assert "resume" in cli("brain", "search", "checkout").stdout
    from code_mode_mcp import brain as brain_mod
    tools = {t.name: t for t in asyncio.run(brain_mod.mcp.list_tools())}
    assert {"remember", "recall", "get_note", "forget", "brain_stats"} <= set(tools)
    assert tools["forget"].annotations.destructiveHint is True
    assert tools["remember"].annotations.destructiveHint is False


# ------------------------------------------------------------------ 5. web scrape
PAGES = {
    "/robots.txt": ("text/plain", "User-agent: *\nDisallow: /private\n"),
    "/jobs": ("text/html", """<html><head><title>Jobs</title><meta name="description" content="Open roles">
        <meta property="og:title" content="We're hiring"><script type="application/ld+json">
        {"@type": "JobPosting", "title": "Senior PM"}</script></head><body><main>
        <h1>Open roles</h1><ul><li class="job"><a href="/j/1">Product Manager</a><span class="loc">Remote</span></li>
        <li class="job"><a href="/j/2">Senior PM, Growth</a><span class="loc">NYC</span></li></ul>
        <table><tr><th>Team</th><th>Openings</th></tr><tr><td>Product</td><td>2</td></tr></table>
        <script>var tracking = 1;</script></main></body></html>"""),
    "/api": ("application/json", '{"jobs": [{"title": "PM"}]}'),
    "/private/x": ("text/html", "<p>secret</p>"),
}


class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        if self.path not in PAGES:
            self.send_response(404)
            self.end_headers()
            return
        ctype, body = PAGES[self.path]
        self.send_response(200)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *a):
        pass


@check("5a web: fetch_page / extract / get_tables / fetch_json / get_metadata, robots.txt respected")
async def _():
    from code_mode_mcp import web
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        p = await web.fetch_page(base + "/jobs", links=True)
        assert p["title"] == "Jobs" and "Product Manager" in p["text"] and "tracking" not in p["text"], p
        assert any(l["href"] == base + "/j/1" for l in p["links"]), p["links"]
        rows = await web.extract(base + "/jobs", {"title": "a", "link": "a@href", "loc": ".loc"}, item_selector="li.job")
        assert rows == [{"title": "Product Manager", "link": base + "/j/1", "loc": "Remote"},
                        {"title": "Senior PM, Growth", "link": base + "/j/2", "loc": "NYC"}], rows
        t = await web.get_tables(base + "/jobs")
        assert t == [{"headers": ["Team", "Openings"], "rows": [["Product", "2"]]}], t
        j = await web.fetch_json(base + "/api")
        assert j["data"]["jobs"][0]["title"] == "PM"
        m = await web.get_metadata(base + "/jobs")
        assert m["meta"]["description"] == "Open roles" and m["meta"]["og:title"] == "We're hiring", m
        assert m["json_ld"][0]["title"] == "Senior PM", m
        for bad, err in ((base + "/private/x", PermissionError), ("file:///etc/passwd", ValueError),
                         (base + "/missing", RuntimeError)):
            try:
                await web.fetch_page(bad)
                raise AssertionError(bad)
            except err:
                pass
    finally:
        srv.shutdown()


@check("5b web tools are all read-only, so they never wait for approval")
def _():
    from code_mode_mcp import web
    tools = asyncio.run(web.mcp.list_tools())
    assert {t.name for t in tools} == {"fetch_page", "fetch_json", "extract", "get_tables", "get_metadata"}
    assert all(t.annotations.readOnlyHint for t in tools)
    from code_mode_mcp import ai_server
    assert all(t.annotations.readOnlyHint for t in asyncio.run(ai_server.mcp.list_tools()))


# ------------------------------------------------------------------ 6. job hunt
JOB_TEXT = ("We want a product manager to own checkout and payments. You will run pricing experiments, "
            "write SQL, partner with engineering and design, and grow conversion.")


def _job_hub(with_ai: bool):
    notes = {}
    h = {
        "brain__get_note": lambda title: {"title": title, "body": (
            "Senior PM\n- Led checkout redesign, +12% conversion\n- Ran pricing experiments in SQL\n"
            "- Shipped mobile onboarding")},
        "brain__remember": lambda title, body, tags=None, replace=False: notes.__setitem__(title, body) or {"id": 1},
        "web__fetch_json": lambda url: _boards(url),
        "mail__send_message": lambda **k: {"sent": True},          # exists, must never be called
    }
    if with_ai:
        h["ai__write"] = lambda prompt, system="", max_tokens=900: {"cost_usd": 0.002, "text": (
            # one reply keeps the plain ===== layout...
            "1) TAILORED RESUME: Payments PM.\n=====\n2) OUTREACH: Hi [Name], I led checkout." if "Figma" in prompt
            # ...the other echoes the instructions above an extra ===== (as Haiku really did)
            else "Two sections, divided by =====.\n\n=====\n\n**TAILORED RESUME**\nPayments PM.\n\n=====\n\n"
                 "OUTREACH\n\nHi [Name], I led checkout.")}
    hub = FakeHub(h, annotations={"brain__remember": {"destructiveHint": False},
                                  "web__fetch_json": {"readOnlyHint": True},
                                  "brain__get_note": {"readOnlyHint": True},
                                  "ai__write": {"readOnlyHint": True}})
    return hub, notes


def _boards(url):
    if "greenhouse" in url and url.endswith("/stripe/jobs"):
        return {"data": {"jobs": [
            {"id": 11, "title": "Senior Product Manager, Payments", "absolute_url": "https://gh/11",
             "location": {"name": "USA"}},
            {"id": 12, "title": "Product Marketing Manager", "absolute_url": "https://gh/12", "location": {"name": "USA"}},
            {"id": 13, "title": "Project Manager", "absolute_url": "https://gh/13", "location": {"name": "Remote"}},
            {"id": 14, "title": "Manager, Software Engineering - Production Engineering", "absolute_url": "https://gh/14",
             "location": {"name": "Remote"}},
            {"id": 15, "title": "Product Partner Manager", "absolute_url": "https://gh/15", "location": {"name": "Remote"}}]}}
    if "greenhouse" in url and url.endswith("/figma/jobs"):
        return {"data": {"jobs": [{"id": 21, "title": "Product Manager, Growth", "absolute_url": "https://gh/21",
                                   "location": {"name": "Remote"}}]}}
    if "greenhouse" in url and url.rsplit("/", 1)[-1] in ("11", "21"):     # detail: only matched roles are fetched
        return {"data": {"content": "&lt;p&gt;" + JOB_TEXT}}
    if "greenhouse" in url and "/jobs/" in url:
        raise AssertionError(f"fetched detail for a role that did not match: {url}")
    if "lever" in url and "spotify" in url:
        raise RuntimeError("HTTP 404 for " + url)
    return {"data": {"jobs": []} if "greenhouse" in url else []}


@check("6a job hunt with AI: finds PM roles only, tailors + drafts per role in parallel, saves drafts, sends nothing")
async def _():
    hub, notes = _job_hub(with_ai=True)
    code = (ROOT / "examples/workflows/job_hunt.py").read_text()
    res, gate = await library.execute(hub, code, mode="queue", name="job-hunt")
    assert not res.error, res.render()
    out = res.stdout
    assert "2 PM roles matched, top 2 drafted with AI" in out, out
    assert "Senior Product Manager, Payments - Stripe" in out and "Product Manager, Growth - Figma" in out, out
    assert "Marketing" not in out and "Project Manager" not in out
    assert "Sources that failed (skipped): spotify (" in out and "404" in out, out
    assert "Software Engineering" not in out and "Partner" not in out, out
    assert "outreach: Hi [Name], I led checkout" in out and "OUTREACH" not in out.split("PM roles matched")[1], out
    assert len(notes) == 2 and all("OUTREACH DRAFT (not sent)" in b and "Hi [Name], I led checkout" in b
                                   for b in notes.values()), notes
    names = [c[0] for c in hub.calls]
    assert names.count("ai__write") == 2 and "mail__send_message" not in names and not gate.held
    assert "Nothing was sent" in out


@check("6b job hunt without an API key still drafts (keyword tailoring + template note)")
async def _():
    hub, notes = _job_hub(with_ai=False)
    res, _ = await library.execute(hub, (ROOT / "examples/workflows/job_hunt.py").read_text(), mode="queue")
    assert not res.error, res.render()
    assert "no API key" in res.stdout and len(notes) == 2, res.stdout
    body = next(iter(notes.values()))
    assert "Lead with these resume bullets" in body and "checkout" in body and "[Name]" in body, body


if __name__ == "__main__":
    for t in TESTS:
        t()
    print(f"\nall {len(PASSED)} feature tests passed")
