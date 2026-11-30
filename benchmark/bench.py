"""Benchmark: baseline tool loop vs code mode vs maxx, on the same tasks.

Modes:
  baseline   normal tool loop on --model
  codemode   one script, written by --model (the original code mode)
  maxx_cold  maxx API mode, script cache off: Haiku 5.5 first, escalate on failure,
             cached prompt prefix, parallel() by default, tool search
  maxx       the same with the script cache on: repeat runs of a task cost $0
  --batch    also send every task once through the Message Batches API (50% price)

Usage:
  export ANTHROPIC_API_KEY=...        # or `ant auth login`
  python bench.py                     # all tasks, all modes, 3 runs each
  python bench.py --runs 1 --tasks eu_revenue_usd --modes baseline,maxx
  python bench.py --batch             # adds the batch comparison (can take minutes to an hour)
"""
import argparse
import csv
import statistics
import time
from dataclasses import asdict

import anthropic

import agents
import tools
import maxx_mode
from tasks import TASKS, grade

# USD per million tokens (input, output). Update if pricing changes.
PRICES = {
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-opus-5-5": (4.0, 20.0),
    "claude-haiku-5-5": (0.10, 0.50),
}


def main(argv=None, client=None, aclient=None):
    p = argparse.ArgumentParser()
    p.add_argument("--model", default="claude-sonnet-5-5")
    p.add_argument("--runs", type=int, default=3)
    p.add_argument("--modes", default="baseline,codemode,maxx_cold,maxx")
    p.add_argument("--batch", action="store_true", help="also run every task once via the Batches API")
    p.add_argument("--tasks", default="", help="comma-separated task ids (default: all)")
    p.add_argument("--effort", default=None, help="low|medium|high|xhigh|max (default: model default)")
    p.add_argument("--tool-latency", type=float, default=0.15, help="seconds each tool call sleeps")
    p.add_argument("--out", default="results.csv")
    a = p.parse_args(argv)

    tools.TOOL_LATENCY = a.tool_latency
    client = client or anthropic.Anthropic()
    aclient = aclient or anthropic.AsyncAnthropic()
    task_ids = set(filter(None, a.tasks.split(",")))
    tasks = [t for t in TASKS if not task_ids or t["id"] in task_ids]
    modes = a.modes.split(",")
    pin, pout = PRICES.get(a.model, (0.0, 0.0))

    rows = []
    for run in range(a.runs):
        for task in tasks:
            for mode in modes:  # interleave modes so drift in API latency hits both equally
                if mode in ("maxx", "maxx_cold"):
                    s = maxx_mode.run(aclient, task["prompt"], use_cache=(mode == "maxx"), effort=a.effort)
                else:
                    s = agents.MODES[mode](client, a.model, task["prompt"], effort=a.effort)
                ok = grade(s.answer, task["expected"])
                cost = s.cost_usd if s.cost_usd is not None else (s.input_tokens * pin + s.output_tokens * pout) / 1e6
                row = {"run": run, "task": task["id"], **asdict(s), "expected": task["expected"],
                       "correct": ok, "cost_usd": round(cost, 5)}
                row.pop("scripts")
                rows.append(row)
                print(f"[run {run}] {task['id']:<26} {mode:<9} "
                      f"{'OK ' if ok else 'BAD'} {s.wall_seconds:6.1f}s  llm={s.llm_calls:<2} "
                      f"tools={s.tool_calls:<3} tok={s.input_tokens + s.output_tokens:<6} "
                      f"${cost:.4f}  ans={s.answer!r}"
                      f"{'  via ' + s.model if s.model else ''}{'  ERR ' + s.error if s.error else ''}",
                      flush=True)

    if a.batch:
        print("\nBatch: sending every task once through the Message Batches API ...", flush=True)
        t0 = time.perf_counter()
        sols = maxx_mode.run_batch(aclient, {t["id"]: t["prompt"] for t in tasks}, effort=a.effort)
        turnaround = time.perf_counter() - t0
        for task in tasks:
            s = sols[task["id"]]
            ok = grade(s.answer, task["expected"])
            row = {"run": "batch", "task": task["id"], **asdict(s), "expected": task["expected"],
                   "correct": ok, "cost_usd": round(s.cost_usd or 0, 6)}
            row.pop("scripts")
            rows.append(row)
            print(f"[batch] {task['id']:<26} {'OK ' if ok else 'BAD'} ${s.cost_usd:.5f} route={s.route}")
        print(f"Batch turnaround: {turnaround:.0f}s")
        modes = modes + ["maxx_batch"]

    with open(a.out, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)

    print(f"\nSummary ({a.model}, {a.runs} run(s), tool latency {a.tool_latency}s)")
    hdr = (f"{'mode':<10} {'accuracy':>8} {'median s':>9} {'mean s':>7} {'LLM calls':>9} {'tokens':>8} "
           f"{'cache rd':>8} {'cost $':>8} {'$/task':>8}")
    print(hdr)
    print("-" * len(hdr))
    summary = {}
    for mode in modes:
        r = [x for x in rows if x["mode"] == mode]
        summary[mode] = {
            "accuracy": sum(x["correct"] for x in r) / len(r),
            "median_s": statistics.median(x["wall_seconds"] for x in r),
            "mean_s": statistics.mean(x["wall_seconds"] for x in r),
            "llm_calls": statistics.mean(x["llm_calls"] for x in r),
            "tokens": statistics.mean(x["input_tokens"] + x["output_tokens"] for x in r),
            "cost": sum(x["cost_usd"] for x in r),
            "cache_read": statistics.mean(x.get("cache_read_tokens", 0) for x in r),
            "per_task": sum(x["cost_usd"] for x in r) / len(r),
        }
        s = summary[mode]
        print(f"{mode:<10} {s['accuracy']:>8.0%} {s['median_s']:>9.1f} {s['mean_s']:>7.1f} "
              f"{s['llm_calls']:>9.1f} {s['tokens']:>8.0f} {s['cache_read']:>8.0f} {s['cost']:>8.4f} "
              f"{s['per_task']:>8.5f}")
    print("\nPer task, median wall seconds:")
    for t in tasks:
        parts = []
        for mode in modes:
            v = [x["wall_seconds"] for x in rows if x["task"] == t["id"] and x["mode"] == mode]
            if v:
                parts.append(f"{mode}={statistics.median(v):.1f}s")
        print(f"  {t['id']:<26} " + "  ".join(parts))
    mx = [x for x in rows if x["mode"] == "maxx_cold" and x.get("model")]
    if mx:
        from collections import Counter
        print("\nmaxx_cold: which model wrote the winning script: "
              + ", ".join(f"{k}={v}" for k, v in Counter(x["model"] for x in mx).items()))
    hits = [x for x in rows if x["mode"] == "maxx"]
    if hits:
        print(f"maxx: script-cache hits {sum(x['cache_hit'] for x in hits)}/{len(hits)}")
    print(f"\nRaw rows: {a.out}")
    return rows, summary


if __name__ == "__main__":
    main()
