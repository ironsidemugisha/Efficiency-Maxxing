"""Offline tests for API mode (code_mode_mcp.agent): routing, script cache,
prompt caching, tool search and batch mode, driven by a scripted fake client.

Run:  python tests/test_agent.py
"""
import asyncio
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from code_mode_mcp import agent  # noqa: E402
from code_mode_mcp.hub import ToolInfo  # noqa: E402

GOOD = 'rows = parallel([(store__price, {"sku": s}) for s in ["a", "b", "c"]])\nprint("ANSWER:", sum(rows))'
BROKEN = 'print(store__price(sku="nope"))'


def usage(i=900, o=80, r=0, w=0):
    return NS(input_tokens=i, output_tokens=o, cache_read_input_tokens=r, cache_creation_input_tokens=w)


def reply(text, **u):
    return NS(content=[NS(type="text", text=f"```python\n{text}\n```")], stop_reason="end_turn", usage=usage(**u))


class FakeMessages:
    def __init__(self, good_from="claude-sonnet-5-5"):
        self.calls = []
        self.good_from = good_from
        self.batches = FakeBatches(self)

    async def create(self, **kw):
        self.calls.append({**kw, "messages": list(kw["messages"])})
        ok = agent.LADDER.index(kw["model"]) >= agent.LADDER.index(self.good_from)
        first = len(self.calls) == 1
        return reply(GOOD if ok else BROKEN, w=1200 if first else 0, r=0 if first else 1200)


class FakeBatches:
    def __init__(self, parent):
        self.parent, self.reqs = parent, []

    async def create(self, requests):
        self.reqs = requests
        return NS(id="b1", processing_status="in_progress", request_counts=NS(processing=len(requests)))

    async def retrieve(self, _id):
        return NS(id="b1", processing_status="ended", request_counts=NS(processing=0))

    async def results(self, _id):
        async def gen():
            for r in self.reqs:
                ok = agent.LADDER.index(r["params"]["model"]) >= agent.LADDER.index(self.parent.good_from)
                yield NS(custom_id=r["custom_id"], result=NS(type="succeeded", message=reply(GOOD if ok else BROKEN)))
        return gen()


def client(good_from):
    m = FakeMessages(good_from)
    return NS(messages=m), m


PRICES = {"a": 1, "b": 2, "c": 4}


async def price(name, args):
    if args["sku"] not in PRICES:
        raise ValueError("unknown sku")
    return PRICES[args["sku"]]


def tools(n_extra=0, price_schema=None):
    t = {"store__price": ToolInfo("store__price", "store", "price", "Price of one SKU.",
                                  price_schema or {"type": "object", "properties": {"sku": {"type": "string"}},
                                                   "required": ["sku"]})}
    for i in range(n_extra):
        t[f"misc__thing{i}"] = ToolInfo(f"misc__thing{i}", "misc", f"thing{i}", f"Unrelated widget {i}.",
                                        {"type": "object", "properties": {}})
    return t


def check(label, cond):
    print(("PASS " if cond else "FAIL ") + label)
    if not cond:
        raise SystemExit(1)


