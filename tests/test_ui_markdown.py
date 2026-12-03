"""The status UI renders agent notes as Markdown without letting HTML through."""

from __future__ import annotations

import json
import random
import re
import shutil
import subprocess
from pathlib import Path

import pytest

WEB = Path(__file__).resolve().parents[1] / "sadoc/web"
RENDERER = WEB / "markdown.js"

_RUNNER = """
const md = require(process.argv[1]);
let input = "";
process.stdin.on("data", (chunk) => (input += chunk));
process.stdin.on("end", () => {
  process.stdout.write(JSON.stringify(JSON.parse(input).map((s) => md.render(s))));
});
"""


def render(*sources: str) -> list[str]:
    if not shutil.which("node"):
        pytest.skip("Node is needed to run the UI Markdown renderer")
    proc = subprocess.run(
        ["node", "-e", _RUNNER, str(RENDERER)],
        input=json.dumps(list(sources)),
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    return json.loads(proc.stdout)


def render_one(source: str) -> str:
    return render(source)[0]


def test_agent_notes_from_a_major_update_render_as_markdown():
    notes = (
        "Pre-update impact:\n"
        "## Summary\n"
        "\n"
        "- **No library/code changes required.** Both `actions/checkout` and "
        "`actions/setup-node` are used only inside CI.\n"
        "- **Minimal change is a version bump:** `@v6` → `@v7` in the workflow files.\n"
        "\n"
        "## Details\n"
        "\n"
        "### actions/checkout v6 → v7\n"
        "\n"
        "**Sources**\n"
        "- v7.0.0 release notes: https://github.com/actions/checkout/releases/tag/v7.0.0\n"
    )
    html = render_one(notes)
    assert "<p>Pre-update impact:</p>" in html
    assert "<h2>Summary</h2>" in html
    assert "<h2>Details</h2>" in html
    assert "<h3>actions/checkout v6 → v7</h3>" in html
    assert (
        "<li><strong>No library/code changes required.</strong> Both "
        "<code>actions/checkout</code> and <code>actions/setup-node</code> "
        "are used only inside CI.</li>"
    ) in html
    assert "<p><strong>Sources</strong></p>" in html
    assert (
        '<a href="https://github.com/actions/checkout/releases/tag/v7.0.0" '
        'target="_blank" rel="noopener noreferrer">'
        "https://github.com/actions/checkout/releases/tag/v7.0.0</a></li>"
    ) in html
    assert "##" not in html
    assert "**" not in html


def test_raw_html_and_dangerous_links_are_neutralised():
    html, link, image, quoted, autolink = render(
        "<script>alert(1)</script> <img src=x onerror=alert(1)>",
        "[click](javascript:alert(1))",
        "![pixel](https://tracker.example/p.png)",
        '[x](https://example.com/"onmouseover="alert(1))',
        "<javascript:alert(1)>",
    )
    assert "<script" not in html and "<img" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "javascript:" not in link and "<a" not in link and "click" in link
    assert "<img" not in image
    assert '<a href="https://tracker.example/p.png"' in image
    assert 'onmouseover="' not in quoted
    assert "<a" not in autolink and "&lt;javascript:alert(1)&gt;" in autolink


def test_code_is_literal():
    fenced, span = render(
        "```yaml\n- uses: actions/checkout@v6\n  with: <b>**x**</b>\n```",
        "Use `**not bold** <i>` here",
    )
    assert fenced == (
        "<pre><code>- uses: actions/checkout@v6\n  with: &lt;b&gt;**x**&lt;/b&gt;</code></pre>"
    )
    assert "<code>**not bold** &lt;i&gt;</code>" in span
    assert "<strong>" not in span


def test_lists_nest_and_keep_their_numbering():
    html = render_one("3. three\n4. four\n   - nested *one*\n   - nested two\n5. five")
    assert html.startswith('<ol start="3"><li>three</li><li>four')
    assert "<ul><li>nested <em>one</em></li><li>nested two</li></ul>" in html
    assert html.endswith("<li>five</li></ol>")


def test_a_bullet_list_directly_after_a_paragraph_starts_a_list():
    html = render_one("Codebase impact\n- first\n- second")
    assert html == "<p>Codebase impact</p>\n<ul><li>first</li><li>second</li></ul>"


def test_identifiers_with_underscores_are_not_emphasised():
    html = render_one("Set NODE_AUTH_TOKEN and snake_case_name, but _this_ is emphasis")
    assert "NODE_AUTH_TOKEN" in html and "snake_case_name" in html
    assert "<em>this</em>" in html
    assert html.count("<em>") == 1


def test_urls_stop_before_trailing_punctuation():
    html = render_one("See https://example.com/a_b_(c). Or (https://example.com/x).")
    assert '<a href="https://example.com/a_b_(c)"' in html
    assert '<a href="https://example.com/x"' in html
    assert "</a>." in html and "</a>)." in html


def test_links_with_labels_and_inline_code():
    html = render_one("[`gh pr merge`](https://cli.github.com/manual/gh_pr_merge) docs")
    assert (
        '<a href="https://cli.github.com/manual/gh_pr_merge" target="_blank" '
        'rel="noopener noreferrer"><code>gh pr merge</code></a> docs'
    ) in html


def test_tables_blockquotes_and_rules():
    html = render_one(
        "| Package | Change |\n|:--|--:|\n| `a` | 1 → 2 |\n\n> quoted **text**\n\n---\nafter"
    )
    assert '<th style="text-align:left">Package</th>' in html
    assert '<td style="text-align:right">1 → 2</td>' in html
    assert '<td style="text-align:left"><code>a</code></td>' in html
    assert "<blockquote><p>quoted <strong>text</strong></p></blockquote>" in html
    assert "<hr>" in html


def test_single_newlines_inside_a_paragraph_are_kept():
    assert render_one("line one\nline two") == "<p>line one<br>line two</p>"


def test_empty_and_missing_input():
    assert render("", "   \n\n") == ["", ""]


def test_ordered_lists_need_a_one_to_interrupt_a_paragraph():
    assert render_one("Released in\n2. quarter") == "<p>Released in<br>2. quarter</p>"


def test_backslash_escapes_are_literal():
    html = render_one(r"\*not em\* and \`not code\` and \_x\_")
    assert html == "<p>*not em* and `not code` and _x_</p>"


def test_mailto_links_are_allowed():
    html = render_one("[mail](mailto:ops@example.com)")
    assert (
        '<a href="mailto:ops@example.com" target="_blank" rel="noopener noreferrer">mail</a>'
        in html
    )


def test_an_unclosed_fence_runs_to_the_end():
    assert render_one("```\ncode <b>\nmore") == "<pre><code>code &lt;b&gt;\nmore</code></pre>"


def test_a_blank_line_between_items_makes_a_loose_list():
    assert render_one("- a\n\n- b") == "<ul><li><p>a</p></li><li><p>b</p></li></ul>"


def test_heading_edge_cases():
    assert render("## Title ##", "## C#", "#hashtag") == [
        "<h2>Title</h2>",
        "<h2>C#</h2>",
        "<p>#hashtag</p>",
    ]


_ATOMS = [
    *("#", "## ", "- ", "* ", "1. ", "3) ", "  ", "    ", "\n", "\n\n", "\t", "\x00"),
    *("`", "```", "~~~", "**", "*", "_", "__", "~~", "\\", "---", "***", "> "),
    *("[", "]", "(", ")", "![", "<", ">", "|", "|---|", ":--", '"', "'", "&"),
    *("https://a.example/c_d", "mailto:a@b", "javascript:alert(1)", "<script>", " onerror="),
    *("x", "word ", "<a href=x>", "&lt;"),
    # Link destinations next to code spans and autolinks.
    *("](", "[a](https://x/", "<https://y>", "`id`"),
]
_TAGS = {"p", "br", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "li", "strong", "em", "del"}
_TAGS |= {
    "code",
    "pre",
    "blockquote",
    "hr",
    "a",
    "table",
    "thead",
    "tbody",
    "tr",
    "th",
    "td",
    "div",
}
_ATTRS = re.compile(
    r'href="(?:https?://|mailto:)[^"<>]*" target="_blank" rel="noopener noreferrer"'
    r'|class="md-table"|start="\d+"|style="text-align:(?:left|right|center)"'
)


def _assert_own_markup(source: str, html: str) -> None:
    assert "\x00" not in html, source
    for tag in re.findall(r"<[^>]*>", html):
        m = re.fullmatch(r"<(/?)([a-z][a-z0-9]*)(?: (.*))?>", tag)
        assert m and m[2] in _TAGS, (tag, source)
        assert not m[3] or (not m[1] and _ATTRS.fullmatch(m[3])), (tag, source)
    text = re.sub(r"<[^>]*>", "", html)
    assert "<" not in text and ">" not in text, source


def test_random_input_only_ever_produces_the_renderers_own_markup():
    rng = random.Random(20261203)
    sources = ["".join(rng.choice(_ATOMS) for _ in range(rng.randrange(40))) for _ in range(3000)]
    for source, html in zip(sources, render(*sources), strict=True):
        _assert_own_markup(source, html)


def test_code_spans_and_autolinks_never_end_up_inside_an_href():
    sources = (
        "[a](https://x/`id`)",
        "[a](https://x/<https://y>)",
        "<https://x/`id`>",
        "<https://x/<https://y>>",
    )
    for source, html in zip(sources, render(*sources), strict=True):
        _assert_own_markup(source, html)
        for href in re.findall(r'href="([^"]*)"', html):
            assert "<" not in href and "&quot;" not in href, (href, source)
    code_in_link, autolink_in_link, code_in_autolink, _ = render(*sources)
    assert "<code>id</code>" in code_in_link
    assert '<a href="https://y"' in autolink_in_link
    assert "<code>id</code>" in code_in_autolink


def test_the_ui_loads_the_renderer_before_the_app_and_uses_it_for_notes():
    index = (WEB / "index.html").read_text()
    assert index.index("/assets/markdown.js") < index.index("/assets/app.js")
    app = (WEB / "app.js").read_text()
    assert "proseBox(d.agent_notes)" in app
    assert "proseBox(setup.notes)" in app
