"""Tool catalog: turns MCP tool JSON schemas into compact Python stubs and searches them."""

from __future__ import annotations

import keyword
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any


def estimate_tokens(text: str) -> int:
    """Cheap, model-agnostic token estimate (~4 chars per token)."""
    return max(1, math.ceil(len(text) / 4))


def to_identifier(name: str) -> str:
    ident = re.sub(r"\W", "_", name)
    if not ident or ident[0].isdigit():
        ident = "_" + ident
    if keyword.iskeyword(ident) or ident in ("print", "json", "ToolError"):
        ident += "_"
    return ident


def _resolve_ref(schema: dict[str, Any], root: dict[str, Any]) -> dict[str, Any]:
    ref = schema.get("$ref")
    if not isinstance(ref, str) or not ref.startswith("#/"):
        return schema
    node: Any = root
    for part in ref[2:].split("/"):
        if not isinstance(node, dict) or part not in node:
            return {}
        node = node[part]
    return node if isinstance(node, dict) else {}


def type_hint(schema: Any, root: dict[str, Any] | None = None, depth: int = 0) -> str:
    """Render a JSON schema as a compact, Python-flavoured type expression.

    Objects with known properties are shown inline as ``{key: type, opt?: type}`` so the
    model knows their shape without a separate lookup.
    """
    if not isinstance(schema, dict) or depth > 4:
        return "Any"
    root = root if root is not None else schema
    if "$ref" in schema:
        return type_hint(_resolve_ref(schema, root), root, depth + 1)
    if "const" in schema:
        return f"Literal[{schema['const']!r}]"
    if "enum" in schema and isinstance(schema["enum"], list):
        values = schema["enum"][:12]
        more = ", ..." if len(schema["enum"]) > 12 else ""
        return "Literal[" + ", ".join(repr(v) for v in values) + more + "]"
    for key in ("anyOf", "oneOf"):
        if isinstance(schema.get(key), list):
            parts = _dedupe(type_hint(s, root, depth + 1) for s in schema[key])
            return " | ".join(parts) if parts else "Any"
    if isinstance(schema.get("allOf"), list) and len(schema["allOf"]) == 1:
        return type_hint(schema["allOf"][0], root, depth + 1)

    t = schema.get("type")
    if isinstance(t, list):
        return " | ".join(_dedupe(type_hint({**schema, "type": x}, root, depth) for x in t))
    simple = {"string": "str", "integer": "int", "number": "float", "boolean": "bool", "null": "None"}
    if t in simple:
        return simple[t]
    if t == "array" or "items" in schema:
        return f"list[{type_hint(schema.get('items'), root, depth + 1)}]"
    if t == "object" or "properties" in schema:
        props = schema.get("properties")
        if isinstance(props, dict) and props and depth < 3:
            required = set(schema.get("required") or [])
            inner = ", ".join(
                f"{k}{'' if k in required else '?'}: {type_hint(v, root, depth + 1)}"
                for k, v in list(props.items())[:25]
            )
            if len(props) > 25:
                inner += ", ..."
            return "{" + inner + "}"
        extra = schema.get("additionalProperties")
        if isinstance(extra, dict):
            return f"dict[str, {type_hint(extra, root, depth + 1)}]"
        return "dict"
    return "Any"


def _dedupe(items: Any) -> list[str]:
    out: list[str] = []
    for item in items:
        if item not in out:
            out.append(item)
    return out


def _compact(signature: str, max_return_chars: int = 90) -> str:
    """A signature as one short line: no ``async def``, and no return type unless it is brief."""
    head, arrow, returns = signature.removeprefix("async def ").rpartition(" -> ")
    if not arrow or returns == "Any":
        return head or returns
    if len(returns) > max_return_chars:
        returns = "list" if returns.startswith("list") else "dict" if returns.startswith("{") else "Any"
    return head if returns == "Any" else f"{head} -> {returns}"


