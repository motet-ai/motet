"""
Motet - HTML to readable text tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-06

Description:
    ``html_to_text`` turns a page into the words a reader sees in light
    Markdown: scripts, styles and the head are dropped (the title is kept),
    headings, list items, links, tables and ``pre`` blocks are marked, and
    blank lines never stack. ``looks_like_html`` decides from the content
    type, or from the body when there is none.

Dependencies:
    - motet.core.tools.html_text: html_to_text, looks_like_html

Usage:
    pytest tests/unit/core/tools/test_html_text.py -q
"""

from __future__ import annotations

from motet.core.tools.html_text import html_to_text, looks_like_html

PAGE = """<!DOCTYPE html><html><head><title>Rates &amp; Fees</title>
<style>p { color: red }</style><script>window.track = 1;</script></head>
<body><nav><a href="/">Home</a> <a href="#main">Skip</a></nav>
<h1>Our   rates</h1><p>Plans start at <b>$5</b> a month. See <a href="plans/basic">the basic plan</a>.</p>
<ul><li>Basic</li><li>Pro <a href="https://other.example/pro">details</a></li></ul>
<pre>  $ motet up
    ready</pre>
<table><tr><th>Plan</th><th>Price</th></tr><tr><td>Basic</td><td>$5</td></tr></table>
<noscript>Enable JavaScript</noscript><svg><title>logo</title></svg><p>Thanks.</p></body></html>"""


def test_a_page_reads_as_its_words_in_light_markdown() -> None:
    title, text = html_to_text(PAGE, base_url="https://shop.example/docs/")

    assert title == "Rates & Fees"
    assert text == (
        "[Home](https://shop.example/) Skip\n\n"
        "# Our rates\n\n"
        "Plans start at $5 a month. See [the basic plan](https://shop.example/docs/plans/basic).\n\n"
        "- Basic\n- Pro [details](https://other.example/pro)\n\n"
        "```\n  $ motet up\n    ready\n```\n\n"
        "Plan | Price\nBasic | $5\n\n"
        "Thanks."
    )


def test_scripts_styles_and_hidden_parts_are_dropped() -> None:
    _, text = html_to_text(PAGE)
    for gone in ("window.track", "color: red", "Enable JavaScript", "logo"):
        assert gone not in text


def test_html_is_known_by_its_type_or_its_opening() -> None:
    assert looks_like_html("text/html; charset=utf-8", b"")
    assert looks_like_html("application/xhtml+xml", b"")
    assert not looks_like_html("text/plain", b"<html><body>hi</body></html>")
    assert looks_like_html("", b"  <!-- c --><!doctype html><html>")
    assert not looks_like_html("", b'{"html": true}')


def test_an_unclosed_pre_still_ends_its_block() -> None:
    _, text = html_to_text("<p>a</p><pre>  kept\n  spacing")
    assert text == "a\n\n```\n  kept\n  spacing\n```"


def test_a_page_that_leaves_out_the_head_end_tag_keeps_its_body() -> None:
    """``</head>`` is optional in HTML: the head ends at ``<body>``, or at the first element that cannot be in it."""
    assert html_to_text("<!doctype html><html><head><title>T</title><body><p>Hello world</p>") == ("T", "Hello world")
    assert html_to_text("<html><head><title>T</title><script>var a = 1;</script><p>No body tag</p>") == ("T", "No body tag")


def test_a_noscript_in_the_head_stays_dropped_with_what_it_holds() -> None:
    page = ("<html><head><title>T</title><noscript><img src=p.gif>Turn on JavaScript</noscript>"
            "<style>p{}</style></head><body><p>The page</p></body></html>")
    assert html_to_text(page) == ("T", "The page")
