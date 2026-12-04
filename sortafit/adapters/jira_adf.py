"""Jira Atlassian Document Format (ADF) converter.

Converts between ADF (Jira's rich text format) and Markdown.

The architect runner reads a card description as markdown, appends its plan
and writes the whole thing back, so both directions must be faithful:
anything a human put in the description (links, mentions, code blocks,
tables, nested lists, attachments) has to survive ``adf_to_markdown`` ->
``markdown_to_adf``.

``adf_to_markdown`` renders every node type it knows and falls back to the
text / URL carried by unknown nodes instead of dropping them.

``markdown_to_adf`` understands the markdown subset Claude and humans write
in card descriptions: ATX headings, paragraphs (single newlines become hard
breaks), ``-``/``*``/``+`` and ``1.`` lists with nesting, fenced code blocks
(contents are never parsed), blockquotes, GFM tables, horizontal rules, and
inline ``**bold**``, ``*em*``, ``~~strike~~``, `` `code` ``, ``[text](url)``
and bare URLs. It never emits empty text nodes (Jira rejects them) and keeps
marks within ADF's rules (``code`` combines only with ``link``).
"""
from __future__ import annotations

import re
from datetime import datetime, timezone

# ---------------------------------------------------------------------------
# ADF -> markdown
# ---------------------------------------------------------------------------

_LIST_TYPES = ("bulletList", "orderedList", "taskList", "decisionList")

# Node types that are rendered as blocks (joined by blank lines) rather than
# concatenated inline. Used to decide how to render unknown container nodes.
_BLOCK_TYPES = {
    "doc", "paragraph", "heading", "bulletList", "orderedList", "listItem",
    "taskList", "taskItem", "decisionList", "decisionItem", "codeBlock",
    "blockquote", "panel", "rule", "table", "tableRow", "tableHeader",
    "tableCell", "mediaSingle", "mediaGroup", "expand", "nestedExpand",
    "blockCard", "embedCard", "layoutSection", "layoutColumn", "extension",
    "bodiedExtension",
}

# Scheme used to carry a Jira attachment (media node) through markdown so the
# node can be rebuilt when the description is written back.
_ATTACHMENT_SCHEME = "attachment:"


def adf_to_markdown(node: dict | list | None) -> str:
    """Convert a Jira ADF node (or list of nodes) to markdown text."""
    if not node:
        return ""
    if isinstance(node, list):
        return _render_blocks(node)
    node_type = node.get("type", "")
    if node_type in _BLOCK_TYPES or _has_block_children(node):
        return _render_block(node).strip("\n")
    return _render_inline([node])


def _has_block_children(node: dict) -> bool:
    return any(
        isinstance(c, dict) and c.get("type") in _BLOCK_TYPES
        for c in node.get("content") or []
    )


def _render_blocks(nodes: list, sep: str = "\n\n") -> str:
    parts = []
    for child in nodes or []:
        if not isinstance(child, dict):
            continue
        rendered = _render_block(child)
        if rendered.strip():
            parts.append(rendered)
    return sep.join(parts)


