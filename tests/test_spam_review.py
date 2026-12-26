"""Single-process integration tests on a fresh disposable PostgreSQL database."""
import json
import os
import sys
import tempfile
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from sqlalchemy.engine import make_url

import psycopg2
from psycopg2 import sql
from flask_wtf.csrf import generate_csrf

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class PrivateReview(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        url = os.environ["WORKER_TEST_DATABASE_URL"]
        dbname = "wikihub_spam_test_" + uuid.uuid4().hex[:12]
        owner = psycopg2.connect(url)
        owner.autocommit = True
        cls.addClassCleanup(owner.close)
        with owner.cursor() as cur:
            cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(dbname)))

        def cleanup():
            with owner.cursor() as cur:
                cur.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(dbname)))

        cls.addClassCleanup(cleanup)
        repos = tempfile.TemporaryDirectory()
        cls.addClassCleanup(repos.cleanup)
        os.environ.update(DATABASE_URL=make_url(url).set(database=dbname).render_as_string(hide_password=False),
                          REPOS_DIR=repos.name, SECRET_KEY="private-test-only", SESSION_COOKIE_SECURE="0")
        from app import create_app, db
        from config import Config
        from app.git_backend import init_wiki_repo
        from app.models import User, Wiki

        class Pilot(Config):
            PRIVATE_SPAM_REVIEW = True
            SHARED_RATE_LIMITS_IN_TESTS = True
            TESTING = True

        assert make_url(Config.SQLALCHEMY_DATABASE_URI).database == dbname
        normal = create_app()
        with normal.app_context():
            assert db.engine.url.database == dbname
            assert all(r.endpoint != "spam_review.report" for r in normal.url_map.iter_rules())
            db.engine.dispose()
        cls.app = create_app(Pilot)
        cls.db = db

        @cls.app.get("/test-only/token")
        def token():
            return generate_csrf()

        with cls.app.app_context():
            users = [User(username=name, trusted=(name == "writer")) for name in
                     ["writer", "reader", "editor", "other", "barred"]]
            db.session.add_all(users)
            db.session.flush()
            cls.ids = {u.username: u.id for u in users}
            cls.app.config["SPAM_REVIEW_EDITOR_IDS"] = {cls.ids["editor"]}
            wiki = Wiki(owner_id=users[0].id, slug="example")
            db.session.add(wiki)
            db.session.commit()
            cls.wiki = wiki.id
            init_wiki_repo("writer", "example")

        def dispose():
            with cls.app.app_context():
                db.session.remove()
                db.engine.dispose()

        cls.addClassCleanup(dispose)

    def setUp(self):
        from app.models import Page, RateLimitBucket
        from app.spam_review import ReportCase
        from app.git_sync import sync_page_to_repo, regenerate_public_mirror
        from app.wiki_ops import update_page_metadata
        with self.app.app_context():
            db = self.db
            ReportCase.query.delete()
            RateLimitBucket.query.delete()
            path = self._testMethodName + ".md"
            text = "---\nvisibility: public\n---\n# Example\n[Guide](https://guide.invalid)"
            page = Page(wiki_id=self.wiki, path=path, visibility="public")
            update_page_metadata(page, text)
            db.session.add(page)
            db.session.commit()
            self.payload = dict(page_id=page.id, revision=page.content_hash)
            sync_page_to_repo("writer", "example", path, text)
            regenerate_public_mirror("writer", "example")

    def post(self, actor="reader", action="report", payload=None, csrf=True):
        client = self.app.test_client()
        if actor:
            with client.session_transaction() as session:
                session["_user_id"] = str(self.ids[actor])
                session["_fresh"] = True
        headers = {"X-CSRFToken": client.get("/test-only/token").text} if csrf else {}
        return client.post("/review/spam/" + action, headers=headers,
                           json=self.payload if payload is None else payload)

    def queue(self):
        response = self.post("editor", "queue", {})
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response.headers["Cache-Control"])
        return response.json["items"]

    def test_access_and_generic_receipts(self):
        from app.models import User, utcnow
        from app.spam_review import ReportCase
        self.assertEqual(self.post(csrf=False).status_code, 400)
        self.assertEqual(self.post(None).status_code, 401)
        self.assertEqual(self.post("reader", "queue").status_code, 403)
        with self.app.app_context():
            self.db.session.get(User, self.ids["barred"]).suspended_at = utcnow()
            self.db.session.commit()
        self.assertEqual(self.post("barred").status_code, 401)
        for data in [dict(self.payload, page_id=2147483647), dict(self.payload, revision="0"*64),
                     dict(self.payload, note="PRIVATE-MARKER")]:
            reply = self.post(payload=data)
            self.assertEqual((reply.status_code, reply.json), (202, {"received": True}))
        with self.app.app_context():
            self.assertEqual(ReportCase.query.count(), 0)

    def test_parallel_duplicates_and_brigades(self):
        from app.spam_review import Reporter, ReportCase
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(self.post, ["reader", "other"] * 4))
        self.assertTrue(all(r.status_code == 202 and r.json == {"received": True} for r in results))
        with self.app.app_context():
            case = ReportCase.query.one()
            self.assertEqual(Reporter.query.count(), 2)
            self.assertEqual(case.expires_at - case.opened_at, timedelta(days=7))
            expiry = case.expires_at
        self.post()
        with self.app.app_context():
            self.assertEqual(ReportCase.query.one().expires_at, expiry)
        self.assertEqual(len(self.queue()), 1)
        self.assertEqual(set(self.queue()[0]), {"case_id", "page_id", "revision", "hint", "expires_at"})

    def test_quota_before_target_lookup(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            replies = list(pool.map(lambda _: self.post(payload={}), range(10)))
        self.assertEqual(len(replies), 10)
        self.assertEqual(self.post().json, {"received": True})
        self.assertEqual(self.queue(), [])
        self.post("other")
        self.assertEqual(len(self.queue()), 1)

    def test_public_state_and_decision(self):
        from app.discovery import discoverable_wiki_ids
        from app.models import CurationJudgement, Page
        from app.spam_review import ReportCase

        def snapshot():
            client = self.app.test_client()
            public = client.get("/api/v1/curation")
            self.assertEqual(public.status_code, 200)
            self.assertNotIn(b"PRIVATE-MARKER", public.data)
            html = client.get("/@writer/example/" + self._testMethodName)
            self.assertEqual(html.status_code, 200)
            self.assertNotIn(b"PRIVATE-MARKER", html.data)
            self.assertNotIn(b"curation-notice", html.data)
            self.assertNotIn(b"wikihub:curation", html.data)
            self.assertIn(b"https://guide.invalid", html.data)
            with self.app.app_context():
                page = self.db.session.get(Page, self.payload["page_id"])
                return (html.headers.get("X-Robots-Tag"), public.json["judgements"], CurationJudgement.query.count(),
                        discoverable_wiki_ids(), page.visibility, page.content_hash,
                        str(page.search_vector), page.updated_at)

        before = snapshot()
        self.assertIn(self.wiki, before[3])
        self.post()
        self.assertEqual(before, snapshot())
        case = self.queue()[0]
        data = dict(case_id=case["case_id"], revision=case["revision"], outcome="permitted")
        self.assertEqual(self.post("reader", "decide", data).status_code, 403)
        self.assertEqual(self.post("editor", "decide", data).status_code, 200)
        self.assertEqual(self.post("editor", "decide", data).status_code, 409)
        self.post("other")
        self.assertEqual(self.queue(), [])
        self.assertEqual(before, snapshot())
        with self.app.app_context():
            row = ReportCase.query.one()
            self.assertEqual((row.outcome, row.editor_id), ("permitted", self.ids["editor"]))
            self.assertIsNotNone(row.decided_at)

    def test_conflicts_and_suspension(self):
        from app.models import User, utcnow
        self.post("editor")
        case = self.queue()[0]
        decision = dict(case_id=case["case_id"], revision=case["revision"], outcome="reviewed")
        self.assertEqual(self.post("editor", "decide", decision).status_code, 409)
        with self.app.app_context():
            self.db.session.get(User, self.ids["writer"]).suspended_at = utcnow()
            self.db.session.commit()
        try:
            self.assertEqual(self.queue(), [])
        finally:
            with self.app.app_context():
                self.db.session.get(User, self.ids["writer"]).suspended_at = None
                self.db.session.commit()

    def test_missing_and_mismatched_mirror(self):
        from unittest.mock import patch
        for blob in [None, "PRIVATE-MARKER"]:
            with patch("app.spam_review.read_file_for_viewer", return_value=blob) as read:
                self.assertEqual(self.post().status_code, 202)
                self.assertTrue(read.call_args.kwargs["public"])
                self.assertFalse(read.call_args.kwargs["viewer_is_owner"])
        self.assertEqual(self.queue(), [])

    def test_withdrawn_page_and_revision(self):
        from app.models import Page
        self.post()
        case = self.queue()[0]
        decision = dict(case_id=case["case_id"], revision=case["revision"], outcome="reviewed")
        for visibility, revision in [("private", case["revision"]), ("unlisted", case["revision"]),
                                     ("public", "a"*64)]:
            with self.app.app_context():
                page = self.db.session.get(Page, case["page_id"])
                page.visibility, page.content_hash = visibility, revision
                self.db.session.commit()
            self.assertEqual(self.queue(), [])
            self.assertEqual(self.post("editor", "decide", decision).status_code, 409)

    def test_expiry_and_purge(self):
        from app.models import utcnow
        from app.spam_review import ReportCase, Reporter
        self.post()
        with self.app.app_context():
            ReportCase.query.one().expires_at = utcnow()
            self.db.session.commit()
        self.post("other")
        self.assertEqual(self.queue(), [])
        runner = self.app.test_cli_runner()
        result = runner.invoke(args=["spam_review", "purge"])
        self.assertIn("dry run", result.output)
        with self.app.app_context():
            self.assertEqual(Reporter.query.count(), 1)
        result = runner.invoke(args=["spam_review", "purge", "--execute"])
        self.assertEqual(result.exit_code, 0, result.output)
        with self.app.app_context():
            self.assertEqual((ReportCase.query.count(), Reporter.query.count()), (0, 0))

    def test_labeled_examples(self):
        from app.spam_review import link_hint
        fixture = Path(__file__).with_name("spam_report_cases.json")
        results = {}
        for case in json.loads(fixture.read_text()):
            flagged = link_hint(case["body"], case["recent"]) == "repeated-links"
            review = case["label"] == "review"
            result = "tp" if flagged and review else "fp" if flagged else "fn" if review else "tn"
            results.setdefault(case["publisher"], []).append(result)
        self.assertEqual(results, {"new": ["tp", "tn", "fp"], "established": ["tp", "tn", "fn"]})


if __name__ == "__main__":
    unittest.main()
