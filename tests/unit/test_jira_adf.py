"""Unit tests for sortafit.adapters.jira_adf — ADF <-> markdown conversion.

Fixtures mirror the shape of real Jira Cloud ADF: list items and table
cells wrap their text in paragraphs, task items carry inline content
directly, and marks live on text nodes.
"""
import json

import pytest

from sortafit.adapters.jira_adf import adf_to_markdown, markdown_to_adf


# -- ADF builders -------------------------------------------------------------

def t(text, *marks):
    node = {"type": "text", "text": text}
    if marks:
        node["marks"] = list(marks)
    return node


def p(*content):
    return {"type": "paragraph", "content": list(content)}


def li(*content):
    return {"type": "listItem", "content": list(content)}


def bullets(*items):
    return {"type": "bulletList", "content": list(items)}


def ordered(*items, order=None):
    node = {"type": "orderedList", "content": list(items)}
    if order is not None:
        node["attrs"] = {"order": order}
    return node


def doc(*content):
    return {"type": "doc", "version": 1, "content": list(content)}


STRONG = {"type": "strong"}
EM = {"type": "em"}
CODE = {"type": "code"}
STRIKE = {"type": "strike"}


def link(href):
    return {"type": "link", "attrs": {"href": href}}


def walk(node):
    """Yield every node in an ADF tree."""
    yield node
    for child in node.get("content", []) or []:
        yield from walk(child)


def all_text(adf):
    return "".join(n.get("text", "") for n in walk(adf) if n.get("type") == "text")


def assert_no_empty_text_nodes(adf):
    for n in walk(adf):
        if n.get("type") == "text":
            assert n.get("text"), f"empty text node: {n}"


def assert_code_mark_exclusive(adf):
    """ADF forbids combining the code mark with anything but link."""
    for n in walk(adf):
        marks = {m["type"] for m in n.get("marks", [])}
        if "code" in marks:
            assert marks <= {"code", "link"}, f"code combined with {marks}"


# -- ADF -> markdown ----------------------------------------------------------

