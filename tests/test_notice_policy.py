import dataclasses
import json
import pathlib
import sys
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone

sys.path.append(str(pathlib.Path(__file__).resolve().parents[1] / "app"))

from notice_policy import (  # noqa: E402
    Assessment, Attestation, Decision, Evidence, Key, Receipt, Revision, project)

T0 = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
NOW = T0 + timedelta(days=1)
HOUR = timedelta(hours=1)
REV = Revision(746251, 918273, "a" * 64, 1)
KEY = Key("opinion-1", 1, REV)
BASE = Assessment(KEY, "editor-a", "promotional", "pilot-v1", T0,
                  T0 + timedelta(days=14), T0 + timedelta(days=30))


def pair(key=KEY, surface="banner"):
    return (Decision(key, "pilot-v1", surface, T0 + 2 * HOUR),
            Receipt(key, "pilot-v1", surface, T0 + HOUR))


def run(items=(BASE,), current=REV, now=NOW, pairs=None, visible=True, policy="pilot-v1", **kwargs):
    pairs = [pair()] if pairs is None else pairs
    kwargs.setdefault("public_reasons", [item.key for item in items])
    return project(items, current, now, visible=visible, policy=policy,
                   decisions=[d for d, _ in pairs],
                   receipts=[r for _, r in pairs], **kwargs)


