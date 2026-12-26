"""Opt-in private intake. No judgment, discovery or publication writes."""

import hashlib
import hmac
import re
from collections import Counter
from datetime import timedelta
from urllib.parse import urlsplit

import click
from flask import Blueprint, current_app, jsonify, request
from flask_login import current_user
from sqlalchemy.dialects.postgresql import insert

from app import db, rate_limit
from app.discovery import DISCOVERABLE_VISIBILITIES
from app.git_sync import read_file_for_viewer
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


def _public_page(page_id, revision, *, lock=False):
    query = (db.session.query(Page, Wiki, User)
             .join(Wiki, Page.wiki_id == Wiki.id).join(User, Wiki.owner_id == User.id)
             .filter(Page.id == page_id, Page.content_hash == revision,
                     Page.visibility.in_(DISCOVERABLE_VISIBILITIES), User.suspended_at.is_(None)))
    if lock:
        query = query.with_for_update(of=Page)
    row = query.one_or_none()
    if not row:
        return None
    page, wiki, owner = row
    if not is_content_page_path(page.path) or not page.path.endswith(".md"):
        return None
    # Skip missing or divergent mirrors, including raw hashes with private bands.
    text = read_file_for_viewer(owner.username, wiki.slug, page.path,
                                viewer_is_owner=False, public=True)
    if text is None or hashlib.sha256(text.encode()).hexdigest() != revision:
        return None
    return page, wiki, text


@review_bp.before_request
def _session():
    if not current_app.testing or not current_app.config.get("PRIVATE_SPAM_REVIEW"):
        return jsonify(error="not_found"), 404
    if not current_user.is_authenticated or current_user.is_suspended:
        return jsonify(error="sign_in_required"), 401
    if request.endpoint != "spam_review.report":
        if current_user.id not in current_app.config.get("SPAM_REVIEW_EDITOR_IDS", ()):
            return jsonify(error="forbidden"), 403
    request.max_content_length = 2048


@review_bp.after_request
def _private(response):
    response.headers["Cache-Control"] = "private, no-store"
    response.vary.add("Cookie")
    return response


@review_bp.post("/report")
def report():
    actor = current_user.id
    # Count all attempts before looking up the page. This shared bucket commits separately.
    allowed, _ = rate_limit.hit("spam:" + _key("quota", actor), 10, 3600)
    data = request.get_json(silent=True)
    receipt = jsonify(received=True), 202
    if not allowed or not isinstance(data, dict) or set(data) != {"page_id", "revision"}:
        return receipt
    page_id, revision = data["page_id"], data["revision"]
    if (type(page_id) is not int or not 0 < page_id <= 2147483647 or
            not isinstance(revision, str) or not re.fullmatch("[0-9a-f]{64}", revision)):
        return receipt
    target = _public_page(page_id, revision, lock=True)
    if target is None:
        return receipt
    page, wiki, _ = target
    now = utcnow()
    case = ReportCase.query.filter_by(wiki_id=wiki.id, page_id=page.id, revision=revision).first()
    if case is None:
        case = ReportCase(wiki_id=wiki.id, page_id=page.id, revision=revision,
                          opened_at=now, expires_at=now + timedelta(days=7))
        db.session.add(case)
        db.session.flush()
    if case.outcome is None and case.expires_at > now:
        db.session.execute(insert(Reporter).values(
            case_id=case.id, token=_key(case.id, actor)).on_conflict_do_nothing())
    db.session.commit()
    return receipt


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
        target = _public_page(case.page_id, case.revision)
        if not target:
            continue
        page, wiki, text = target
        if wiki.id != case.wiki_id:
            continue
        recent = (Page.query.filter(Page.wiki_id == wiki.id, Page.created_at > now - timedelta(days=1),
                                    Page.visibility.in_(DISCOVERABLE_VISIBILITIES),
                                    content_page_path_filter(Page.path)).limit(10).count())
        items.append(dict(case_id=case.id, page_id=page.id, revision=case.revision,
                          hint=link_hint(text, recent), expires_at=case.expires_at.isoformat()))
    return jsonify(items=items, after=cases[24].id if len(cases) > 25 else None)


@review_bp.post("/decide")
def decide():
    data = request.get_json(silent=True)
    if (not isinstance(data, dict) or set(data) != {"case_id", "revision", "outcome"} or
            type(data["case_id"]) is not int or not 0 < data["case_id"] < 2**63 or
            data["outcome"] not in ("permitted", "insufficient", "reviewed")):
        return jsonify(error="invalid_decision"), 400
    # A non-key update lock permits concurrent reporter FK checks. The page
    # lock below serializes intake. Refresh the conflict check after that lock.
    case = (ReportCase.query.filter_by(id=data["case_id"])
            .with_for_update(key_share=True).one_or_none())
    if case and not case.outcome and case.revision == data["revision"]:
        target = _public_page(case.page_id, case.revision, lock=True)
        now = utcnow()
        conflict = db.session.get(Reporter, (case.id, _key(case.id, current_user.id)))
        if (target and target[1].id == case.wiki_id and now < case.expires_at
                and not conflict and target[1].owner_id != current_user.id):
            case.outcome = data["outcome"]
            case.editor_id = current_user.id
            case.decided_at = now
            db.session.commit()
            return jsonify(recorded=True)
    return jsonify(error="unavailable"), 409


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
