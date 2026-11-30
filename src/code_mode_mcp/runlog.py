"""Run log behind the usage dashboard: one JSON line per run in ~/.config/maxx/runs.jsonl.

Savings are an ESTIMATE of what the normal tool-calling loop would have cost for
the same number of tool calls, calibrated on benchmark v2 (Claude Sonnet 5.5,
5 tasks, 88 tool calls): $0.0250 and 9.1 s per task over 17.6 tool calls on average.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from .config import HOME_DIR

BASELINE_USD_PER_TASK = 0.0034          # fixed part of a normal-loop task (prompt + final answer)
BASELINE_USD_PER_CALL = 0.00123         # each tool call adds a round trip of tokens
BASELINE_S_PER_TASK = 2.6
BASELINE_S_PER_CALL = 0.37


def log_path() -> Path:
    return HOME_DIR / "runs.jsonl"


def baseline_estimate(tool_calls: int) -> tuple[float, float]:
    if tool_calls <= 0:
        return 0.0, 0.0
    return (BASELINE_USD_PER_TASK + BASELINE_USD_PER_CALL * tool_calls,
            BASELINE_S_PER_TASK + BASELINE_S_PER_CALL * tool_calls)


def log_run(*, source: str, name: str = "", ok: bool, seconds: float, tool_calls: int,
            llm_calls: int = 0, cost_usd: float = 0.0, model: str = "", cache_hit: bool = False,
            held_writes: int = 0, error: str | None = None, path: Path | None = None) -> dict:
    base_cost, base_s = baseline_estimate(tool_calls)
    rec = {
        "ts": time.time(), "source": source, "name": name, "ok": ok,
        "seconds": round(seconds, 3), "tool_calls": tool_calls, "llm_calls": llm_calls,
        "cost_usd": round(cost_usd, 6), "model": model, "cache_hit": cache_hit,
        "held_writes": held_writes,
        "baseline_cost_usd": round(base_cost, 6), "baseline_seconds": round(base_s, 2),
        "saved_usd": round(max(0.0, base_cost - cost_usd), 6),
        "saved_seconds": round(max(0.0, base_s - seconds), 2),
        "error": (error or "")[:300] or None,
    }
    p = path or log_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a") as f:
            f.write(json.dumps(rec) + "\n")
    except OSError:
        pass  # logging must never break a run
    return rec


def read_runs(path: Path | None = None, limit: int = 5000) -> list[dict]:
    p = path or log_path()
    if not p.exists():
        return []
    out = []
    for line in p.read_text().splitlines()[-limit:]:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out
