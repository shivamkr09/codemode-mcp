"""Benchmark scenarios: everyday tasks over real MCP servers, each with a checkable answer.

The scenarios are deliberately mixed. Some are the kind of work Code Mode is built for
(many calls, large intermediate results); others are the kind where it should make little
or no difference (one call, small result, or a tool that already does the heavy lifting).
A benchmark that only showed the first kind would not be an honest one.

Every scenario computes its own ground truth directly (SQLite, ``git``, the file system),
without going through MCP or an LLM, and checks the model's final answer against it.

    python benchmarks/scenarios.py      # print each scenario's ground truth
"""

from __future__ import annotations

import re
import sqlite3
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "benchmarks" / "data" / "shop.db"
VIP = ROOT / "benchmarks" / "data" / "vip_emails.txt"
SRC = ROOT / "src" / "codemode_mcp"
EXAMPLES = ROOT / "examples"
NEEDLE = "contextlib.suppress"
ORDER_VALUE = "SUM(i.quantity * i.unit_price)"


@dataclass
class Scenario:
    key: str
    title: str
    shape: str
    """What kind of work it is, in a few words (shown in the report)."""
    expectation: str
    """What we expected before measuring: ``large``, ``some`` or ``none`` (Code Mode saving)."""
    prompt: str
    truth: Callable[[], Any]
    check: Callable[[str, Any], bool]
    group: str = "original"
    """``original``: the six tasks the library's instructions were improved against.
    ``unseen``: tasks added afterwards and measured without changing the library in response."""


# -- helpers ---------------------------------------------------------------------------


def _numbers(text: str) -> list[float]:
    out = []
    for raw in re.findall(r"(?<![\w.])-?\d[\d,]*(?:\.\d+)?", text):
        try:
            out.append(float(raw.replace(",", "")))
        except ValueError:
            pass
    return out


def _has_number(text: str, value: float, tolerance: float = 1.0) -> bool:
    return any(abs(n - value) <= tolerance for n in _numbers(text))


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=True).stdout


