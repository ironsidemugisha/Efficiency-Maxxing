"""Simulated backend tools. Each call sleeps TOOL_LATENCY to mimic a real API.

The data is deterministic so every task has one known correct answer.
"""
import random
import time

TOOL_LATENCY = 0.15  # seconds per tool call; set via bench.py --tool-latency

REGIONS = ["EU", "US", "APAC"]
CATEGORIES = ["electronics", "books", "home", "toys"]
RATES = {"USD": 1.0, "EUR": 0.92, "GBP": 0.79, "JPY": 151.3}

_rng = random.Random(42)
PRODUCTS = {
    f"P{i}": {
        "id": f"P{i}",
        "name": f"Product {i}",
        "category": CATEGORIES[i % len(CATEGORIES)],
        "price_usd": round(_rng.uniform(5, 300), 2),
    }
    for i in range(1, 21)
}
CUSTOMERS = []
ORDERS = {}
_cid = 1
for region in REGIONS:
    for _ in range(6):
        cid = f"C{_cid}"
        _cid += 1
        CUSTOMERS.append({"id": cid, "name": f"Customer {cid}", "region": region})
        ORDERS[cid] = [
            {
                "order_id": f"O{cid}-{k}",
                "product_id": f"P{_rng.randint(1, 20)}",
                "qty": _rng.randint(1, 4),
            }
            for k in range(_rng.randint(1, 4))
        ]


def _sleep():
    if TOOL_LATENCY:
        time.sleep(TOOL_LATENCY)


def list_customers(region: str) -> list:
    """List customers in a region. region is one of EU, US, APAC. Returns [{id, name, region}]."""
    _sleep()
    if region not in REGIONS:
        raise ValueError(f"unknown region {region!r}; valid: {REGIONS}")
    return [c for c in CUSTOMERS if c["region"] == region]


def get_orders(customer_id: str) -> list:
    """Get all orders for one customer. Returns [{order_id, product_id, qty}]."""
    _sleep()
    if customer_id not in ORDERS:
        raise ValueError(f"unknown customer {customer_id!r}")
    return ORDERS[customer_id]


def get_product(product_id: str) -> dict:
    """Get one product. Returns {id, name, category, price_usd}."""
    _sleep()
    if product_id not in PRODUCTS:
        raise ValueError(f"unknown product {product_id!r}")
    return PRODUCTS[product_id]


def get_exchange_rate(currency: str) -> float:
    """Units of `currency` per 1 USD. currency is one of USD, EUR, GBP, JPY."""
    _sleep()
    if currency not in RATES:
        raise ValueError(f"unknown currency {currency!r}; valid: {list(RATES)}")
    return RATES[currency]


# name -> (function, JSON schema for its input)
REGISTRY = {
    "list_customers": (list_customers, {
        "type": "object",
        "properties": {"region": {"type": "string", "enum": REGIONS}},
        "required": ["region"], "additionalProperties": False}),
    "get_orders": (get_orders, {
        "type": "object",
        "properties": {"customer_id": {"type": "string"}},
        "required": ["customer_id"], "additionalProperties": False}),
    "get_product": (get_product, {
        "type": "object",
        "properties": {"product_id": {"type": "string"}},
        "required": ["product_id"], "additionalProperties": False}),
    "get_exchange_rate": (get_exchange_rate, {
        "type": "object",
        "properties": {"currency": {"type": "string", "enum": list(RATES)}},
        "required": ["currency"], "additionalProperties": False}),
}


def call_tool(name: str, args: dict):
    fn, _ = REGISTRY[name]
    return fn(**args)


def anthropic_tool_defs() -> list:
    """Tool definitions for the Messages API (baseline mode)."""
    return [
        {"name": n, "description": fn.__doc__, "input_schema": schema}
        for n, (fn, schema) in REGISTRY.items()
    ]


def python_stubs() -> str:
    """Typed Python signatures + docstrings shown to the model in code mode."""
    out = []
    for n, (fn, schema) in REGISTRY.items():
        params = ", ".join(f"{p}: str" for p in schema["properties"])
        ret = fn.__annotations__.get("return", object).__name__
        out.append(f"def {n}({params}) -> {ret}:\n    \"\"\"{fn.__doc__}\"\"\"")
    return "\n\n".join(out)
