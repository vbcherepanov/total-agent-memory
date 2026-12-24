"""html_text: visible text of HTML, including the tag spellings a regular expression misses."""

from __future__ import annotations

import pytest

from html_text import html_to_line, html_to_text


@pytest.mark.parametrize("markup", [
    "<script>steal()</script>",
    "<SCRIPT>steal()</SCRIPT>",
    "<script >steal()</script >",
    "<style>body{steal:1}</style >",
    "<noscript>steal()</noscript>",
])
def test_hidden_elements_never_reach_the_text(markup):
    assert html_to_line(f"<p>before</p>{markup}<p>after</p>") == "before after"


@pytest.mark.parametrize("markup", [
    "<script type='text/javascript'>steal()</script\t\n bar>",
    "<ScRiPt>steal()</sCrIpT foo='x'>",
])
def test_an_end_tag_with_attributes_never_shows_the_script(markup):
    # Where the parser ends such an element depends on the Python patch release; its content stays hidden on all.
    text = html_to_line(f"<p>before</p>{markup}<p>after</p>")
    assert text in ("before", "before after")


def test_an_unclosed_script_hides_the_rest():
    assert html_to_line("<p>seen</p><script>steal() <p>not seen</p>") == "seen"


def test_tags_go_entities_are_decoded_once_and_blocks_end_lines():
    html = "<h1>Title</h1><p>a &amp; b &lt;tag&gt; &amp;lt;</p><ul><li>one</li><li>two<br>three<br/>four</li></ul>"
    assert html_to_text(html) == "Title\na & b <tag> &lt;\none\ntwo\nthree\nfour"
    assert html_to_line(html) == "Title a & b <tag> &lt; one two three four"


def test_inline_tags_do_not_split_words_and_plain_text_passes_through():
    assert html_to_line("un<b>break</b>able   text\n\n here") == "unbreakable text here"
    assert html_to_text("") == "" and html_to_line("no markup at all") == "no markup at all"


def test_a_stray_end_tag_does_not_unhide_or_break():
    assert html_to_line("</script>shown<script>hidden</script></script>also shown") == "shownalso shown"