class TestAdfToMarkdown:
    def test_plain_text(self):
        assert adf_to_markdown(doc(p(t("Hello world")))) == "Hello world"

    def test_heading(self):
        node = doc({"type": "heading", "attrs": {"level": 2}, "content": [t("Title")]})
        assert adf_to_markdown(node) == "## Title"

    @pytest.mark.parametrize("level", [1, 2, 3, 4, 5, 6])
    def test_all_heading_levels(self, level):
        node = doc({"type": "heading", "attrs": {"level": level}, "content": [t("H")]})
        assert adf_to_markdown(node) == "#" * level + " H"

    def test_bullet_list(self):
        node = doc(bullets(li(p(t("item one"))), li(p(t("item two")))))
        assert adf_to_markdown(node) == "- item one\n- item two"

    def test_blocks_are_separated_by_blank_lines(self):
        node = doc(
            {"type": "heading", "attrs": {"level": 2}, "content": [t("Summary")]},
            p(t("First paragraph.")),
            p(t("Second paragraph.")),
            bullets(li(p(t("a")))),
        )
        assert adf_to_markdown(node) == (
            "## Summary\n\nFirst paragraph.\n\nSecond paragraph.\n\n- a"
        )

    def test_nested_list_is_indented(self):
        node = doc(bullets(li(p(t("parent")), bullets(li(p(t("child")))))))
        assert adf_to_markdown(node) == "- parent\n  - child"

    def test_ordered_list(self):
        node = doc(ordered(li(p(t("one"))), li(p(t("two")))))
        assert adf_to_markdown(node) == "1. one\n2. two"

    def test_ordered_list_respects_start(self):
        node = doc(ordered(li(p(t("three"))), li(p(t("four"))), order=3))
        assert adf_to_markdown(node) == "3. three\n4. four"

    def test_ordered_list_nested_in_bullet(self):
        node = doc(bullets(li(p(t("steps")), ordered(li(p(t("one"))), li(p(t("two")))))))
        assert adf_to_markdown(node) == "- steps\n  1. one\n  2. two"

    def test_list_item_with_two_paragraphs(self):
        node = doc(bullets(li(p(t("first")), p(t("second"))), li(p(t("next")))))
        assert adf_to_markdown(node) == "- first\n\n  second\n- next"

    def test_code_block_in_list_item(self):
        node = doc(bullets(li(
            p(t("run")),
            {"type": "codeBlock", "attrs": {"language": "sh"}, "content": [t("make test")]},
        )))
        assert adf_to_markdown(node) == "- run\n\n  ```sh\n  make test\n  ```"

    def test_table(self):
        node = doc({"type": "table", "content": [
            {"type": "tableRow", "content": [
                {"type": "tableHeader", "content": [p(t("Field"))]},
                {"type": "tableHeader", "content": [p(t("Type"))]},
            ]},
            {"type": "tableRow", "content": [
                {"type": "tableCell", "content": [p(t("id"))]},
                {"type": "tableCell", "content": [p(t("int"))]},
            ]},
        ]})
        assert adf_to_markdown(node) == "| Field | Type |\n| --- | --- |\n| id | int |"

    def test_table_cell_escapes_pipes_and_keeps_marks(self):
        node = doc({"type": "table", "content": [
            {"type": "tableRow", "content": [
                {"type": "tableHeader", "content": [p(t("A"))]},
            ]},
            {"type": "tableRow", "content": [
                {"type": "tableCell", "content": [p(t("a|b", CODE)), p(t("second"))]},
            ]},
        ]})
        assert adf_to_markdown(node) == "| A |\n| --- |\n| `a\\|b`<br>second |"

    def test_task_list(self):
        node = doc({"type": "taskList", "attrs": {"localId": "a"}, "content": [
            {"type": "taskItem", "attrs": {"localId": "b", "state": "TODO"}, "content": [t("Add tests")]},
            {"type": "taskItem", "attrs": {"localId": "c", "state": "DONE"}, "content": [t("Write docs")]},
        ]})
        assert adf_to_markdown(node) == "- [ ] Add tests\n- [x] Write docs"

    def test_nested_task_list(self):
        node = doc({"type": "taskList", "attrs": {"localId": "a"}, "content": [
            {"type": "taskItem", "attrs": {"localId": "b", "state": "TODO"}, "content": [t("parent")]},
            {"type": "taskList", "attrs": {"localId": "d"}, "content": [
                {"type": "taskItem", "attrs": {"localId": "e", "state": "DONE"}, "content": [t("child")]},
            ]},
        ]})
        assert adf_to_markdown(node) == "- [ ] parent\n  - [x] child"

    def test_mention_inline_card_and_link(self):
        node = doc(p(
            {"type": "mention", "attrs": {"id": "x", "text": "@Dana"}}, t(" see "),
            {"type": "inlineCard", "attrs": {"url": "https://github.com/o/r/pull/12"}}, t(" and "),
            t("the spec", link("https://example.com/spec")),
        ))
        assert adf_to_markdown(node) == (
            "@Dana see https://github.com/o/r/pull/12 and [the spec](https://example.com/spec)"
        )

    def test_mention_without_text_falls_back_to_id(self):
        node = doc(p({"type": "mention", "attrs": {"id": "abc123"}}))
        assert adf_to_markdown(node) == "@abc123"

    def test_link_whose_text_is_the_url_renders_bare(self):
        url = "https://github.com/o/r/pull/7"
        node = doc(p(t("PR opened: "), t(url, link(url))))
        assert adf_to_markdown(node) == f"PR opened: {url}"

    def test_block_card(self):
        node = doc(p(t("See:")), {"type": "blockCard", "attrs": {"url": "https://example.com/doc"}})
        assert adf_to_markdown(node) == "See:\n\nhttps://example.com/doc"

    def test_code_block_with_language(self):
        node = doc(p(t("Run:")), {"type": "codeBlock", "attrs": {"language": "bash"},
                                   "content": [t("npm ci\nnpm test")]})
        assert adf_to_markdown(node) == "Run:\n\n```bash\nnpm ci\nnpm test\n```"

    def test_code_block_without_language(self):
        node = doc({"type": "codeBlock", "content": [t("x = 1")]})
        assert adf_to_markdown(node) == "```\nx = 1\n```"

    def test_marks(self):
        node = doc(p(
            t("bold", STRONG), t(" "), t("italic", EM), t(" "), t("code", CODE),
            t(" "), t("gone", STRIKE),
        ))
        assert adf_to_markdown(node) == "**bold** *italic* `code` ~~gone~~"

    def test_adjacent_nodes_with_same_marks_are_merged(self):
        node = doc(p(t("foo ", STRONG), t("bar", STRONG)))
        assert adf_to_markdown(node) == "**foo bar**"

    def test_whitespace_moves_outside_emphasis(self):
        node = doc(p(t("foo ", STRONG), t("bar")))
        assert adf_to_markdown(node) == "**foo** bar"

    def test_link_with_code_mark(self):
        node = doc(p(t("cfg.py", CODE, link("https://example.com/cfg"))))
        assert adf_to_markdown(node) == "[`cfg.py`](https://example.com/cfg)"

    def test_emoji_status_and_date_nodes(self):
        node = doc(p(
            {"type": "emoji", "attrs": {"shortName": ":tada:", "text": "\U0001F389"}}, t(" "),
            {"type": "status", "attrs": {"text": "IN PROGRESS", "color": "blue"}}, t(" due "),
            {"type": "date", "attrs": {"timestamp": "1767225600000"}},
        ))
        assert adf_to_markdown(node) == "\U0001F389 [IN PROGRESS] due 2026-01-01"

    def test_emoji_without_text_uses_short_name(self):
        node = doc(p({"type": "emoji", "attrs": {"shortName": ":thumbsup:"}}))
        assert adf_to_markdown(node) == ":thumbsup:"

    def test_panel_paragraphs_are_kept_separate(self):
        node = doc({"type": "panel", "attrs": {"panelType": "info"},
                    "content": [p(t("First.")), p(t("Second."))]})
        assert adf_to_markdown(node) == "> First.\n>\n> Second."

    def test_blockquote(self):
        node = doc({"type": "blockquote", "content": [p(t("quoted"))]})
        assert adf_to_markdown(node) == "> quoted"

    def test_rule(self):
        node = doc(p(t("above")), {"type": "rule"}, p(t("below")))
        assert adf_to_markdown(node) == "above\n\n---\n\nbelow"

    def test_expand_keeps_title_and_body(self):
        node = doc({"type": "expand", "attrs": {"title": "Details"}, "content": [p(t("hidden body"))]})
        assert adf_to_markdown(node) == "**Details**\n\nhidden body"

    def test_media_file_is_not_dropped(self):
        node = doc({"type": "mediaSingle", "attrs": {"layout": "center"}, "content": [
            {"type": "media", "attrs": {"id": "abc-123", "type": "file", "collection": "jira-1"}},
        ]})
        assert adf_to_markdown(node) == "![attachment](attachment:abc-123?collection=jira-1)"

    def test_media_alt_text_is_used(self):
        node = doc({"type": "mediaSingle", "content": [
            {"type": "media", "attrs": {"id": "abc", "type": "file", "collection": "", "alt": "screenshot.png"}},
        ]})
        assert adf_to_markdown(node) == "![screenshot.png](attachment:abc)"

    def test_external_media_keeps_url(self):
        node = doc({"type": "mediaSingle", "content": [
            {"type": "media", "attrs": {"type": "external", "url": "https://example.com/a.png"}},
        ]})
        assert adf_to_markdown(node) == "![image](https://example.com/a.png)"

    def test_media_group(self):
        node = doc({"type": "mediaGroup", "content": [
            {"type": "media", "attrs": {"id": "a", "type": "file", "collection": "c"}},
            {"type": "media", "attrs": {"id": "b", "type": "file", "collection": "c"}},
        ]})
        assert adf_to_markdown(node) == (
            "![attachment](attachment:a?collection=c)\n![attachment](attachment:b?collection=c)"
        )

    def test_unknown_node_keeps_its_text(self):
        node = doc({"type": "someFutureBlock", "content": [p(t("still here"))]})
        assert adf_to_markdown(node) == "still here"

    def test_hard_break(self):
        node = {"type": "paragraph", "content": [t("line1"), {"type": "hardBreak"}, t("line2")]}
        assert adf_to_markdown(node) == "line1\nline2"

    def test_empty_paragraph_between_blocks_is_dropped(self):
        node = doc(p(t("a")), {"type": "paragraph", "content": []}, p(t("b")))
        assert adf_to_markdown(node) == "a\n\nb"

    def test_none_input(self):
        assert adf_to_markdown(None) == ""

    def test_empty_doc(self):
        assert adf_to_markdown({"type": "doc", "content": []}) == ""


