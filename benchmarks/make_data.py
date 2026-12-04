"""Build the deterministic shop database and VIP list used by the benchmark scenarios.

    python benchmarks/make_data.py

Writes ``benchmarks/data/shop.db`` (SQLite) and ``benchmarks/data/vip_emails.txt``. The data
is synthetic but seeded, so everyone who runs the benchmarks gets the same rows and the
same ground truth.
"""

from __future__ import annotations

import random
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

DATA = Path(__file__).resolve().parent / "data"
DB = DATA / "shop.db"
VIP = DATA / "vip_emails.txt"

FIRST = (
    "Aarav Priya Rohan Ananya Vikram Meera Arjun Kavya Dev Isha Liam Emma Noah Olivia Lucas Mia Ethan Zoe "
    "Hugo Chloe Kenji Yuki Hiro Sakura Mateo Sofia Diego Lucia Omar Layla Amir Nour Jonas Lena Felix Clara"
).split()
LAST = (
    "Sharma Patel Iyer Reddy Nair Gupta Smith Brown Wilson Taylor Martin Dubois Tanaka Sato Suzuki Garcia "
    "Lopez Torres Haddad Khalil Mansour Becker Weber Fischer Rossi Conti Novak Kowalski Jensen Lindqvist"
).split()
COUNTRIES = ["IN", "US", "GB", "DE", "FR", "JP", "ES", "AE", "BR", "CA"]
TIERS = ["free", "free", "free", "pro", "pro", "enterprise"]
CATEGORIES = {
    "Keyboards": (49, 189),
    "Monitors": (129, 899),
    "Audio": (19, 349),
    "Cables": (5, 39),
    "Desks": (199, 749),
    "Chairs": (149, 1099),
    "Lighting": (15, 129),
    "Storage": (39, 329),
}
STATUSES = ["paid"] * 7 + ["refunded", "cancelled", "pending"]


def build() -> None:
    rng = random.Random(20260101)
    DATA.mkdir(parents=True, exist_ok=True)
    DB.unlink(missing_ok=True)
    con = sqlite3.connect(DB)
    con.executescript(
        """
        CREATE TABLE customers (
            id INTEGER PRIMARY KEY, name TEXT NOT NULL, email TEXT NOT NULL UNIQUE,
            country TEXT NOT NULL, tier TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE products (
            id INTEGER PRIMARY KEY, name TEXT NOT NULL, category TEXT NOT NULL, price REAL NOT NULL);
        CREATE TABLE orders (
            id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL REFERENCES customers(id),
            status TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE order_items (
            order_id INTEGER NOT NULL REFERENCES orders(id), product_id INTEGER NOT NULL REFERENCES products(id),
            quantity INTEGER NOT NULL, unit_price REAL NOT NULL);
        CREATE INDEX orders_customer ON orders(customer_id);
        CREATE INDEX items_order ON order_items(order_id);
        """
    )

    names = [f"{f} {last}" for f in FIRST for last in LAST]
    rng.shuffle(names)
    customers = []
    for i, name in enumerate(names[:480], start=1):
        email = f"{name.lower().replace(' ', '.')}@example.com"
        created = datetime(2023, 1, 1) + timedelta(days=rng.randrange(900))
        customers.append((i, name, email, rng.choice(COUNTRIES), rng.choice(TIERS), created.date().isoformat()))
    con.executemany("INSERT INTO customers VALUES (?,?,?,?,?,?)", customers)

    products = []
    pid = 1
    for category, (lo, hi) in CATEGORIES.items():
        for n in range(1, 9):
            products.append(
                (pid, f"{category[:-1]} {chr(64 + n)}{rng.randrange(100, 999)}", category, rng.randrange(lo, hi) + 0.99)
            )
            pid += 1
    con.executemany("INSERT INTO products VALUES (?,?,?,?)", products)

    orders, items = [], []
    for oid in range(1, 4201):
        customer = rng.choice(customers)[0]
        when = datetime(2024, 1, 1) + timedelta(days=rng.randrange(730), minutes=rng.randrange(1440))
        orders.append((oid, customer, rng.choice(STATUSES), when.isoformat(timespec="minutes")))
        for product in rng.sample(products, rng.randrange(1, 5)):
            items.append((oid, product[0], rng.randrange(1, 4), product[3]))
    con.executemany("INSERT INTO orders VALUES (?,?,?,?)", orders)
    con.executemany("INSERT INTO order_items VALUES (?,?,?,?)", items)
    con.commit()
    con.close()

    known = [c[2] for c in rng.sample(customers, 35)]
    unknown = [
        f"{rng.choice(FIRST).lower()}.{rng.choice(LAST).lower()}{rng.randrange(10, 99)}@example.org" for _ in range(5)
    ]
    emails = known + unknown
    rng.shuffle(emails)
    VIP.write_text("\n".join(emails) + "\n", encoding="utf-8")
    print(f"wrote {DB} ({len(customers)} customers, {len(orders)} orders, {len(items)} items) and {VIP}")


if __name__ == "__main__":
    build()
