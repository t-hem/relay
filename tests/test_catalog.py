"""The catalog of agent-facing prose must cover exactly the tools and arguments both clients expose."""

import asyncio
import copy
import re
from pathlib import Path

import pytest

from relay import catalog, shim

PI = Path(__file__).resolve().parent.parent / "plugins" / "pi" / "index.ts"


def advertised():
    server = shim.build_server(shim.RelayClient("claude-code", "http://127.0.0.1:1", None))
    return server, asyncio.run(server.list_tools())


def test_catalog_covers_exactly_the_mcp_tools_and_their_arguments():
    server, tools = advertised()
    entries = catalog.load()["tools"]
    assert {t.name for t in tools} == set(entries)
    for t in tools:
        props = t.input_schema.get("properties", {})
        assert set(props) == set(entries[t.name]["parameters"]), t.name
        assert t.description == catalog.tool(t.name)["description"]
        for param, schema in props.items():
            assert schema.get("description") == catalog.tool(t.name)["parameters"][param]
    assert server.instructions == catalog.instructions()


def test_pi_registers_the_same_tools_and_arguments():
    source = PI.read_text()
    blocks = re.split(r'\n  tool\("', source)[1:]
    names = {b.split('"', 1)[0]: b for b in blocks}
    entries = catalog.load()["tools"]
    assert set(names) == set(entries)
    for name, block in names.items():
        body = block.split("\n\n", 1)[0]
        assert set(re.findall(r'd\("([a-z_]+)"\)', body)) == set(entries[name]["parameters"]), name


def test_tool_references_render_per_client():
    text = catalog.tool("send_dm")["description"]
    assert "who_is_online" in text and "{tool:" not in text
    assert "relay_who_is_online" in catalog.tool("send_dm", prefix="relay_")["description"]


def test_validation_rejects_an_incomplete_catalog():
    good = catalog.load()
    for breakage in (
        lambda d: d.update(version=2),
        lambda d: d.update(instructions=" "),
        lambda d: d["tools"]["send_dm"].update(description=""),
        lambda d: d["tools"]["send_dm"]["parameters"].update(message=""),
        lambda d: d["tools"]["send_dm"].update(description="See {tool:no_such_tool}."),
    ):
        bad = copy.deepcopy(good)
        breakage(bad)
        with pytest.raises(catalog.CatalogError):
            catalog.validate(bad)
