import json
import re
from collections import Counter
from collections.abc import Iterable

import frontmatter
from markdown_it import MarkdownIt

from app.acl import normalize_page_visibility


# Private bands ("private sections"): regions inside a page that only the wiki
# owner, plus any accounts named in the open marker, can see.
#
#   <!-- private -->
#   ...only the wiki owner sees this...
#   <!-- /private -->
#
#   <!-- private @alice @bob -->
#   ...the wiki owner, alice and bob see this...
#   <!-- /private -->
#
# Rules (see docs/private-sections.md and AGENTS.md "key invariants"):
# - Markers are case-insensitive and tolerate whitespace inside the comment.
# - The OPEN marker shares a band only when everything after ``private`` is
#   ``@username`` tokens (wikihub-td1). Any other text means owner-only.
# - Sharing is read-only and opt-in per surface: strip_private_bands removes
#   EVERY band unless a caller asks for shared_view(content, username).
# - Markers inside fenced/indented code blocks are literal text.
# - No nesting: a second open inside a band does not start a new band, but it
#   can only narrow who sees the band (audiences are intersected).
# - An unclosed band is private to the end of the file (fails closed).
# - Frontmatter is never inside a band.
PRIVATE_OPEN_RE = re.compile(r"<!--\s*private(?:\s[\s\S]*?)?-->", re.IGNORECASE)
PRIVATE_CLOSE_RE = re.compile(r"<!--\s*/private\s*-->", re.IGNORECASE)
_SHARED_OPEN_RE = re.compile(r"<!--\s*private((?:[\s,]+@[\w-]+)+)\s*-->", re.IGNORECASE)
_RAW_FRONTMATTER_RE = re.compile(r"\A---[ \t]*\r?\n(?:.*?\r?\n)??(?:---|\.\.\.)[ \t]*(?:\r?\n|\Z)", re.DOTALL)
_WIKILINK_STOP_RE = re.compile(r"[\]|]")

_SCAN_MD = MarkdownIt("commonmark", {"html": True})


def _normalize_frontmatter_value(key, value):
    if key == "tags":
        if isinstance(value, str):
            raw_tags = [part.strip() for part in value.split(",")]
        elif isinstance(value, Iterable):
            raw_tags = [str(part).strip() for part in value]
        else:
            raw_tags = [str(value).strip()]
        return [tag.lstrip("#") for tag in raw_tags if tag]

    if isinstance(value, str):
        return value.strip()
    return value


def parse_markdown_document(content):
    metadata = {}
    body = content

    if content.startswith("---"):
        try:
            post = frontmatter.loads(content)
            metadata = {
                str(key).strip().lower(): _normalize_frontmatter_value(str(key).strip().lower(), value)
                for key, value in post.metadata.items()
            }
            body = post.content.lstrip("\n")
        except Exception:
            pass  # malformed frontmatter — treat entire content as body

    return metadata, body


# Same pattern the editor's client-side splitFrontmatter() uses, so the server
# and the Visual editor agree on where the YAML block ends (wikihub-k7k5).
_FRONTMATTER_BLOCK_RE = re.compile(r"\A(---\r?\n[\s\S]*?\r?\n---\r?\n?)([\s\S]*)\Z")


def split_frontmatter_block(content):
    """Split raw content into (frontmatter_block_text, body) without re-serializing.

    The block keeps its exact original bytes (including the closing `---` line
    and newline) so re-attaching it reproduces the file verbatim.
    """
    content = content or ""
    match = _FRONTMATTER_BLOCK_RE.match(content)
    if not match:
        return "", content
    return match.group(1), match.group(2)


def strip_injected_frontmatter(body):
    """Drop any leading block that the frontmatter parser would read as metadata.

    Uses python-frontmatter itself (the parser behind parse_markdown_document /
    set_visibility_in_content) as the authority, so YAML comments, quoted or
    indented keys, `--- ` boundaries etc. cannot smuggle metadata past us. A body
    that merely opens with a horizontal rule (no mapping) is left alone.
    """
    for _ in range(5):
        if not body.startswith("---"):
            break
        try:
            post = frontmatter.loads(body)
        except Exception:
            break
        if not post.metadata:
            break
        body = post.content.lstrip("\n")
    return body


def replace_body_keep_frontmatter(current_content, new_body):
    """Return current_content's frontmatter block + new_body.

    Any frontmatter included in new_body is discarded: callers use this where
    the editor must not change frontmatter (suggested edits). The blank-line
    gap between the block and the body is preserved from the current file so
    proposal diffs stay minimal.
    """
    current_fm, current_body = split_frontmatter_block(current_content)
    body = strip_injected_frontmatter((new_body or "").replace("\r\n", "\n"))
    if not current_fm:
        return body
    gap = current_body[: len(current_body) - len(current_body.lstrip("\n"))]
    return current_fm + gap + body.lstrip("\n")


