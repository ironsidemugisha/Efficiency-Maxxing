"""maxx modes for the benchmark: the package's API-mode agent (code_mode_mcp.agent)
run against the same simulated store tools as the other modes.

  maxx_cold  routing (Haiku -> Sonnet -> Opus) + prompt caching + parallel-by-default
             + tool search, with the script cache OFF: the cost of a brand-new task
  maxx       the same, with the script cache ON: repeat tasks rerun their saved script
"""
import asyncio
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from code_mode_mcp import agent  # noqa: E402
from code_mode_mcp.hub import ToolInfo  # noqa: E402

import tools  # noqa: E402
from agents import ANSWER_RE, RunStats  # noqa: E402

TOOLS = {n: ToolInfo(n, "store", n, fn.__doc__ or "", schema) for n, (fn, schema) in tools.REGISTRY.items()}
ANSWER_RULE = 'The script must end by printing one line exactly like: print("ANSWER:", value)'
LOOP = asyncio.new_event_loop()          # one loop for the whole run, so the async client can reuse connections
CACHE_DIR = Path(tempfile.mkdtemp(prefix="maxx-bench-cache-"))   # fresh per benchmark run: run 0 is cold


async def call_tool(name, args):
    return await asyncio.to_thread(tools.call_tool, name, args)


def check(stdout):
    return bool(ANSWER_RE.search(stdout))


def _stats(mode, sol) -> RunStats:
    s = RunStats(mode=mode)
    m = ANSWER_RE.search(sol.stdout or "")
    s.answer = m.group(1).strip() if (sol.ok and m) else None
    s.llm_calls, s.tool_calls = sol.llm_calls, sol.tool_calls
    s.input_tokens, s.output_tokens = sol.usage.input_tokens, sol.usage.output_tokens
    s.cache_read_tokens, s.cache_write_tokens = sol.usage.cache_read_tokens, sol.usage.cache_write_tokens
    s.llm_seconds, s.tool_seconds, s.wall_seconds = sol.llm_seconds, sol.tool_seconds, sol.wall_seconds
    s.model, s.cache_hit, s.cost_usd = sol.model, sol.cache_hit, sol.usage.cost_usd
    s.route = " > ".join(f"{a}:{b}" for a, b in sol.attempts)
    s.error = None if sol.ok else (sol.error or "no successful script")
    if sol.script:
        s.scripts.append(sol.script)
    return s


def run(aclient, prompt, *, use_cache, effort=None, ladder=agent.LADDER) -> RunStats:
    cache = agent.ScriptCache(CACHE_DIR if use_cache else None)
    try:
        sol = LOOP.run_until_complete(agent.solve(
            aclient, prompt, TOOLS, call_tool, ladder=ladder, cache=cache, check=check,
            answer_rule=ANSWER_RULE, effort=effort))
    except Exception as e:  # noqa: BLE001
        s = RunStats(mode="maxx" if use_cache else "maxx_cold")
        s.error = f"{type(e).__name__}: {e}"
        return s
    return _stats("maxx" if use_cache else "maxx_cold", sol)


def run_batch(aclient, tasks: dict, effort=None, ladder=agent.LADDER, poll_seconds=20):
    sols = LOOP.run_until_complete(agent.solve_batch(
        aclient, tasks, TOOLS, call_tool, ladder=ladder, cache=agent.ScriptCache(None), check=check,
        answer_rule=ANSWER_RULE, effort=effort, poll_seconds=poll_seconds,
        on_status=lambda b: print(f"  batch {b.processing_status}, {b.request_counts.processing} processing",
                                  flush=True)))
    return {tid: _stats("maxx_batch", s) for tid, s in sols.items()}
