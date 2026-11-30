"""Benchmark tasks. Expected answers are computed from the tool data, not hard-coded."""
from tools import CUSTOMERS, ORDERS, PRODUCTS, RATES


def _spend(cid):
    return sum(PRODUCTS[o["product_id"]]["price_usd"] * o["qty"] for o in ORDERS[cid])


def _region(r):
    return [c for c in CUSTOMERS if c["region"] == r]


TASKS = [
    {
        "id": "price_gbp",
        "prompt": "What is the price of product P7 in GBP? Round to 2 decimals.",
        "expected": round(PRODUCTS["P7"]["price_usd"] * RATES["GBP"], 2),
    },
    {
        "id": "eu_revenue_usd",
        "prompt": "What is the total revenue in USD across all orders from customers in the EU region? Round to 2 decimals.",
        "expected": round(sum(_spend(c["id"]) for c in _region("EU")), 2),
    },
    {
        "id": "top_us_customer",
        "prompt": "Which customer in the US region has the highest total spend? Answer with the customer id only (e.g. C3).",
        "expected": max(_region("US"), key=lambda c: _spend(c["id"]))["id"],
    },
    {
        "id": "apac_distinct_products",
        "prompt": "How many distinct products were ordered by customers in the APAC region? Answer with an integer.",
        "expected": len({o["product_id"] for c in _region("APAC") for o in ORDERS[c["id"]]}),
    },
    {
        "id": "electronics_revenue_eur",
        "prompt": "What is the total revenue in EUR from 'electronics' category products, across customers in all regions (EU, US, APAC)? Round to 2 decimals.",
        "expected": round(sum(
            PRODUCTS[o["product_id"]]["price_usd"] * o["qty"]
            for c in CUSTOMERS for o in ORDERS[c["id"]]
            if PRODUCTS[o["product_id"]]["category"] == "electronics") * RATES["EUR"], 2),
    },
]


def grade(answer, expected) -> bool:
    if answer is None:
        return False
    a = str(answer).strip().strip("'\"").rstrip(".")
    if isinstance(expected, (int, float)):
        try:
            return abs(float(a.replace(",", "")) - float(expected)) <= 0.011
        except ValueError:
            return False
    return a.upper() == str(expected).upper()
