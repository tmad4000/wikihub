"""Offline experiment on pairs of stripped synthetic bodies. Never read page history."""

from collections import Counter
from urllib.parse import urlsplit

from markdown_it import MarkdownIt


def _paragraphs(body):
    """Count distinct HTTP destinations by host in top-level prose only."""
    if not body or not body.strip() or len(body) > 16384:
        return None
    paragraphs = []
    tokens = MarkdownIt("commonmark").parse(body)
    for index, token in enumerate(tokens):
        if token.type != "paragraph_open" or token.level != 0:
            continue
        links = set()
        for child in tokens[index + 1].children or ():
            if child.type != "link_open":
                continue
            try:
                url = urlsplit(child.attrGet("href") or "")
            except ValueError:
                return None
            if url.scheme in ("https", "http") and url.hostname:
                # Tracking parameters and anchors cannot manufacture a cluster.
                links.add((url.hostname.rstrip("."), url.path or "/"))
        paragraphs.append(Counter(host for host, _ in links))
    return paragraphs or None


def current_placement(body):
    """Control for the parser and clustering rules without looking at a prior body."""
    paragraphs = _paragraphs(body)
    if not paragraphs:
        return "insufficient"
    cluster = any(count >= 3 for group in paragraphs for count in group.values())
    lead = sum(count >= 2 for count in paragraphs[0].values())
    return "present" if cluster or lead >= 2 else "no_signal"


def compare_placement(before, after):
    """Return one coarse result, without retaining content or host identifiers."""
    old, new = _paragraphs(before), _paragraphs(after)
    if not old or not new:
        return "insufficient"
    old_max = Counter()
    for paragraph in old:
        old_max |= paragraph
    for paragraph in new:
        if any(count >= 3 and old_max[host] < 3 for host, count in paragraph.items()):
            return "changed"
    moved = sum(count >= 2 and old[0][host] < 2 and old_max[host] >= 2
                for host, count in new[0].items())
    return "changed" if moved >= 2 else "no_signal"
