"""Single-process integration tests on a fresh disposable PostgreSQL database."""
import json
import os
import re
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


class SyntheticPlacement(unittest.TestCase):
    def test_labeled_pairs(self):
        from spam_placement import compare_placement, current_placement
        from app.spam_review import link_hint

        cases = json.loads(Path(__file__).with_name("spam_placement_cases.json").read_text())
        results = {}
        for case in cases:
            signal = compare_placement(case["before"], case["after"])
            with self.subTest(case=case["case"]):
                self.assertIn(signal, ("changed", "no_signal"))
                self.assertEqual(compare_placement(case["after"], case["after"]), "no_signal")
            baseline = link_hint(case["after"], recent_pages=1) == "repeated-links"
            control = current_placement(case["after"])
            group = results.setdefault((case["publisher"], case["label"]), [0, 0, 0, 0])
            group[0] += 1
            group[1] += baseline
            group[2] += control == "present"
            group[3] += signal == "changed"
        # Each row counts examples, current hints, matched controls and pair signals.
        self.assertEqual(results, {
            ("new", "review"): [3, 1, 2, 2], ("established", "review"): [3, 1, 2, 2],
            ("new", "allowed"): [3, 2, 0, 0], ("established", "allowed"): [3, 3, 2, 1],
        })

    def test_missing_or_incomplete_pairs_abstain(self):
        from spam_placement import compare_placement
        for missing in (None, "", " ", "# Heading only", "x" * 16385):
            self.assertEqual(compare_placement(missing, "Example"), "insufficient")
            self.assertEqual(compare_placement("Example", missing), "insufficient")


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
        from app.spam_review import ReportCase, public_revision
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
            self.payload = dict(page_id=page.id, revision=public_revision(page, text.encode()))
            self.initial_hash = page.content_hash
            sync_page_to_repo("writer", "example", path, text)
            regenerate_public_mirror("writer", "example")

    def post(self, actor="reader", action="report", payload=None, csrf=True):
        client = self.app.test_client()
        if actor:
            with client.session_transaction() as session:
                session["_user_id"] = str(self.ids[actor])
                session["_fresh"] = True
        if payload is None:
            payload = self.payload
        if action == "report" and set(payload) == {"page_id", "revision"}:
            from app.spam_review import _signer
            with self.app.app_context():
                signer = _signer(self.ids.get(actor, 0), payload["page_id"])
                payload = dict(page_id=payload["page_id"], token=signer.dumps(payload["revision"]))
        headers = {"X-CSRFToken": client.get("/test-only/token").text} if csrf else {}
        return client.post("/review/spam/" + action, headers=headers,
                           json=payload)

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
        self.assertEqual(self.post("reader", "queue").status_code, 404)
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

    def test_reader_action_is_bound_to_account_page_and_time(self):
        from unittest.mock import patch
        from app.spam_review import ReportCase
        from app.models import Page

        def read_as(actor):
            client = self.app.test_client()
            if actor:
                with client.session_transaction() as session:
                    session["_user_id"] = str(self.ids[actor])
                    session["_fresh"] = True
            return client.get("/@writer/example/" + self._testMethodName)

        for actor in (None, "writer"):
            self.assertNotIn(b"data-report-token", read_as(actor).data)
        html = read_as("reader")
        self.assertEqual(html.status_code, 200)
        self.assertIn("private", html.headers["Cache-Control"])
        self.assertNotIn(b"analytics.ideaflow.app", html.data)
        token = re.search(rb'data-report-token="([^"]+)"', html.data)[1].decode()
        data = dict(page_id=self.payload["page_id"], token=token)
        self.assertEqual(self.post("other", payload=data).status_code, 202)
        self.assertEqual(self.post("writer").status_code, 202)
        self.post(payload=dict(data, page_id=123456))
        self.post(payload=dict(data, token=token + "bad"))
        with patch("itsdangerous.timed.TimestampSigner.get_timestamp", return_value=4102444800):
            self.assertEqual(self.post(payload=data).status_code, 202)
        with self.app.app_context():
            self.assertEqual(ReportCase.query.count(), 0)
        self.assertEqual(self.post(payload=data).status_code, 202)
        self.assertEqual(len(self.queue()), 1)
        with self.app.app_context():
            self.db.session.get(Page, data["page_id"]).visibility = "private"
            self.db.session.commit()
        self.assertNotIn(b"data-report-token", read_as("reader").data)

    def test_editor_shell_and_revocation(self):
        from unittest.mock import patch
        self.post()
        client = self.app.test_client()
        path = "/review/spam/"
        self.assertEqual(client.get(path).status_code, 404)
        with client.session_transaction() as session:
            session["_user_id"] = str(self.ids["editor"])
            session["_fresh"] = True
        shell = client.get(path)
        self.assertEqual(shell.status_code, 200)
        self.assertIn("no-store", shell.headers["Cache-Control"])
        self.assertIn("frame-ancestors 'none'", shell.headers["Content-Security-Policy"])
        self.assertEqual(shell.headers["Referrer-Policy"], "no-referrer")
        for marker in ("analytics", "guide.invalid", "case_id", self.payload["revision"]):
            self.assertNotIn(marker, shell.text)
        token = re.search(r'name="csrf-token" content="([^"]+)"', shell.text)[1]
        headers = {"X-CSRFToken": token}
        case = client.post(path + "queue", json={}, headers=headers).json["items"][0]
        key = dict(case_id=case["case_id"], revision=case["revision"])
        self.assertNotEqual(key["revision"], self.payload["revision"])
        self.assertEqual(client.post(path + "preview", json=key).status_code, 400)
        with patch.dict(self.app.config, SPAM_REVIEW_EDITOR_IDS=set()):
            self.assertEqual(client.get(path).status_code, 404)
            for action in ("queue", "preview", "decide"):
                self.assertEqual(client.post(path + action, json=key, headers=headers).status_code, 404)

    def test_preview_filters_and_rechecks(self):
        body = ("Read\u202e this\u200b <img src=/test>\n<!-- private -->SecretCanary<!-- /private -->\n"
                + chr(96)*3 + "wikihub-encrypted\nHiddenCanary\n" + chr(96)*3 + "\n" + "a"*17000)
        self.replace_page(body)
        self.post()
        case = self.queue()[0]
        key = dict(case_id=case["case_id"], revision=case["revision"])
        response = self.post("editor", "preview", key)
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertTrue(response.json["truncated"])
        self.assertIn("Read[U+202E] this[U+200B]", response.json["text"])
        self.assertNotIn("Canary", response.text)
        self.assertNotIn("visibility:", response.text)
        self.replace_page("Changed")
        self.assertEqual(self.post("editor", "preview", key).status_code, 409)
        self.assertEqual(self.post("editor", "decide", dict(key, outcome="reviewed")).status_code, 409)

    def test_two_editors_cannot_share_keys_or_overwrite(self):
        from unittest.mock import patch
        self.post()
        with patch.dict(self.app.config, SPAM_REVIEW_EDITOR_IDS=set(self.ids.values())):
            self.assertEqual(self.post("writer", "queue", {}).json["items"], [])
            self.assertEqual(self.post("reader", "queue", {}).json["items"], [])

            def key(actor):
                case = self.post(actor, "queue", {}).json["items"][0]
                return dict(case_id=case["case_id"], revision=case["revision"])

            first, second = key("editor"), key("other")
            self.assertEqual(self.post("other", "preview", first).status_code, 409)
            with ThreadPoolExecutor(max_workers=2) as pool:
                replies = [pool.submit(self.post, actor, "decide", dict(ref, outcome="permitted"))
                           for actor, ref in (("editor", first), ("other", second))]
                self.assertEqual(sorted(r.result().status_code for r in replies), [200, 409])
            self.assertEqual(self.post("editor", "preview", first).status_code, 409)

    def test_empty_batch_keeps_cursor(self):
        from app.models import utcnow
        from app.spam_review import ReportCase
        with self.app.app_context():
            for i in range(25):
                self.db.session.add(ReportCase(page_id=999999, wiki_id=self.wiki, revision=f"{i:064x}",
                                               opened_at=utcnow(), expires_at=utcnow()+timedelta(days=1)))
            self.db.session.commit()
        self.post()
        first = self.post("editor", "queue", {}).json
        self.assertEqual(first["items"], [])
        self.assertIsNotNone(first["after"])
        second = self.post("editor", "queue", {"after": first["after"]}).json
        self.assertEqual(len(second["items"]), 1)
        self.assertIsNone(second["after"])

    def test_valid_intake_has_one_statement_shape_and_receipt(self):
        from sqlalchemy import event
        from app.models import utcnow
        from app.spam_review import Reporter, ReportCase

        statements = []

        def capture(conn, cursor, statement, parameters, context, executemany):
            if "private_spam_" in statement:
                statements.append(" ".join(statement.split()))  # Never record parameters.

        def submit(actor):
            statements.clear()
            response = self.post(actor)
            headers = sorted((name.lower(), value) for name, value in response.headers
                             if name.lower() not in ("date", "set-cookie"))
            return tuple(statements), response.status_code, response.data, headers

        with self.app.app_context():
            engine = self.db.engine
        event.listen(engine, "before_cursor_execute", capture)
        self.addCleanup(event.remove, engine, "before_cursor_execute", capture)
        first = submit("reader")
        shape, status, body, _ = first
        self.assertEqual((status, json.loads(body)), (202, {"received": True}))
        self.assertEqual([s.split()[0] for s in shape], ["INSERT", "SELECT", "INSERT"])
        self.assertTrue(shape[0].startswith("INSERT INTO private_spam_cases"))
        self.assertTrue(shape[2].startswith("INSERT INTO private_spam_reporters"))
        with self.app.app_context():
            original = ReportCase.query.one()
            expiry = original.expires_at
            first_id = original.id
        self.assertEqual(submit("reader"), first)
        self.assertEqual(submit("other"), first)
        case = self.queue()[0]
        decision = dict(case_id=case["case_id"], revision=case["revision"], outcome="permitted")
        self.assertEqual(self.post("editor", "decide", decision).status_code, 200)
        self.assertEqual(submit("editor"), first)
        with self.app.app_context():
            row = ReportCase.query.one()
            self.assertEqual((row.expires_at, row.outcome, Reporter.query.count()), (expiry, "permitted", 2))

        self.replace_page("A different public revision")
        self.assertEqual(submit("reader"), first)
        with self.app.app_context():
            row = ReportCase.query.filter_by(revision=self.payload["revision"]).one()
            self.assertEqual(row.id, first_id + 1)  # Duplicates did not consume visible IDs.
            row.expires_at = expired = utcnow()
            self.db.session.commit()
        self.assertEqual(submit("other"), first)
        with self.app.app_context():
            row = ReportCase.query.filter_by(revision=self.payload["revision"]).one()
            self.assertEqual((row.expires_at, Reporter.query.count()), (expired, 3))

    def test_editor_report_and_decision_serialize_in_either_order(self):
        from threading import Event
        from flask import request
        from sqlalchemy import event
        from app.spam_review import Reporter, ReportCase, _key

        with self.app.app_context():
            engine = self.db.engine

        def race(first, second, decision):
            # Pause after the leader has locked the page. Let the second
            # connection reach its locking read before releasing the leader.
            locked, competing = Event(), Event()
            backends = {}
            writes = {"report": "INSERT INTO private_spam_cases", "decide": "UPDATE private_spam_cases"}

            def coordinate(conn, cursor, statement, parameters, context, executemany):
                action = request.path.rsplit("/", 1)[-1]
                if action == first and statement.startswith(writes[first]):
                    backends[first] = cursor.connection.get_backend_pid()
                    locked.set()
                    self.assertTrue(competing.wait(10))
                elif action == second and "FOR UPDATE OF pages" in statement:
                    backends[second] = cursor.connection.get_backend_pid()
                    competing.set()

            payloads = {"report": None, "decide": decision}
            event.listen(engine, "before_cursor_execute", coordinate)
            try:
                with ThreadPoolExecutor(max_workers=2) as pool:
                    leading = pool.submit(self.post, "editor", first, payloads[first])
                    self.assertTrue(locked.wait(10))
                    trailing = pool.submit(self.post, "editor", second, payloads[second])
                    replies = {first: leading.result(timeout=15), second: trailing.result(timeout=15)}
            finally:
                event.remove(engine, "before_cursor_execute", coordinate)
            self.assertNotEqual(backends[first], backends[second])
            return replies

        for first, second in (("report", "decide"), ("decide", "report")):
            with self.subTest(first=first):
                self.replace_page("Public revision for " + first)
                self.assertEqual(self.post("reader").status_code, 202)
                case = self.queue()[0]
                decision = dict(case_id=case["case_id"], revision=case["revision"], outcome="reviewed")
                replies = race(first, second, decision)
                self.assertEqual(replies["report"].status_code, 202)
                self.assertEqual(replies["decide"].status_code, 409 if first == "report" else 200)
                with self.app.app_context():
                    row = self.db.session.get(ReportCase, case["case_id"])
                    token = _key(row.id, self.ids["editor"])
                    reported = self.db.session.get(Reporter, (row.id, token)) is not None
                    self.assertEqual(reported, first == "report")
                    self.assertEqual(row.outcome, None if reported else "reviewed")
                    self.assertEqual(row.editor_id, None if reported else self.ids["editor"])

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

    def test_offline_pair_uses_only_verified_public_bodies(self):
        from app.spam_review import _public_page, ReportCase
        from spam_placement import compare_placement

        def capture():
            with self.app.app_context():
                target = _public_page(**self.payload)
                return target[2] if target else None

        baseline = capture()
        links = " ".join(f"[Offer](https://shop.invalid/{i})" for i in range(3))
        fence = chr(96) * 3
        self.replace_page(f"[Guide](https://guide.invalid)\n<!-- private -->{links}<!-- /private -->\n"
                          f"{fence}wikihub-encrypted\n{links}\n{fence}")
        hidden = capture()
        self.assertNotIn("shop.invalid", hidden)
        self.assertEqual(compare_placement(baseline, hidden), "no_signal")
        self.replace_page(links, mirror=False)
        self.assertEqual(compare_placement(hidden, capture()), "insufficient")
        self.replace_page(links)
        self.assertEqual(compare_placement(hidden, capture()), "changed")
        with self.app.app_context():
            self.assertEqual(ReportCase.query.count(), 0)
        self.assertEqual(self.queue(), [])

    def test_anonymous_exports_and_search_order_survive_review(self):
        from app.models import Page
        from app.wiki_ops import update_page_metadata
        from app.git_sync import sync_page_to_repo, regenerate_public_mirror

        self.replace_page("PlacementProbe PlacementProbe\n<!-- private -->SecretCanary<!-- /private -->")
        # Keep the query out of both titles so the repeated body term leads.
        peer = "control.md"
        text = "---\nvisibility: public\n---\nPlacementProbe"
        with self.app.app_context():
            page = Page(wiki_id=self.wiki, path=peer, visibility="public")
            update_page_metadata(page, text)
            self.db.session.add(page)
            self.db.session.commit()
            sync_page_to_repo("writer", "example", peer, text)
            regenerate_public_mirror("writer", "example")

        def snapshot():
            client = self.app.test_client()
            responses = [client.get(url) for url in ("/llms-full.txt", "/@writer/example/llms-full.txt",
                                                     "/api/v1/search?q=PlacementProbe")]
            for response in responses:
                self.assertEqual(response.status_code, 200)
                self.assertIn(self._testMethodName, response.text)
                self.assertNotIn("SecretCanary", response.text)
            self.assertEqual([row["page"] for row in responses[-1].json["results"]],
                             [self._testMethodName + ".md", peer])
            return [response.data for response in responses]

        before = snapshot()
        self.post()
        self.assertEqual(snapshot(), before)
        case = self.queue()[0]
        self.assertNotIn(case["revision"].encode(), b"".join(before))
        decision = dict(case_id=case["case_id"], revision=case["revision"], outcome="reviewed")
        self.assertEqual(self.post("editor", "decide", decision).status_code, 200)
        self.assertEqual(snapshot(), before)

    def test_embedding_input_stays_public_through_review(self):
        from unittest.mock import Mock
        from app.spam_review import Reporter, ReportCase

        # Offline consumer of the anonymous page API. Capture exactly what a
        # title + content embedder receives. Never call a model or reuse a cache.
        embed = Mock()
        path = "/api/v1/wikis/writer/example/pages/" + self._testMethodName + ".md"

        def ingest():
            response = self.app.test_client().get(path, headers={"Cache-Control": "no-cache"})
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("SecretCanary", response.text)
            page = response.json
            self.assertEqual(page["visibility"], "public")
            embed(page["title"] + " " + page["content"])
            return response.data

        self.replace_page("PublicCanary\n<!-- private -->SecretCanary<!-- /private -->")
        initial = ingest()
        self.assertIn("PublicCanary", embed.call_args.args[0])
        self.assertEqual(self.post().status_code, 202)
        case = self.queue()[0]
        with self.app.app_context():
            markers = (case["revision"], ReportCase.query.one().revision, Reporter.query.one().token)
        self.assertEqual(ingest(), initial)
        decision = dict(case_id=case["case_id"], revision=case["revision"], outcome="reviewed")
        self.assertEqual(self.post("editor", "decide", decision).status_code, 200)
        self.assertEqual(ingest(), initial)
        self.assertEqual(embed.call_args_list, [embed.call_args_list[0]] * 3)
        for marker in markers:
            self.assertNotIn(marker.encode(), initial)

        # A real public change must reach the consumer, even after a decision.
        self.replace_page("UpdatedCanary\n<!-- private -->SecretCanary<!-- /private -->")
        self.assertNotEqual(ingest(), initial)
        self.assertEqual(embed.call_count, 4)
        self.assertIn("UpdatedCanary", embed.call_args.args[0])
        self.assertNotEqual(embed.call_args, embed.call_args_list[0])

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
        self.assertEqual(self.post("reader", "decide", data).status_code, 404)
        self.assertEqual(self.post("editor", "decide", data).status_code, 200)
        self.assertEqual(self.post("editor", "decide", data).status_code, 200)
        self.assertEqual(self.post("editor", "decide", dict(data, outcome="reviewed")).status_code, 409)
        self.post("other")
        self.assertEqual(self.queue(), [])
        self.assertEqual(before, snapshot())
        with self.app.app_context():
            row = ReportCase.query.one()
            self.assertEqual((row.outcome, row.editor_id), ("permitted", self.ids["editor"]))
            self.assertIsNotNone(row.decided_at)

    def test_conflicts_and_suspension(self):
        from app.models import User, utcnow
        self.post()
        case = self.queue()[0]
        self.post("editor")
        self.assertEqual(self.queue(), [])
        self.assertEqual(self.post("editor", "preview", dict(case_id=case["case_id"],
                                                           revision=case["revision"])).status_code, 409)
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

    def replace_page(self, body, *, mirror=True):
        from app.models import Page
        from app.content_utils import strip_private_bands
        from app.git_sync import sync_page_to_repo, regenerate_public_mirror
        from app.spam_review import public_revision
        from app.wiki_ops import update_page_metadata
        text = "---\nvisibility: public\n---\n# Example\n" + body
        with self.app.app_context():
            page = self.db.session.get(Page, self.payload["page_id"])
            sync_page_to_repo("writer", "example", page.path, text)
            update_page_metadata(page, text)
            self.db.session.commit()
            if mirror:
                regenerate_public_mirror("writer", "example")
            self.payload["revision"] = public_revision(page, strip_private_bands(text).encode())
            return page.content_hash

    def test_private_sections_cannot_affect_triage(self):
        from unittest.mock import patch
        from app.spam_review import ReportCase, link_hint
        from app.models import Page
        private = "SecretCanary " + "https://hidden.invalid/deal " * 4
        for start, end in [
            ("<!-- private -->", "<!-- /private -->"),
            ("<!-- private @editor -->", "<!-- /private -->"),
            ("<!-- private -->\n<!-- private @reader -->", "<!-- /private -->"),
            ("<!-- private -->", ""),
        ]:
            raw = self.replace_page(f"PublicCanary\n{start}\n{private}\n{end}")
            self.assertNotEqual(raw, self.payload["revision"])
            self.assertEqual(self.post().status_code, 202)
            with patch("app.spam_review.link_hint", wraps=link_hint) as hint:
                items = self.queue()
                self.assertEqual(len(items), 1)
                self.assertEqual(items[0]["hint"], "manual")
                self.assertIn("PublicCanary", hint.call_args.args[0])
                self.assertNotIn("SecretCanary", hint.call_args.args[0])
                self.assertNotIn("hidden.invalid", hint.call_args.args[0])
            self.assertNotIn(raw, json.dumps(items))
            with self.app.app_context():
                row = ReportCase.query.one()
                self.assertEqual(row.revision, self.payload["revision"])
                page = self.db.session.get(Page, row.page_id)
                self.assertNotIn("secretcanary", str(page.search_vector).lower())
                self.assertNotIn("SecretCanary", page.excerpt)
        client = self.app.test_client()
        search = client.get("/api/v1/search?q=SecretCanary")
        self.assertEqual(search.status_code, 200)
        self.assertEqual(search.json["results"], [])
        for path in ["/api/v1/curation", "/llms-full.txt", "/@writer/example/" + self._testMethodName]:
            response = client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertNotIn(b"SecretCanary", response.data)

    def test_hidden_edit_keeps_case_but_public_edit_invalidates_it(self):
        from app.spam_review import ReportCase
        first = self.replace_page("Read this\n<!-- private -->first<!-- /private -->")
        self.post(payload=dict(self.payload, revision=first))
        with self.app.app_context():
            self.assertEqual(ReportCase.query.count(), 0)
        self.post()
        initial = self.queue()[0]
        second = self.replace_page("Read this\n<!-- private -->second<!-- /private -->")
        self.assertNotEqual(first, second)
        self.assertEqual(self.queue(), [initial])
        self.replace_page("Read this too\n<!-- private -->second<!-- /private -->", mirror=False)
        self.assertEqual(self.queue(), [])
        self.assertEqual(self.post().status_code, 202)
        self.replace_page("Read this too\n<!-- private -->second<!-- /private -->")
        self.assertEqual(self.queue(), [])
        data = dict(case_id=initial["case_id"], revision=initial["revision"], outcome="reviewed")
        self.assertEqual(self.post("editor", "decide", data).status_code, 409)

    def test_missing_and_mismatched_mirror(self):
        from unittest.mock import patch
        from app.spam_review import _git_bytes
        import subprocess
        with patch("app.spam_review._git_bytes", side_effect=subprocess.CalledProcessError(1, "git")):
            self.assertEqual(self.post().status_code, 202)

        def stale(repo, *args):
            return b"PRIVATE-MARKER" if repo.endswith("-public.git") else _git_bytes(repo, *args)
        with patch("app.spam_review._git_bytes", side_effect=stale):
            self.assertEqual(self.post().status_code, 202)
        self.assertEqual(self.queue(), [])

    def test_changed_head_prevents_decision(self):
        from unittest.mock import patch
        from app.spam_review import _head_commit
        self.post()
        case = self.queue()[0]
        data = dict(case_id=case["case_id"], revision=case["revision"], outcome="reviewed")
        seen = set()

        def changed(repo):
            if repo in seen:
                return "different"
            seen.add(repo)
            return _head_commit(repo)
        with patch("app.spam_review._head_commit", side_effect=changed):
            self.assertEqual(self.post("editor", "decide", data).status_code, 409)
        self.assertEqual(self.queue(), [case])

    def test_encrypted_blocks_and_literal_marker(self):
        block = chr(96) * 3
        self.replace_page(f"{block}wikihub-encrypted\n" + "https://hidden.invalid/ " * 4 + f"\n{block}")
        self.post()
        self.assertEqual(self.queue()[0]["hint"], "manual")
        self.replace_page(f"{block}\n<!-- private -->\n{block}")
        self.post()
        self.assertEqual(self.queue(), [])

    def test_withdrawn_page_and_revision(self):
        from app.models import Page
        self.post()
        case = self.queue()[0]
        decision = dict(case_id=case["case_id"], revision=case["revision"], outcome="reviewed")
        for visibility, revision in [("private", self.initial_hash), ("unlisted", self.initial_hash),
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