def _render_block(node: dict) -> str:
    node_type = node.get("type", "")
    attrs = node.get("attrs") or {}
    content = node.get("content") or []

    if node_type == "doc":
        return _render_blocks(content)
    if node_type == "paragraph":
        return _render_inline(content)
    if node_type == "heading":
        level = attrs.get("level", 2)
        try:
            level = min(max(int(level), 1), 6)
        except (TypeError, ValueError):
            level = 2
        return f"{'#' * level} {_render_inline(content)}".rstrip()
    if node_type == "bulletList":
        return _render_list(content, ordered=False)
    if node_type == "orderedList":
        start = attrs.get("order", 1)
        try:
            start = int(start)
        except (TypeError, ValueError):
            start = 1
        return _render_list(content, ordered=True, start=start)
    if node_type in ("taskList", "decisionList"):
        return _render_task_list(content)
    if node_type == "listItem":
        return _render_list_item(content)
    if node_type in ("taskItem", "decisionItem"):
        return _render_task_item(node)
    if node_type == "codeBlock":
        language = attrs.get("language") or ""
        code = "".join(c.get("text", "") for c in content if isinstance(c, dict))
        fence = "````" if "```" in code else "```"
        return f"{fence}{language}\n{code}\n{fence}"
    if node_type in ("blockquote", "panel"):
        return _prefix_lines(_render_blocks(content), "> ", ">")
    if node_type == "rule":
        return "---"
    if node_type == "table":
        return _render_table(content)
    if node_type in ("mediaSingle", "mediaGroup"):
        rendered = []
        for child in content:
            if not isinstance(child, dict):
                continue
            if child.get("type") in ("media", "mediaInline"):
                rendered.append(_render_media(child.get("attrs") or {}))
            else:  # e.g. caption
                rendered.append(_render_inline(child.get("content") or []))
        return "\n".join(r for r in rendered if r)
    if node_type in ("expand", "nestedExpand"):
        title = attrs.get("title") or ""
        body = _render_blocks(content)
        return f"**{title}**\n\n{body}" if title else body
    if node_type in ("blockCard", "embedCard"):
        return _card_url(attrs)
    if node_type in ("tableRow", "tableHeader", "tableCell", "layoutSection",
                     "layoutColumn", "bodiedExtension", "extension"):
        return _render_blocks(content)

    # Unknown node: keep whatever it carries.
    if content:
        if _has_block_children(node):
            return _render_blocks(content)
        return _render_inline(content)
    return _render_inline_node(node)


def _render_list(items: list, ordered: bool, start: int = 1) -> str:
    lines = []
    number = start
    for item in items:
        if not isinstance(item, dict):
            continue
        if item.get("type") in _LIST_TYPES and lines:
            # Malformed but seen in the wild: a list directly inside a list.
            lines[-1] += "\n" + _indent(_render_block(item), "  ")
            continue
        marker = f"{number}. " if ordered else "- "
        number += 1
        body = _render_block(item) if item.get("type") != "listItem" else _render_list_item(
            item.get("content") or [])
        lines.append(_prefix_first(body, marker, " " * len(marker)))
    return "\n".join(lines)


def _render_list_item(content: list) -> str:
    out = ""
    for child in content:
        if not isinstance(child, dict):
            continue
        rendered = _render_block(child)
        if not rendered.strip() and child.get("type") == "paragraph":
            continue
        if not out:
            out = rendered
        elif child.get("type") in _LIST_TYPES:
            out += "\n" + rendered
        else:
            out += "\n\n" + rendered
    return out


def _render_task_list(content: list) -> str:
    lines: list[str] = []
    for child in content:
        if not isinstance(child, dict):
            continue
        if child.get("type") in _LIST_TYPES:
            nested = _indent(_render_block(child), "  ")
            if lines:
                lines[-1] += "\n" + nested
            else:
                lines.append(nested)
            continue
        lines.append(_render_block(child))
    return "\n".join(lines)


def _render_task_item(node: dict) -> str:
    attrs = node.get("attrs") or {}
    content = node.get("content") or []
    inline = [c for c in content if isinstance(c, dict) and c.get("type") not in _BLOCK_TYPES]
    nested = [c for c in content if isinstance(c, dict) and c.get("type") in _BLOCK_TYPES]
    text = _render_inline(inline)
    if node.get("type") == "decisionItem":
        line = f"- {text}"
    else:
        box = "[x]" if str(attrs.get("state", "")).upper() == "DONE" else "[ ]"
        line = f"- {box} {text}".rstrip()
    for child in nested:
        line += "\n" + _indent(_render_block(child), "  ")
    return line


def _render_table(rows: list) -> str:
    grid: list[list[str]] = []
    for row in rows:
        if not isinstance(row, dict) or row.get("type") != "tableRow":
            continue
        cells = []
        for cell in row.get("content") or []:
            if not isinstance(cell, dict):
                continue
            text = _render_blocks(cell.get("content") or [], sep="\n")
            text = text.replace("|", "\\|").replace("\n", "<br>")
            cells.append(text.strip())
        grid.append(cells)
    if not grid:
        return ""
    width = max(len(r) for r in grid) or 1
    for r in grid:
        r.extend([""] * (width - len(r)))

    def fmt(cells: list[str]) -> str:
        return "| " + " | ".join(cells) + " |"

    lines = [fmt(grid[0]), fmt(["---"] * width)]
    lines.extend(fmt(r) for r in grid[1:])
    return "\n".join(lines)


