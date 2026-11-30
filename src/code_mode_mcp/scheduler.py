"""Run saved workflows on a schedule.

macOS: a launchd agent per workflow (~/Library/LaunchAgents/com.maxx.<name>.plist).
Linux: a line in your crontab. Scheduled runs always use write mode "queue":
nothing gets sent or deleted until you run `maxx approve`.

Your API key is never written into the schedule. The job starts your login
shell, which loads it from your shell profile (e.g. ~/.zshrc) like a terminal would.

Specs:  hourly | every 30m | every 2h | daily 8am | daily 18:30 | weekdays 9am | weekly mon 9am
"""
from __future__ import annotations

import json
import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

from .config import HOME_DIR

DAYS = {"sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6}


def registry_path() -> Path:
    return HOME_DIR / "schedules.json"


def logs_dir() -> Path:
    return HOME_DIR / "logs"


def _time(s: str) -> tuple[int, int]:
    m = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", s.strip().lower())
    if not m:
        raise ValueError(f"can't read time {s!r}; use 8am, 8:30pm or 18:30")
    h, mi, ap = int(m.group(1)), int(m.group(2) or 0), m.group(3)
    if ap:
        if not 1 <= h <= 12:
            raise ValueError(f"bad hour in {s!r}")
        h = (h % 12) + (12 if ap == "pm" else 0)
    if not (0 <= h <= 23 and 0 <= mi <= 59):
        raise ValueError(f"bad time {s!r}")
    return h, mi


def parse(spec: str) -> dict:
    """-> {"interval": seconds} or {"calendar": [{"Hour", "Minute", "Weekday"?}, ...]}"""
    w = spec.lower().split()
    if not w:
        raise ValueError("empty schedule")
    if w == ["hourly"]:
        return {"calendar": [{"Minute": 0}]}
    if w[0] == "every" and len(w) == 2:
        m = re.fullmatch(r"(\d+)(m|min|h|hr)", w[1])
        if not m or int(m.group(1)) < 1:
            raise ValueError("use e.g. 'every 30m' or 'every 2h'")
        n = int(m.group(1)) * (3600 if m.group(2).startswith("h") else 60)
        if n < 300:
            raise ValueError("the shortest interval is 5 minutes")
        return {"interval": n}
    if w[0] == "daily" and len(w) == 2:
        h, mi = _time(w[1])
        return {"calendar": [{"Hour": h, "Minute": mi}]}
    if w[0] == "weekdays" and len(w) == 2:
        h, mi = _time(w[1])
        return {"calendar": [{"Weekday": d, "Hour": h, "Minute": mi} for d in range(1, 6)]}
    if w[0] == "weekly" and len(w) == 3 and w[1][:3] in DAYS:
        h, mi = _time(w[2])
        return {"calendar": [{"Weekday": DAYS[w[1][:3]], "Hour": h, "Minute": mi}]}
    raise ValueError(f"can't read schedule {spec!r}. Examples: hourly, every 30m, daily 8am, "
                     "weekdays 9am, weekly mon 9am")


def cron_lines(rule: dict) -> list[str]:
    if "interval" in rule:
        n = rule["interval"] // 60
        return [f"*/{n} * * * *"] if n < 60 else [f"0 */{n // 60} * * *"]
    out = []
    for c in rule["calendar"]:
        out.append(f"{c['Minute']} {c.get('Hour', '*')} * * {c.get('Weekday', '*')}")
    return out


def _label(name: str) -> str:
    return f"com.maxx.{name}"


def _in_uv_cache(exe: str) -> bool:
    """uvx runs maxx from a throwaway env in uv's cache (…/uv/archive-v0/<hash>/).
    `uv cache clean` or an upgrade deletes it, so a schedule must not point there."""
    return any(p.startswith("archive-v") for p in Path(exe).parts)


def _install_source() -> str | None:
    """Where this maxx was installed from (PEP 610 direct_url.json), as a `uvx --from` value."""
    try:
        from importlib.metadata import distribution
        d = json.loads(distribution("code-mode-mcp").read_text("direct_url.json") or "{}")
    except Exception:  # noqa: BLE001
        return None
    url = d.get("url") or ""
    vcs = d.get("vcs_info") or {}
    if vcs.get("vcs") == "git":
        rev = vcs.get("requested_revision")
        return "git+" + url + (f"@{rev}" if rev else "")
    if url.startswith("file://"):
        from urllib.parse import unquote, urlparse
        return unquote(urlparse(url).path)
    return None


def _launcher() -> str:
    """The command a scheduled job uses to start maxx. A Python inside uv's cache
    disappears on `uv cache clean`, so then go through uvx like Claude does."""
    if _in_uv_cache(sys.executable):
        src, uvx = _install_source(), shutil.which("uvx")
        if src and uvx:
            return f"{shlex.quote(uvx)} --from {shlex.quote(src)} maxx"
    return f"{shlex.quote(sys.executable)} -m code_mode_mcp.cli"


def _shell_command(name: str) -> str:
    home = shlex.quote(str(HOME_DIR))
    return f"CODE_MODE_HOME={home} exec {_launcher()} run {shlex.quote(name)} --scheduled"


def _shell() -> str:
    sh = os.environ.get("SHELL") or ("/bin/zsh" if sys.platform == "darwin" else "/bin/bash")
    return sh if Path(sh).exists() else "/bin/sh"


def backend() -> str:
    b = os.environ.get("MAXX_SCHEDULER")
    if b:
        return b
    return "launchd" if sys.platform == "darwin" else "cron"


def plist_for(name: str, rule: dict) -> dict:
    logs_dir().mkdir(parents=True, exist_ok=True)
    pl = {"Label": _label(name),
          # -l -i: login + interactive shell, so ~/.zshrc (and your API key) load like in Terminal
          "ProgramArguments": [_shell(), "-lic", _shell_command(name)],
          "StandardOutPath": str(logs_dir() / f"{name}.log"),
          "StandardErrorPath": str(logs_dir() / f"{name}.log"),
          "RunAtLoad": False}
    if "interval" in rule:
        pl["StartInterval"] = rule["interval"]
    else:
        pl["StartCalendarInterval"] = rule["calendar"] if len(rule["calendar"]) > 1 else rule["calendar"][0]
    return pl


def _plist_path(name: str) -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{_label(name)}.plist"


def _run(cmd: list[str], **kw):
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def _load_registry() -> dict:
    p = registry_path()
    try:
        return json.loads(p.read_text()) if p.exists() else {}
    except ValueError:
        return {}


def _save_registry(reg: dict):
    registry_path().parent.mkdir(parents=True, exist_ok=True)
    registry_path().write_text(json.dumps(reg, indent=1))


def _cron_get() -> list[str]:
    r = _run(["crontab", "-l"])
    return r.stdout.splitlines() if r.returncode == 0 else []


def _cron_set(lines: list[str]):
    r = _run(["crontab", "-"], input="\n".join(lines) + "\n")
    if r.returncode != 0:
        raise RuntimeError(f"crontab failed: {r.stderr.strip()}")


def schedule(name: str, spec: str) -> str:
    rule = parse(spec)
    b = backend()
    unschedule(name, quiet=True)
    if b == "launchd":
        path = _plist_path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("wb") as f:
            plistlib.dump(plist_for(name, rule), f)
        uid = os.getuid()
        r = _run(["launchctl", "bootstrap", f"gui/{uid}", str(path)])
        if r.returncode != 0:
            r = _run(["launchctl", "load", "-w", str(path)])
            if r.returncode != 0:
                raise RuntimeError(f"launchctl could not load {path}: {r.stderr.strip()}")
    elif b == "cron":
        tag = f"# maxx:{name}"
        cmd = f"{_shell()} -lic {shlex.quote(_shell_command(name))} >> {shlex.quote(str(logs_dir() / (name + '.log')))} 2>&1"
        logs_dir().mkdir(parents=True, exist_ok=True)
        _cron_set(_cron_get() + [f"{c} {cmd} {tag}" for c in cron_lines(rule)])
    reg = _load_registry()
    reg[name] = {"spec": spec, "rule": rule, "backend": b, "created": time.time()}
    _save_registry(reg)
    return f"scheduled {name!r}: {spec} ({b})"


def unschedule(name: str, quiet: bool = False) -> str:
    reg = _load_registry()
    b = (reg.get(name) or {}).get("backend") or backend()
    if b == "launchd":
        _run(["launchctl", "bootout", f"gui/{os.getuid()}/{_label(name)}"])
        _plist_path(name).unlink(missing_ok=True)
    elif b == "cron":
        lines = _cron_get()
        keep = [l for l in lines if not l.endswith(f"# maxx:{name}")]
        if keep != lines:
            _cron_set(keep)
    existed = reg.pop(name, None) is not None
    _save_registry(reg)
    if quiet:
        return ""
    return f"unscheduled {name!r}" if existed else f"{name!r} was not scheduled"


def list_schedules() -> dict:
    return _load_registry()


def fire_now(name: str) -> str:
    """Trigger the scheduled job right now through the scheduler itself (proves it fires)."""
    reg = _load_registry()
    if name not in reg:
        raise ValueError(f"{name!r} is not scheduled")
    if reg[name]["backend"] == "launchd":
        r = _run(["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{_label(name)}"])
        if r.returncode != 0:
            raise RuntimeError(f"launchctl kickstart failed: {r.stderr.strip()}")
        return f"fired {name!r} via launchd; output goes to {logs_dir() / (name + '.log')}"
    r = _run([_shell(), "-lic", _shell_command(name)], timeout=900)
    return (r.stdout + r.stderr).strip()
