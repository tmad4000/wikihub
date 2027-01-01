"""Exercise the synthetic publisher workflow with literal public mirrors."""

import pathlib
import sys
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from notice_harness import Pilot, SearchChange  # noqa: E402
from app.notice_policy import Assessment, Decision, Key  # noqa: E402

T = datetime(2026, 1, 1, tzinfo=timezone.utc)
H = timedelta(hours=1)


class PilotTest(unittest.TestCase):
    def setUp(self):
        for target in ("socket.socket.connect", "socket.getaddrinfo", "sqlalchemy.engine.Engine.connect",
                       "smtplib.SMTP.sendmail"):
            guard = patch(target, side_effect=AssertionError("Unexpected external operation"))
            self.addCleanup(guard.stop)
            guard.start()
        self.h = Pilot(7, "fixture")

    def opinion(self, name="a", version=1, at=T):
        key = Key(name, version, self.h.current)
        self.h.assess(Assessment(key, "editor", "promotional", "fixture", at,
                                 at + 24 * H, at + 48 * H, possible_spam=True))
        return key

    def authorize(self, key, surface):
        self.h.notify(key, surface, T + H)
        return Decision(key, "fixture", surface, T + 2 * H)

    def active(self):
        self.h.observe(1, 11, "page.md", "A", "A", T)
        key = self.opinion()
        decisions = [self.authorize(key, s) for s in ("banner", "search_last")]
        args = dict(decisions=decisions, public_reasons=[key])
        self.assertTrue(self.h.preview(T + 2 * H, **args)[0].search_last)
        return key, args

    def changes(self):
        return [e.search_last for e in self.h.outbox(11) if isinstance(e, SearchChange)]

    def test_a_b_a_gets_new_generation_each_change(self):
        first = self.h.observe(1, 11, "page.md", "A", "A", T)
        second = self.h.observe(2, 11, "page.md", "B", "B", T)
        third = self.h.observe(3, 11, "page.md", "A", "A", T)
        self.assertEqual([r.generation for r in (first, second, third)], [1, 2, 3])
        self.assertEqual(first.public_digest, third.public_digest)

    def test_gap_holds_until_all_observations_arrive(self):
        self.h.observe(1, 11, "page.md", "A", "A", T)
        with self.assertRaises(ValueError):
            self.h.observe(3, 11, "page.md", "B", "B", T)
        self.assertIsNone(self.h.current)
        self.assertIsNone(self.h.observe(2, 11, "page.md", "B", "B", T))
        fixed = self.h.observe(3, 11, "page.md", "B", "B", T)
        self.assertEqual(fixed.generation, 2)

    def test_same_bytes_restore_advances_once_on_retry(self):
        key, args = self.active()
        for _ in range(2):
            restored = self.h.observe(2, 11, "page.md", "A", "A", T + 3 * H, restore=True)
            self.assertEqual(restored.generation, 2)
            self.assertEqual(self.h.preview(T + 3 * H, **args), ())
        self.assertEqual(self.h.review_queue, {key})
        self.assertEqual(self.changes(), [True, False])

    def test_private_edits_never_change_public_revision(self):
        public = "A\n\n"
        original = self.h.observe(1, 11, "page.md", public, public, T)
        key = self.opinion()
        decision = self.authorize(key, "banner")
        for seq, band in enumerate(("<!-- private -->\nCANARY\n<!-- /private -->\n",
                                    "<!-- private @reader -->\nCANARY\n<!-- /private -->\n",
                                    "\n<!-- private -->\nCANARY"), 2):
            rev = self.h.observe(seq, 11, "page.md", "A\n" + band, public, T + 2 * H)
            self.assertEqual(rev, original)
            notices = self.h.preview(T + 2 * H, public_reasons=[key], decisions=[decision])
            self.assertEqual(len(notices), 1)
            self.assertNotIn("CANARY", repr((vars(self.h), notices)))
        self.assertFalse(self.h.review_queue)
        self.assertEqual(len(self.h.outbox(11)), 1)

    def test_mirror_lag_blocks_reads_and_receipts_without_advancing(self):
        key, args = self.active()
        now = T + 3 * H
        with self.assertRaisesRegex(ValueError, "^Unverified public snapshot$"):
            self.h.observe(2, 11, "page.md", "A", "CANARY", now)
        self.assertFalse(self.h.preview(now, **args))
        with self.assertRaises(ValueError):
            self.h.notify(key, "banner", now)
        self.assertIsNone(self.h.observe(1, 11, "page.md", "A", "A", now))
        self.assertEqual(self.h.observe(2, 11, "page.md", "A", "A", now).generation, 1)
        self.assertTrue(self.h.preview(now, **args))
        self.assertEqual(self.changes(), [True])
        self.assertFalse(self.h.review_queue)

    def test_strip_failure_never_falls_back(self):
        _, args = self.active()
        now = T + 3 * H
        with patch("notice_harness.content_for_viewer", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.h.observe(2, 11, "page.md", "A", "A", now)
        self.assertFalse(self.h.preview(now, **args))

    def test_transfer_isolates_old_outbox_and_requires_fresh_notice(self):
        key, args = self.active()
        now = T + 3 * H
        self.h.observe(2, 12, "page.md", "A", "A", now)
        self.assertEqual(self.h.outbox(12), self.h.outbox(13))
        self.assertEqual(self.changes(), [True, False])
        self.assertEqual(self.h.review_queue, {key})
        self.assertFalse(self.h.preview(now, **args))
        with self.assertRaises(ValueError):
            self.h.notify(key, "banner", now)
        new = self.opinion(version=2, at=now)
        d = Decision(new, "fixture", "banner", now + H)
        self.assertFalse(self.h.preview(now + H, decisions=[d], public_reasons=[new]))
        r = self.h.notify(new, "banner", now + H)
        self.assertEqual(self.h.outbox(12), (r,))
        self.assertNotIn(r, self.h.outbox(11))

    def test_rename_and_visibility_do_not_restore_notices(self):
        key, args = self.active()
        now = T + 3 * H
        renamed = self.h.observe(2, 11, "other.md", "A", "A", now)
        self.assertEqual(renamed.generation, 2)
        later = self.opinion(version=2, at=now)
        self.assertIsNone(self.h.observe(3, 11, "other.md", None, None, now, visible=False))
        self.assertEqual(self.h.review_queue, {key, later})
        self.assertEqual(self.h.observe(4, 11, "other.md", "A", "A", now).generation, 4)
        self.assertFalse(self.h.preview(now, **args))

    def test_search_needs_its_own_prior_notice_and_decision(self):
        self.h.observe(1, 11, "page.md", "A", "A", T)
        key = self.opinion()
        banner = self.authorize(key, "banner")
        search = Decision(key, "fixture", "search_last", T + 2 * H)
        args = dict(decisions=[banner, search], public_reasons=[key])
        self.assertFalse(self.h.preview(T + 2 * H, **args)[0].search_last)
        for i in (3, 4):
            self.h.notify(key, "search_last", T + i * H)
        self.assertEqual(len(self.h.outbox(11)), 2)
        self.assertFalse(self.h.preview(T + 4 * H, **args)[0].search_last)
        self.assertFalse(self.changes())

    def test_only_net_search_transitions_reach_test_owner(self):
        self.h.observe(1, 11, "page.md", "A", "A", T)
        keys = [self.opinion(name) for name in ("a", "b")]
        decisions = [self.authorize(k, s) for k in keys for s in ("banner", "search_last")]
        args = dict(decisions=decisions, public_reasons=keys)
        for i in (2, 3):
            self.assertEqual(len(self.h.preview(T + i * H, **args)), 2)
        self.assertEqual(len(self.h.preview(T + 4 * H, withdrawn=keys[:1], **args)), 1)
        self.assertEqual(self.changes(), [True])
        self.assertEqual(len(self.h.preview(T + 5 * H, **args)), 1)
        self.assertEqual(self.h.preview(T + 24 * H, **args), ())
        self.assertEqual(self.changes(), [True, False])

    def test_edit_queues_only_current_active_versions(self):
        key, args = self.active()
        now = T + 3 * H
        newer = self.opinion(version=2, at=now)
        ended = self.opinion("b", at=now)
        self.h.preview(now, withdrawn=[ended], **args)
        self.h.observe(2, 11, "page.md", "B", "B", now)
        self.assertEqual(self.h.review_queue, {newer})
        self.assertNotIn(key, self.h.review_queue)
        self.assertEqual(self.changes(), [True, False])


if __name__ == "__main__":
    unittest.main()