def _render_inline(content: list) -> str:
    """Render inline nodes, merging adjacent text nodes with identical marks."""
    out: list[str] = []
    pending_text = ""
    pending_marks: list | None = None

    def flush():
        nonlocal pending_text, pending_marks
        if pending_text:
            out.append(_apply_marks(pending_text, pending_marks or []))
        pending_text = ""
        pending_marks = None

    for node in content or []:
        if not isinstance(node, dict):
            continue
        if node.get("type") == "text":
            marks = node.get("marks") or []
            if pending_marks is not None and _marks_key(marks) == _marks_key(pending_marks):
                pending_text += node.get("text", "")
            else:
                flush()
                pending_text = node.get("text", "")
                pending_marks = marks
            continue
        flush()
        if node.get("type") in _BLOCK_TYPES:
            out.append(_render_block(node))
        else:
            out.append(_render_inline_node(node))
    flush()
    return "".join(out)


def _marks_key(marks: list) -> tuple:
    return tuple(sorted(
        (m.get("type", ""), (m.get("attrs") or {}).get("href", ""))
        for m in marks if isinstance(m, dict)
    ))


def _apply_marks(text: str, marks: list) -> str:
    types = {m.get("type"): m for m in marks if isinstance(m, dict)}
    if "code" in types:
        tick = "``" if "`" in text else "`"
        pad = " " if text.startswith("`") or text.endswith("`") else ""
        rendered = f"{tick}{pad}{text}{pad}{tick}"
    else:
        lead = text[: len(text) - len(text.lstrip())]
        trail = text[len(text.rstrip()):]
        core = text.strip()
        if core:
            if "strike" in types:
                core = f"~~{core}~~"
            if "em" in types:
                core = f"*{core}*"
            if "strong" in types:
                core = f"**{core}**"
        rendered = f"{lead}{core}{trail}" if core else text
    link = types.get("link")
    if link:
        href = (link.get("attrs") or {}).get("href", "")
        if href:
            if text == href and len(types) == 1:
                return href
            return f"[{rendered}]({href})"
    return rendered


def _render_inline_node(node: dict) -> str:
    node_type = node.get("type", "")
    attrs = node.get("attrs") or {}
    if node_type == "text":
        return _apply_marks(node.get("text", ""), node.get("marks") or [])
    if node_type == "hardBreak":
        return "\n"
    if node_type == "mention":
        text = attrs.get("text") or attrs.get("id") or ""
        return text if text.startswith("@") else f"@{text}"
    if node_type == "emoji":
        return attrs.get("text") or attrs.get("shortName") or ""
    if node_type == "status":
        text = attrs.get("text") or ""
        return f"[{text}]" if text else ""
    if node_type == "date":
        return _format_date(attrs.get("timestamp"))
    if node_type in ("inlineCard", "blockCard", "embedCard"):
        return _card_url(attrs)
    if node_type in ("media", "mediaInline"):
        return _render_media(attrs)
    if node_type == "placeholder":
        # Editor hint text, not user content.
        return ""
    content = node.get("content")
    if content:
        return _render_inline(content)
    return str(attrs.get("text") or attrs.get("url") or "")


def _card_url(attrs: dict) -> str:
    url = attrs.get("url")
    if not url and isinstance(attrs.get("data"), dict):
        url = attrs["data"].get("url")
    return url or ""


def _render_media(attrs: dict) -> str:
    alt = (attrs.get("alt") or "").replace("]", "\\]")
    url = attrs.get("url")
    if attrs.get("type") == "external" and url:
        return f"![{alt or 'image'}]({url})"
    media_id = attrs.get("id")
    if media_id:
        target = f"{_ATTACHMENT_SCHEME}{media_id}"
        if attrs.get("collection"):
            target += f"?collection={attrs['collection']}"
        return f"![{alt or 'attachment'}]({target})"
    if url:
        return f"![{alt or 'image'}]({url})"
    return f"![{alt or 'image'}]"


