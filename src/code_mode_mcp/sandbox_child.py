"""Runs INSIDE the sandbox. Standard library only, so it also runs in a bare
python Docker image. It never sees credentials: every tool call is a JSON line
sent to the host over stdout, and the host replies over stdin.

Protocol (one JSON object per line):
  host -> child  {"code": str, "tools": [names]}
  child -> host  {"id": n, "call": name, "args": {...}}  |  {"id": n, "batch": [{"call","args"}...]}
  host -> child  {"id": n, "result": x} | {"id": n, "error": str} | {"id": n, "results": [...]}
  child -> host  {"done": true, "stdout": str, "error": str | null}
"""
import io
import json
import os
import sys
import threading
import traceback

MAX_OUT = 60_000


def main():
    rpc_in = os.fdopen(os.dup(0), "r", encoding="utf-8")
    rpc_out = os.fdopen(os.dup(1), "w", encoding="utf-8", buffering=1)
    # Detach fds 0/1 so stray writes from the script cannot corrupt the RPC stream.
    devnull = os.open(os.devnull, os.O_RDWR)
    os.dup2(devnull, 0)
    os.dup2(devnull, 1)
    sys.stdin = io.StringIO("")
    out = io.StringIO()
    sys.stdout = out

    first = json.loads(rpc_in.readline())
    code, names = first["code"], first["tools"]
    lock = threading.Lock()
    counter = [0]

    def rpc(msg):
        with lock:
            counter[0] += 1
            msg["id"] = counter[0]
            rpc_out.write(json.dumps(msg) + "\n")
            return json.loads(rpc_in.readline())

    class ToolError(RuntimeError):
        pass

    def make_stub(name):
        def stub(*args, **kwargs):
            if args:
                raise TypeError(f"{name}() takes keyword arguments only")
            kwargs = {k: v for k, v in kwargs.items() if v is not None}
            reply = rpc({"call": name, "args": kwargs})
            if "error" in reply:
                raise ToolError(f"{name} failed: {reply['error']}")
            return reply["result"]
        stub.__name__ = name
        return stub

    def parallel(calls):
        """Run [(tool_fn, {kwargs}), ...] concurrently on the host. Returns results in order.
        A failed call returns a ToolError instance instead of raising, so one failure
        does not lose the other results."""
        batch = [{"call": fn.__name__, "args": {k: v for k, v in kw.items() if v is not None}}
                 for fn, kw in calls]
        reply = rpc({"batch": batch})
        if "error" in reply:
            raise ToolError(reply["error"])
        return [ToolError(f"{b['call']} failed: {r['error']}") if "error" in r else r["result"]
                for b, r in zip(batch, reply["results"])]

    env = {"__name__": "__main__", "__builtins__": __builtins__,
           "parallel": parallel, "ToolError": ToolError}
    for n in names:
        env[n] = make_stub(n)

    error = None
    try:
        exec(compile(code, "script.py", "exec"), env)
    except SystemExit:
        pass
    except BaseException:  # noqa: BLE001
        tb = traceback.format_exc().splitlines()
        # drop the frames that belong to this runner
        keep = [l for l in tb if "sandbox_child.py" not in l]
        error = "\n".join(keep)[-6000:]
    text = out.getvalue()
    if len(text) > MAX_OUT:
        text = text[:MAX_OUT] + f"\n... [truncated {len(text) - MAX_OUT} chars]"
    with lock:
        rpc_out.write(json.dumps({"done": True, "stdout": text, "error": error}) + "\n")


if __name__ == "__main__":
    main()
