"""Readable content extraction: HTML -> clean Markdown + structured JSON.

Agents want the article, not the chrome. This picks the main content block by
text density, drops nav/aside/boilerplate, and renders lean Markdown. It runs
on selectolax (already a dependency) -- no heavy readability stack, so it stays
inside the lite footprint.

    extract(html, base_url) -> {
      title, byline, markdown, text, links[], word_count, main_found
    }

Heuristic, so it's strong on articles and docs and weaker on app-like pages;
`main_found` says whether a confident main block was located or it fell back to
the whole body.
"""

from __future__ import annotations

import re
from urllib.parse import urljoin

from selectolax.lexbor import LexborHTMLParser, LexborNode

_STRIP = ("script", "style", "noscript", "template", "svg", "iframe", "form",
          "nav", "aside", "header", "footer")
_BOILERPLATE_RE = re.compile(r"(^|[\s_-])(nav|menu|sidebar|footer|header|comment|share|social|"
                             r"promo|advert|ad-|cookie|banner|breadcrumb|related|subscribe|newsletter)", re.I)
_BLOCK = {"p", "div", "section", "article", "main", "li", "blockquote", "pre",
          "h1", "h2", "h3", "h4", "h5", "h6", "figure", "table"}


def _clean(tree: LexborHTMLParser) -> None:
    for tag in _STRIP:
        for n in tree.css(tag):
            n.decompose()
    # Drop obvious boilerplate containers by id/class. Skip structural roots:
    # lexbor refuses to decompose <html>, and wiping <html>/<body> would gut the
    # whole document anyway (e.g. Wikipedia's <html class="...-header...">).
    for n in tree.css("[class], [id]"):
        if n.tag in ("html", "body", "h1", "h2", "h3"):
            continue
        ident = f"{n.attributes.get('class', '')} {n.attributes.get('id', '')}"
        if _BOILERPLATE_RE.search(ident):
            n.decompose()


def _text_len(node: LexborNode) -> int:
    return len((node.text() or "").strip())


def _score(node: LexborNode) -> float:
    """Text density: characters of text, penalised by how many links it is."""
    text = (node.text() or "").strip()
    if len(text) < 140:
        return 0.0
    link_text = sum(len(a.text() or "") for a in node.css("a"))
    link_ratio = link_text / max(len(text), 1)
    p_count = len(node.css("p"))
    return len(text) * (1 - min(link_ratio, 0.9)) + p_count * 25


def _pick_main(tree: LexborHTMLParser) -> tuple[LexborNode, bool]:
    for sel in ("article", "main", "[role=main]"):
        found = tree.css_first(sel)
        if found and _text_len(found) > 200:
            return found, True
    body = tree.body or tree.root
    best, best_score = body, 0.0
    for node in body.css("div, section, article, main"):
        sc = _score(node)
        if sc > best_score:
            best, best_score = node, sc
    return (best, True) if best_score > 400 else (body, False)


def _inline_md(node: LexborNode, base_url: str) -> str:
    parts: list[str] = []
    for child in node.iter(include_text=True):
        tag = child.tag
        if tag == "-text":
            parts.append(re.sub(r"\s+", " ", child.text(deep=False) or ""))
        elif tag in ("strong", "b"):
            t = _inline_md(child, base_url).strip()
            parts.append(f"**{t}**" if t else "")
        elif tag in ("em", "i"):
            t = _inline_md(child, base_url).strip()
            parts.append(f"*{t}*" if t else "")
        elif tag == "code":
            parts.append(f"`{(child.text() or '').strip()}`")
        elif tag == "a":
            t = _inline_md(child, base_url).strip() or (child.text() or "").strip()
            href = (child.attributes.get("href") or "").strip()
            if href and t and not href.startswith(("javascript:", "#")):
                parts.append(f"[{t}]({urljoin(base_url, href)})")
            else:
                parts.append(t)
        elif tag == "br":
            parts.append("\n")
        else:
            parts.append(_inline_md(child, base_url))
    return "".join(parts)


def _table_md(node: LexborNode) -> str:
    rows = []
    for tr in node.css("tr"):
        cells = [re.sub(r"\s+", " ", (c.text() or "").strip()) for c in tr.css("th, td")]
        if cells:
            rows.append(cells)
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    rows = [r + [""] * (width - len(r)) for r in rows]
    out = ["| " + " | ".join(rows[0]) + " |", "| " + " | ".join(["---"] * width) + " |"]
    out += ["| " + " | ".join(r) + " |" for r in rows[1:]]
    return "\n".join(out)


def _to_markdown(node: LexborNode, base_url: str) -> str:
    blocks: list[str] = []
    seen_text: set[str] = set()

    def walk(n: LexborNode) -> None:
        tag = n.tag
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            level = int(tag[1])
            t = _inline_md(n, base_url).strip()
            if t:
                blocks.append(f"{'#' * level} {t}")
            return
        if tag == "pre":
            code = (n.text() or "").rstrip()
            if code:
                blocks.append(f"```\n{code}\n```")
            return
        if tag == "blockquote":
            t = _inline_md(n, base_url).strip()
            if t:
                blocks.append("\n".join(f"> {line}" for line in t.splitlines()))
            return
        if tag == "table":
            md = _table_md(n)
            if md:
                blocks.append(md)
            return
        if tag in ("ul", "ol"):
            ordered = tag == "ol"
            items = []
            for i, li in enumerate(n.css("li"), start=1):
                t = _inline_md(li, base_url).strip()
                if t:
                    items.append(f"{i}. {t}" if ordered else f"- {t}")
            if items:
                blocks.append("\n".join(items))
            return
        if tag == "p":
            t = _inline_md(n, base_url).strip()
            if t and t not in seen_text:
                seen_text.add(t)
                blocks.append(t)
            return
        # containers: recurse into children
        for child in n.iter(include_text=False):
            walk(child)

    walk(node)
    md = "\n\n".join(b for b in blocks if b.strip())
    return re.sub(r"\n{3,}", "\n\n", md).strip()


def _meta(tree: LexborHTMLParser, name: str) -> str:
    for sel in (f'meta[property="{name}"]', f'meta[name="{name}"]'):
        n = tree.css_first(sel)
        if n and n.attributes.get("content"):
            return n.attributes["content"].strip()
    return ""


def extract(html: str, base_url: str = "") -> dict:
    tree = LexborHTMLParser(html or "")
    title_node = tree.css_first("title")
    title = _meta(tree, "og:title") or (title_node.text().strip() if title_node else "")
    byline = _meta(tree, "author") or _meta(tree, "article:author")

    # Links from the whole document (before we prune) -- agents follow these.
    links = []
    seen = set()
    for a in tree.css("a[href]"):
        href = (a.attributes.get("href") or "").strip()
        label = re.sub(r"\s+", " ", (a.text() or "").strip())[:120]
        if not href or href.startswith(("javascript:", "#", "mailto:", "tel:")):
            continue
        full = urljoin(base_url, href)
        if label and full not in seen:
            seen.add(full)
            links.append({"i": len(links) + 1, "label": label, "href": full})
        if len(links) >= 200:
            break

    _clean(tree)
    main, found = _pick_main(tree)
    markdown = _to_markdown(main, base_url)
    text = re.sub(r"\s+", " ", (main.text() or "").strip())
    return {
        "title": title,
        "byline": byline,
        "markdown": markdown,
        "text": text,
        "links": links,
        "word_count": len(text.split()),
        "main_found": found,
    }
