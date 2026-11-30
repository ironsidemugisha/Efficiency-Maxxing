"""The two agent modes being compared.

Mode A, baseline: standard tool-use loop. One model round trip per batch of tool calls.
Mode B, code mode: the model writes one Python script against typed stubs; the
script runs in the sandbox and calls the tools directly. A model round trip
happens only to write the script (and to fix it if it crashes).
"""
from __future__ import annotations
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

import sandbox
import tools

ANSWER_RE = re.compile(r"ANSWER:\s*(.+)")


@dataclass
class RunStats:
    mode: str
    answer: str | None = None
    llm_calls: int = 0
    tool_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    llm_seconds: float = 0.0
    tool_seconds: float = 0.0
    wall_seconds: float = 0.0
    error: str | None = None
    scripts: list = field(default_factory=list)
    model: str | None = None          # maxx modes: which model wrote the script ("cache" on a hit)
    cache_hit: bool = False
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cost_usd: float | None = None     # maxx modes compute their own (mixed models, cache pricing)
    route: str = ""


def _call(client, stats, **kw):
    t = time.perf_counter()
    resp = client.messages.create(**kw)
    stats.llm_seconds += time.perf_counter() - t
    stats.llm_calls += 1
    stats.input_tokens += resp.usage.input_tokens
    stats.output_tokens += resp.usage.output_tokens
    if resp.stop_reason == "refusal":
        raise RuntimeError("model refused")
    return resp


def _text(resp) -> str:
    return "".join(b.text for b in resp.content if b.type == "text")


def _extra(effort):
    return {"output_config": {"effort": effort}} if effort else {}


# ---------------------------------------------------------------- Mode A
BASELINE_SYSTEM = (
    "You answer questions about a store's data using the provided tools. "
    "Call tools as needed (you may call several in parallel when they are independent). "
    "When you have the result, reply with a final line exactly like: ANSWER: <value>"
)


def run_baseline(client, model, prompt, max_turns=40, effort=None) -> RunStats:
    stats = RunStats(mode="baseline")
    t0 = time.perf_counter()
    messages = [{"role": "user", "content": prompt}]
    pool = ThreadPoolExecutor(max_workers=16)
    try:
        for _ in range(max_turns):
            resp = _call(client, stats, model=model, max_tokens=16000,
                         system=BASELINE_SYSTEM, tools=tools.anthropic_tool_defs(),
                         messages=messages, **_extra(effort))
            messages.append({"role": "assistant", "content": resp.content})
            uses = [b for b in resp.content if b.type == "tool_use"]
            if resp.stop_reason != "tool_use" or not uses:
                m = ANSWER_RE.search(_text(resp))
                stats.answer = m.group(1).strip() if m else None
                break

            def run_one(b):
                try:
                    return b.id, json.dumps(tools.call_tool(b.name, b.input)), False
                except Exception as e:
                    return b.id, f"{type(e).__name__}: {e}", True

            t = time.perf_counter()
            results = list(pool.map(run_one, uses))  # parallel calls run concurrently
            stats.tool_seconds += time.perf_counter() - t
            stats.tool_calls += len(uses)
            # all tool_results go back in ONE user message
            messages.append({"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": i, "content": c, "is_error": e}
                for i, c, e in results]})
        else:
            stats.error = "max_turns reached"
    except Exception as e:
        stats.error = f"{type(e).__name__}: {e}"
    finally:
        pool.shutdown(wait=False)
    stats.wall_seconds = time.perf_counter() - t0
    return stats


# ---------------------------------------------------------------- Mode B
CODE_SYSTEM = """You answer questions about a store's data by writing ONE Python script.

These functions are already defined in the script's global scope. Call them with keyword arguments. Each one is a slow network call, so plan the whole workflow first and avoid redundant calls (cache results you reuse).

```python
{stubs}

def parallel(calls: list[tuple[callable, dict]]) -> list:
    \"\"\"Run independent tool calls concurrently. Example:
    orders = parallel([(get_orders, {{"customer_id": c["id"]}}) for c in customers])
    Returns results in the same order. Use it whenever calls don't depend on each other.\"\"\"
```

Rules:
- Reply with exactly one ```python code block and nothing else.
- Standard library only. No network or file access.
- The script must end by printing one line exactly like: print("ANSWER:", value)
- If a call raises, let it raise; you will get the traceback and can fix the script.
"""

CODE_BLOCK_RE = re.compile(r"```(?:python)?\n(.*?)```", re.S)


def run_codemode(client, model, prompt, max_attempts=3, effort=None) -> RunStats:
    stats = RunStats(mode="codemode")
    t0 = time.perf_counter()
    system = CODE_SYSTEM.format(stubs=tools.python_stubs())
    messages = [{"role": "user", "content": prompt}]
    try:
        for _ in range(max_attempts):
            resp = _call(client, stats, model=model, max_tokens=16000,
                         system=system, messages=messages, **_extra(effort))
            messages.append({"role": "assistant", "content": resp.content})
            m = CODE_BLOCK_RE.search(_text(resp))
            if not m:
                messages.append({"role": "user", "content": "No ```python block found. Reply with one."})
                continue
            script = m.group(1)
            stats.scripts.append(script)
            res = sandbox.run_script(script)
            stats.tool_seconds += res.seconds
            stats.tool_calls += res.tool_calls
            ans = ANSWER_RE.search(res.stdout)
            if res.returncode == 0 and ans:
                stats.answer = ans.group(1).strip()
                break
            why = "timed out" if res.timed_out else f"exit code {res.returncode}"
            messages.append({"role": "user", "content":
                f"The script failed ({why}).\nstdout:\n{res.stdout[-3000:]}\n"
                f"stderr:\n{res.stderr[-3000:]}\nFix it and reply with the full corrected script."})
        else:
            stats.error = "no successful script after max_attempts"
    except Exception as e:
        stats.error = f"{type(e).__name__}: {e}"
    stats.wall_seconds = time.perf_counter() - t0
    return stats


MODES = {"baseline": run_baseline, "codemode": run_codemode}
