"""The live suite calls every page reader directly.

A tool reads its page only while Goodreads challenges GraphQL (#499), so a
live test that calls the tool does not fetch the page when GraphQL answers.
The live suite skips offline, so this reads its source.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from goodreads_mcp import server

_LIVE = Path(__file__).parent / "e2e" / "test_smoke_live.py"

_PAGE_READERS = [
    "_author_page_works",
    "_book_page_review_connection",
    "_chart_page_top_list",
    "_editions_page_editions",
    "_lists_page_lists",
    "_series_page_books",
    "_similar_page_books",
]


@pytest.mark.parametrize("reader", _PAGE_READERS)
def test_a_live_test_calls_the_page_reader(reader):
    assert callable(getattr(server, reader))
    called = {
        node.func.attr
        for test in ast.parse(_LIVE.read_text(encoding="utf-8")).body
        if isinstance(test, ast.FunctionDef) and test.name.startswith("test_")
        for node in ast.walk(test)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }
    assert reader in called
