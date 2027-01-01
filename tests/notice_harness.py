"""Synthetic, ordered, single-page replay. No delivery or persistent storage."""

from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256

from app.content_utils import content_for_viewer
from app.notice_policy import NEGATIVE, Receipt, Revision, _latest, _utc, project


@dataclass(frozen=True)
class SearchChange:
    revision: Revision
    search_last: bool
    at: datetime


class Pilot:
    def __init__(self, page_id, policy):
        self.page_id = page_id
        self.policy = policy
        self._seq = self._through = self._generation = 0
        self._event = self._revision = self._time = None
        self._items = []
        self._withdrawn = set()
        self._receipts = {}
        self._changes = []
        self._last = self._blocked = False
        self.review_queue = set()

    @property
    def current(self):
        return self._revision if not self._blocked and self._seq == self._through else None

    def _clock(self, now):
        if self._time is not None and _utc(now) < self._time:
            raise ValueError("Clock moved backwards")
        self._time = _utc(now)

    def _search(self, active, now):
        if self._last != active:
            self._changes.append(SearchChange(self._revision, active, now))
            self._last = active

    def observe(self, seq, owner_id, path, source, mirror, now, *, visible=True, restore=False):
        """Replay a complete, sequenced public snapshot, including restore events."""
        # Refuse reads until every observed sequence number has been verified.
        self._blocked = True
        if type(seq) is not int or seq < 1:
            raise ValueError("Expected a positive sequence")
        self._through = max(self._through, seq)
        if seq not in (self._seq, self._seq + 1):
            raise ValueError("Unexpected sequence")
        self._clock(now)
        if (type(visible) is not bool or type(restore) is not bool
                or not isinstance(path, str) or not path
                or type(owner_id) is not int or owner_id < 1):
            raise ValueError("Invalid page snapshot")
        digest = None
        if visible:
            if (not isinstance(source, str) or not isinstance(mirror, str)
                    or content_for_viewer(source, viewer_is_owner=False) != mirror):
                raise ValueError("Unverified public snapshot")
            digest = sha256(mirror.encode()).hexdigest()
        # Hidden snapshots retain neither source, path nor digest.
        identity = (owner_id, path if visible else None, digest)
        event = (identity, restore)
        if seq == self._seq:
            if self._event != event:
                raise ValueError("Conflicting replay")
            # A valid retry cannot clear an outstanding gap.
            self._blocked = False
            return self.current
        if not self._event or self._event[0] != identity or restore:
            generation = self._generation + 1
            new = Revision(self.page_id, owner_id, digest, generation) if visible else None
            if self._revision is not None:
                self.review_queue.update(item.key for item in self._eligible(now))
                self._search(False, now)
            self._revision = new
            self._generation = generation
        self._event, self._seq = event, seq
        self._blocked = False
        return self.current

    def _eligible(self, now):
        return (item for item in _latest(self._items)
                if item.key.revision == self._revision and item.policy == self.policy
                and item.created_at <= now < item.review_at
                and not any(k.public_id == item.key.public_id and k.version >= item.key.version
                            for k in self._withdrawn))

    def assess(self, item):
        if item.key.revision != self.current or item.policy != self.policy:
            raise ValueError("Expected the current public revision and policy")
        self._clock(item.created_at)
        self._items.append(item)

    def notify(self, key, surface, now):
        """Acknowledge a proposed effect in the test outbox. Never grant it."""
        self._clock(now)
        item = next((i for i in self._eligible(now) if i.key == key), None)
        if (not self.current or not item or surface not in ("banner", "search_last")
                or (surface == "search_last" and item.reason not in NEGATIVE)):
            raise ValueError("Invalid notice request")
        return self._receipts.setdefault((key, surface), Receipt(key, self.policy, surface, now))

    def outbox(self, owner_id):
        """Simulate a private read for a fixture owner, without an auth service."""
        if type(owner_id) is not int:
            return ()
        receipts = (r for r in self._receipts.values() if r.key.revision.owner_id == owner_id)
        changes = (c for c in self._changes if c.revision.owner_id == owner_id)
        return tuple(sorted((*receipts, *changes), key=lambda entry: entry.at))

    def preview(self, now, *, decisions=(), public_reasons=(), withdrawn=(), evidence=(), attestations=()):
        self._clock(now)
        self._withdrawn.update(withdrawn)
        if self.current is None:
            return ()
        notices = project(self._items, self.current, now, visible=True, policy=self.policy,
                          decisions=decisions, receipts=self._receipts.values(),
                          public_reasons=public_reasons, withdrawn=self._withdrawn,
                          evidence=evidence, attestations=attestations)
        self._search(any(n.search_last for n in notices), now)
        return notices
