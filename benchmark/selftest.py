"""Offline self-test: no API key needed. A scripted fake model drives both
modes through the real sandbox, tools, grading and benchmark code, with a
simulated model latency, so you can check the plumbing before spending tokens.

  python selftest.py
"""
import json
import re
import time
from types import SimpleNamespace as NS

import bench
import sandbox
from tasks import TASKS, grade

FAKE_LLM_LATENCY = 1.0  # seconds per fake model call


def blk_text(t):
    return NS(type="text", text=t)


def blk_tool(i, name, inp):
    return NS(type="tool_use", id=f"tu_{i}", name=name, input=inp)


def msg(content, stop):
    return NS(content=content, stop_reason=stop, usage=NS(input_tokens=500, output_tokens=120))


GOOD_SCRIPT = '''
customers = list_customers(region="EU")
orders = [o for os_ in parallel([(get_orders, {"customer_id": c["id"]}) for c in customers]) for o in os_]
pids = sorted({o["product_id"] for o in orders})
products = dict(zip(pids, parallel([(get_product, {"product_id": p}) for p in pids])))
total = sum(products[o["product_id"]]["price_usd"] * o["qty"] for o in orders)
print("ANSWER:", round(total, 2))
'''
BROKEN_SCRIPT = 'for c in list_customers(region="EU"):\n    print(c["missing_key"])\n'


class FakeMessages:
    """Plays the eu_revenue_usd task in both modes."""

    def __init__(self, break_first_script=False):
        self.break_first = break_first_script

    def create(self, **kw):
        time.sleep(FAKE_LLM_LATENCY)
        msgs = kw["messages"]
        if "tools" not in kw:  # code mode
            n_assistant = sum(1 for m in msgs if m["role"] == "assistant")
            script = BROKEN_SCRIPT if (self.break_first and n_assistant == 0) else GOOD_SCRIPT
            return msg([blk_text(f"```python\n{script}```")], "end_turn")
        # baseline: decide from the last tool results
        turn = sum(1 for m in msgs if m["role"] == "assistant")
        last = msgs[-1]["content"]
        if turn == 0:
            return msg([blk_tool(0, "list_customers", {"region": "EU"})], "tool_use")
        results = [json.loads(r["content"]) for r in last]
        if turn == 1:
            return msg([blk_tool(i, "get_orders", {"customer_id": c["id"]})
                        for i, c in enumerate(results[0])], "tool_use")
        if turn == 2:
            self.orders = [o for r in results for o in r]
            pids = sorted({o["product_id"] for o in self.orders})
            return msg([blk_tool(i, "get_product", {"product_id": p}) for i, p in enumerate(pids)],
                       "tool_use")
        prices = {r["id"]: r["price_usd"] for r in results}
        total = sum(prices[o["product_id"]] * o["qty"] for o in self.orders)
        return msg([blk_text(f"ANSWER: {round(total, 2)}")], "end_turn")


class FakeAsyncMessages:
    """maxx modes: Haiku writes a broken script, Sonnet a good one."""
    def __init__(self):
        self.calls = []

    async def create(self, **kw):
        self.calls.append(kw["model"])
        script = BROKEN_SCRIPT if kw["model"] == "claude-haiku-5-5" else GOOD_SCRIPT
        return NS(content=[blk_text(f"```python\n{script}```")], stop_reason="end_turn",
                  usage=NS(input_tokens=300, output_tokens=120, cache_read_input_tokens=600,
                           cache_creation_input_tokens=0))


class FakeAsyncClient:
    def __init__(self):
        self.messages = FakeAsyncMessages()


class FakeClient:
    def __init__(self, **kw):
        self.messages = FakeMessages(**kw)


def check(cond, label):
    print(("PASS " if cond else "FAIL ") + label)
    if not cond:
        raise SystemExit(1)


if __name__ == "__main__":
    # 1. sandbox basics
    r = sandbox.run_script('print("ANSWER:", get_exchange_rate(currency="EUR"))')
    check(r.returncode == 0 and "ANSWER: 0.92" in r.stdout, "sandbox runs script and serves tool calls")
    r = sandbox.run_script('get_product(product_id="NOPE")')
    check(r.returncode != 0 and "unknown product" in r.stderr, "tool errors surface as exceptions in the script")
    r = sandbox.run_script("while True: pass", timeout=2, cpu_seconds=1)
    check(r.returncode != 0, "runaway script is killed by limits")
    r = sandbox.run_script("import os; print(sorted(os.environ))")
    check("ANTHROPIC_API_KEY" not in r.stdout, "host secrets are not in the sandbox env")

    # 2. grading
    check(grade("12.30", 12.3) and grade("C5", "c5") and not grade("12.5", 12.3), "grader")

    # 3. code mode retry path
    import agents
    s = agents.run_codemode(FakeClient(break_first_script=True), "fake", "q")
    check(s.llm_calls == 2 and s.answer is not None, "code mode fixes a crashing script on retry")

    # 4. full benchmark on one task with the fake model
    ac = FakeAsyncClient()
    rows, summary = bench.main(["--runs", "2", "--tasks", "eu_revenue_usd", "--model", "fake",
                                "--out", "/tmp/selftest_results.csv"], client=FakeClient(), aclient=ac)
    check(all(r["correct"] for r in rows), "all modes get the right answer")
    check(summary["codemode"]["llm_calls"] < summary["baseline"]["llm_calls"],
          "code mode uses fewer model round trips")
    cold = [r for r in rows if r["mode"] == "maxx_cold"]
    check(all(r["model"] == "claude-sonnet-5-5" for r in cold), "maxx escalates from Haiku when its script fails")
    warm = [r for r in rows if r["mode"] == "maxx"]
    check(not warm[0]["cache_hit"] and warm[1]["cache_hit"] and warm[1]["llm_calls"] == 0
          and warm[1]["cost_usd"] == 0, "maxx reruns a repeat task from the script cache for $0")
    print("\nAll self-tests passed.")
