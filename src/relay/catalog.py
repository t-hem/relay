"""The one editable source of Relay's agent-facing prose: server instructions and tool descriptions.

`resources/mcp-descriptions.json` holds the text; handlers, argument types and authorization stay in
code. Text refers to tools as `{tool:name}`, filled in with the names each client shows (Pi adds
`relay_`), and to the operator as `{operator}`, or `{Operator}` where a sentence begins (config.py). The Pi extension reads the same file.
"""

from __future__ import annotations

import json
import re
from functools import cache
from importlib import resources
from typing import Any

from .config import operator_text

TOOL_REF = re.compile(r"\{tool:([a-z_]+)\}")
VERSION = 1


class CatalogError(ValueError):
    pass


@cache
def load() -> dict[str, Any]:
    data = json.loads(resources.files("relay").joinpath("resources/mcp-descriptions.json").read_text())
    validate(data)
    return data


def validate(data: dict[str, Any]) -> None:
    """Structural checks; coverage against the actual handlers is checked by the tests."""
    if data.get("version") != VERSION:
        raise CatalogError(f"catalog version {data.get('version')!r}, expected {VERSION}")
    if not str(data.get("instructions", "")).strip():
        raise CatalogError("catalog has no server instructions")
    tools = data.get("tools")
    if not isinstance(tools, dict) or not tools:
        raise CatalogError("catalog has no tools")
    for name, tool in tools.items():
        for key in ("label", "description"):
            if not str(tool.get(key, "")).strip():
                raise CatalogError(f"tool {name} has no {key}")
        if not isinstance(tool.get("parameters"), dict):
            raise CatalogError(f"tool {name} has no parameters object")
        for param, text in tool["parameters"].items():
            if not str(text).strip():
                raise CatalogError(f"tool {name} parameter {param} has no description")
    for where, text in _texts(data):
        for ref in TOOL_REF.findall(text):
            if ref not in tools:
                raise CatalogError(f"{where} refers to unknown tool {ref}")


def _texts(data: dict[str, Any]):
    yield "instructions", data["instructions"]
    for name, tool in data["tools"].items():
        yield f"tool {name}", tool["description"]
        for param, text in tool["parameters"].items():
            yield f"tool {name} parameter {param}", text


def render(text: str, prefix: str = "") -> str:
    """Fill in the operator's name, and tool references with the names a client shows."""
    return TOOL_REF.sub(lambda m: prefix + m.group(1), operator_text(text))


def instructions(prefix: str = "") -> str:
    return render(load()["instructions"], prefix)


def tool(name: str, prefix: str = "") -> dict[str, Any]:
    """A tool's label, description and parameter descriptions, rendered for a client."""
    t = load()["tools"][name]
    return {
        "label": render(t["label"], prefix),
        "description": render(t["description"], prefix),
        "parameters": {p: render(text, prefix) for p, text in t["parameters"].items()},
    }