def split_frontmatter(content):
    if not content.startswith("---"):
        return "", content

    post = frontmatter.loads(content)
    prefix = frontmatter.dumps(frontmatter.Post("", **post.metadata))
    if prefix.endswith("\n\n"):
        prefix = prefix[:-1]
    return prefix, post.content.lstrip("\n")


def upsert_frontmatter_value(content, key, value):
    key = key.strip().lower()
    post = frontmatter.loads(content) if content.startswith("---") else frontmatter.Post(content)
    metadata = dict(post.metadata)
    if value is None:
        metadata.pop(key, None)
    else:
        metadata[key] = value
    updated = frontmatter.Post(post.content, **metadata)
    return frontmatter.dumps(updated).replace("\r\n", "\n")


def set_visibility_in_content(content, visibility):
    # Frontmatter carries page-level visibility only. Coerce ACL-file tokens and
    # old aliases (e.g. `unlisted-view`, `public`) down to the page enum so they
    # never leak into page frontmatter, and reject genuinely unknown values
    # (wikihub issue #15).
    raw = (visibility or "").strip().lower() or None
    if raw is None:
        normalized = None
    else:
        normalized = normalize_page_visibility(raw)
        if normalized is None:
            raise ValueError(f"Invalid visibility '{visibility}'")
    return upsert_frontmatter_value(content, "visibility", normalized)


# A real link target is one line and short. `[[` inside code or prose can
# otherwise capture kilobytes across newlines, which exceeds the btree row
# limit of ix_wikilinks_unresolved_target_path (2704 bytes) and aborts the
# whole write or reindex.
MAX_WIKILINK_TARGET_BYTES = 1024


def _is_link_target(target):
    return bool(target) and not any(ch in target for ch in "\n\r\x00") and len(target.encode("utf-8")) <= MAX_WIKILINK_TARGET_BYTES


def _iter_wikilinks(text):
    """(start, end, target, label or None) of each [[target]] / [[target|label]].

    Matches the same text as the regex it replaced (kept in
    tests/test_wikilink_extraction.py) but takes linear time: on text full of unclosed "[[" that pattern rescans to the end from
    every bracket, so one page could hold a worker for minutes (wikihub-td1)."""
    pos = 0
    stop = close = -1
    while (start := text.find("[[", pos)) != -1:
        if stop < start + 2:
            match = _WIKILINK_STOP_RE.search(text, start + 2)
            if not match:
                return
            stop = match.start()
        if stop > start + 2:
            if text.startswith("]]", stop):
                yield start, stop + 2, text[start + 2:stop], None
                pos = stop + 2
                continue
            if text[stop] == "|":
                if close <= stop:
                    close = text.find("]", stop + 1)
                    if close == -1:
                        close = len(text)
                if close > stop + 1 and text.startswith("]]", close):
                    yield start, close + 2, text[start + 2:stop], text[stop + 1:close]
                    pos = close + 2
                    continue
            # Every "[[" before this stop fails the same way.
            pos = stop
        else:
            pos = start + 1


def extract_wikilinks(content):
    _, body = parse_markdown_document(content)
    targets = (target.strip() for _, _, target, _ in _iter_wikilinks(body))
    return [target for target in targets if _is_link_target(target)]


def page_reference_aliases(path, title=None):
    aliases = {path}
    if path.endswith(".md"):
        without_ext = path[:-3]
        aliases.add(without_ext)
        aliases.add(path.rsplit("/", 1)[-1])
        aliases.add(without_ext.rsplit("/", 1)[-1])
    if title:
        aliases.add(title.strip())
    return {alias for alias in aliases if alias}


def rewrite_wikilinks(content, old_aliases, new_path):
    if new_path.endswith(".md"):
        new_target_no_ext = new_path[:-3]
    else:
        new_target_no_ext = new_path

    out = []
    pos = 0
    for start, end, target, label in _iter_wikilinks(content):
        target = target.strip()
        if target not in old_aliases:
            continue
        rewritten_target = new_path if target.endswith(".md") else new_target_no_ext
        suffix = "" if label is None else f"|{label}"
        out += [content[pos:start], f"[[{rewritten_target}{suffix}]]"]
        pos = end
    return "".join(out) + content[pos:]


_LINE_BREAK_RE = re.compile(r"\r\n|\r|\n")