def _format_date(timestamp) -> str:
    try:
        seconds = int(str(timestamp)) / 1000
        return datetime.fromtimestamp(seconds, tz=timezone.utc).strftime("%Y-%m-%d")
    except (TypeError, ValueError, OverflowError, OSError):
        return str(timestamp or "")


def _prefix_first(body: str, first: str, rest: str) -> str:
    lines = body.split("\n")
    out = [f"{first}{lines[0]}".rstrip() if lines[0] else first.rstrip()]
    out.extend(f"{rest}{line}" if line else "" for line in lines[1:])
    return "\n".join(out)


def _indent(body: str, prefix: str) -> str:
    return "\n".join(f"{prefix}{line}" if line else "" for line in body.split("\n"))


def _prefix_lines(body: str, prefix: str, empty_prefix: str) -> str:
    return "\n".join(f"{prefix}{line}" if line else empty_prefix for line in body.split("\n"))


# ---------------------------------------------------------------------------
# markdown -> ADF
# ---------------------------------------------------------------------------

_FENCE_RE = re.compile(r"^(?P<indent> {0,3})(?P<fence>`{3,}|~{3,})\s*(?P<lang>[^\s`]*)[^`]*$")
_HEADING_RE = re.compile(r"^ {0,3}(?P<hashes>#{1,6})(?:[ \t]+(?P<text>.*?))?(?:[ \t]+#+)?[ \t]*$")
_RULE_RE = re.compile(r"^ {0,3}(?P<ch>[-*_])(?:[ \t]*(?P=ch)){2,}[ \t]*$")
_BULLET_RE = re.compile(r"^(?P<indent>[ \t]*)(?P<marker>[-*+])(?:[ \t]+(?P<text>.*)|[ \t]*)$")
_ORDERED_RE = re.compile(r"^(?P<indent>[ \t]*)(?P<num>\d{1,9})(?P<delim>[.)])(?:[ \t]+(?P<text>.*)|[ \t]*)$")
_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?\s*$")
_ATTACHMENT_IMAGE_RE = re.compile(
    r"^\s*!\[(?P<alt>(?:\\.|[^\]])*)\]\(" + re.escape(_ATTACHMENT_SCHEME)
    + r"(?P<id>[^?\s)]+)(?:\?collection=(?P<collection>[^\s)]*))?\)\s*$"
)
_URL_RE = re.compile(r"https?://[^\s<>\[\]`]+")
_ESCAPABLE = set("\\`*_{}[]()#+-.!|~<>")

# Children ADF allows inside a listItem / blockquote. Anything else is
# downgraded so Jira does not reject the document.
_LIST_ITEM_ALLOWED = {"paragraph", "bulletList", "orderedList", "codeBlock", "mediaSingle"}
_BLOCKQUOTE_ALLOWED = {"paragraph", "bulletList", "orderedList", "codeBlock", "mediaSingle",
                       "mediaGroup"}


def markdown_to_adf(markdown: str) -> dict:
    """Convert markdown text to a Jira ADF document."""
    text = (markdown or "").replace("\r\n", "\n").replace("\r", "\n")
    content = _parse_blocks(text.split("\n"))
    if not content:
        content = [{"type": "paragraph", "content": [{"type": "text", "text": " "}]}]
    return {"type": "doc", "version": 1, "content": content}


def _indent_of(line: str) -> int:
    """Width of the leading whitespace, counting a tab as up to 4 columns."""
    width = 0
    for ch in line:
        if ch == " ":
            width += 1
        elif ch == "\t":
            width += 4 - (width % 4)
        else:
            break
    return width


def _dedent(line: str, cols: int) -> str:
    """Remove up to ``cols`` columns of leading whitespace (tabs = 4 columns).

    Only leading whitespace is touched, so tabs inside code stay tabs.
    """
    width = 0
    i = 0
    while i < len(line) and width < cols and line[i] in " \t":
        step = 4 - (width % 4) if line[i] == "\t" else 1
        if width + step > cols:
            return " " * (width + step - cols) + line[i + 1:]
        width += step
        i += 1
    return line[i:]