# -- markdown -> ADF ----------------------------------------------------------

class TestMarkdownToAdf:
    def test_plain_paragraph(self):
        result = markdown_to_adf("Hello world")
        assert result["type"] == "doc"
        assert result["version"] == 1
        assert result["content"][0]["type"] == "paragraph"
        assert result["content"][0]["content"][0]["text"] == "Hello world"

    def test_heading(self):
        result = markdown_to_adf("## My Title")
        assert result["content"][0]["type"] == "heading"
        assert result["content"][0]["attrs"]["level"] == 2

    @pytest.mark.parametrize("level", [1, 2, 3, 4, 5, 6])
    def test_all_heading_levels(self, level):
        result = markdown_to_adf("#" * level + " Title")
        node = result["content"][0]
        assert node["type"] == "heading"
        assert node["attrs"]["level"] == level
        assert node["content"] == [{"type": "text", "text": "Title"}]

    def test_hashtag_is_not_a_heading(self):
        result = markdown_to_adf("#hashtag")
        assert result["content"][0]["type"] == "paragraph"

    def test_empty_heading_has_no_empty_text_node(self):
        result = markdown_to_adf("## \nbody")
        assert result["content"][0]["type"] == "heading"
        assert result["content"][0]["content"] == []
        assert_no_empty_text_nodes(result)

    def test_bullet_list(self):
        result = markdown_to_adf("- item one\n- item two")
        assert result["content"][0]["type"] == "bulletList"
        items = result["content"][0]["content"]
        assert len(items) == 2
        assert items[0]["content"][0] == p(t("item one"))

    @pytest.mark.parametrize("marker", ["*", "+"])
    def test_star_and_plus_bullets(self, marker):
        result = markdown_to_adf(f"{marker} star item\n{marker} second")
        assert result["content"][0]["type"] == "bulletList"
        assert len(result["content"][0]["content"]) == 2

    def test_ordered_list(self):
        result = markdown_to_adf("1. step one\n2. step two")
        node = result["content"][0]
        assert node["type"] == "orderedList"
        assert [i["content"][0]["content"][0]["text"] for i in node["content"]] == [
            "step one", "step two",
        ]

    def test_ordered_list_start_number(self):
        result = markdown_to_adf("3. three\n4. four")
        assert result["content"][0]["attrs"] == {"order": 3}

    def test_nested_bullets(self):
        result = markdown_to_adf("- top\n  - nested\n  - nested two\n- second top")
        top = result["content"][0]
        assert top["type"] == "bulletList"
        assert len(top["content"]) == 2
        first = top["content"][0]
        assert first["content"][0] == p(t("top"))
        nested = first["content"][1]
        assert nested["type"] == "bulletList"
        assert [i["content"][0]["content"][0]["text"] for i in nested["content"]] == [
            "nested", "nested two",
        ]

    def test_paragraph_followed_by_list(self):
        result = markdown_to_adf("Steps:\n1. a\n2. b")
        assert [n["type"] for n in result["content"]] == ["paragraph", "orderedList"]

    def test_code_fence_is_not_parsed(self):
        md = "```python\nx = 1\n\n- not a list\n## not a heading\n**not bold**\n```"
        result = markdown_to_adf(md)
        assert len(result["content"]) == 1
        block = result["content"][0]
        assert block["type"] == "codeBlock"
        assert block["attrs"] == {"language": "python"}
        assert block["content"] == [t("x = 1\n\n- not a list\n## not a heading\n**not bold**")]

    def test_code_fence_without_language(self):
        result = markdown_to_adf("```\nplain\n```")
        block = result["content"][0]
        assert block["type"] == "codeBlock"
        assert "language" not in block.get("attrs", {})

    def test_unclosed_code_fence_runs_to_end(self):
        result = markdown_to_adf("```\nline1\nline2")
        assert result["content"][0]["content"] == [t("line1\nline2")]

    def test_inline_marks(self):
        result = markdown_to_adf("**bold** and *em* and `code` and ~~gone~~ and [link](https://x.test)")
        assert result["content"][0]["content"] == [
            t("bold", STRONG), t(" and "), t("em", EM), t(" and "), t("code", CODE),
            t(" and "), t("gone", STRIKE), t(" and "), t("link", link("https://x.test")),
        ]

    def test_bare_url_becomes_link_without_trailing_punctuation(self):
        result = markdown_to_adf("See https://github.com/o/r/pull/4.")
        assert result["content"][0]["content"] == [
            t("See "),
            t("https://github.com/o/r/pull/4", link("https://github.com/o/r/pull/4")),
            t("."),
        ]

    def test_snake_case_is_not_italic(self):
        result = markdown_to_adf("call my_func_name and 2 * 3 * 4")
        assert result["content"][0]["content"] == [t("call my_func_name and 2 * 3 * 4")]

    def test_code_mark_is_not_combined_with_strong(self):
        result = markdown_to_adf("**use `foo()` here**")
        assert_code_mark_exclusive(result)
        assert all_text(result) == "use foo() here"

    def test_code_span_contents_are_literal(self):
        result = markdown_to_adf("`**x** [a](b)`")
        assert result["content"][0]["content"] == [t("**x** [a](b)", CODE)]

    def test_multi_line_paragraph_uses_hard_breaks(self):
        result = markdown_to_adf("line one\nline two")
        assert result["content"] == [p(t("line one"), {"type": "hardBreak"}, t("line two"))]

    def test_rule(self):
        result = markdown_to_adf("above\n\n---\n\nbelow")
        assert [n["type"] for n in result["content"]] == ["paragraph", "rule", "paragraph"]

    def test_user_message_line_is_not_a_rule(self):
        result = markdown_to_adf("--- please also update docs")
        assert result["content"] == [p(t("--- please also update docs"))]

    def test_blockquote(self):
        result = markdown_to_adf("> quoted\n> more")
        assert result["content"][0]["type"] == "blockquote"
        assert result["content"][0]["content"][0]["type"] == "paragraph"

    def test_table(self):
        result = markdown_to_adf("| a | b |\n| --- | --- |\n| `x` | y |")
        table = result["content"][0]
        assert table["type"] == "table"
        header, row = table["content"]
        assert [c["type"] for c in header["content"]] == ["tableHeader", "tableHeader"]
        assert [c["type"] for c in row["content"]] == ["tableCell", "tableCell"]
        assert row["content"][0]["content"] == [p(t("x", CODE))]

    def test_checklist_keeps_checkbox_state(self):
        result = markdown_to_adf("- [ ] unchecked\n- [x] checked")
        items = result["content"][0]["content"]
        assert items[0]["content"][0]["content"][0]["text"] == "[ ] unchecked"
        assert items[1]["content"][0]["content"][0]["text"] == "[x] checked"

    def test_attachment_image_is_rebuilt_as_media(self):
        result = markdown_to_adf("![attachment](attachment:abc-123?collection=jira-1)")
        assert result["content"] == [{
            "type": "mediaSingle", "attrs": {"layout": "center"},
            "content": [{"type": "media", "attrs": {
                "id": "abc-123", "type": "file", "collection": "jira-1",
            }}],
        }]

    def test_external_image_becomes_link(self):
        result = markdown_to_adf("![diagram](https://example.com/a.png)")
        assert result["content"] == [p(t("diagram", link("https://example.com/a.png")))]

    @pytest.mark.parametrize("md", [
        "", "## ", "- ", "1. ", "**", "``", "[]()", "> ", "| |\n| --- |\n| |",
        "**bold**", "a  \nb", "- [ ] ", "```\n```", "\n\n\n",
    ])
    def test_never_emits_empty_text_nodes(self, md):
        result = markdown_to_adf(md)
        assert_no_empty_text_nodes(result)
        assert result["content"], "doc must not be empty"

    def test_empty_produces_space(self):
        result = markdown_to_adf("")
        assert result["content"][0]["content"][0]["text"] == " "

    def test_list_items_always_start_with_paragraph(self):
        result = markdown_to_adf("- ## heading in item\n-\n- ```\n  code\n  ```")
        for item in result["content"][0]["content"]:
            assert item["content"][0]["type"] in ("paragraph", "codeBlock")
            assert item["content"][0]["type"] != "heading"