def _shorten(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _nullable(type_str: str) -> bool:
    return type_str == "Any" or "None" in type_str.split(" | ")


def is_wrapped_result(schema: dict[str, Any] | None) -> bool:
    """MCP SDKs wrap non-object return values as ``{"result": value}``; detect that envelope."""
    if not isinstance(schema, dict):
        return False
    props = schema.get("properties")
    return isinstance(props, dict) and list(props) == ["result"] and schema.get("required") == ["result"]


_NO_DEFAULT: Any = object()


def _default_repr(value: Any) -> str:
    text = repr(value)
    return text if len(text) <= 40 else "..."


@dataclass
class Param:
    name: str
    """Original JSON property name sent to the server."""
    py_name: str
    type: str
    required: bool
    description: str = ""
    default: Any = _NO_DEFAULT


@dataclass
class ToolSpec:
    server: str
    name: str
    py_server: str
    py_name: str
    description: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any] | None = None
    params: list[Param] = field(default_factory=list)

    @classmethod
    def from_mcp(
        cls,
        server: str,
        py_server: str,
        py_name: str,
        name: str,
        description: str | None,
        input_schema: dict[str, Any] | None,
        output_schema: dict[str, Any] | None,
    ) -> ToolSpec:
        schema = input_schema or {}
        props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
        required = set(schema.get("required") or [])
        params: list[Param] = []
        used: set[str] = set()
        for pname, pschema in props.items():
            py = to_identifier(pname)
            while py in used:
                py += "_"
            used.add(py)
            pschema = pschema if isinstance(pschema, dict) else {}
            params.append(
                Param(
                    name=pname,
                    py_name=py,
                    type=type_hint(pschema, schema),
                    required=pname in required,
                    description=str(pschema.get("description") or ""),
                    default=pschema["default"]
                    if "default" in pschema and pschema["default"] is not None
                    else _NO_DEFAULT,
                )
            )
        params.sort(key=lambda p: not p.required)
        if is_wrapped_result(output_schema):
            assert output_schema is not None
            inner = output_schema["properties"]["result"]
            defs = {k: v for k, v in output_schema.items() if k in ("$defs", "definitions")}
            output_schema = {**inner, **defs} if isinstance(inner, dict) else None
        return cls(server, name, py_server, py_name, description or "", schema, output_schema, params)

    @property
    def qualified_name(self) -> str:
        return f"{self.py_server}.{self.py_name}"

    def signature(self) -> str:
        parts = [f"{p.py_name}: {p.type}" for p in self.params if p.required]
        optional = [
            f"{p.py_name}: {p.type} = {_default_repr(p.default)}"
            if p.default is not _NO_DEFAULT
            else f"{p.py_name}: {p.type if _nullable(p.type) else p.type + ' | None'} = None"
            for p in self.params
            if not p.required
        ]
        if optional:
            parts.append("*")
            parts.extend(optional)
        ret = type_hint(self.output_schema) if self.output_schema else "Any"
        return f"async def {self.py_name}({', '.join(parts)}) -> {ret}"

    def render(self, max_description_chars: int = 600, indent: str = "    ") -> str:
        """Render as a Python stub (method of the server namespace class)."""
        lines = [f"{indent}{self.signature()}:"]
        doc: list[str] = []
        if self.description:
            doc.append(_shorten(self.description, max_description_chars))
        described = [p for p in self.params if p.description]
        if described:
            doc.append("Args:")
            doc.extend(f"  {p.py_name}: {_shorten(p.description, 200)}" for p in described)
        if not doc:
            lines.append(f"{indent}    ...")
        elif len(doc) == 1:
            lines.append(f'{indent}    """{doc[0]}"""')
        else:
            body = "\n".join(f"{indent}    {d}" for d in doc)
            lines.append(f'{indent}    """{body.strip()}\n{indent}    """')
        return "\n".join(lines)

    def sandbox_spec(self) -> dict[str, Any]:
        return {
            "server": self.server,
            "tool": self.name,
            "py_server": self.py_server,
            "py_name": self.py_name,
            "params": [[p.py_name, p.name, p.required] for p in self.params],
            "doc": _shorten(self.description, 300),
        }


_TOKEN_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+")


