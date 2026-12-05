"""Tests for the HTML -> Markdown converter."""

import pytest

from pyhellofresh import html_to_markdown


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        # Whitespace inside <strong> is moved outside so the bold still renders.
        (
            "<p>Add <strong>¼ tsp salt</strong> and the<strong> water for the rice</strong> (see pantry).</p>",
            "Add **¼ tsp salt** and the **water for the rice** (see pantry).",
        ),
        ("<p>One.</p>\n<p>Two. </p>", "One.\n\nTwo."),
        ("<p>a<br>b</p>", "a  \nb"),
        ("<ul><li>one</li><li><b>two</b></li></ul><p>after</p>", "- one\n- **two**\n\nafter"),
        ("<ol><li>a</li><li>b</li></ol>", "1. a\n2. b"),
        ("<p><strong></strong>empty</p>", "empty"),
        ("", ""),
        (None, ""),
    ],
)
def test_conversion(html: str | None, expected: str) -> None:
    assert html_to_markdown(html) == expected


def test_text_is_escaped() -> None:
    md = html_to_markdown("<p>5 * 2 [x](http://evil) _y_ <b>`code`</b></p>")
    assert md == r"5 \* 2 \[x\](http://evil) \_y\_ **\`code\`**"


def test_line_start_constructs_escaped() -> None:
    assert html_to_markdown("<p># not a heading</p><p>1. not a list</p><p>- nor this</p>") == (
        "\\# not a heading\n\n1\\. not a list\n\n\\- nor this"
    )


def test_unsafe_links_reduced_to_text() -> None:
    md = html_to_markdown(
        '<p><a href="javascript:alert(1)">bad</a> <a href="https://hellofresh.co.uk/a b">ok</a></p>'
    )
    assert md == "bad [ok](https://hellofresh.co.uk/a%20b)"


def test_script_style_and_raw_html_dropped() -> None:
    md = html_to_markdown("<p>hi<script>alert(1)</script><style>p{}</style><img src=x onerror=y></p>")
    assert md == "hi"
    assert "<" not in html_to_markdown("<p>&lt;script&gt;</p>").replace("\\<", "")


def test_bad_nesting_tolerated() -> None:
    assert html_to_markdown("<p><strong>unclosed <em>nest</p><p>next</p>") == (
        "**unclosed *nest***\n\nnext"
    )


IMPORTANT_STEP = (
    "<p>Roast the <strong>salmon</strong>, 10-15 mins. "
    '<span style="color: rgb(224, 62, 45)"><strong>IMPORTANT:</strong></span>'
    "<em> It&#39;s cooked when opaque</em>.</p>"
)
TIP_STEP = (
    "<p>Stir until melted, 1-2 mins. "
    '<span style="color: rgb(45, 194, 107)"><strong>TIP:</strong></span> '
    "<em>If your honey has hardened, warm the sachet</em>.</p>"
)


def test_important_becomes_gfm_alert() -> None:
    assert html_to_markdown(IMPORTANT_STEP) == (
        "Roast the **salmon**, 10-15 mins.\n\n"
        "> [!IMPORTANT]\n"
        "> *It's cooked when opaque*."
    )


def test_tip_becomes_gfm_alert() -> None:
    assert html_to_markdown(TIP_STEP) == (
        "Stir until melted, 1-2 mins.\n\n"
        "> [!TIP]\n"
        "> *If your honey has hardened, warm the sachet*."
    )