def _line_offsets(text):
    """Start offset of every line, using exactly the line breaks markdown-it
    recognises (\r\n, \r, \n). str.splitlines() also splits on \x0b, \x0c,
    \x1c-\x1e, \x85, \u2028 and \u2029, which shifted code-block ranges and let
    a crafted page hide an open marker from the scanner."""
    offsets = [0] + [match.end() for match in _LINE_BREAK_RE.finditer(text)]
    if offsets[-1] != len(text):
        offsets.append(len(text))
    return offsets


def _protected_ranges(body):
    offsets = _line_offsets(body)
    protected = []
    for token in _SCAN_MD.parse(body):
        if token.type not in {"fence", "code_block"} or not token.map:
            continue
        start_line, end_line = token.map
        start = offsets[start_line]
        end = offsets[end_line] if end_line < len(offsets) else len(body)
        protected.append((start, end))
    return protected


def _in_protected_range(index, protected):
    return any(start <= index < end for start, end in protected)


def _scan_private_markers(body):
    # No marker can end after the last "-->". Stopping there keeps the search
    # linear when a page repeats "<!-- private" without closing the comment.
    limit = body.rfind("-->") + 3
    if limit < 3:
        return []
    protected = _protected_ranges(body)
    markers = []
    for pattern, kind in ((PRIVATE_OPEN_RE, "open"), (PRIVATE_CLOSE_RE, "close")):
        for match in pattern.finditer(body, 0, limit):
            if _in_protected_range(match.start(), protected):
                continue
            markers.append((match.start(), match.end(), kind))
    markers.sort(key=lambda item: item[0])
    return markers


def _split_frontmatter_raw(content):
    """Split frontmatter WITHOUT re-serializing it, so band stripping never
    changes the bytes outside the bands (keeps 3-way merges clean).

    Fails closed: a leading ``---`` that is really a horizontal rule (the
    block is not a YAML mapping) or a block that contains a private marker is
    treated as body, so bands there are still found and stripped."""
    match = _RAW_FRONTMATTER_RE.match(content)
    if not match:
        return "", content
    prefix = content[:match.end()]
    if "-->" in prefix and (PRIVATE_OPEN_RE.search(prefix) or PRIVATE_CLOSE_RE.search(prefix)):
        return "", content
    inner = _LINE_BREAK_RE.split(prefix, maxsplit=1)[1] if _LINE_BREAK_RE.search(prefix) else ""
    inner = re.sub(r"(?:^|\r?\n|\r)(?:---|\.\.\.)[ \t]*(?:\r?\n|\r)?\Z", "", inner)
    try:
        import yaml
        parsed = yaml.safe_load(inner) if inner.strip() else {}
    except Exception:
        return "", content
    if not isinstance(parsed, dict):
        return "", content
    return prefix, content[match.end():]


def has_private_bands(content):
    if not content:
        return False
    _, body = _split_frontmatter_raw(content)
    return any(kind == "open" for _, _, kind in _scan_private_markers(body))


def marker_audience(marker):
    """Usernames an open marker shares its band with (empty = owner only)."""
    match = _SHARED_OPEN_RE.fullmatch(marker)
    return frozenset(re.findall(r"@([\w-]+)", match.group(1))) if match else frozenset()


def _bands(body):
    """(start, end, inner_start, inner_end, audience) of each band in ``body``;
    start/end include the markers. An unclosed band runs to the end."""
    bands = []
    current = None
    for m_start, m_end, kind in _scan_private_markers(body):
        if kind == "open":
            audience = marker_audience(body[m_start:m_end])
            if current is None:
                current = (m_start, m_end, audience)
            else:
                current = (current[0], current[1], current[2] & audience)
        elif current is not None:
            bands.append((current[0], m_end, current[1], m_start, current[2]))
            current = None
    if current is not None:
        bands.append((current[0], len(body), current[1], len(body), current[2]))
    return bands


def _band_spans(body):
    return [(band[0], band[1]) for band in _bands(body)]


def band_inventory(content):
    """Counter of (audience, text without whitespace) for every band: what a
    non-owner write must leave intact (app/private_bands.py)."""
    _, body = _split_frontmatter_raw(content or "")
    return Counter((band[4], "".join(body[band[2]:band[3]].split())) for band in _bands(body))


