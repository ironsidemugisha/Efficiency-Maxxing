"""Runs inside the sandbox process. Never imports the real tools: every tool
call is a JSON-RPC line written to the host over a pipe, and the host answers.

argv: <request_fd> <response_fd> <script_path> <tool_name> [<tool_name> ...]
"""
import json
import os
import sys


def main():
    req_fd, resp_fd, script_path = int(sys.argv[1]), int(sys.argv[2]), sys.argv[3]
    tool_names = sys.argv[4:]
    req = os.fdopen(req_fd, "w", buffering=1)
    resp = os.fdopen(resp_fd, "r")

    def make_stub(name):
        def stub(*args, **kwargs):
            if args:
                raise TypeError(f"{name}() takes keyword arguments only")
            req.write(json.dumps({"tool": name, "args": kwargs}) + "\n")
            reply = json.loads(resp.readline())
            if "error" in reply:
                raise RuntimeError(f"{name} failed: {reply['error']}")
            return reply["result"]
        stub.__name__ = name
        return stub

    def parallel(calls):
        """Run [(tool_fn, {kwargs}), ...] concurrently on the host; returns results in order."""
        batch = [{"tool": fn.__name__, "args": kw} for fn, kw in calls]
        req.write(json.dumps({"batch": batch}) + "\n")
        replies = json.loads(resp.readline())["results"]
        out = []
        for b, r in zip(batch, replies):
            if "error" in r:
                raise RuntimeError(f"{b['tool']} failed: {r['error']}")
            out.append(r["result"])
        return out

    env = {"__name__": "__main__", "__builtins__": __builtins__, "parallel": parallel}
    for n in tool_names:
        env[n] = make_stub(n)

    with open(script_path) as f:
        code = f.read()
    exec(compile(code, "agent_script.py", "exec"), env)


if __name__ == "__main__":
    main()
