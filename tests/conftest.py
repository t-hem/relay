"""Tests run with the JSON agent text; `@pytest.mark.markdown` ones check the Markdown format kept beside it."""

import os

os.environ["RELAY_OPERATOR"] = "Sam, Samuel"  # read when relay is first imported, so before it; never this machine's own

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def text_format(request, monkeypatch):
    monkeypatch.setenv("RELAY_TEXT_FORMAT", "markdown" if request.node.get_closest_marker("markdown") else "json")
