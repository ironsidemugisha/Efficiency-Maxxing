"""API mode: maxx writes and runs the script itself with the Anthropic API.

This is where the optimizations that need their own model calls live. In MCP
mode the user's own Claude writes the code, so only the optimizations that
don't need a model (script cache, parallel by default, tool search) apply there.

  1. Script cache:   a task seen before reruns its saved script, with no model call.
                     The entry is invalidated when a tool it uses changes schema.
  2. Model routing:  Haiku 5.5 first, then Sonnet 5.5, then Opus 5.5 only on failure.
  3. Prompt caching: the instructions + stubs are a stable, cached system prefix.
  4. Parallel:       the prompt makes parallel() the default for independent calls.
  5. Tool search:    only the stubs relevant to the task are sent.
  6. Batch mode:     solve_batch() sends many tasks through the Message Batches
                     API at 50% of the price, for jobs that can wait.

Requires: pip install "code-mode-mcp[api]"  (the anthropic SDK) and ANTHROPIC_API_KEY.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable

from . import sandbox, stubs
from .hub import ToolInfo

LADDER = ["claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5"]
# USD per million tokens: input, output, cache read, cache write (5-minute TTL = 1.25x input)
PRICES = {
    "claude-haiku-5-5": (0.10, 0.50, 0.01, 0.125),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10, 2.50),
    "claude-opus-5-5": (4.00, 20.00, 0.20, 5.00),
}
BATCH_DISCOUNT = 0.5

SYSTEM = """You complete the user's task by writing ONE Python script.

The functions listed below are already defined in the script's global scope. Call them with keyword arguments only. Every call is a slow network round trip, so plan the whole job first and never make the same call twice.

Rules:
- DEFAULT TO parallel(). Whenever calls don't depend on each other, run them together:
      results = parallel([(fn, {"arg": x}) for x in items])
  Never call tools one by one in a loop when the calls are independent. A failed call inside parallel() returns a ToolError instance instead of raising.
- Do all filtering, joining and arithmetic in the script.
- Standard library only. No network or file access except through the functions.
- print() only the final, compact result. {answer_rule}
- Reply with exactly one ```python code block and nothing else.
- If a call raises, let it raise; you will get the traceback and can fix the script.

Available functions:
```python
def parallel(calls: list[tuple[callable, dict]]) -> list: ...

