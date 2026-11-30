"""A/B benchmark: baseline tool loop vs code mode on the same tasks and model.

Usage:
  export ANTHROPIC_API_KEY=...        # or `ant auth login`
  python bench.py                     # all tasks, both modes, 3 runs each
  python bench.py --runs 1 --tasks eu_revenue_usd --model claude-opus-5-5
"""
import argparse
import csv
import statistics
import time
from dataclasses import asdict

import anthropic

import agents
import tools
from tasks import TASKS, grade

# USD per million tokens (input, output). Update if pricing changes.
PRICES = {
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-opus-5-5": (4.0, 20.0),
    "claude-haiku-5-5": (0.10, 0.50),
}


def main(argv=None, client=None):
    p = argparse.ArgumentParser()
    p.add_argument("--model", default="claude-sonnet-5-5")
    p.add_argument("--runs", type=int, default=3)
    p.add_argument("--modes", default="baseline,codemode")
    p.add_argument("--tasks", default="", help="comma-separated task ids (default: all)")
    p.add_argument("--effort", default=None, help="low|medium|high|xhigh|max (default: model default)")
    p.add_argument("--tool-latency", type=float, default=0.15, help="seconds each tool call sleeps")
    p.add_argument("--out", default="results.csv")
    a = p.parse_args(argv)

    tools.TOOL_LATENCY = a.tool_latency
    client = client or anthropic.Anthropic()
    task_ids = set(filter(None, a.tasks.split(",")))
    tasks = [t for t in TASKS if not task_ids or t["id"] in task_ids]
    modes = a.modes.split(",")
    pin, pout = PRICES.get(a.model, (0.0, 0.0))

    rows = []
    for run in range(a.runs):
        for task in tasks:
            for mode in modes:  # interleave modes so drift in API latency hits both equally
                s = agents.MODES[mode](client, a.model, task["prompt"], effort=a.effort)
                ok = grade(s.answer, task["expected"])
                cost = (s.input_tokens * pin + s.output_tokens * pout) / 1e6
                row = {"run": run, "task": task["id"], **asdict(s), "expected": task["expected"],
                       "correct": ok, "cost_usd": round(cost, 5)}
                row.pop("scripts")
                rows.append(row)
                print(f"[run {run}] {task['id']:<26} {mode:<9} "
                      f"{'OK ' if ok else 'BAD'} {s.wall_seconds:6.1f}s  llm={s.llm_calls:<2} "
                      f"tools={s.tool_calls:<3} tok={s.input_tokens + s.output_tokens:<6} "
                      f"${cost:.4f}  ans={s.answer!r}{'  ERR ' + s.error if s.error else ''}",
                      flush=True)

    with open(a.out, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)

    print(f"\nSummary ({a.model}, {a.runs} run(s), tool latency {a.tool_latency}s)")
    hdr = f"{'mode':<9} {'accuracy':>8} {'median s':>9} {'mean s':>7} {'LLM calls':>9} {'tokens':>8} {'cost $':>8}"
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
        }
        s = summary[mode]
        print(f"{mode:<9} {s['accuracy']:>8.0%} {s['median_s']:>9.1f} {s['mean_s']:>7.1f} "
              f"{s['llm_calls']:>9.1f} {s['tokens']:>8.0f} {s['cost']:>8.4f}")
    print("\nPer task, median wall seconds:")
    for t in tasks:
        parts = []
        for mode in modes:
            v = [x["wall_seconds"] for x in rows if x["task"] == t["id"] and x["mode"] == mode]
            parts.append(f"{mode}={statistics.median(v):.1f}s")
        print(f"  {t['id']:<26} " + "  ".join(parts))
    print(f"\nRaw rows: {a.out}")
    return rows, summary


if __name__ == "__main__":
    main()