def _match_list_item(line: str):
    """Return (indent, kind, number, text, content_col) or None."""
    if _RULE_RE.match(line):
        return None
    m = _BULLET_RE.match(line)
    if m:
        indent = _indent_of(line)
        return indent, "bullet", None, (m.group("text") or "").rstrip(), indent + 2
    m = _ORDERED_RE.match(line)
    if m:
        indent = _indent_of(line)
        marker_len = len(m.group("num")) + 1
        return (indent, "ordered", int(m.group("num")), (m.group("text") or "").rstrip(),
                indent + marker_len + 1)
    return None


def _is_table_start(lines: list[str], i: int) -> bool:
    if i + 1 >= len(lines):
        return False
    header, sep = lines[i], lines[i + 1]
    return "|" in header and "|" in sep and "-" in sep and bool(_TABLE_SEP_RE.match(sep))


def _starts_block(lines: list[str], i: int) -> bool:
    line = lines[i]
    return bool(
        _FENCE_RE.match(line)
        or _HEADING_RE.match(line)
        or _RULE_RE.match(line)
        or line.lstrip().startswith(">")
        or _match_list_item(line)
        or _is_table_start(lines, i)
        or _ATTACHMENT_IMAGE_RE.match(line)
    )


def _parse_blocks(lines: list[str]) -> list[dict]:
    blocks: list[dict] = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        if not line.strip():
            i += 1
            continue

        fence = _FENCE_RE.match(line)
        if fence:
            block, i = _parse_fence(lines, i, fence)
            blocks.append(block)
            continue

        heading = _HEADING_RE.match(line)
        if heading:
            level = len(heading.group("hashes"))
            blocks.append({
                "type": "heading", "attrs": {"level": level},
                "content": _parse_inline((heading.group("text") or "").strip()),
            })
            i += 1
            continue

        if _RULE_RE.match(line):
            blocks.append({"type": "rule"})
            i += 1
            continue

        if _is_table_start(lines, i):
            block, i = _parse_table(lines, i)
            blocks.append(block)
            continue

        if line.lstrip().startswith(">"):
            quoted = []
            while i < n and lines[i].lstrip().startswith(">"):
                stripped = lines[i].lstrip()[1:]
                quoted.append(stripped[1:] if stripped.startswith(" ") else stripped)
                i += 1
            inner = _sanitize(_parse_blocks(quoted), _BLOCKQUOTE_ALLOWED)
            if inner:
                blocks.append({"type": "blockquote", "content": inner})
            continue

        if _match_list_item(line):
            block, i = _parse_list(lines, i)
            blocks.append(block)
            continue

        image = _ATTACHMENT_IMAGE_RE.match(line)
        if image:
            blocks.append(_media_single(image))
            i += 1
            continue

        para_lines = [line]
        i += 1
        while i < n and lines[i].strip() and not _starts_block(lines, i):
            para_lines.append(lines[i])
            i += 1
        blocks.append(_paragraph(para_lines))
    return blocks


def _parse_fence(lines: list[str], i: int, match) -> tuple[dict, int]:
    indent = len(match.group("indent"))
    fence = match.group("fence")
    language = match.group("lang") or ""
    body: list[str] = []
    i += 1
    while i < len(lines):
        candidate = lines[i].strip()
        if candidate.startswith(fence[0] * len(fence)) and set(candidate) == {fence[0]}:
            i += 1
            break
        body.append(_dedent(lines[i], indent))
        i += 1
    code = "\n".join(body)
    block: dict = {"type": "codeBlock"}
    if language:
        block["attrs"] = {"language": language}
    block["content"] = [{"type": "text", "text": code}] if code else []
    return block, i


