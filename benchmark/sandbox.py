"""Host side of the sandbox: runs a model-written script in a separate,
resource-limited Python process and serves its tool calls over pipes.

Isolation here is process-level only (separate interpreter, empty env, temp
cwd, CPU/memory/time limits). It does NOT block network or filesystem
access. For untrusted production use, run sandbox_child.py inside E2B,
Docker with --network none, gVisor, or Firecracker instead.
"""
import json
import os
import resource
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

import tools

CHILD = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sandbox_child.py")


@dataclass
class SandboxResult:
    stdout: str
    stderr: str
    returncode: int
    timed_out: bool
    tool_calls: int
    seconds: float
    calls: list = field(default_factory=list)


def _limits(cpu_seconds, mem_bytes):
    def apply():
        # macOS rejects some limits (e.g. RLIMIT_AS); apply what the OS supports.
        for lim, val in ((resource.RLIMIT_CPU, cpu_seconds), (resource.RLIMIT_AS, mem_bytes),
                         (resource.RLIMIT_NPROC, 64), (resource.RLIMIT_FSIZE, 10 * 2**20)):
            try:
                resource.setrlimit(lim, (val, val))
            except (ValueError, OSError):
                pass
    return apply


def run_script(script: str, timeout: float = 60, cpu_seconds: int = 20,
               mem_bytes: int = 512 * 2**20, allowed_tools=None) -> SandboxResult:
    allowed = list(allowed_tools or tools.REGISTRY)
    workdir = tempfile.mkdtemp(prefix="sbx-")
    script_path = os.path.join(workdir, "agent_script.py")
    with open(script_path, "w") as f:
        f.write(script)

    req_r, req_w = os.pipe()     # child -> host
    resp_r, resp_w = os.pipe()   # host -> child
    out = tempfile.TemporaryFile(mode="w+")
    err = tempfile.TemporaryFile(mode="w+")
    t0 = time.perf_counter()
    proc = subprocess.Popen(
        [sys.executable, "-I", CHILD, str(req_w), str(resp_r), script_path, *allowed],
        stdin=subprocess.DEVNULL, stdout=out, stderr=err, cwd=workdir,
        env={"PATH": "/usr/bin:/bin"}, pass_fds=(req_w, resp_r),
        preexec_fn=_limits(cpu_seconds, mem_bytes),
    )
    os.close(req_w)
    os.close(resp_r)

    timed_out = {"v": False}

    def kill():
        timed_out["v"] = True
        proc.kill()
    timer = threading.Timer(timeout, kill)
    timer.start()

    calls = []

    def serve(msg):
        name = msg.get("tool", "?")
        calls.append(name)
        try:
            if name not in allowed:
                raise PermissionError(f"tool {name} not allowed")
            return {"result": tools.call_tool(name, msg.get("args", {}))}
        except Exception as e:  # tool errors go back to the script
            return {"error": f"{type(e).__name__}: {e}"}

    with ThreadPoolExecutor(max_workers=16) as pool, \
            os.fdopen(req_r, "r") as reqs, os.fdopen(resp_w, "w", buffering=1) as resps:
        for line in reqs:
            try:
                msg = json.loads(line)
                if "batch" in msg:
                    reply = {"results": list(pool.map(serve, msg["batch"][:200]))}
                else:
                    reply = serve(msg)
            except Exception as e:
                reply = {"error": f"bad request: {e}"}
            try:
                resps.write(json.dumps(reply) + "\n")
            except BrokenPipeError:
                break
    proc.wait()
    timer.cancel()
    out.seek(0)
    err.seek(0)
    return SandboxResult(
        stdout=out.read()[-20000:], stderr=err.read()[-5000:],
        returncode=proc.returncode, timed_out=timed_out["v"],
        tool_calls=len(calls), seconds=time.perf_counter() - t0, calls=calls,
    )
