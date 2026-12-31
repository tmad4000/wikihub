"""Offline policy for revision-specific notices. No routes, storage or enforcement.

Inputs are verified, immutable source records from the synthetic harness. A
future adapter must supply the full version history, current public revision,
permissions and conflict-checked attestations. Never ingest private reports.
"""

import re
from dataclasses import dataclass
from datetime import datetime, timedelta


NEGATIVE = frozenset({"promotional", "affiliate_farm", "automated_link_placement",
                      "low_quality", "off_topic"})
POSITIVE = frozenset({"featured", "official", "editor_pick"})
SPAM_REASONS = frozenset({"promotional", "affiliate_farm", "automated_link_placement"})
REPEATED_LINKS = "The same destination appears more than once."


def _utc(value):
    if not isinstance(value, datetime) or value.utcoffset() != timedelta(0):
        raise ValueError("Use UTC timestamps")
    return value


def _identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", value):
        raise ValueError("Expected a source-issued identifier")


@dataclass(frozen=True)
class Revision:
    page_id: int
    owner_id: int
    public_digest: str
    generation: int

    def __post_init__(self):
        if any(type(v) is not int or v < 1 for v in (self.page_id, self.owner_id, self.generation)):
            raise ValueError("Invalid page, owner or public generation")
        if not re.fullmatch("[0-9a-f]{64}", self.public_digest):
            raise ValueError("Expected the digest of the verified public body")


@dataclass(frozen=True)
class Key:
    public_id: str
    version: int
    revision: Revision

    def __post_init__(self):
        _identifier(self.public_id)
        if type(self.version) is not int or self.version < 1 or not isinstance(self.revision, Revision):
            raise ValueError("Expected a versioned page revision")


@dataclass(frozen=True)
class Assessment:
    key: Key
    curator: str
    reason: str
    policy: str
    created_at: datetime
    review_at: datetime
    expires_at: datetime
    possible_spam: bool = False

    def __post_init__(self):
        if not isinstance(self.key, Key):
            raise ValueError("A page revision is required")
        _identifier(self.curator)
        _identifier(self.policy)
        if self.reason not in NEGATIVE | POSITIVE:
            raise ValueError("Unknown reason")
        if type(self.possible_spam) is not bool or (self.possible_spam and self.reason not in SPAM_REASONS):
            raise ValueError("Incompatible finding")
        start = _utc(self.created_at)
        review = _utc(self.review_at)
        end = _utc(self.expires_at)
        if not (start < review <= end <= start + timedelta(days=30)
                and review <= start + timedelta(days=14)):
            raise ValueError("Invalid review window")


@dataclass(frozen=True)
class Attestation:
    key: Key
    reviewer: str

    def __post_init__(self):
        _identifier(self.reviewer)


@dataclass(frozen=True)
class Evidence:
    key: Key
    code: str
    public: bool


@dataclass(frozen=True)
class Receipt:
    """Private test outbox acknowledgement for the owner in key.revision."""
    key: Key
    policy: str
    surface: str
    at: datetime

    def __post_init__(self):
        _utc(self.at)


@dataclass(frozen=True)
class Decision:
    """Affirmative local policy decision for exactly one surface."""
    key: Key
    policy: str
    surface: str
    at: datetime

    def __post_init__(self):
        _utc(self.at)


@dataclass(frozen=True)
class Notice:
    public_id: str
    version: int
    public_generation: int
    curator: str
    reason: str
    finding: str
    policy: str
    review_at: datetime
    expires_at: datetime
    review_basis: str
    evidence: tuple[str, ...]
    search_last: bool
    review_url: str = "/curation#reply"


def _latest(assessments):
    # Choose versions before checking eligibility. An ended, edited or
    # disputed latest version must never cause a fallback to its predecessor.
    versions = {}
    for item in assessments:
        by_version = versions.setdefault(item.key.public_id, {})
        by_version.setdefault(item.key.version, set()).add(item)
    for public_id in sorted(versions):
        history = versions[public_id]
        current = history[max(history)]
        if len(current) == 1:
            yield next(iter(current))


def project(assessments, current, now, *, visible, policy, public_reasons=(),
            decisions=(), receipts=(),
            evidence=(), attestations=(), withdrawn=()):
    """Compute hypothetical notices from one trusted snapshot. Never apply them."""
    _utc(now)
    if visible is not True or not isinstance(current, Revision):
        return ()
    allowed = set(public_reasons)
    # Keep a withdrawal floor even if an older snapshot omits the ended record.
    ended = {}
    for key in withdrawn:
        ended[key.public_id] = max(ended.get(key.public_id, 0), key.version)
    acknowledged = {}
    for receipt in receipts:
        if isinstance(receipt, Receipt) and receipt.policy == policy:
            acknowledged.setdefault((receipt.key, receipt.surface), []).append(receipt.at)
    approved = {}
    for decision in decisions:
        if isinstance(decision, Decision) and decision.policy == policy and decision.at <= now:
            approved.setdefault((decision.key, decision.surface), []).append(decision.at)
    reviewed = {(a.key, a.reviewer) for a in attestations}
    shareable = {e.key for e in evidence if e.public is True and e.code == "repeated-links"}

    def authorized(item, surface):
        pair = (item.key, surface)
        return any(item.created_at <= sent < decided
                   for sent in acknowledged.get(pair, ())
                   for decided in approved.get(pair, ()))

    notices = []
    for item in _latest(assessments):
        key = item.key
        if (key.revision != current or key.version <= ended.get(key.public_id, 0)
                or key not in allowed or item.policy != policy
                or not item.created_at <= now < item.review_at
                or not authorized(item, "banner")):
            continue
        negative = item.reason in NEGATIVE
        independent = any(k == key and who.casefold() != item.curator.casefold() for k, who in reviewed)
        notices.append(Notice(
            public_id=key.public_id, version=key.version, public_generation=current.generation,
            curator=item.curator, reason=item.reason, policy=item.policy,
            finding="Possible spam" if item.possible_spam else "Editorial opinion",
            review_at=item.review_at, expires_at=item.expires_at,
            review_basis="independent" if independent else "single",
            evidence=(REPEATED_LINKS,) if key in shareable else (),
            search_last=negative and authorized(item, "search_last"),
        ))
    return tuple(notices)