def _terms(text: str) -> list[str]:
    out = []
    for raw in _TOKEN_RE.findall(text):
        t = raw.lower()
        if len(t) > 3 and t.endswith("ies"):
            t = t[:-3] + "y"
        elif len(t) > 3 and t.endswith("s") and not t.endswith("ss"):
            t = t[:-1]
        out.append(t)
    return out


class Catalog:
    """All upstream tools, addressable as ``<server>.<tool>`` inside the sandbox."""

    def __init__(self, tools: list[ToolSpec], max_description_chars: int = 600):
        self.tools = tools
        self.max_description_chars = max_description_chars
        self._by_qualified = {t.qualified_name: t for t in tools}
        self._docs: list[Counter[str]] = []
        df: Counter[str] = Counter()
        for t in tools:
            doc: Counter[str] = Counter()
            for term in _terms(t.name):
                doc[term] += 4
            for term in _terms(t.server):
                doc[term] += 2
            for term in _terms(t.description):
                doc[term] += 1
            for p in t.params:
                for term in _terms(p.name):
                    doc[term] += 1
            self._docs.append(doc)
            df.update(doc.keys())
        n = max(1, len(tools))
        self._idf = {term: math.log(1 + (n - c + 0.5) / (c + 0.5)) for term, c in df.items()}

    def __len__(self) -> int:
        return len(self.tools)

    def get(self, qualified_name: str) -> ToolSpec | None:
        return self._by_qualified.get(qualified_name)

    @property
    def servers(self) -> list[str]:
        return _dedupe(t.py_server for t in self.tools)

    def search(self, query: str, limit: int = 8) -> list[ToolSpec]:
        exact = self.get(query.strip())
        if exact:
            return [exact]
        names = [n for n in re.split(r"[\s,]+", query.strip()) if n]
        named = [t for n in names for t in self.tools if n in (t.qualified_name, f"{t.py_server}.{t.py_name}")]
        if names and len(named) >= len(names):
            return _dedupe(named)
        q_terms = _terms(query)
        if not q_terms:
            return self.tools[:limit]
        scored = []
        for tool, doc in zip(self.tools, self._docs, strict=True):
            score = 0.0
            for term in q_terms:
                tf = doc.get(term, 0)
                if not tf:
                    # Partial match (e.g. "repo" vs "repository").
                    tf = 0.5 * sum(
                        v
                        for k, v in doc.items()
                        if len(term) >= 3 and (k.startswith(term) or term.startswith(k) and len(k) >= 3)
                    )
                if tf:
                    score += self._idf.get(term, 1.0) * (tf * 2.2) / (tf + 1.2)
            if score > 0:
                scored.append((score, tool))
        scored.sort(key=lambda x: -x[0])
        return [t for _, t in scored[:limit]]

    def render(self, tools: list[ToolSpec] | None = None) -> str:
        """Render tools grouped by server as Python class stubs."""
        tools = self.tools if tools is None else tools
        blocks = []
        for server in _dedupe(t.py_server for t in tools):
            members = [t.render(self.max_description_chars) for t in tools if t.py_server == server]
            blocks.append(f"class {server}:\n" + "\n\n".join(members))
        return "\n\n".join(blocks)

    def render_signatures(self, tools: list[ToolSpec] | None = None) -> str:
        """One line per tool, grouped by server: parameters and types, no documentation."""
        tools = self.tools if tools is None else tools
        lines = []
        for server in _dedupe(t.py_server for t in tools):
            lines.append(f"{server}:")
            for t in tools:
                if t.py_server == server:
                    lines.append("  " + _compact(t.signature()))
        return "\n".join(lines)

    def render_names(self) -> str:
        lines = []
        for server in self.servers:
            names = [t.py_name for t in self.tools if t.py_server == server]
            lines.append(f"{server}: {', '.join(names)}")
        return "\n".join(lines)

    def render_servers(self) -> str:
        counts = Counter(t.py_server for t in self.tools)
        return ", ".join(f"{s} ({counts[s]} tools)" for s in self.servers)

    def sandbox_specs(self) -> list[dict[str, Any]]:
        return [t.sandbox_spec() for t in self.tools]
