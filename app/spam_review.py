"""Opt-in private intake. No judgment, discovery or publication writes."""

import hashlib
import hmac
import re
import subprocess
from contextlib import ExitStack
from collections import Counter
from datetime import timedelta
from urllib.parse import urlsplit

import click
from flask import Blueprint, current_app, jsonify, render_template, request
from flask_login import current_user
from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy import func, literal, select
from sqlalchemy.dialects.postgresql import insert

from app import db, rate_limit
from app.discovery import DISCOVERABLE_VISIBILITIES
from app.acl import resolve_visibility
from app.content_utils import content_for_viewer, parse_markdown_document, strip_encrypted_blocks
from app.git_sync import _git_bytes, _head_commit, _repo_path, _repo_write_lock
from app.wiki_ops import load_acl_rules
from app.models import Page, User, Wiki, utcnow
from app.page_utils import content_page_path_filter, is_content_page_path

review_bp = Blueprint("spam_review", __name__, url_prefix="/review/spam")
LINK = re.compile(r"https?://[^\s)\]>\"'<]+", re.IGNORECASE)


class ReportCase(db.Model):
    __tablename__ = "private_spam_cases"
    id = db.Column(db.BigInteger, primary_key=True)
    page_id = db.Column(db.Integer, nullable=False)
    wiki_id = db.Column(db.Integer, nullable=False)
    revision = db.Column(db.String(64), nullable=False)
    opened_at = db.Column(db.DateTime(timezone=True), nullable=False)
    expires_at = db.Column(db.DateTime(timezone=True), nullable=False, index=True)
    # A single terminal decision is the audit record. No free text.
    outcome = db.Column(db.String(24))
    editor_id = db.Column(db.Integer)
    decided_at = db.Column(db.DateTime(timezone=True))
    __table_args__ = (db.UniqueConstraint("wiki_id", "page_id", "revision"),)


class Reporter(db.Model):
    __tablename__ = "private_spam_reporters"
    case_id = db.Column(db.BigInteger, db.ForeignKey("private_spam_cases.id", ondelete="CASCADE"),
                        primary_key=True)
    token = db.Column(db.String(64), primary_key=True)


def _key(scope, actor):
    secret = current_app.config["SECRET_KEY"]
    if isinstance(secret, str):
        secret = secret.encode()
    return hmac.new(secret, f"spam-review:{scope}:{actor}".encode(), "sha256").hexdigest()


def link_hint(text, recent_pages):
    """A hint for editors only. Never include hosts, excerpts or counts in output."""
    hosts = Counter()
    for link in LINK.findall(text[:16384]):
        try:
            host = urlsplit(link).hostname
        except ValueError:
            continue
        if host:
            hosts[host.rstrip(".")] += 1
    repeated = max(hosts.values(), default=0)
    if repeated >= 3 or (repeated >= 2 and recent_pages >= 10):
        return "repeated-links"
    return "manual"


def public_revision(page, public_bytes):
    """Bind review to exactly the public mirror bytes, even for privileged readers."""
    key = _key("public-revision", f"{page.wiki_id}:{page.id}")
    return hmac.new(key.encode(), public_bytes, "sha256").hexdigest()


def _signer(actor, page_id):
    return URLSafeTimedSerializer(current_app.secret_key, salt=f"report:v1:{actor}:{page_id}")


def report_token(page, displayed):
    """Issue a short-lived action only for the public version the reader saw."""
    if not current_user.is_authenticated or current_user.id == page.wiki.owner_id:
        return None
    revision = public_revision(page, displayed.encode())
    if _public_page(page.id, revision) is None:
        return None
    return _signer(current_user.id, page.id).dumps(revision)


