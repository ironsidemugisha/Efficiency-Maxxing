"""Host side of the sandbox.

local  (default): separate Python process, empty environment, temp working dir,
                  CPU / memory / file-size / process limits. Keys never enter it,
                  but it can still reach the network and filesystem.
docker:           same child inside `docker run --network none --read-only`,
                  so the script cannot reach the network or your files at all.
                  Set CODE_MODE_SANDBOX=docker.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

CHILD = Path(__file__).with_name("sandbox_child.py")
LINE_LIMIT = 32 * 2**20


@dataclass
class RunResult:
    stdout: str = ""
    error: str | None = None
    tool_calls: int = 0
    seconds: float = 0.0
    timed_out: bool = False
    calls: list = field(default_factory=list)
    failures: list = field(default_factory=list)

    def render(self) -> str:
        parts = []
        if self.stdout:
            parts.append(self.stdout.rstrip())
        if self.error:
            parts.append("[error]\n" + self.error)
        if self.timed_out:
            parts.append("[error] script timed out. Make fewer calls, use parallel(), or raise timeout_seconds.")
        if self.failures:
            lines = [f"- {name}: {' '.join(err.split())[:300]}" for name, err in self.failures[:10]]
            if len(self.failures) > 10:
                lines.append(f"- ... and {len(self.failures) - 10} more")
            parts.append(f"[{len(self.failures)} failed tool call(s)]\n" + "\n".join(lines))
        if not parts:
            parts.append("(script printed nothing; use print() to return results)")
        parts.append(f"[{self.tool_calls} tool calls, {self.seconds:.1f}s]")
        return "\n".join(parts)


def _limits():
    import resource
    for lim, val in ((resource.RLIMIT_CPU, 60), (resource.RLIMIT_FSIZE, 20 * 2**20),
                     (resource.RLIMIT_NPROC, 0 if sys.platform != "darwin" else 1)):
        try:
            resource.setrlimit(lim, (val, val))
        except (ValueError, OSError):
            pass
    if sys.platform.startswith("linux"):
        try:
            resource.setrlimit(resource.RLIMIT_AS, (1024 * 2**20, 1024 * 2**20))
        except (ValueError, OSError):
            pass


def _command(workdir: str) -> tuple[list[str], dict]:
    mode = os.environ.get("CODE_MODE_SANDBOX", "local").lower()
    if mode == "docker":
        docker = shutil.which("docker")
        if not docker:
            raise RuntimeError("CODE_MODE_SANDBOX=docker but docker is not installed")
        image = os.environ.get("CODE_MODE_DOCKER_IMAGE", "python:3.12-slim")
        return [docker, "run", "--rm", "-i", "--network", "none", "--read-only",
                "--memory", "512m", "--cpus", "1", "--pids-limit", "64",
                "--tmpfs", "/tmp:size=64m", "--security-opt", "no-new-privileges",
                "--cap-drop", "ALL", "-e", "PYTHONDONTWRITEBYTECODE=1",
                "-v", f"{CHILD}:/sbx/child.py:ro", image,
                "python", "-I", "/sbx/child.py"], {"PATH": os.environ.get("PATH", "")}
    env = {"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1", "HOME": workdir,
           "TMPDIR": workdir, "PYTHONIOENCODING": "utf-8"}
    if os.name == "nt":
        env["SYSTEMROOT"] = os.environ.get("SYSTEMROOT", "")
    return [sys.executable, "-I", str(CHILD)], env


async def run(code: str, tool_names: list[str], call_tool, timeout: float = 120) -> RunResult:
    """call_tool: async (name, args) -> value; raises on failure."""
    res = RunResult()
    t0 = time.perf_counter()
    workdir = tempfile.mkdtemp(prefix="codemode-")
    cmd, env = _command(workdir)
    kw = {"preexec_fn": _limits} if os.name == "posix" and "docker" not in cmd[0] else {}
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, cwd=workdir, env=env, limit=LINE_LIMIT, **kw)

    async def serve_one(name, args):
        res.tool_calls += 1
        res.calls.append(name)
        try:
            if name not in tool_names:
                raise PermissionError(f"unknown tool {name}")
            return {"result": await call_tool(name, args or {})}
        except Exception as e:  # noqa: BLE001 - errors go back to the script
            msg = str(e) if type(e).__name__ == "ToolCallError" else f"{type(e).__name__}: {e}"
            res.failures.append((name, msg))
            return {"error": msg[:4000]}

    async def send(obj):
        proc.stdin.write((json.dumps(obj, default=str) + "\n").encode())
        await proc.stdin.drain()

    async def loop():
        await send({"code": code, "tools": tool_names})
        while True:
            line = await proc.stdout.readline()
            if not line:
                err = (await proc.stderr.read()).decode(errors="replace")[-4000:]
                res.error = res.error or ("sandbox exited unexpectedly\n" + err).strip()
                return
            msg = json.loads(line)
            if msg.get("done"):
                res.stdout, res.error = msg.get("stdout", ""), msg.get("error")
                return
            if "batch" in msg:
                batch = msg["batch"][:500]
                results = await asyncio.gather(*(serve_one(b.get("call"), b.get("args")) for b in batch))
                await send({"id": msg["id"], "results": list(results)})
            else:
                reply = await serve_one(msg.get("call"), msg.get("args"))
                await send({"id": msg["id"], **reply})

    try:
        await asyncio.wait_for(loop(), timeout)
    except asyncio.TimeoutError:
        res.timed_out = True
    except Exception as e:  # noqa: BLE001
        res.error = f"sandbox failure: {type(e).__name__}: {e}"
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        await proc.wait()
        shutil.rmtree(workdir, ignore_errors=True)
    res.seconds = time.perf_counter() - t0
    return res