def test_alerts_disabled_gives_plain_commonmark() -> None:
    # Colour spans are dropped, entities decoded, emphasis kept.
    assert html_to_markdown(IMPORTANT_STEP, alerts=False) == (
        "Roast the **salmon**, 10-15 mins. **IMPORTANT:** *It's cooked when opaque*."
    )


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        # Label at paragraph start, colon outside the bold, multi-line body.
        ("<p><strong>NOTE</strong>: one<br>two</p>", "> [!NOTE]\n> one  \n> two"),
        # Two callouts in one paragraph.
        (
            "<p>Do it. <b>WARNING:</b> hot. <b>TIP:</b> use a lid.</p>",
            "Do it.\n\n> [!WARNING]\n> hot.\n\n> [!TIP]\n> use a lid.",
        ),
        # Bare label with nothing after it stays bold.
        ("<p>Only <strong>NOTE:</strong></p>", "Only **NOTE:**"),
        # Not upper-case: ordinary bold.
        ("<p><b>Tip:</b> lower</p>", "**Tip:** lower"),
        # Inside a list or nested in other emphasis: no alert.
        ("<ul><li><strong>TIP:</strong> x</li></ul>", "- **TIP:** x"),
        ("<p><em><strong>IMPORTANT:</strong> x</em></p>", "***IMPORTANT:** x*"),
    ],
)
def test_alert_edge_cases(html: str, expected: str) -> None:
    assert html_to_markdown(html) == expected


def test_alert_sentinel_cannot_be_forged() -> None:
    assert html_to_markdown("<p>a \x00TIP\x00 b</p>") == "a TIP b"


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        ("<p>## Heat the oven</p>", "\\## Heat the oven"),
        ("<p>###### six</p>", "\\###### six"),
        ("<p>---</p>", "\\---"),
        ("<p>- - -</p>", "\\- - -"),
        ("<p>***</p>", "\\*\\*\\*"),
        ("<p>Title<br>===</p>", "Title  \n\\==="),
        ("<p>Title<br>--</p>", "Title  \n\\--"),
        # Not line-start syntax: left alone.
        ("<p>#hashtag</p>", "#hashtag"),
        ("<p>10-15 mins</p>", "10-15 mins"),
    ],
)
def test_repeated_line_start_markers_escaped(html: str, expected: str) -> None:
    assert html_to_markdown(html) == expected


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        ("<ul><li><p>one</p></li><li><p>two</p></li></ul>", "- one\n- two"),
        ("<ol><li><p>a</p><p>more</p></li><li>b</li></ol>", "1. a\n  more\n2. b"),
        ("<ul><li>parent<ul><li>child</li></ul></li><li>next</li></ul>", "- parent\n  - child\n- next"),
        ("<ul><li>unclosed<li>second</ul>", "- unclosed\n- second"),
    ],
)
def test_list_items_keep_their_marker(html: str, expected: str) -> None:
    assert html_to_markdown(html) == expected


def test_malformed_link_reduced_to_text() -> None:
    assert html_to_markdown('<p><a href="https://[">x</a> ok</p>') == "x ok"


def test_link_destination_cannot_inject_html() -> None:
    html = (
        '<p><a href="https://example.test/&#10;&#10;&lt;img&#9;src=x&#9;'
        'onerror=&quot;alert`1`&quot;&gt;">x</a></p>'
    )
    md = html_to_markdown(html)
    assert md == "[x](https://example.test/%0A%0A%3Cimg%09src=x%09onerror=%22alert%601%60%22%3E)"
    assert "<" not in md and "\n" not in md


def test_link_destination_encoding_keeps_normal_urls() -> None:
    url = "https://www.hellofresh.co.uk/recipes/x-123?utm=a&b=%20c#step-2"
    assert html_to_markdown(f'<p><a href="{url}">r</a></p>') == f"[r]({url})"
    assert html_to_markdown('<p><a href="https://e.test/a(b)\\c">r</a></p>') == (
        "[r](https://e.test/a%28b%29%5Cc)"
    )


def test_self_closing_skip_tags_keep_the_rest() -> None:
    html = "<p>Before</p><style/><p>After <strong>garlic</strong></p><script/><template/>"
    assert html_to_markdown(html) == "Before\n\nAfter **garlic**"


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        ("<p><em><strong>x</strong></em></p>", "***x***"),
        ("<p><strong><em>x</em></strong></p>", "***x***"),
        ("<p><em><em>x</em></em></p>", "*x*"),
        ("<p><strong><b>x</b></strong></p>", "**x**"),
        ("<p><em><strong><em>x</em></strong></em></p>", "***x***"),
    ],
)
def test_nested_emphasis(html: str, expected: str) -> None:
    assert html_to_markdown(html) == expected