def _parse_table(lines: list[str], i: int) -> tuple[dict, int]:
    header = _split_row(lines[i])
    width = len(header)
    i += 2
    rows = [header]
    while i < len(lines) and lines[i].strip() and "|" in lines[i]:
        rows.append(_split_row(lines[i]))
        i += 1
    table_rows = []
    for index, cells in enumerate(rows):
        cells = (cells + [""] * width)[:width]
        cell_type = "tableHeader" if index == 0 else "tableCell"
        table_rows.append({
            "type": "tableRow",
            "content": [
                {"type": cell_type, "content": [_paragraph(re.split(r"<br\s*/?>", cell))]}
                for cell in cells
            ],
        })
    return {"type": "table", "content": table_rows}, i


def _split_row(line: str) -> list[str]:
    row = line.strip()
    if row.startswith("|"):
        row = row[1:]
    if row.endswith("|") and not row.endswith("\\|"):
        row = row[:-1]
    cells = re.split(r"(?<!\\)\|", row)
    return [c.strip().replace("\\|", "|") for c in cells]


def _parse_list(lines: list[str], i: int) -> tuple[dict, int]:
    base_indent, kind, start, _, _ = _match_list_item(lines[i])
    n = len(lines)
    items: list[dict] = []
    while i < n:
        item = _match_list_item(lines[i])
        if not item or item[0] != base_indent or item[1] != kind:
            break
        _, _, _, text, content_col = item
        body = [text]
        i += 1
        while i < n:
            line = lines[i]
            if not line.strip():
                j = i
                while j < n and not lines[j].strip():
                    j += 1
                if j < n and _indent_of(lines[j]) > base_indent:
                    body.extend([""] * (j - i))
                    i = j
                    continue
                break
            if _indent_of(line) > base_indent:
                body.append(_dedent(line, content_col))
                i += 1
                continue
            break
        items.append({"type": "listItem", "content": _list_item_content(body)})

        # A blank line followed by another item of the same list continues it.
        j = i
        while j < n and not lines[j].strip():
            j += 1
        nxt = _match_list_item(lines[j]) if j < n else None
        if j > i and nxt and nxt[0] == base_indent and nxt[1] == kind:
            i = j

    node: dict = {"type": "bulletList" if kind == "bullet" else "orderedList", "content": items}
    if kind == "ordered" and start not in (None, 1):
        node["attrs"] = {"order": start}
    return node, i


def _list_item_content(body: list[str]) -> list[dict]:
    blocks = _sanitize(_parse_blocks(body), _LIST_ITEM_ALLOWED)
    if not blocks or blocks[0]["type"] not in ("paragraph", "codeBlock", "mediaSingle"):
        blocks.insert(0, {"type": "paragraph", "content": []})
    return blocks


def _sanitize(blocks: list[dict], allowed: set[str]) -> list[dict]:
    """Downgrade blocks ADF does not allow in the parent container."""
    out: list[dict] = []
    for block in blocks:
        block_type = block.get("type")
        if block_type in allowed:
            out.append(block)
        elif block_type == "heading":
            out.append({"type": "paragraph", "content": _add_mark(block.get("content") or [],
                                                                    {"type": "strong"})})
        elif block_type == "blockquote":
            out.extend(_sanitize(block.get("content") or [], allowed))
        elif block_type == "table":
            for row in block.get("content") or []:
                text = " | ".join(
                    adf_to_markdown(cell.get("content") or []) for cell in row.get("content") or []
                )
                out.append(_paragraph([text]))
        elif block_type == "rule":
            continue
        else:
            text = adf_to_markdown(block)
            if text:
                out.append(_paragraph(text.split("\n")))
    return out


def _add_mark(nodes: list[dict], mark: dict) -> list[dict]:
    result = []
    for node in nodes:
        node = dict(node)
        marks = list(node.get("marks") or [])
        if node.get("type") == "text" and not any(m["type"] == "code" for m in marks):
            marks.append(mark)
            node["marks"] = marks
        result.append(node)
    return result


def _media_single(match) -> dict:
    attrs = {
        "id": match.group("id"),
        "type": "file",
        "collection": match.group("collection") or "",
    }
    alt = (match.group("alt") or "").replace("\\]", "]")
    if alt and alt not in ("attachment", "image"):
        attrs["alt"] = alt
    return {
        "type": "mediaSingle", "attrs": {"layout": "center"},
        "content": [{"type": "media", "attrs": attrs}],
    }


