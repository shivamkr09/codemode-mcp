"""A demo MCP server (fake shop CRM) used by the tests and examples.

Run standalone with:  python examples/demo_server.py
"""

from __future__ import annotations

import json
import random
from typing import Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations

server = MCPServer("shop")

_rng = random.Random(42)
COUNTRIES = ["IN", "US", "DE", "BR", "JP"]
PRODUCTS = [
    {"id": i, "name": n, "price": p, "category": c, "description": f"The {n.lower()} - " + "lorem ipsum " * 20}
    for i, (n, p, c) in enumerate(
        [
            ("Laptop", 1200.0, "electronics"),
            ("Phone", 800.0, "electronics"),
            ("Desk", 300.0, "furniture"),
            ("Chair", 150.0, "furniture"),
            ("Headphones", 120.0, "electronics"),
            ("Lamp", 45.0, "furniture"),
            ("Monitor", 350.0, "electronics"),
            ("Notebook", 5.0, "stationery"),
            ("Pen", 2.0, "stationery"),
        ],
        start=1,
    )
]
CUSTOMERS = [
    {
        "id": i,
        "name": f"Customer {i}",
        "email": f"customer{i}@example.com",
        "country": _rng.choice(COUNTRIES),
        "tier": _rng.choice(["free", "pro", "enterprise"]),
        "notes": "Long account history notes. " * 15,
    }
    for i in range(1, 41)
]
ORDERS = []
for _cid in range(1, 41):
    for _n in range(_rng.randint(1, 6)):
        _items = [
            {"product_id": _rng.randint(1, len(PRODUCTS)), "qty": _rng.randint(1, 3)} for _ in range(_rng.randint(1, 4))
        ]
        ORDERS.append(
            {
                "id": len(ORDERS) + 1,
                "customer_id": _cid,
                "status": _rng.choice(["paid", "shipped", "refunded"]),
                "items": _items,
                "total": round(sum(PRODUCTS[i["product_id"] - 1]["price"] * i["qty"] for i in _items), 2),
                "shipping_address": f"{_rng.randint(1, 999)} Example Street, Some City",
            }
        )
SENT_EMAILS: list[dict] = []


@server.tool()
def list_customers(country: str | None = None, tier: Literal["free", "pro", "enterprise"] | None = None) -> list[dict]:
    """List customers, optionally filtered by ISO country code and/or tier."""
    return [
        c for c in CUSTOMERS if (country is None or c["country"] == country) and (tier is None or c["tier"] == tier)
    ]


@server.tool()
def get_orders(customer_id: int) -> list[dict]:
    """Get all orders for a customer, including line items and totals."""
    if not any(c["id"] == customer_id for c in CUSTOMERS):
        raise ToolError(f"customer {customer_id} not found")
    return [o for o in ORDERS if o["customer_id"] == customer_id]


@server.tool()
def get_product(product_id: int) -> str:
    """Get a product by id (returned as a JSON string)."""
    for p in PRODUCTS:
        if p["id"] == product_id:
            return json.dumps(p)
    raise ToolError(f"product {product_id} not found")


@server.tool(name="send-email")
def send_email(to: str, subject: str, body: str) -> str:
    """Send an email to a customer."""
    SENT_EMAILS.append({"to": to, "subject": subject, "body": body})
    return f"sent to {to}"


@server.tool()
def sent_email_count() -> int:
    """How many emails have been sent in this session."""
    return len(SENT_EMAILS)


@server.tool(annotations=ToolAnnotations(destructive_hint=True))
def delete_customer(customer_id: int) -> str:
    """Permanently delete a customer (demo of a destructive tool that needs approval)."""
    return f"customer {customer_id} deleted"


@server.resource("shop://policies/refunds", name="refund_policy", description="Refund policy text")
def refund_policy() -> str:
    return "Refunds are accepted within 30 days of delivery."


@server.prompt()
def customer_report(country: str) -> str:
    """Draft a report about the customers in a country."""
    return f"Write a short report about our customers in {country}, including their total spend."


if __name__ == "__main__":
    server.run()