class NoticePolicyTest(unittest.TestCase):
    def test_basic_notice(self):
        result = run()
        self.assertIsInstance(result, tuple)
        self.assertEqual(len(result), 1)
        notice = result[0]
        self.assertEqual(
            (notice.public_id, notice.version, notice.curator, notice.reason),
            ("opinion-1", 1, "editor-a", "promotional"))
        self.assertEqual(notice.review_basis, "single")
        self.assertEqual(notice.evidence, ())
        self.assertIs(notice.search_last, False)
        self.assertEqual(notice.review_url, "/curation#reply")
        self.assertEqual(notice.review_at, BASE.review_at)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            notice.reason = "official"

    def test_finding_requires_an_explicit_assessment(self):
        self.assertEqual(run()[0].finding, "Editorial opinion")
        probable = replace(BASE, possible_spam=True)
        self.assertEqual(run([probable])[0].finding, "Possible spam")
        with self.assertRaises(ValueError):
            replace(probable, reason="official")
        self.assertEqual(run(policy="retired-policy"), ())

    def test_no_fallback_to_an_older_version(self):
        newer = replace(BASE, key=replace(KEY, version=2))
        both = [BASE, newer]
        self.assertEqual(run(both), ())  # No fresh receipt or decision.
        pairs = [pair(), pair(newer.key)]
        self.assertEqual(run(both, pairs=pairs)[0].version, 2)
        self.assertEqual(run(both, pairs=pairs, withdrawn=[newer.key]), ())
        self.assertEqual(run(both, pairs=pairs, withdrawn=[KEY])[0].version, 2)
        conflict = replace(newer, curator="other")
        self.assertEqual(run([*both, conflict], pairs=pairs), ())
        self.assertEqual(run([BASE, BASE]), run())

    def test_review_deadline_and_visibility(self):
        self.assertEqual(run(now=BASE.review_at), ())
        self.assertEqual(run(now=BASE.review_at - timedelta(seconds=1)), run())
        self.assertEqual(run(current=None), ())
        self.assertEqual(run(visible=None), ())
        self.assertEqual(run(visible="false"), ())
        self.assertEqual(run(attestations=[Attestation(KEY, "EDITOR-A")]), run())

    def test_invalid_assessments_rejected(self):
        naive = T0.replace(tzinfo=None)
        cases = (
            {"reason": "unknown-reason"},
            {"created_at": naive},
            {"review_at": naive + timedelta(days=1)},
            {"expires_at": naive + timedelta(days=20)},
            {"review_at": T0 + timedelta(days=14, seconds=1)},
            {"expires_at": T0 + timedelta(days=30, seconds=1)},
            {"expires_at": T0 + timedelta(days=13)},
        )
        for change in cases:
            with self.subTest(change=change), self.assertRaises(ValueError):
                replace(BASE, **change)

    def test_only_exact_current_revision_matches(self):
        changes = ({"generation": 2}, {"owner_id": 918274},
                   {"page_id": 746252}, {"public_digest": "b" * 64})
        for change in changes:  # generation 2 has restored, identical bytes
            with self.subTest(change=change):
                self.assertEqual(run(current=replace(REV, **change)), ())

    def test_expired_hidden_and_withdrawn(self):
        self.assertEqual(run(now=BASE.expires_at + HOUR), ())
        self.assertEqual(run(visible=False), ())
        self.assertEqual(run(withdrawn=[KEY]), ())
        self.assertEqual(run(withdrawn=[replace(KEY, version=2)]), ())

    def test_decision_and_receipt_are_both_required(self):
        decision, receipt = pair()
        context = dict(visible=True, policy="pilot-v1", public_reasons=[KEY])
        self.assertEqual(project([BASE], REV, NOW, **context), ())
        self.assertEqual(project([BASE], REV, NOW, **context, decisions=[decision]), ())
        self.assertEqual(project([BASE], REV, NOW, **context, receipts=[receipt]), ())

    def test_mismatched_or_mistimed_pairs_block(self):
        decision, receipt = pair()
        cases = {
            "decision policy": (replace(decision, policy="other"), receipt),
            "receipt policy": (decision, replace(receipt, policy="other")),
            "receipt surface": (decision, replace(receipt, surface="search_last")),
            "other version": pair(replace(KEY, version=2)),
            "other opinion": pair(replace(KEY, public_id="opinion-2")),
            "before creation": (decision, replace(receipt, at=T0 - HOUR)),
            "simultaneous": (decision, replace(receipt, at=decision.at)),
            "after decision": (decision, replace(receipt, at=decision.at + HOUR)),
            "future decision": (replace(decision, at=NOW + HOUR), receipt),
        }
        for name, bad in cases.items():
            with self.subTest(name):
                self.assertEqual(run(pairs=[bad]), ())
        at_bounds = (replace(decision, at=NOW), replace(receipt, at=T0))
        self.assertEqual(len(run(pairs=[at_bounds])), 1)

    def test_surfaces_are_independent(self):
        banner, search = pair(), pair(surface="search_last")
        self.assertIs(run(pairs=[banner, search])[0].search_last, True)
        self.assertEqual(run(pairs=[search]), ())
        for partial in ((search[0], banner[1]), (banner[0], search[1])):
            notice = run(pairs=[banner, partial])[0]
            self.assertIs(notice.search_last, False)
        positive = replace(BASE, reason="official")
        notice = run([positive], pairs=[banner, search])[0]
        self.assertIs(notice.search_last, False)

    def test_review_basis_needs_distinct_reviewer_on_same_key(self):
        cases = ((KEY, "editor-a", "single"), (KEY, "editor-b", "independent"),
                 (replace(KEY, version=2), "editor-b", "single"))
        for key, reviewer, expected in cases:
            with self.subTest(key=key, reviewer=reviewer):
                notice = run(attestations=[Attestation(key, reviewer)])[0]
                self.assertEqual(notice.review_basis, expected)

    def test_separate_permission_for_reason_and_evidence(self):
        good = Evidence(KEY, "repeated-links", True)
        self.assertEqual(run(public_reasons=[], evidence=[good]), ())
        self.assertEqual(run(public_reasons=[replace(KEY, version=2)]), ())
        self.assertEqual(run(evidence=[replace(good, public=False)]), run())
        self.assertEqual(run(evidence=[good, good]), run(evidence=[good]))

    def test_outbox_receipt_cannot_authorize_its_own_effect(self):
        _, receipt = pair()
        self.assertEqual(run(pairs=[(replace(receipt, at=NOW), receipt)]), ())

    def test_only_safe_evidence_is_exposed(self):
        good = Evidence(KEY, "repeated-links", True)
        bad = [replace(good, public=False), replace(good, code="private-note"),
               replace(good, key=replace(KEY, version=2))]
        self.assertEqual(run(evidence=bad)[0].evidence, ())
        labels = run(evidence=[*bad, good])[0].evidence
        self.assertEqual(len(labels), 1)
        self.assertNotIn("private-note", labels)

    def test_serialization_omits_internal_identity(self):
        data = dataclasses.asdict(run()[0])
        self.assertEqual(set(data), {
            "public_id", "version", "curator", "reason", "review_basis",
            "evidence", "search_last", "review_url", "review_at",
            "public_generation", "expires_at", "policy", "finding"})
        text = json.dumps(data, default=str)
        for secret in (REV.page_id, REV.owner_id, REV.public_digest):
            self.assertNotIn(str(secret), text)

    def test_conflicts_are_kept_in_stable_order(self):
        key2 = replace(KEY, public_id="opinion-2")
        positive = replace(BASE, key=key2, curator="editor-b", reason="official")
        items, pairs = [BASE, positive], [pair(), pair(key2)]
        result = run(items, pairs=pairs)
        self.assertEqual([(n.public_id, n.reason) for n in result],
                         [("opinion-1", "promotional"), ("opinion-2", "official")])
        self.assertEqual(run(items[::-1], pairs=pairs[::-1]), result)


if __name__ == "__main__":
    unittest.main()
