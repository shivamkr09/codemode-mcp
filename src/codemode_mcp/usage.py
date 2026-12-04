"""Token accounting: what Code Mode actually used vs what classic MCP would have used.

Every ``run_code`` / ``search_tools`` / direct tool call is recorded in a local SQLite
database (no code, arguments or results are stored — only counts and tool names).

Estimation model (deliberately conservative towards classic MCP):

* **Code Mode tokens** for one call = Code Mode tool definitions (one LLM turn)
  + the code / query the model wrote + the output returned to the model.
* **Classic MCP tokens** for the same work = one LLM turn carrying all classic tool
  definitions (charged once per ``run_code``, as if every upstream call of the run were
  issued as parallel tool calls in that turn) + each call's arguments + its full raw
  result. Extra turns for calls that depend on earlier results, and conversation history
  re-sent on later turns, are *not* counted, so real classic usage is usually higher.
  Provider-side discounts (prompt caching) and clients that defer tool definitions are
  not modelled; the estimate is in raw tokens.

Measured numbers from real LLM runs (``codemode-mcp benchmark`` and the built-in agent
loops) are stored alongside, tagged ``measured``.
"""

from __future__ import annotations

import json
import math
import os
import sqlite3
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


def codemode_home() -> Path:
    return Path(os.environ.get("CODEMODE_HOME") or Path.home() / ".codemode-mcp")


class Tokenizer:
    """Counts tokens with tiktoken (o200k_base) when installed, else ~4 chars/token."""

    def __init__(self, kind: str = "auto"):
        self._enc = None
        if kind in ("auto", "tiktoken"):
            try:
                import tiktoken

                self._enc = tiktoken.get_encoding("o200k_base")
            except Exception:
                if kind == "tiktoken":
                    raise RuntimeError(
                        "tokenizer 'tiktoken' requested but tiktoken is not installed "
                        "(pip install 'codemode-mcp[tokens]')"
                    ) from None
        self.name = "tiktoken:o200k_base" if self._enc else "chars/4"

    def count(self, text: str) -> int:
        if not text:
            return 0
        if self._enc is not None:
            return len(self._enc.encode(text, disallowed_special=()))
        return math.ceil(len(text) / 4)

    def count_json(self, value: Any) -> int:
        if isinstance(value, str):
            return self.count(value)
        return self.count(json.dumps(value, ensure_ascii=False, default=str))


@dataclass
class UsageEvent:
    kind: str
    """run_code | search_tools | direct | llm | benchmark"""
    codemode_tokens: int = 0
    classic_tokens: int = 0
    upstream_calls: int = 0
    tools: list[str] = field(default_factory=list)
    ok: bool = True
    duration_ms: int = 0
    measured: bool = False
    session: str = ""
    details: dict[str, Any] = field(default_factory=dict)
    ts: float = field(default_factory=time.time)

    @property
    def saved_tokens(self) -> int:
        return self.classic_tokens - self.codemode_tokens


_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    session TEXT NOT NULL,
    kind TEXT NOT NULL,
    codemode_tokens INTEGER NOT NULL,
    classic_tokens INTEGER NOT NULL,
    upstream_calls INTEGER NOT NULL,
    tools TEXT NOT NULL,
    ok INTEGER NOT NULL,
    duration_ms INTEGER NOT NULL,
    measured INTEGER NOT NULL,
    details TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts);