def _verified_text(page, wiki, owner, revision, locks):
    # Writers take the page lock first, then both repository locks through commit.
    # Git pushes can bypass those locks, so also pin and recheck the two heads.
    source = _repo_path(owner.username, wiki.slug)
    mirror = _repo_path(owner.username, wiki.slug, public=True)
    try:
        if locks is not None:
            locks.enter_context(_repo_write_lock(source))
            locks.enter_context(_repo_write_lock(mirror))
        heads = _head_commit(source), _head_commit(mirror)
        if not all(heads):
            return None
        raw = _git_bytes(source, "cat-file", "blob", f"{heads[0]}:{page.path}")
        if hashlib.sha256(raw).hexdigest() != page.content_hash:
            return None
        # Only the independently fetched mirror may supply classifier input.
        public = _git_bytes(mirror, "cat-file", "blob", f"{heads[1]}:{page.path}")
        expected = content_for_viewer(raw.decode(), viewer_is_owner=False)
        if expected.encode() != public or re.search(rb"<!--\s*/?\s*private\b", public, re.I):
            return None
        text = public.decode()
        metadata, body = parse_markdown_document(text)
        rules = load_acl_rules(owner.username, wiki.slug)
        if resolve_visibility(page.path, rules, metadata.get("visibility")) not in DISCOVERABLE_VISIBILITIES:
            return None
        if heads != (_head_commit(source), _head_commit(mirror)):
            return None
        if not hmac.compare_digest(public_revision(page, public), revision):
            return None
        body = strip_encrypted_blocks(body)
        if "wikihub-encrypted" in body.casefold():
            return None
        return body
    except (OSError, ValueError, TypeError, subprocess.CalledProcessError):
        # The normal response cannot distinguish unavailable content from a stale report.
        return None


def _public_page(page_id, revision, *, locks=None):
    query = (db.session.query(Page, Wiki, User)
             .join(Wiki, Page.wiki_id == Wiki.id).join(User, Wiki.owner_id == User.id)
             .filter(Page.id == page_id,
                     Page.visibility.in_(DISCOVERABLE_VISIBILITIES), User.suspended_at.is_(None)))
    if locks is not None:
        query = query.with_for_update(of=Page)
    row = query.one_or_none()
    if not row:
        return None
    page, wiki, owner = row
    if not is_content_page_path(page.path) or not page.path.endswith(".md"):
        return None
    text = _verified_text(page, wiki, owner, revision, locks)
    if text is None:
        return None
    return page, wiki, text


@review_bp.before_request
def _session():
    if not current_app.testing or not current_app.config.get("PRIVATE_SPAM_REVIEW"):
        return jsonify(error="not_found"), 404
    signed_in = current_user.is_authenticated and not current_user.is_suspended
    if request.endpoint == "spam_review.report":
        if not signed_in:
            return jsonify(error="sign_in_required"), 401
    elif not signed_in or current_user.id not in current_app.config.get("SPAM_REVIEW_EDITOR_IDS", ()):
        return jsonify(error="not_found"), 404
    request.max_content_length = 2048


@review_bp.after_request
def _private(response):
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Content-Security-Policy"] = (
        "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
    )
    response.vary.add("Cookie")
    return response


@review_bp.post("/report")
def report():
    actor = current_user.id
    # Count all attempts before looking up the page. This shared bucket commits separately.
    allowed, _ = rate_limit.hit("spam:" + _key("quota", actor), 10, 3600)
    data = request.get_json(silent=True)
    receipt = jsonify(received=True), 202
    if not allowed or not isinstance(data, dict) or set(data) != {"page_id", "token"}:
        return receipt
    page_id, token = data["page_id"], data["token"]
    if type(page_id) is not int or not 0 < page_id <= 2147483647 or not isinstance(token, str):
        return receipt
    try:
        revision = _signer(actor, page_id).loads(token, max_age=900)
    except (BadData, ValueError):
        return receipt
    if not isinstance(revision, str) or not re.fullmatch("[0-9a-f]{64}", revision):
        return receipt
    with ExitStack() as locks:
        target = _public_page(page_id, revision, locks=locks)
        if target is None or target[1].owner_id == actor:
            return receipt
        page, wiki, _ = target
        now = utcnow()
        _record_attempt(wiki.id, page.id, revision, actor, now)
        db.session.commit()
    return receipt


def _record_attempt(wiki_id, page_id, revision, actor, now):
    """Keep the same three statements for every verified, eligible target.

    The caller holds the page lock. Avoid an UPDATE or a conflicting case
    lock here: a reviewer can already hold NO KEY UPDATE while waiting for
    the page. A reporter FK check takes a compatible KEY SHARE lock.
    """
    cases = ReportCase.__table__
    reporters = Reporter.__table__
    key = dict(wiki_id=wiki_id, page_id=page_id, revision=revision)
    lookup = select(cases.c.id).filter_by(**key)
    # Skip sequence allocation on duplicates. A gap per attempt would let
    # editors infer report volume from the queue cursor.
    candidate = select(literal(wiki_id), literal(page_id), literal(revision),
                       literal(now), literal(now + timedelta(days=7))).where(~lookup.exists())
    db.session.execute(insert(cases).from_select(
        ["wiki_id", "page_id", "revision", "opened_at", "expires_at"], candidate
    ).on_conflict_do_nothing(index_elements=list(key)))

    # READ COMMITTED takes a fresh snapshot. An expired case can disappear
    # during purge. A missing ID still follows the same empty insert path.
    case_id = db.session.scalar(lookup)
    token = _key(case_id, actor)
    pending = select(cases.c.id, literal(token)).where(
        cases.c.id == literal(case_id, type_=cases.c.id.type),
        cases.c.outcome.is_(None),
        cases.c.expires_at > func.clock_timestamp(),
    )
    db.session.execute(insert(reporters).from_select(
        ["case_id", "token"], pending
    ).on_conflict_do_nothing())


