"""Link extraction must ignore multi-line or oversized `[[...]]` captures.

`[[` inside code or prose used to be captured across newlines into a
kilobytes-long target_path, which exceeds the btree row limit of
ix_wikilinks_unresolved_target_path and aborted the whole write/reindex.
"""
from app.content_utils import MAX_WIKILINK_TARGET_BYTES, extract_wikilinks


def test_normal_links_are_extracted():
    content = "See [[notes/one]] and [[Two|label]] and [[three.md]]."
    assert extract_wikilinks(content) == ["notes/one", "Two", "three.md"]


def test_multiline_capture_is_ignored():
    content = "Use `[[note` in the composer.\n\nMore prose\nwith a later ]] closing, then [[real]]."
    assert extract_wikilinks(content) == ["real"]


def test_oversized_target_is_ignored():
    long_target = "x" * (MAX_WIKILINK_TARGET_BYTES + 1)
    assert extract_wikilinks(f"[[{long_target}]] [[ok]]") == ["ok"]
    at_limit = "y" * MAX_WIKILINK_TARGET_BYTES
    assert extract_wikilinks(f"[[{at_limit}]]") == [at_limit]


def test_limit_is_in_bytes_not_characters():
    # 4-byte characters: 300 of them is 1200 bytes, over the limit.
    assert extract_wikilinks("[[" + "\U0001F600" * 300 + "]]") == []


def test_scanners_match_the_old_patterns_in_linear_time():
    import random
    import re
    import time
    from app.content_utils import (
        _iter_wikilinks, describe_bands, rewrite_wikilinks, strip_encrypted_blocks, strip_private_bands)
    link = re.compile(r"\[\[([^\]|]+)(\|([^\]]+))?\]\]")
    block = re.compile(r"^```wikihub-encrypted[ \t]*\r?\n.*?^```[ \t]*$", re.MULTILINE | re.DOTALL)
    rng = random.Random(7)
    for _ in range(20000):
        text = "".join(rng.choice("[[]]|a \n") for _ in range(rng.randrange(24)))
        assert list(_iter_wikilinks(text)) == [
            (m.start(), m.end(), m.group(1), m.group(3)) for m in link.finditer(text)], repr(text)
        text = "".join(rng.choice(["```wikihub-encrypted\n", "```", "\n", "x", " "]) for _ in range(rng.randrange(12)))
        assert strip_encrypted_blocks(text) == block.sub("", text), repr(text)
    assert rewrite_wikilinks("[[a]] [[a|x]] [[b]] [[a.md]]", {"a", "a.md"}, "n/c.md") == "[[n/c]] [[n/c|x]] [[b]] [[n/c.md]]"
    started = time.monotonic()
    for unit in ("[", "[[a|", "<!-- private ", "<!-- private @a ", "```wikihub-encrypted\nx\n"):
        text = unit * (100_000 // len(unit))
        for scan in (extract_wikilinks, describe_bands, strip_private_bands, strip_encrypted_blocks):
            scan(text)
    assert time.monotonic() - started < 30, "a scanner is no longer linear"


def test_nul_in_target_is_ignored():
    assert extract_wikilinks("[[bad\x00target]] [[good]]") == ["good"]
