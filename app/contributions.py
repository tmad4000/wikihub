"""Plain-text contributions to existing, anonymously editable Markdown pages."""
import html
import re

from app.page_utils import is_content_page_path


def contribution_mode(owner, wiki, page):
    if (not page or not page.path.endswith(".md") or not is_content_page_path(page.path)
            or page.visibility not in ("public-edit", "unlisted-edit")):
        return None
    default = "asks" if (owner.username, wiki.slug, page.path) == (
        "jacobcole", "jacobcole", "friends-asks.md"
    ) else None
    mode = (page.frontmatter_json or {}).get("contributions", default)
    return mode if mode in ("asks", "list") else None


def _literal(text):
    # Prevent headings, links, wiki embeds, HTML and formatting in pasted text.
    return re.sub(r"([\\\[\]*_~|{}#\x60])", r"\\\1", html.escape(text, quote=False))


def contribution_section(data, mode, date):
    name = data.get("name")
    items = data.get("items")
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 80 or not name.isprintable():
        raise ValueError("Enter a name of up to 80 characters.")
    if not isinstance(items, list) or not 1 <= len(items) <= 100:
        raise ValueError("Include 1 to 100 entries.")
    if any(not isinstance(s, str) or not 1 <= len(s.strip()) <= 1000
           or not s.isprintable() for s in items):
        raise ValueError("Use one line per entry, up to 1,000 characters each.")
    heading = _literal(name.strip()) + ("’s asks" if mode == "asks" else "")
    rows = "\n".join(f"- {date} · {_literal(s.strip())}" for s in items)
    return f"## {heading}\n\n{rows}\n"