def _paragraph(lines: list[str]) -> dict:
    content: list[dict] = []
    first = True
    for raw in lines:
        line = raw.strip()
        if line.endswith("\\") and not line.endswith("\\\\"):
            line = line[:-1].rstrip()
        inline = _parse_inline(line)
        if not first and (content or inline):
            content.append({"type": "hardBreak"})
        content.extend(inline)
        first = False
    while content and content[-1]["type"] == "hardBreak":
        content.pop()
    return {"type": "paragraph", "content": content}


# -- inline parsing -----------------------------------------------------------

def _parse_inline(text: str, marks: tuple = ()) -> list[dict]:
    nodes: list[dict] = []
    buf: list[str] = []
    i = 0
    n = len(text)

    def flush():
        if buf:
            _emit_plain("".join(buf), marks, nodes)
            buf.clear()

    while i < n:
        ch = text[i]

        if ch == "\\" and i + 1 < n and text[i + 1] in _ESCAPABLE:
            buf.append(text[i + 1])
            i += 2
            continue

        if ch == "`":
            run = len(text[i:]) - len(text[i:].lstrip("`"))
            close = _find_backtick_close(text, i + run, run)
            if close != -1:
                flush()
                code = text[i + run:close]
                if len(code) > 1 and code.startswith(" ") and code.endswith(" ") and code.strip():
                    code = code[1:-1]
                if code:
                    code_marks = tuple(m for m in marks if m[0] == "link") + (("code", ""),)
                    nodes.append(_text_node(code, code_marks))
                i = close + run
                continue
            buf.append(text[i:i + run])
            i += run
            continue

        if ch == "!" and text.startswith("[", i + 1):
            parsed = _match_link(text, i + 1)
            if parsed:
                label, url, end = parsed
                flush()
                link_marks = _with_link(marks, url)
                inner = _parse_inline(label, link_marks) if label else []
                nodes.extend(inner or [_text_node(url, link_marks)])
                i = end
                continue

        if ch == "[":
            parsed = _match_link(text, i)
            if parsed:
                label, url, end = parsed
                flush()
                link_marks = _with_link(marks, url)
                inner = _parse_inline(label, link_marks) if label else []
                nodes.extend(inner or [_text_node(url, link_marks)])
                i = end
                continue

        if ch == "<":
            m = re.match(r"<(https?://[^\s>]+)>", text[i:])
            if m:
                flush()
                url = m.group(1)
                nodes.append(_text_node(url, _with_link(marks, url)))
                i += m.end()
                continue

        if text.startswith("**", i) or text.startswith("__", i):
            delim = text[i:i + 2]
            close = _find_emphasis_close(text, i, delim)
            if close != -1:
                flush()
                nodes.extend(_parse_inline(text[i + 2:close], _add(marks, ("strong", ""))))
                i = close + 2
                continue

        if text.startswith("~~", i):
            close = _find_emphasis_close(text, i, "~~")
            if close != -1:
                flush()
                nodes.extend(_parse_inline(text[i + 2:close], _add(marks, ("strike", ""))))
                i = close + 2
                continue

        if ch in "*_" and not text.startswith(ch * 2, i):
            close = _find_emphasis_close(text, i, ch)
            if close != -1:
                flush()
                nodes.extend(_parse_inline(text[i + 1:close], _add(marks, ("em", ""))))
                i = close + 1
                continue

        buf.append(ch)
        i += 1

    flush()
    return _merge_text_nodes(nodes)


def _find_backtick_close(text: str, start: int, run: int) -> int:
    i = start
    while True:
        idx = text.find("`" * run, i)
        if idx == -1:
            return -1
        after = idx + run
        if (after >= len(text) or text[after] != "`") and (idx == 0 or text[idx - 1] != "`"):
            return idx
        i = idx + 1
        while i < len(text) and text[i] == "`":
            i += 1