"""


class UsageStore:
    """Thread-safe SQLite store of usage events."""

    def __init__(self, path: str | os.PathLike[str] | None = None):
        self.path = Path(path) if path else codemode_home() / "usage.db"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False, timeout=10)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(_SCHEMA)
            self._conn.execute("PRAGMA journal_mode=WAL")

    def record(self, e: UsageEvent) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO events (ts, session, kind, codemode_tokens, classic_tokens, upstream_calls, tools, ok,"
                " duration_ms, measured, details) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    e.ts,
                    e.session,
                    e.kind,
                    e.codemode_tokens,
                    e.classic_tokens,
                    e.upstream_calls,
                    json.dumps(e.tools),
                    int(e.ok),
                    e.duration_ms,
                    int(e.measured),
                    json.dumps(e.details, default=str),
                ),
            )
            self._conn.commit()

    def _where(self, since: float | None, kinds: tuple[str, ...] | None) -> tuple[str, list[Any]]:
        clauses, args = [], []
        if since is not None:
            clauses.append("ts >= ?")
            args.append(since)
        if kinds:
            clauses.append(f"kind IN ({','.join('?' * len(kinds))})")
            args.extend(kinds)
        return (" WHERE " + " AND ".join(clauses)) if clauses else "", args

    def summary(self, since: float | None = None) -> dict[str, Any]:
        """Aggregate estimated savings (tool activity) plus measured LLM/benchmark data."""
        where, args = self._where(since, ("run_code", "search_tools", "direct"))
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) n, COALESCE(SUM(codemode_tokens),0) cm, COALESCE(SUM(classic_tokens),0) cl,"
                f" COALESCE(SUM(upstream_calls),0) calls, COALESCE(SUM(1-ok),0) errors FROM events{where}",
                args,
            ).fetchone()
            by_kind = self._conn.execute(
                "SELECT kind, COUNT(*) n, SUM(codemode_tokens) cm, SUM(classic_tokens) cl, SUM(upstream_calls) calls"
                f" FROM events{where} GROUP BY kind ORDER BY n DESC",
                args,
            ).fetchall()
            days = self._conn.execute(
                "SELECT date(ts, 'unixepoch', 'localtime') day, SUM(codemode_tokens) cm, SUM(classic_tokens) cl,"
                f" COUNT(*) n FROM events{where} GROUP BY day ORDER BY day",
                args,
            ).fetchall()
            tool_rows = self._conn.execute(f"SELECT tools FROM events{where}", args).fetchall()
            mwhere, margs = self._where(since, ("llm",))
            llm = self._conn.execute(
                "SELECT COUNT(*) n, COALESCE(SUM(codemode_tokens),0) tokens,"
                f" COALESCE(SUM(json_extract(details,'$.input_tokens')),0) inp,"
                f" COALESCE(SUM(json_extract(details,'$.output_tokens')),0) outp FROM events{mwhere}",
                margs,
            ).fetchone()
        tool_counts: dict[str, int] = {}
        for r in tool_rows:
            for t in json.loads(r["tools"]):
                tool_counts[t] = tool_counts.get(t, 0) + 1
        cm, cl = row["cm"], row["cl"]
        return {
            "calls": row["n"],
            "upstream_calls": row["calls"],
            "errors": row["errors"],
            "codemode_tokens": cm,
            "classic_tokens_estimate": cl,
            "saved_tokens": cl - cm,
            "saved_pct": round(100 * (cl - cm) / cl, 1) if cl else 0.0,
            "by_kind": [dict(r) for r in by_kind],
            "by_day": [dict(r) for r in days],
            "top_tools": sorted(tool_counts.items(), key=lambda kv: -kv[1])[:15],
            "llm": {"requests_logged": llm["n"], "input_tokens": llm["inp"], "output_tokens": llm["outp"]},
            "benchmarks": self.benchmarks(since=since, limit=20),
        }

    def benchmarks(self, since: float | None = None, limit: int = 20) -> list[dict[str, Any]]:
        where, args = self._where(since, ("benchmark",))
        with self._lock:
            rows = self._conn.execute(
                f"SELECT ts, codemode_tokens, classic_tokens, ok, details FROM events{where} ORDER BY ts DESC LIMIT ?",
                [*args, limit],
            ).fetchall()
        out = []
        for r in rows:
            d = json.loads(r["details"])
            out.append(
                {
                    "ts": r["ts"],
                    "codemode_tokens": r["codemode_tokens"],
                    "classic_tokens": r["classic_tokens"],
                    "saved_pct": round(100 * (1 - r["codemode_tokens"] / r["classic_tokens"]), 1)
                    if r["classic_tokens"]
                    else 0.0,
                    **d,
                }
            )
        return out

    def recent(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM events ORDER BY ts DESC LIMIT ?", (limit,)).fetchall()
        return [
            {
                **dict(r),
                "tools": json.loads(r["tools"]),
                "details": json.loads(r["details"]),
                "ok": bool(r["ok"]),
                "measured": bool(r["measured"]),
            }
            for r in rows
        ]

    def clear(self) -> int:
        with self._lock:
            n = self._conn.execute("DELETE FROM events").rowcount
            self._conn.commit()
        return n

    def close(self) -> None:
        with self._lock:
            self._conn.close()


class UsageTracker:
    """Computes per-call token accounting and writes it to a ``UsageStore``."""

    def __init__(self, store: UsageStore | None, tokenizer: Tokenizer, session: str | None = None):
        self.store = store
        self.tokenizer = tokenizer
        self.session = session or uuid.uuid4().hex[:12]
        self.classic_defs_tokens = 0
        self.codemode_defs_tokens = 0
        self.totals = {"codemode_tokens": 0, "classic_tokens": 0, "calls": 0, "upstream_calls": 0}

    def set_definitions(self, classic_defs: list[dict[str, Any]], codemode_defs: list[dict[str, Any]]) -> None:
        self.classic_defs_tokens = self.tokenizer.count_json(classic_defs)
        self.codemode_defs_tokens = self.tokenizer.count_json(codemode_defs)

    def classic_payload_cost(self, args: Any, result: Any) -> int:
        """Tokens one upstream call's arguments and raw result add to a classic agent's context."""
        return self.tokenizer.count_json(args) + self.tokenizer.count_json(result) + 12

    def classic_run_cost(self, payload_tokens: int, upstream_calls: int) -> int:
        """Lower-bound classic cost of the work one ``run_code`` did.

        Tool definitions are charged once, as if a classic agent had issued every upstream
        call of the run as parallel tool calls in a single LLM turn. Charging them per call
        would assume one turn per call, which overstates classic usage for loops.
        """
        if upstream_calls <= 0:
            return 0
        return self.classic_defs_tokens + payload_tokens

    def classic_call_cost(self, args: Any, result: Any) -> int:
        """Tokens a single upstream tool call costs when it is a classic LLM turn of its own."""
        return self.classic_defs_tokens + self.classic_payload_cost(args, result)

    def record(self, event: UsageEvent) -> UsageEvent:
        event.session = event.session or self.session
        if not event.measured:
            self.totals["codemode_tokens"] += event.codemode_tokens
            self.totals["classic_tokens"] += event.classic_tokens
            self.totals["calls"] += 1
            self.totals["upstream_calls"] += event.upstream_calls
        if self.store is not None:
            try:
                self.store.record(event)
            except Exception:  # never let accounting break tool execution
                pass
        return event

    def session_summary(self) -> dict[str, Any]:
        cm, cl = self.totals["codemode_tokens"], self.totals["classic_tokens"]
        return {
            **self.totals,
            "saved_tokens": cl - cm,
            "saved_pct": round(100 * (cl - cm) / cl, 1) if cl else 0.0,
            "tokenizer": self.tokenizer.name,
        }


def event_to_dict(e: UsageEvent) -> dict[str, Any]:
    return {**asdict(e), "saved_tokens": e.saved_tokens}