@review_bp.get("/")
def editor():
    return render_template("spam_review.html")


def _editor_revision(case):
    return _key(f"review:{case.id}:{case.revision}", current_user.id)


def _eligible(case, *, locks=None):
    target = _public_page(case.page_id, case.revision, locks=locks)
    if not target or target[1].id != case.wiki_id or target[1].owner_id == current_user.id:
        return None
    if case.expires_at <= utcnow() or db.session.get(Reporter, (case.id, _key(case.id, current_user.id))):
        return None
    return target


@review_bp.post("/queue")
def queue():
    data = request.get_json(silent=True)
    after = data.get("after", 0) if isinstance(data, dict) else 0
    if type(after) is not int or not 0 <= after < 2**63:
        return jsonify(error="bad_cursor"), 400
    now = utcnow()
    cases = (ReportCase.query.filter(ReportCase.id > after, ReportCase.outcome.is_(None),
                                     ReportCase.expires_at > now)
             .order_by(ReportCase.id).limit(26).all())
    items = []
    for case in cases[:25]:
        target = _eligible(case)
        if not target:
            continue
        page, wiki, text = target
        recent = (Page.query.filter(Page.wiki_id == wiki.id, Page.created_at > now - timedelta(days=1),
                                    Page.visibility.in_(DISCOVERABLE_VISIBILITIES),
                                    content_page_path_filter(Page.path)).limit(10).count())
        items.append(dict(case_id=case.id, page_id=page.id, revision=_editor_revision(case),
                          hint=link_hint(text, recent), expires_at=case.expires_at.isoformat()))
    return jsonify(items=items, after=cases[24].id if len(cases) > 25 else None)


@review_bp.post("/preview")
@review_bp.post("/decide", defaults={"deciding": True})
def review_case(deciding=False):
    data = request.get_json(silent=True)
    fields = {"case_id", "revision"}
    if deciding:
        fields.add("outcome")
    if (not isinstance(data, dict) or set(data) != fields or
            type(data["case_id"]) is not int or not 0 < data["case_id"] < 2**63 or
            not isinstance(data["revision"], str) or not re.fullmatch("[0-9a-f]{64}", data["revision"]) or
            (deciding and data["outcome"] not in ("permitted", "insufficient", "reviewed"))):
        return jsonify(error="invalid_request"), 400
    # Serialize preview and decision against other reviews. The non-key lock
    # permits reporter FK checks. Recheck conflicts after taking the page lock.
    case = (ReportCase.query.filter_by(id=data["case_id"])
            .with_for_update(key_share=True).one_or_none())
    unavailable = jsonify(error="unavailable"), 409
    if not case or not hmac.compare_digest(_editor_revision(case), data["revision"]):
        return unavailable
    with ExitStack() as locks:
        target = _eligible(case, locks=locks)
        if not target:
            return unavailable
        if case.outcome:
            # Only an exact replay by the committing editor can recover a lost receipt.
            if deciding and case.editor_id == current_user.id and case.outcome == data["outcome"]:
                return jsonify(recorded=True)
            return unavailable
        if not deciding:
            text = target[2]
            limit = 16384
            excerpt = re.sub(r"[\u061c\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]",
                             lambda m: f"[U+{ord(m[0]):04X}]", text[:limit])
            return jsonify(text=excerpt, truncated=len(text) > limit)
        case.outcome = data["outcome"]
        case.editor_id = current_user.id
        case.decided_at = utcnow()
        db.session.commit()
        return jsonify(recorded=True)


@review_bp.cli.command("purge")
@click.option("--execute", is_flag=True)
def purge(execute):
    """Delete expired cases and their private reporter tokens after seven days."""
    old = ReportCase.query.filter(ReportCase.expires_at <= utcnow())
    if execute:
        count = old.delete(synchronize_session=False)
        db.session.commit()
    else:
        count = old.count()
    click.echo(f"{count} expired cases ({'removed' if execute else 'dry run'})")