# -- round trips --------------------------------------------------------------

REALISTIC_DESCRIPTION = """## Summary

Users cannot reset their password when the email contains a **plus sign**. See [the Sentry event](https://sentry.example/e/1) and https://github.com/o/r/issues/4.

## Acceptance Criteria

- [ ] Reset works for `user+tag@example.com`
- [x] Existing tests still pass
- Validation handles:
  - plus signs
  - unicode *domains*

## Steps

1. Open the reset page
2. Enter the email
3. Submit

## Relevant Files

| File | Change |
| --- | --- |
| `auth/reset.py` | Fix the regex |
| `tests/test_reset.py` | Add cases |

```python
def normalize(email):

    return email.strip().lower()
```

> Note: keep the old endpoint working.

---

--- Please also update the docs.
Second line of the same paragraph."""


class TestRoundTrip:
    def test_markdown_round_trip_is_exact(self):
        adf = markdown_to_adf(REALISTIC_DESCRIPTION)
        assert_no_empty_text_nodes(adf)
        assert_code_mark_exclusive(adf)
        assert adf_to_markdown(adf) == REALISTIC_DESCRIPTION

    def test_markdown_round_trip_is_idempotent_for_unnormalized_input(self):
        md = "## Title\n- a\n* b\nPara line\n```\ncode\n```\n### Sub"
        once = adf_to_markdown(markdown_to_adf(md))
        twice = adf_to_markdown(markdown_to_adf(once))
        assert once == twice
        for fragment in ("## Title", "- a", "- b", "Para line", "code", "### Sub"):
            assert fragment in once

    def test_rich_adf_survives_read_and_write_back(self):
        """The architect runner reads the description as markdown, appends
        its plan and writes the result back. User content must survive."""
        human = doc(
            p(t("Repro: see "), t("Sentry event", link("https://sentry.example/e/1")), t(" and "),
              {"type": "inlineCard", "attrs": {"url": "https://github.com/o/r/issues/4"}},
              t(" cc "), {"type": "mention", "attrs": {"id": "u1", "text": "@Dana"}}),
            {"type": "mediaSingle", "content": [
                {"type": "media", "attrs": {"id": "abc", "type": "file", "collection": "c"}}]},
            {"type": "codeBlock", "attrs": {"language": "python"}, "content": [t("def f():\n    return 1")]},
            {"type": "table", "content": [
                {"type": "tableRow", "content": [
                    {"type": "tableHeader", "content": [p(t("k"))]},
                    {"type": "tableHeader", "content": [p(t("v"))]}]},
                {"type": "tableRow", "content": [
                    {"type": "tableCell", "content": [p(t("a"))]},
                    {"type": "tableCell", "content": [p(t("1"))]}]},
            ]},
            bullets(li(p(t("parent")), bullets(li(p(t("child")))))),
        )
        md = adf_to_markdown(human)
        updated = f"{md}\n\n---\n## Architecture Plan (Sorta)\n## Relevant Files\n- a.py"
        written = markdown_to_adf(updated)
        assert_no_empty_text_nodes(written)
        assert_code_mark_exclusive(written)
        serialized = json.dumps(written)

        links = {m["attrs"]["href"] for n in walk(written) for m in n.get("marks", [])
                 if m["type"] == "link"}
        assert "https://sentry.example/e/1" in links
        assert "https://github.com/o/r/issues/4" in links
        assert "@Dana" in all_text(written)
        media = [n for n in walk(written) if n.get("type") == "media"]
        assert media and media[0]["attrs"]["id"] == "abc"
        code = [n for n in walk(written) if n.get("type") == "codeBlock"]
        assert code[0]["attrs"]["language"] == "python"
        assert code[0]["content"][0]["text"] == "def f():\n    return 1"
        assert any(n.get("type") == "table" for n in walk(written))
        nested = written["content"][4]["content"][0]["content"][1]
        assert nested["type"] == "bulletList"
        assert "Architecture Plan" in serialized
        # The human's part reads back exactly, and further cycles are stable.
        reread = adf_to_markdown(written)
        assert reread.startswith(md)
        assert adf_to_markdown(markdown_to_adf(reread)) == reread