def _sql(query: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    con = sqlite3.connect(DB)
    try:
        return con.execute(query, params).fetchall()
    finally:
        con.close()


# -- ground truths and checks ----------------------------------------------------------


def _truth_time() -> str:
    return datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%H:%M")


def _check_time(answer: str, _truth: Any) -> bool:
    now = datetime.now(ZoneInfo("Asia/Tokyo"))
    now_minutes = now.hour * 60 + now.minute
    for h, m in re.findall(r"(?<!\d)([01]?\d|2[0-3]):([0-5]\d)", answer):
        diff = abs(int(h) * 60 + int(m) - now_minutes)
        if min(diff, 1440 - diff) <= 5:
            return True
    return False


def _truth_history() -> dict[str, Any]:
    subjects = _git("log", "--format=%s").splitlines()
    return {"commits": len(subjects), "oldest_subject": subjects[-1]}


def _check_history(answer: str, truth: dict[str, Any]) -> bool:
    key = " ".join(_norm(truth["oldest_subject"]).split()[:5])
    return _has_number(answer, truth["commits"], 0) and key in _norm(answer)


def _truth_top_customers() -> list[tuple[str, float]]:
    rows = _sql(
        f"""SELECT c.name, ROUND({ORDER_VALUE}, 2) AS total
            FROM customers c JOIN orders o ON o.customer_id = c.id JOIN order_items i ON i.order_id = o.id
            WHERE o.status = 'paid' AND o.created_at >= '2025-01-01' AND o.created_at < '2026-01-01'
            GROUP BY c.id ORDER BY total DESC LIMIT 5"""
    )
    return [(name, float(total)) for name, total in rows]


def _check_top_customers(answer: str, truth: list[tuple[str, float]]) -> bool:
    return all(name in answer and _has_number(answer, total) for name, total in truth)


def _truth_grep() -> list[str]:
    return sorted(p.name for p in SRC.glob("*.py") if NEEDLE in p.read_text(encoding="utf-8"))


def _check_grep(answer: str, truth: list[str]) -> bool:
    every = [p.name for p in SRC.glob("*.py")]
    mentioned = {name for name in every if re.search(r"(?<![A-Za-z0-9_])" + re.escape(name), answer)}
    return mentioned == set(truth)


def _truth_commits() -> dict[str, Any]:
    commits = []
    for line in _git("log", "-5", "--format=%H%x09%s").splitlines():
        sha, subject = line.split("\t", 1)
        files = [f for f in _git("show", "--name-only", "--format=", sha).splitlines() if f.strip()]
        commits.append({"sha": sha, "subject": subject, "files": len(files)})
    return {"commits": commits, "largest": max(commits, key=lambda c: c["files"])}


def _check_commits(answer: str, truth: dict[str, Any]) -> bool:
    largest = truth["largest"]
    return largest["sha"][:7] in answer or _norm(largest["subject"]) in _norm(answer)


def _truth_vip() -> dict[str, Any]:
    emails = [e.strip() for e in VIP.read_text(encoding="utf-8").splitlines() if e.strip()]
    marks = ",".join("?" * len(emails))
    known = {row[0] for row in _sql(f"SELECT email FROM customers WHERE email IN ({marks})", tuple(emails))}
    total = _sql(
        f"""SELECT ROUND(COALESCE({ORDER_VALUE}, 0), 2)
            FROM customers c JOIN orders o ON o.customer_id = c.id JOIN order_items i ON i.order_id = o.id
            WHERE o.status = 'paid' AND c.email IN ({marks})""",
        tuple(emails),
    )[0][0]
    return {"total": float(total), "missing": sorted(e for e in emails if e not in known)}


def _check_vip(answer: str, truth: dict[str, Any]) -> bool:
    return _has_number(answer, truth["total"]) and all(e in answer for e in truth["missing"])


def _truth_convert() -> str:
    morning = datetime.now(ZoneInfo("America/New_York")).replace(hour=9, minute=30, second=0, microsecond=0)
    return morning.astimezone(ZoneInfo("Asia/Kolkata")).strftime("%H:%M")


def _check_convert(answer: str, truth: str) -> bool:
    return re.search(r"(?<!\d)" + re.escape(truth) + r"(?!\d)", answer) is not None


def _truth_category() -> tuple[str, float]:
    name, total = _sql(
        """SELECT p.category, ROUND(SUM(i.quantity * i.unit_price), 2) AS total
           FROM order_items i JOIN orders o ON o.id = i.order_id JOIN products p ON p.id = i.product_id
           WHERE o.status = 'paid' GROUP BY p.category ORDER BY total DESC LIMIT 1"""
    )[0]
    return name, float(total)


def _check_category(answer: str, truth: tuple[str, float]) -> bool:
    return truth[0].lower() in answer.lower() and _has_number(answer, truth[1])


def _truth_biggest() -> str:
    return max((p for p in SRC.iterdir() if p.is_file()), key=lambda p: p.stat().st_size).name


def _check_biggest(answer: str, truth: str) -> bool:
    every = [p.name for p in SRC.iterdir() if p.is_file()]
    mentioned = {name for name in every if re.search(r"(?<![A-Za-z0-9_])" + re.escape(name), answer)}
    return mentioned == {truth}


def _truth_functions() -> tuple[str, int]:
    counts = {
        p.name: len(re.findall(r"^[ \t]*(?:async[ \t]+)?def[ \t]", p.read_text(encoding="utf-8"), flags=re.M))
        for p in EXAMPLES.glob("*.py")
    }
    name = max(counts, key=lambda n: counts[n])
    return name, counts[name]


def _check_functions(answer: str, truth: tuple[str, int]) -> bool:
    return truth[0] in answer and _has_number(answer, truth[1], 0)


# -- the scenarios ---------------------------------------------------------------------

SCENARIOS: list[Scenario] = [
    Scenario(
        key="time-lookup",
        title="What time is it in Tokyo?",
        shape="1 tool call, tiny result",
        expectation="none",
        prompt="What is the current time in Tokyo? Answer in 24-hour HH:MM format.",
        truth=_truth_time,
        check=_check_time,
    ),
    Scenario(
        key="git-history",
        title="Commit count and first commit",
        shape="1 tool call, small result",
        expectation="none",
        prompt=(
            "In this git repository, how many commits are on the current branch in total, and what is the "
            "subject line of the very first (oldest) commit?"
        ),
        truth=_truth_history,
        check=_check_history,
    ),
    Scenario(
        key="sql-top-customers",
        title="Top 5 customers by paid order value",
        shape="a few calls; the database does the aggregation",
        expectation="some",
        prompt=(
            "In the shop SQLite database, which 5 customers have the highest total value of paid orders placed "
            "in 2025? An order's value is the sum of quantity x unit_price over its items; 'paid' means the "
            "order status is 'paid'. Give each customer's name and total."
        ),
        truth=_truth_top_customers,
        check=_check_top_customers,
    ),
    Scenario(
        key="vip-cross-check",
        title="Join a file against the database",
        shape="2 servers; a 40-line file joined with SQL results",
        expectation="some",
        prompt=(
            "The file benchmarks/data/vip_emails.txt lists one customer email per line. Using the shop SQLite "
            "database, tell me (1) the combined total value of all paid orders for the customers on that list "
            "(an order's value is the sum of quantity x unit_price over its items; 'paid' means status 'paid'), "
            "and (2) which emails on the list have no customer record at all."
        ),
        truth=_truth_vip,
        check=_check_vip,
    ),
    Scenario(
        key="grep-source",
        title="Find which source files use an API",
        shape="read ~15 files (about 3,500 lines), keep a short list",
        expectation="large",
        prompt=(
            f"Which Python files directly inside the src/codemode_mcp directory contain the text `{NEEDLE}`? "
            "List just the file names."
        ),
        truth=_truth_grep,
        check=_check_grep,
    ),
    Scenario(
        key="commit-sizes",
        title="Which recent commit changed the most files?",
        shape="1 call per commit, each returning a full diff",
        expectation="large",
        prompt=(
            "Look at the 5 most recent commits in this git repository. For each one, how many files did it "
            "change? Tell me which commit changed the most files, with its short hash and subject."
        ),
        truth=_truth_commits,
        check=_check_commits,
    ),
    # The tasks below were written after the library's instructions were fixed, and the library was
    # not changed in response to their results. They show whether the gains hold on work it has not seen.
    Scenario(
        key="time-convert",
        title="Convert a time between two cities",
        shape="1 tool call, tiny result",
        expectation="none",
        prompt=(
            "When it is 09:30 in New York today, what time is it in Kolkata, India? Answer in 24-hour HH:MM format."
        ),
        truth=_truth_convert,
        check=_check_convert,
        group="unseen",
    ),
    Scenario(
        key="category-revenue",
        title="Best-selling product category",
        shape="a few calls; the database does the aggregation",
        expectation="none",
        prompt=(
            "In the shop SQLite database, which product category brought in the most revenue from paid orders, "
            "and how much? Revenue is the sum of quantity x unit_price over the items of orders whose status "
            "is 'paid'."
        ),
        truth=_truth_category,
        check=_check_category,
        group="unseen",
    ),
    Scenario(
        key="biggest-file",
        title="Find the largest file in a folder",
        shape="1 call if the right tool is found, otherwise 1 per file",
        expectation="none",
        prompt=(
            "Which file directly inside the src/codemode_mcp directory is the largest by size? Give just the file name."
        ),
        truth=_truth_biggest,
        check=_check_biggest,
        group="unseen",
    ),
    Scenario(
        key="count-functions",
        title="Count function definitions per file",
        shape="read 4 files (about 440 lines) and count matching lines",
        expectation="large",
        prompt=(
            "Among the Python files directly inside the examples directory, which one contains the most function "
            "definitions (lines that start with `def ` or `async def `, ignoring leading spaces), and how many "
            "does it have?"
        ),
        truth=_truth_functions,
        check=_check_functions,
        group="unseen",
    ),
]


if __name__ == "__main__":
    for s in SCENARIOS:
        print(f"[{s.key}] expected saving: {s.expectation}\n  {s.truth()}\n")