async def main():
    has_answer = lambda out: "ANSWER:" in out  # noqa: E731

    # 2. routing: Haiku fails twice, Sonnet succeeds; Opus is never called
    c, m = client(good_from="claude-sonnet-5-5")
    sol = await agent.solve(c, "total price of a, b, c", tools(), price, check=has_answer)
    models = [k["model"] for k in m.calls]
    check("routing escalates Haiku -> Sonnet and stops there",
          sol.ok and sol.model == "claude-sonnet-5-5" and models == ["claude-haiku-5-5"] * 2 + ["claude-sonnet-5-5"])
    check("traceback is fed back on retry", "unknown sku" in m.calls[1]["messages"][-1]["content"])
    c, m = client(good_from="claude-haiku-5-5")
    sol = await agent.solve(c, "total price of a, b, c", tools(), price, check=has_answer)
    check("easy task stays on Haiku (1 call)", sol.ok and len(m.calls) == 1 and "ANSWER: 7" in sol.stdout)
    check("cost uses per-model prices", abs(sol.usage.cost_usd - (900 * 0.10 + 80 * 0.50 + 1200 * 0.125) / 1e6) < 1e-12)

    # 3. prompt caching: stable system prefix with a cache breakpoint
    sysblk = m.calls[0]["system"]
    check("system prompt carries cache_control", sysblk[-1].get("cache_control") == {"type": "ephemeral"})
    c2, m2 = client(good_from="claude-haiku-5-5")
    await agent.solve(c2, "a totally different question about a and b", tools(), price, check=has_answer)
    check("prefix is byte-identical across tasks (cacheable)", m2.calls[0]["system"] == sysblk)

    # 4. parallel by default
    check("prompt makes parallel() the default", "DEFAULT TO parallel()" in sysblk[0]["text"])

    # 5. tool search: only relevant stubs once there are many tools
    c, m = client(good_from="claude-haiku-5-5")
    sol = await agent.solve(c, "what is the price of sku a", tools(n_extra=40), price, check=has_answer)
    text = m.calls[0]["system"][0]["text"]
    check("tool search sends the relevant stub and drops unrelated ones",
          "store__price" in text and "misc__thing7" not in text and sol.tools_sent < 41)

    # 1. script cache: repeat task = no model call; schema change invalidates
    cache = agent.ScriptCache(Path(tempfile.mkdtemp()))
    c, m = client(good_from="claude-haiku-5-5")
    await agent.solve(c, "Total price of a, b, c", tools(), price, cache=cache, check=has_answer)
    n = len(m.calls)
    sol = await agent.solve(c, "  total PRICE of a, b, c ", tools(), price, cache=cache, check=has_answer)
    check("repeat task hits the script cache with 0 model calls",
          sol.ok and sol.cache_hit and len(m.calls) == n and sol.usage.cost_usd == 0)
    changed = tools(price_schema={"type": "object", "properties": {"sku": {"type": "string"},
                                                                    "currency": {"type": "string"}}})
    sol = await agent.solve(c, "total price of a, b, c", changed, price, cache=cache, check=has_answer)
    check("changed tool schema invalidates the cached script", not sol.cache_hit and len(m.calls) == n + 1)
    n = len(m.calls)
    sol = await agent.solve(c, "total price of a, b, c", {**changed, **tools(n_extra=3), "store__price": changed["store__price"]},
                            price, cache=cache, check=has_answer)
    check("adding unrelated tools does not invalidate it", sol.cache_hit and len(m.calls) == n)
    # a cached script that starts failing is dropped and rewritten
    cache2 = agent.ScriptCache(Path(tempfile.mkdtemp()))
    cache2.put("q", BROKEN, tools(), "claude-haiku-5-5")
    c, m = client(good_from="claude-haiku-5-5")
    sol = await agent.solve(c, "q", tools(), price, cache=cache2, check=has_answer)
    check("a failing cached script is replaced", sol.ok and not sol.cache_hit and len(m.calls) == 1)

    # 6. batch mode: half price, failures fall back to the ladder one rung up
    c, m = client(good_from="claude-haiku-5-5")
    sols = await agent.solve_batch(c, {"x": "total of a b c", "y": "total again of a b c"}, tools(), price,
                                   check=has_answer, poll_seconds=0)
    check("batch solves all tasks via one batch, no sync calls",
          all(s.ok for s in sols.values()) and len(m.batches.reqs) == 2 and not m.calls)
    check("batch usage is billed at 50%",
          abs(sols["x"].usage.cost_usd - 0.5 * (900 * 0.10 + 80 * 0.50) / 1e6) < 1e-12)
    c, m = client(good_from="claude-sonnet-5-5")
    sols = await agent.solve_batch(c, {"x": "total of a b c"}, tools(), price, check=has_answer, poll_seconds=0)
    check("failed batch result falls back to Sonnet with the traceback",
          sols["x"].ok and m.calls[0]["model"] == "claude-sonnet-5-5"
          and "unknown sku" in m.calls[0]["messages"][-1]["content"])
    print("\nall agent tests passed")


if __name__ == "__main__":
    asyncio.run(main())