def describe_bands(content):
    """Bands for the owner's editor dialog, so the browser never parses
    markers itself. Offsets into ``content`` count UTF-16 units, as JavaScript
    does. ``damaged``: unclosed, or holding a second open marker."""
    prefix, body = _split_frontmatter_raw(content or "")
    opens = [start for start, _, kind in _scan_private_markers(body) if kind == "open"]

    def at(index):
        return len((prefix + body[:index]).encode("utf-16-le", "surrogatepass")) // 2
    return [{
        "start": at(start), "end": at(end), "inner_start": at(inner_start), "inner_end": at(inner_end),
        "people": sorted(audience),
        "damaged": inner_end == end or any(inner_start <= pos < inner_end for pos in opens),
    } for start, end, inner_start, inner_end, audience in _bands(body)]


def shared_view(content, username):
    """READ-ONLY markdown for a non-owner some bands are shared with: their
    bands kept inside plain ``<!-- private -->`` markers (the other names are
    not disclosed), every other band removed. None when nothing is shared, so
    callers keep using the stripped content. The caller must already have
    checked that ``username`` can read the page. Never feed this to an editor,
    a suggestion, an index or an LLM prompt."""
    if not content or not username:
        return None
    prefix, body = _split_frontmatter_raw(content)
    bands = _bands(body)
    if not any(username in band[4] for band in bands):
        return None
    out = []
    cursor = 0
    for start, end, inner_start, inner_end, audience in bands:
        out.append(body[cursor:start])
        if username in audience:
            out.append("<!-- private -->" + body[inner_start:inner_end] + "<!-- /private -->")
        cursor = end
    out.append(body[cursor:])
    return prefix + "".join(out)


def strip_private_bands(content):
    """Remove every private band (markers included). Frontmatter bytes are
    preserved verbatim. Unclosed band = stripped to end of file."""
    if not content:
        return content
    frontmatter_prefix, body = _split_frontmatter_raw(content)
    spans = _band_spans(body)
    if not spans:
        return content

    result = []
    cursor = 0
    for start, end in spans:
        result.append(body[cursor:start])
        cursor = end
    result.append(body[cursor:])
    return frontmatter_prefix + "".join(result)


def content_for_viewer(content, *, viewer_is_owner):
    """Return content exactly as stored for the wiki owner, band-stripped for
    everyone else (ACL grantees, public-edit editors and people a band is
    shared with included; the reader adds shared bands through shared_view).

    This is THE choke point: no route may hand repo content to a non-owner
    (response, template, LLM prompt, proposal row, diff, index) without going
    through here. Raises if stripping fails — callers must never fall back to
    the raw content (fail closed)."""
    if content is None or viewer_is_owner:
        return content
    return strip_private_bands(content)


def band_wikilink_targets(content):
    """Wikilink targets that occur ONLY inside private bands (not elsewhere in
    the public part of the page)."""
    all_targets = set(extract_wikilinks(content or ""))
    if not all_targets:
        return set()
    public_targets = set(extract_wikilinks(strip_private_bands(content)))
    return all_targets - public_targets


# Encrypted sections (wikihub-vha, docs/encrypted-sections.md): a fenced block
# holding one line of JSON ciphertext. Encryption happens in the browser; the
# server never has the passphrase or the text.
ENCRYPTED_FENCE_INFO = "wikihub-encrypted"
_ENCRYPTED_OPEN_RE = re.compile(r"^```" + ENCRYPTED_FENCE_INFO + r"[ \t]*\r?\n", re.MULTILINE)
_ENCRYPTED_CLOSE_RE = re.compile(r"^```[ \t]*$", re.MULTILINE)
_B64URL_RE = re.compile(r"[A-Za-z0-9_-]+")


def parse_encrypted_block(text):
    """The validated v1 fields of an encrypted section, or None when the text
    is not one (it then renders as an ordinary code block)."""
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or data.get("v") != 1:
        return None
    if type(data.get("iter")) is not int or not 100_000 <= data["iter"] <= 5_000_000:
        return None
    for key in ("salt", "iv", "ct"):
        if not isinstance(data.get(key), str) or not _B64URL_RE.fullmatch(data[key]):
            return None
    hint = data.get("hint", "")
    if not isinstance(hint, str):
        return None
    block = {"v": 1, "iter": data["iter"], "salt": data["salt"], "iv": data["iv"], "ct": data["ct"]}
    if hint:
        block["hint"] = hint[:80]
    return block


def strip_encrypted_blocks(content):
    """Drop encrypted sections from text headed for excerpts and search."""
    if not content:
        return content
    out = []
    pos = 0
    # Without a close, no later opening has one either: stop (linear time).
    while (start := _ENCRYPTED_OPEN_RE.search(content, pos)) and (end := _ENCRYPTED_CLOSE_RE.search(content, start.end())):
        out.append(content[pos:start.start()])
        pos = end.end()
    return "".join(out) + content[pos:]