{stubs}
```"""
ANSWER_RULE_DEFAULT = "End with the result the user asked for."
CODE_BLOCK_RE = re.compile(r"```(?:python)?\n(.*?)```", re.S)

CallTool = Callable[[str, dict], Awaitable[object]]


# ------------------------------------------------------------------ results
@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cost_usd: float = 0.0

    def add(self, model: str, u, discount: float = 1.0):
        pin, pout, pread, pwrite = PRICES.get(model, (0, 0, 0, 0))
        i, o = u.input_tokens or 0, u.output_tokens or 0
        r = getattr(u, "cache_read_input_tokens", 0) or 0
        w = getattr(u, "cache_creation_input_tokens", 0) or 0
        self.input_tokens += i
        self.output_tokens += o
        self.cache_read_tokens += r
        self.cache_write_tokens += w
        self.cost_usd += discount * (i * pin + o * pout + r * pread + w * pwrite) / 1e6


@dataclass
class Solution:
    ok: bool = False
    stdout: str = ""
    error: str | None = None
    script: str | None = None
    model: str | None = None          # model that wrote the winning script; "cache" on a hit
    cache_hit: bool = False
    llm_calls: int = 0
    tool_calls: int = 0
    llm_seconds: float = 0.0
    tool_seconds: float = 0.0
    wall_seconds: float = 0.0
    tools_sent: int = 0
    usage: Usage = field(default_factory=Usage)
    attempts: list = field(default_factory=list)   # [(model, "ok" | reason)]


# ------------------------------------------------------------------ 1. script cache
def _norm(task: str) -> str:
    return " ".join(task.lower().split())


def schema_hash(tools: dict[str, ToolInfo], names) -> str:
    blob = json.dumps({n: tools[n].schema if n in tools else None for n in sorted(names)}, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def used_tools(script: str, tools: dict[str, ToolInfo]) -> list[str]:
    return sorted(n for n in tools if re.search(rf"\b{re.escape(n)}\b", script))


class ScriptCache:
    """task text -> script that solved it. Stored as JSON files, one per task."""

    def __init__(self, directory: Path | None):
        self.dir = Path(directory) if directory else None

    def _path(self, task: str) -> Path:
        return self.dir / (hashlib.sha256(_norm(task).encode()).hexdigest()[:24] + ".json")

    def get(self, task: str, tools: dict[str, ToolInfo]) -> str | None:
        if not self.dir:
            return None
        p = self._path(task)
        if not p.exists():
            return None
        try:
            entry = json.loads(p.read_text())
        except ValueError:
            return None
        if schema_hash(tools, entry["tools"]) != entry["schema_hash"]:
            p.unlink(missing_ok=True)   # a tool it uses changed or disappeared
            return None
        return entry["script"]

    def put(self, task: str, script: str, tools: dict[str, ToolInfo], model: str):
        if not self.dir:
            return
        self.dir.mkdir(parents=True, exist_ok=True)
        names = used_tools(script, tools)
        self._path(task).write_text(json.dumps({
            "task": task, "script": script, "tools": names,
            "schema_hash": schema_hash(tools, names), "model": model, "saved": time.time()}, indent=1))

    def drop(self, task: str):
        if self.dir:
            self._path(task).unlink(missing_ok=True)


# ------------------------------------------------------------------ 3 + 5. prompt
def select_tools(task: str, tools: dict[str, ToolInfo], limit: int = 15) -> list[ToolInfo]:
    """Tool search: send only the stubs the task needs. Small tool sets are sent whole,
    which also keeps the cached prefix identical across tasks."""
    if len(tools) <= limit:
        return sorted(tools.values(), key=lambda t: t.pyname)
    hits = stubs.search(tools, task, limit=limit)
    return sorted(hits or list(tools.values())[:limit], key=lambda t: t.pyname)


def build_system(selected: list[ToolInfo], answer_rule: str) -> list[dict]:
    text = SYSTEM.replace("{answer_rule}", answer_rule).replace(
        "{stubs}", "\n\n".join(stubs.stub(t) for t in selected))
    # Stable bytes (sorted stubs, no timestamps) + a breakpoint = a cached prefix.
    return [{"type": "text", "text": text, "cache_control": {"type": "ephemeral"}}]


def _text(resp) -> str:
    return "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")


def _extra(effort):
    return {"output_config": {"effort": effort}} if effort else {}


# ------------------------------------------------------------------ run a script
async def _run_script(sol: Solution, script: str, tools: dict[str, ToolInfo], call_tool: CallTool,
                      check, timeout: float) -> tuple[bool, str]:
    res = await sandbox.run(script, list(tools), call_tool, timeout=timeout)
    sol.tool_calls += res.tool_calls
    sol.tool_seconds += res.seconds
    sol.stdout = res.stdout
    sol.error = res.error or ("timed out" if res.timed_out else None)
    if sol.error:
        return False, res.render()
    if check and not check(res.stdout):
        return False, res.render() + "\nThe output is missing the required final result line."
    return True, ""


# ------------------------------------------------------------------ 2. routed solve
async def solve(client, task: str, tools: dict[str, ToolInfo], call_tool: CallTool, *,
                ladder=LADDER, tries_per_model: int = 2, cache: ScriptCache | None = None,
                check=None, answer_rule: str = ANSWER_RULE_DEFAULT, effort: str | None = None,
                timeout: float = 120, start_messages: list | None = None) -> Solution:
    """client: anthropic.AsyncAnthropic. check(stdout) -> bool decides success
    beyond "the script didn't crash"."""
    sol = Solution()
    t0 = time.perf_counter()
    cache = cache or ScriptCache(None)

    cached = cache.get(task, tools)
    if cached:
        ok, _ = await _run_script(sol, cached, tools, call_tool, check, timeout)
        if ok:
            sol.ok, sol.script, sol.model, sol.cache_hit = True, cached, "cache", True
            sol.attempts.append(("cache", "ok"))
            sol.wall_seconds = time.perf_counter() - t0
            return sol
        cache.drop(task)
        sol.attempts.append(("cache", "stale script failed, rewriting"))

    selected = select_tools(task, tools)
    sol.tools_sent = len(selected)
    system = build_system(selected, answer_rule)
    messages = list(start_messages or [{"role": "user", "content": task}])

    for model in ladder:
        for _ in range(tries_per_model):
            t = time.perf_counter()
            resp = await client.messages.create(model=model, max_tokens=16000, system=system,
                                                messages=messages, **_extra(effort))
            sol.llm_seconds += time.perf_counter() - t
            sol.llm_calls += 1
            sol.usage.add(model, resp.usage)
            if resp.stop_reason == "refusal":
                sol.attempts.append((model, "refusal"))
                break                      # escalate
            reply = _text(resp)
            messages.append({"role": "assistant", "content": reply or "(no text)"})
            m = CODE_BLOCK_RE.search(reply)
            if not m:
                sol.attempts.append((model, "no code block"))
                messages.append({"role": "user", "content": "Reply with exactly one ```python block."})
                continue
            script = m.group(1)
            ok, feedback = await _run_script(sol, script, tools, call_tool, check, timeout)
            if ok:
                sol.ok, sol.script, sol.model = True, script, model
                sol.attempts.append((model, "ok"))
                cache.put(task, script, tools, model)
                sol.wall_seconds = time.perf_counter() - t0
                return sol
            sol.attempts.append((model, (sol.error or "check failed").splitlines()[-1][:120]))
            messages.append({"role": "user", "content":
                             f"The script failed:\n{feedback[-4000:]}\nFix it and reply with the full corrected script."})
    sol.wall_seconds = time.perf_counter() - t0
    return sol


