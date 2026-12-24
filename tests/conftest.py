"""Tests run with the JSON agent text; `@pytest.mark.markdown` ones check the Markdown format kept beside it."""

import pytest


@pytest.fixture(autouse=True)
def text_format(request, monkeypatch):
    monkeypatch.setenv("RELAY_TEXT_FORMAT", "markdown" if request.node.get_closest_marker("markdown") else "json")