def _find_emphasis_close(text: str, start: int, delim: str) -> int:
    """Find the closing delimiter for emphasis opened at ``start``.

    Conservative by design: the opener must not be intraword (so
    ``snake_case`` and ``2*3*4`` stay literal), the content must not start or
    end with whitespace, and the closer must not be followed by a word char.
    Returns the index of the closer or -1.
    """
    size = len(delim)
    open_end = start + size
    if open_end >= len(text) or text[open_end].isspace():
        return -1
    if start > 0 and text[start - 1].isalnum():
        return -1
    i = open_end + 1  # content is at least one character
    while True:
        idx = text.find(delim, i)
        if idx == -1:
            return -1
        run_end = idx
        while run_end < len(text) and text[run_end] == delim[0]:
            run_end += 1
        if size == 1 and run_end - idx > 1:
            # Part of a ``**`` run (nested bold) — not our closer.
            i = run_end
            continue
        if size == 2 and run_end - idx > 2:
            # ``***`` closes ``**`` with the extra star belonging inside.
            idx = run_end - 2
        after = text[run_end] if run_end < len(text) else ""
        if not text[idx - 1].isspace() and not after.isalnum():
            return idx
        i = run_end


def _match_link(text: str, start: int):
    """Match ``[label](url)`` at ``start``; return (label, url, end) or None."""
    if start >= len(text) or text[start] != "[":
        return None
    depth = 0
    i = start
    while i < len(text):
        c = text[i]
        if c == "\\":
            i += 2
            continue
        if c == "[":
            depth += 1
        elif c == "]":
            depth -= 1
            if depth == 0:
                break
        i += 1
    else:
        return None
    label_end = i
    if label_end + 1 >= len(text) or text[label_end + 1] != "(":
        return None
    depth = 0
    j = label_end + 1
    while j < len(text):
        c = text[j]
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                break
        j += 1
    else:
        return None
    target = text[label_end + 2:j].strip()
    target = re.sub(r"\s+\"[^\"]*\"$", "", target).strip("<> ")
    if not target or " " in target or target.startswith(_ATTACHMENT_SCHEME):
        # Inline attachment references stay literal text: a non-URL href
        # could get the whole document rejected.
        return None
    return text[start + 1:label_end], target, j + 1


def _with_link(marks: tuple, url: str) -> tuple:
    return tuple(m for m in marks if m[0] != "link") + (("link", url),)


def _add(marks: tuple, mark: tuple) -> tuple:
    if mark in marks:
        return marks
    if any(m[0] == "code" for m in marks):
        return marks
    return marks + (mark,)


def _emit_plain(text: str, marks: tuple, nodes: list[dict]) -> None:
    """Emit plain text, turning bare URLs into links (unless already linked)."""
    if not text:
        return
    if any(m[0] in ("link", "code") for m in marks):
        nodes.append(_text_node(text, marks))
        return
    pos = 0
    for m in _URL_RE.finditer(text):
        url = _trim_url(m.group(0))
        start, end = m.start(), m.start() + len(url)
        if start > pos:
            nodes.append(_text_node(text[pos:start], marks))
        nodes.append(_text_node(url, _with_link(marks, url)))
        pos = end
    if pos < len(text):
        nodes.append(_text_node(text[pos:], marks))


def _trim_url(url: str) -> str:
    while url and url[-1] in ".,;:!?'\"*_~":
        url = url[:-1]
    while url.endswith(")") and url.count(")") > url.count("("):
        url = url[:-1]
    return url


def _text_node(text: str, marks: tuple) -> dict:
    node: dict = {"type": "text", "text": text}
    if marks:
        node["marks"] = [
            {"type": "link", "attrs": {"href": value}} if kind == "link" else {"type": kind}
            for kind, value in marks
        ]
    return node


def _merge_text_nodes(nodes: list[dict]) -> list[dict]:
    merged: list[dict] = []
    for node in nodes:
        if node.get("type") == "text":
            if not node.get("text"):
                continue
            if (merged and merged[-1].get("type") == "text"
                    and merged[-1].get("marks") == node.get("marks")):
                merged[-1] = dict(merged[-1], text=merged[-1]["text"] + node["text"])
                continue
        merged.append(node)
    return merged