# ------------------------------------------------------------------ 6. batch mode
async def solve_batch(client, tasks: dict[str, str], tools: dict[str, ToolInfo], call_tool: CallTool, *,
                      ladder=LADDER, cache: ScriptCache | None = None, check=None,
                      answer_rule: str = ANSWER_RULE_DEFAULT, effort: str | None = None,
                      poll_seconds: float = 20, timeout: float = 120,
                      on_status=None) -> dict[str, Solution]:
    """Solve many tasks for half the price. Cached tasks run immediately; the rest go to
    the Message Batches API on the first model of the ladder (most finish within an
    hour, max 24h). Any task whose batched script fails falls back to solve(), starting
    one rung up the ladder, with the failed attempt in its history."""
    cache = cache or ScriptCache(None)
    out: dict[str, Solution] = {}
    pending = {}
    for tid, task in tasks.items():
        cached = cache.get(task, tools)
        if cached:
            sol = Solution()
            ok, _ = await _run_script(sol, cached, tools, call_tool, check, timeout)
            if ok:
                sol.ok, sol.script, sol.model, sol.cache_hit = True, cached, "cache", True
                out[tid] = sol
                continue
            cache.drop(task)
        pending[tid] = task
    if not pending:
        return out

    model = ladder[0]
    requests, systems = [], {}
    for tid, task in pending.items():
        selected = select_tools(task, tools)
        systems[tid] = build_system(selected, answer_rule)
        params = {"model": model, "max_tokens": 16000, "system": systems[tid],
                  "messages": [{"role": "user", "content": task}], **_extra(effort)}
        requests.append({"custom_id": tid, "params": params})
    t0 = time.perf_counter()
    batch = await client.messages.batches.create(requests=requests)
    while batch.processing_status != "ended":
        if on_status:
            on_status(batch)
        await asyncio.sleep(poll_seconds)
        batch = await client.messages.batches.retrieve(batch.id)
    turnaround = time.perf_counter() - t0

    results = {}
    async for r in await client.messages.batches.results(batch.id):
        results[r.custom_id] = r
    for tid, task in pending.items():
        sol = Solution(llm_calls=1, llm_seconds=turnaround, tools_sent=0)
        r = results.get(tid)
        messages = [{"role": "user", "content": task}]
        if r is not None and r.result.type == "succeeded":
            msg = r.result.message
            sol.usage.add(model, msg.usage, discount=BATCH_DISCOUNT)
            reply = _text(msg)
            m = CODE_BLOCK_RE.search(reply)
            if m:
                ok, feedback = await _run_script(sol, m.group(1), tools, call_tool, check, timeout)
                if ok:
                    sol.ok, sol.script, sol.model = True, m.group(1), model
                    sol.attempts.append((f"{model} (batch)", "ok"))
                    cache.put(task, m.group(1), tools, model)
                    out[tid] = sol
                    continue
                messages += [{"role": "assistant", "content": reply},
                             {"role": "user", "content": f"The script failed:\n{feedback[-4000:]}\n"
                                                         "Fix it and reply with the full corrected script."}]
            sol.attempts.append((f"{model} (batch)", "failed"))
        else:
            sol.attempts.append((f"{model} (batch)", r.result.type if r else "missing"))
        # fall back to the synchronous ladder, one rung up
        rest = await solve(client, task, tools, call_tool, ladder=ladder[1:] or ladder, cache=cache,
                           check=check, answer_rule=answer_rule, effort=effort, timeout=timeout,
                           start_messages=messages)
        rest.llm_calls += sol.llm_calls
        rest.llm_seconds += sol.llm_seconds
        rest.tool_calls += sol.tool_calls
        u, s = rest.usage, sol.usage
        u.input_tokens += s.input_tokens
        u.output_tokens += s.output_tokens
        u.cache_read_tokens += s.cache_read_tokens
        u.cache_write_tokens += s.cache_write_tokens
        u.cost_usd += s.cost_usd
        rest.attempts = sol.attempts + rest.attempts
        out[tid] = rest
    return out
