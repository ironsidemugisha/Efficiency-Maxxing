"""Turns MCP tool JSON schemas into typed Python stubs the model can read."""
from __future__ import annotations

import textwrap

from .hub import ToolInfo

_BASIC = {"string": "str", "integer": "int", "number": "float", "boolean": "bool",
          "array": "list", "object": "dict", "null": "None"}


def py_type(s: dict) -> str:
    if not isinstance(s, dict):
        return "Any"
    if "enum" in s:
        return "Literal[" + ", ".join(repr(v) for v in s["enum"][:20]) + "]"
    for key in ("anyOf", "oneOf"):
        if key in s:
            parts = []
            for sub in s[key]:
                t = py_type(sub)
                if t not in parts:
                    parts.append(t)
            return " | ".join(parts)
    t = s.get("type")
    if isinstance(t, list):
        return " | ".join(_BASIC.get(x, "Any") for x in t)
    if t == "array" and isinstance(s.get("items"), dict):
        return f"list[{py_type(s['items'])}]"
    return _BASIC.get(t, "Any")


def stub(t: ToolInfo, max_doc: int = 700) -> str:
    props = t.schema.get("properties", {}) or {}
    req = set(t.schema.get("required", []) or [])
    params, arg_docs = [], []
    for name in sorted(props, key=lambda p: p not in req):
        p = props[name]
        ann = py_type(p)
        if name in req:
            params.append(f"{name}: {ann}")
        else:
            params.append(f"{name}: {ann} = {p['default']!r}" if "default" in p else f"{name}: {ann} = None")
        if p.get("description"):
            arg_docs.append(f"    {name}: {p['description'][:200]}")
    sig = f"def {t.pyname}(" + ("*, " + ", ".join(params) if params else "") + ") -> Any:"
    desc = (t.description or "").strip()
    if len(desc) > max_doc:
        desc = desc[:max_doc] + " ..."
    doc = desc + ("\n\nArgs:\n" + "\n".join(arg_docs) if arg_docs else "")
    return sig + '\n    """' + textwrap.indent(doc, "    ").lstrip() + '\n    """'


def search(tools: dict[str, ToolInfo], query: str, limit: int = 25) -> list[ToolInfo]:
    words = [w for w in query.lower().replace("_", " ").split() if w]
    scored = []
    for t in tools.values():
        hay_name = t.pyname.lower().replace("_", " ")
        hay = hay_name + " " + t.description.lower()
        score = sum(3 if w in hay_name else 1 for w in words if w in hay)
        if score:
            scored.append((score, t.pyname, t))
    scored.sort(key=lambda x: (-x[0], x[1]))
    return [t for _, _, t in scored[:limit]]
