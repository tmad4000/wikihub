import hashlib
from datetime import datetime, timezone
from flask_login import UserMixin
from sqlalchemy.dialects.postgresql import TSVECTOR
from app import db


def utcnow():
    return datetime.now(timezone.utc)


class User(UserMixin, db.Model):
    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(64), unique=True, nullable=False, index=True)
    display_name = db.Column(db.String(128))
    # Uniqueness enforced only for verified emails (partial index below), so
    # two users may claim the same unverified email — first to verify wins.
    email = db.Column(db.String(256), nullable=True)
    email_verified_at = db.Column(db.DateTime(timezone=True), nullable=True)
    password_hash = db.Column(db.String(256), nullable=True)  # null for oauth-only users
    google_id = db.Column(db.String(256), unique=True, nullable=True)
    llm_api_key_encrypted = db.Column(db.Text, nullable=True)  # encrypted Anthropic API key for Curator
    # Per-user override for the wiki cap (wikihub-20ct). NULL = use the config
    # default (Config.MAX_WIKIS_PER_USER). When set, it wins — this is the
    # mechanism for granting an effectively-unlimited cap to specific accounts
    # (e.g. the owner) without hardcoding usernames anywhere. See
    # effective_wiki_limit().
    wiki_limit = db.Column(db.Integer, nullable=True)
    # Trust & safety (wikihub-9ras / wikihub-i8lo). `trusted` is an admin-set
    # override; see app/trust.py for the full rule. A suspended account cannot
    # authenticate and its content is gone (410) everywhere.
    trusted = db.Column(db.Boolean, default=False, nullable=False, server_default=db.text("false"))
    suspended_at = db.Column(db.DateTime(timezone=True), nullable=True)
    suspended_reason = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), default=utcnow, nullable=False)

    wikis = db.relationship("Wiki", backref="owner", lazy="dynamic")
    api_keys = db.relationship("ApiKey", backref="user", lazy="dynamic")
    stars = db.relationship("Star", backref="user", lazy="dynamic")

    __table_args__ = (
        db.Index(
            "ux_users_email_verified",
            "email",
            unique=True,
            postgresql_where=db.text("email_verified_at IS NOT NULL"),
        ),
    )

    @property
    def is_suspended(self):
        return self.suspended_at is not None

    @property
    def is_active(self):
        # Flask-Login refuses login_user() for inactive users.
        return self.suspended_at is None

    def effective_wiki_limit(self):
        """Resolve this user's wiki cap: per-user override wins, else the
        config default. Enforcement sites (api_wikis, upload) MUST use this
        rather than reading MAX_WIKIS_PER_USER directly, so per-user grants
        (wikihub-20ct) are honored everywhere."""
        from flask import current_app
        if self.wiki_limit is not None:
            return self.wiki_limit
        return current_app.config["MAX_WIKIS_PER_USER"]


class IdeaflowFeedbackCredential(db.Model):
    """The latest verified Ideaflow ID token seen at sign-in for an external
    identity, encrypted at rest (world-issue-tracker-julr.6). Used only to mint
    short-lived WIT feedback tokens for in-app "Send feedback"; never sent to
    the browser. Keyed by (issuer, subject) so it is usable only by the local
    account that identity is linked to. Rows past `expires_at` are dead weight
    and are replaced on the next sign-in."""
    __tablename__ = "ideaflow_feedback_credentials"

    issuer = db.Column(db.String(256), primary_key=True)
    subject = db.Column(db.String(256), primary_key=True)
    id_token_encrypted = db.Column(db.Text, nullable=False)
    expires_at = db.Column(db.DateTime(timezone=True), nullable=False)
    updated_at = db.Column(db.DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)


class ExternalIdentity(db.Model):
    """Immutable link from an external OIDC identity to a local WikiHub user
    (wikihub-39pe). The global identity key is the pair (issuer, subject) —
    never email. One subject maps to exactly one local user; one local user
    has at most one linked subject per issuer. Rows are created once by the
    sign-in or explicit-linking flow and never updated in place — to change
    a link, delete the row and re-link."""
    __tablename__ = "external_identities"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    issuer = db.Column(db.String(256), nullable=False)
    subject = db.Column(db.String(256), nullable=False)
    email = db.Column(db.String(256), nullable=True)  # snapshot at link time, informational only
    created_at = db.Column(db.DateTime(timezone=True), default=utcnow, nullable=False)

    user = db.relationship("User", backref=db.backref("external_identities", lazy="dynamic"))

    __table_args__ = (
        db.UniqueConstraint("issuer", "subject", name="uq_external_identity_issuer_subject"),
        db.UniqueConstraint("user_id", "issuer", name="uq_external_identity_user_issuer"),
    )


class Wiki(db.Model):
    __tablename__ = "wikis"

    id = db.Column(db.Integer, primary_key=True)
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    slug = db.Column(db.String(128), nullable=False)
    title = db.Column(db.String(256))
    description = db.Column(db.Text)
    subdomain = db.Column(db.String(63), unique=True, nullable=True)
    forked_from_id = db.Column(db.Integer, db.ForeignKey("wikis.id"), nullable=True)
    star_count = db.Column(db.Integer, default=0, nullable=False)
    fork_count = db.Column(db.Integer, default=0, nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at = db.Column(db.DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)

    pages = db.relationship("Page", backref="wiki", lazy="dynamic", cascade="all, delete-orphan")
    custom_domains = db.relationship(
        "CustomDomain",
        backref="wiki",
        lazy="dynamic",
        cascade="all, delete-orphan",
    )
    forked_from = db.relationship("Wiki", remote_side=[id], backref="forks")

    __table_args__ = (
        db.UniqueConstraint("owner_id", "slug", name="uq_wiki_owner_slug"),
    )


class CustomDomain(db.Model):
    """An externally owned hostname mapped to a public wiki.

    Host ownership is proven with a DNS TXT challenge before routing is
    enabled. TLS provisioning is deliberately tracked separately: the first
    party AdmitSphere rollout is handled by its Cloudflare zone, while the
    same model can later be wired to Cloudflare for SaaS (or another provider)
    without changing hostname routing.
    """

    __tablename__ = "custom_domains"
    __table_args__ = (
        db.Index(
            "uq_custom_domains_one_active_per_wiki",
            "wiki_id",
            unique=True,
            postgresql_where=db.text("status = 'active'"),
            sqlite_where=db.text("status = 'active'"),
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    wiki_id = db.Column(
        db.Integer,
        db.ForeignKey("wikis.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    hostname = db.Column(db.String(253), unique=True, nullable=False, index=True)
    status = db.Column(db.String(32), default="pending", nullable=False)
    verification_token = db.Column(db.String(64), unique=True, nullable=False)
    verified_at = db.Column(db.DateTime(timezone=True), nullable=True)
    tls_status = db.Column(db.String(32), default="pending", nullable=False)
    provider = db.Column(db.String(32), nullable=True)
    provider_hostname_id = db.Column(db.String(128), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at = db.Column(
        db.DateTime(timezone=True),
        default=utcnow,
        onupdate=utcnow,
        nullable=False,
    )


class Page(db.Model):
    """derived metadata index for markdown pages. content lives in git."""
    __tablename__ = "pages"

    id = db.Column(db.Integer, primary_key=True)
    wiki_id = db.Column(db.Integer, db.ForeignKey("wikis.id"), nullable=False)
    path = db.Column(db.Text, nullable=False)  # e.g. "wiki/agents.md"
    title = db.Column(db.String(512))
    visibility = db.Column(db.String(32), default="private", nullable=False)
    frontmatter_json = db.Column(db.JSON)
    excerpt = db.Column(db.String(200))  # ~200 chars for search results
    content_hash = db.Column(db.String(64))
    author = db.Column(db.String(256), nullable=True)  # original author (preserved for audit even when anonymous)
    # anonymous posting (wikihub-7b2r) — hides author in API/UI when anonymous=True,
    # claimable (only meaningful when anonymous) lets any authed user claim first-come-first-served.
    anonymous = db.Column(db.Boolean, default=False, nullable=False)
    claimable = db.Column(db.Boolean, default=False, nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at = db.Column(db.DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)

    # tsvector column for full-text search — populated at index time from content
    search_vector = db.Column(TSVECTOR)

    __table_args__ = (
        db.UniqueConstraint("wiki_id", "path", name="uq_page_wiki_path"),
        db.Index("ix_page_visibility", "visibility"),
        db.Index("ix_page_search", "search_vector", postgresql_using="gin"),
        # migrations/2026-11-03_pages_wiki_updated_idx.sql (wikihub-hnp4)
        db.Index("ix_pages_wiki_updated_at", "wiki_id", "updated_at"),
    )


class Wikilink(db.Model):
    """tracks [[wikilink]] references between pages for graph/resolution"""
    __tablename__ = "wikilinks"

    id = db.Column(db.Integer, primary_key=True)
    source_page_id = db.Column(db.Integer, db.ForeignKey("pages.id", ondelete="CASCADE"), nullable=False)
    target_path = db.Column(db.Text, nullable=False)  # raw link target before resolution
    target_page_id = db.Column(db.Integer, db.ForeignKey("pages.id", ondelete="SET NULL"), nullable=True)
    # True when the link appears only inside an owner-only private band; such
    # edges are hidden from non-owner backlinks/graphs.
    # migrations/2026-11-03_wikilink_private_band.sql
    in_private_band = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())

    source_page = db.relationship("Page", foreign_keys=[source_page_id])
    target_page = db.relationship("Page", foreign_keys=[target_page_id])

    # Backlink lookups — see migrations/2026-04-29_wikilinks_backlink_indexes.sql.
    # Partial indexes mirror the migration so fresh DBs (tests, new installs)
    # match dev/prod exactly. (1) covers the resolved-target lookup,
    # (2) covers the forward-ref alias fallback.
    __table_args__ = (
        db.Index(
            "ix_wikilinks_target_page_id",
            "target_page_id",
            postgresql_where=db.text("target_page_id IS NOT NULL"),
        ),
        db.Index(
            "ix_wikilinks_unresolved_target_path",
            "target_path",
            postgresql_where=db.text("target_page_id IS NULL"),
        ),
    )


class Star(db.Model):
    __tablename__ = "stars"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    wiki_id = db.Column(db.Integer, db.ForeignKey("wikis.id"), nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), default=utcnow, nullable=False)

    wiki = db.relationship("Wiki", backref="stars_rel")

    __table_args__ = (
        db.UniqueConstraint("user_id", "wiki_id", name="uq_star_user_wiki"),
    )


class Fork(db.Model):
    """explicit fork record (supplements wiki.forked_from_id for querying)"""
    __tablename__ = "forks"

    id = db.Column(db.Integer, primary_key=True)
    source_wiki_id = db.Column(db.Integer, db.ForeignKey("wikis.id"), nullable=False)
    forked_wiki_id = db.Column(db.Integer, db.ForeignKey("wikis.id"), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), default=utcnow, nullable=False)

    __table_args__ = (
        db.UniqueConstraint("source_wiki_id", "user_id", name="uq_fork_source_user"),
    )


class PendingInvite(db.Model):
    """a share grant addressed to an email that has no account yet.
    materialized into an ACL grant when a user signs up and verifies that email."""
    __tablename__ = "pending_invites"

    id = db.Column(db.Integer, primary_key=True)
    wiki_id = db.Column(db.Integer, db.ForeignKey("wikis.id", ondelete="CASCADE"), nullable=False)
    pattern = db.Column(db.String(512), nullable=False)  # e.g. "*" or "research/*"
    email = db.Column(db.String(256), nullable=False, index=True)
    role = db.Column(db.String(16), nullable=False)  # "read" | "edit"
    # Random per-invite token embedded in the invite-email URL as ?it=.
    # Valid token at signup/login = proof the user received our email = one-click
    # verify. Nullable so pre-token rows (from before wikihub-yjsv) keep working
    # via the fallback verify-email flow.
    token = db.Column(db.String(64), nullable=True, index=True)
    invited_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), default=utcnow, nullable=False)

    wiki = db.relationship("Wiki")
    invited_by = db.relationship("User", foreign_keys=[invited_by_id])

    __table_args__ = (
        db.UniqueConstraint("wiki_id", "pattern", "email", name="uq_pending_invite"),
    )


class Proposal(db.Model):
    """owner-reviewed suggested edit workflow for one or more wiki pages."""
    __tablename__ = "proposals"

    id = db.Column(db.Integer, primary_key=True)
    wiki_id = db.Column(db.Integer, db.ForeignKey("wikis.id", ondelete="CASCADE"), nullable=False, index=True)
    page_id = db.Column(db.Integer, db.ForeignKey("pages.id", ondelete="SET NULL"), nullable=True, index=True)
    page_path = db.Column(db.Text, nullable=False)
    author_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    author_name = db.Column(db.String(256), nullable=True)
    title = db.Column(db.String(256), nullable=False)
    status = db.Column(db.String(32), default="pending", nullable=False, index=True)
    base_content_hash = db.Column(db.String(64), nullable=True)
    reviewed_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    reviewed_at = db.Column(db.DateTime(timezone=True), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at = db.Column(db.DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)

    wiki = db.relationship("Wiki", backref=db.backref("proposals", lazy="dynamic"))
    page = db.relationship("Page")
    author = db.relationship("User", foreign_keys=[author_id])
    reviewed_by = db.relationship("User", foreign_keys=[reviewed_by_id])
    revisions = db.relationship(
        "ProposalRevision",
        backref="proposal",
        lazy="dynamic",
        cascade="all, delete-orphan",
        order_by="ProposalRevision.revision_number",
    )
    comments = db.relationship(
        "ProposalComment",
        backref="proposal",
        lazy="dynamic",
        cascade="all, delete-orphan",
        order_by="ProposalComment.created_at",
    )


class ProposalRevision(db.Model):
    __tablename__ = "proposal_revisions"

    id = db.Column(db.Integer, primary_key=True)
    proposal_id = db.Column(db.Integer, db.ForeignKey("proposals.id", ondelete="CASCADE"), nullable=False, index=True)
    revision_number = db.Column(db.Integer, nullable=False)
    note = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), default=utcnow, nullable=False)

    patches = db.relationship(
        "ProposalPagePatch",
        backref="revision",
        lazy="dynamic",
        cascade="all, delete-orphan",
        order_by="ProposalPagePatch.id",
    )

    __table_args__ = (
        db.UniqueConstraint("proposal_id", "revision_number", name="uq_proposal_revision_number"),
    )


class ProposalPagePatch(db.Model):
    __tablename__ = "proposal_page_patches"

    id = db.Column(db.Integer, primary_key=True)
    revision_id = db.Column(db.Integer, db.ForeignKey("proposal_revisions.id", ondelete="CASCADE"), nullable=False, index=True)
    page_path = db.Column(db.Text, nullable=False)
    base_content_hash = db.Column(db.String(64), nullable=True)
    base_content = db.Column(db.Text, nullable=False)
    proposed_content = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), default=utcnow, nullable=False)


class ProposalComment(db.Model):
    __tablename__ = "proposal_comments"

    id = db.Column(db.Integer, primary_key=True)
    proposal_id = db.Column(db.Integer, db.ForeignKey("proposals.id", ondelete="CASCADE"), nullable=False, index=True)
    author_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    author_name = db.Column(db.String(256), nullable=True)
    body = db.Column(db.Text, nullable=False)
    event = db.Column(db.String(32), default="comment", nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), default=utcnow, nullable=False)

    author = db.relationship("User")


class ApiKey(db.Model):
    __tablename__ = "api_keys"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    key_hash = db.Column(db.String(256), nullable=False, unique=True)
    key_prefix = db.Column(db.String(16), nullable=False)  # "wh_" + first 8 chars of token
    label = db.Column(db.String(128))
    last_used_at = db.Column(db.DateTime(timezone=True))
    agent_name = db.Column(db.String(256))  # from X-Agent-Name header
    agent_version = db.Column(db.String(64))  # from X-Agent-Version header
    created_at = db.Column(db.DateTime(timezone=True), default=utcnow, nullable=False)


class MagicLoginToken(db.Model):
    __tablename__ = "magic_login_tokens"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    token_hash = db.Column(db.String(256), nullable=False, unique=True, index=True)
    redirect_path = db.Column(db.String(512), nullable=False, default="/")
    expires_at = db.Column(db.DateTime(timezone=True), nullable=False)
    used_at = db.Column(db.DateTime(timezone=True), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), default=utcnow, nullable=False)

    user = db.relationship("User")


class EmailVerificationToken(db.Model):
    """one-time token sent to a user's email at signup (or when they add/change
    email). consuming the token sets users.email_verified_at."""
    __tablename__ = "email_verification_tokens"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    token_hash = db.Column(db.String(256), nullable=False, unique=True)
    new_email = db.Column(db.String(256), nullable=False)
    expires_at = db.Column(db.DateTime(timezone=True), nullable=False)
    used_at = db.Column(db.DateTime(timezone=True), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), default=utcnow, nullable=False)

    user = db.relationship("User")


class PasswordResetToken(db.Model):
    """single-use password-reset token sent to a claimed account email."""
    __tablename__ = "password_reset_tokens"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    token_hash = db.Column(db.String(256), nullable=False, unique=True)
    expires_at = db.Column(db.DateTime(timezone=True), nullable=False)
    used_at = db.Column(db.DateTime(timezone=True), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), default=utcnow, nullable=False)

    user = db.relationship("User")


class RetiredUsername(db.Model):
    """A username given up by a rename or account deletion. Page grants and
    private sections name people by username, so nobody else may register it
    (wikihub-td1). Only a hash is kept. user_id lets the same account take its
    old name back; it is NULL once the account is deleted."""
    __tablename__ = "retired_usernames"

    name_hash = db.Column(db.String(64), primary_key=True)
    user_id = db.Column(db.Integer, nullable=True, index=True)

    @staticmethod
    def hash(username):
        return hashlib.sha256(username.lower().encode("utf-8")).hexdigest()

    @classmethod
    def retire(cls, username, user_id=None):
        db.session.merge(cls(name_hash=cls.hash(username), user_id=user_id))


class UsernameRedirect(db.Model):
    __tablename__ = "username_redirects"

    id = db.Column(db.Integer, primary_key=True)
    old_username = db.Column(db.String(64), unique=True, nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    expires_at = db.Column(db.DateTime(timezone=True), nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), default=utcnow, nullable=False)

    user = db.relationship("User")


class Feedback(db.Model):
    """user feedback (bug/feature/comment/praise) submitted via /api/v1/feedback.
    open/public endpoint — raw IP is never stored; only a daily-salted sha256."""
    __tablename__ = "feedback"

    id = db.Column(db.String(32), primary_key=True)  # e.g. "fb_abc12345"
    kind = db.Column(db.String(16), nullable=False, index=True)  # bug|feature|comment|praise
    subject = db.Column(db.String(200), nullable=False)
    body = db.Column(db.Text, nullable=False)
    context_json = db.Column(db.JSON)
    contact_email = db.Column(db.String(256), nullable=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    ip_hash = db.Column(db.String(64), nullable=True, index=True)  # sha256(ip + daily_salt)
    status = db.Column(db.String(32), nullable=False, default="received")  # received|triaged|resolved|wontfix
    resolution_notes = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), default=utcnow, nullable=False, index=True)
    resolved_at = db.Column(db.DateTime(timezone=True), nullable=True)

    user = db.relationship("User")


class WikiSlugRedirect(db.Model):
    __tablename__ = "wiki_slug_redirects"

    id = db.Column(db.Integer, primary_key=True)
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    old_slug = db.Column(db.String(128), nullable=False, index=True)
    wiki_id = db.Column(db.Integer, db.ForeignKey("wikis.id"), nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), default=utcnow, nullable=False)

    __table_args__ = (
        db.UniqueConstraint("owner_id", "old_slug", name="uq_slug_redirect_owner_slug"),
    )

    wiki = db.relationship("Wiki")


class RateLimitBucket(db.Model):
    """Fixed-window counters shared by every gunicorn worker (wikihub-1ug3).

    One row per (bucket key, window start). Incremented atomically with
    INSERT ... ON CONFLICT DO UPDATE in app.rate_limit.hit()."""
    __tablename__ = "rate_limit_buckets"

    key = db.Column(db.String(200), primary_key=True)
    window_start = db.Column(db.DateTime(timezone=True), primary_key=True)
    count = db.Column(db.Integer, nullable=False, default=0)


class ConnectorAssertionNonce(db.Model):
    """Short-lived hashes only; durable replay prevention across workers."""
    __tablename__ = "connector_assertion_nonces"
    jti_hash = db.Column(db.String(64), primary_key=True)
    expires_at = db.Column(db.DateTime(timezone=True), nullable=False, index=True)


class CurationJudgement(db.Model):
    """An attributed, versioned editorial judgement about an account, wiki or
    page (wikihub-f3b7). See app/curation.py and docs/curation.md.

    The row is the *judgement* (an opinion with a curator, reason, evidence,
    policy version and lifecycle) that /api/v1/curation exports. What WikiHub
    does about it on its own surfaces (banner, discovery exclusion, noindex,
    nofollow ugc) is *enforcement*, derived in app/curation.py. Only
    status='active' rows whose expires_at has not passed have effects. Rows
    are never deleted: unflag sets status='retracted', a replacement sets
    status='superseded' + superseded_by.
    """
    __tablename__ = "curation_judgements"

    id = db.Column(db.Integer, primary_key=True)
    scope_type = db.Column(db.String(16), nullable=False)  # account | wiki | page
    scope_id = db.Column(db.Integer, nullable=False)  # users.id | wikis.id | pages.id
    # Page scope only: the page's wiki and repo path. Page ids change when a
    # wiki is reindexed with reset; app.curation.rekey_page_judgements() uses
    # these to point scope_id at the recreated row.
    scope_wiki_id = db.Column(db.Integer, nullable=True)
    scope_path = db.Column(db.Text, nullable=True)
    polarity = db.Column(db.String(16), nullable=False)  # positive | negative
    reason = db.Column(db.String(40), nullable=False)
    status = db.Column(db.String(16), nullable=False, default="active", server_default="active")
    curator_user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    note = db.Column(db.Text, nullable=True)  # private moderator note
    evidence = db.Column(db.JSON, nullable=False, default=list, server_default=db.text("'[]'::json"))  # public
    affected_version = db.Column(db.String(64), nullable=True)  # wiki git sha at judgement time
    policy_version = db.Column(db.String(32), nullable=False)
    review_at = db.Column(db.DateTime(timezone=True), nullable=True)
    expires_at = db.Column(db.DateTime(timezone=True), nullable=True)
    superseded_by = db.Column(db.Integer, db.ForeignKey("curation_judgements.id", ondelete="SET NULL"), nullable=True)
    reply_url = db.Column(db.Text, nullable=True)  # owner's published reply or appeal
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow, server_default=db.func.now())
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow, server_default=db.func.now())

    __table_args__ = (
        db.CheckConstraint("scope_type IN ('account', 'wiki', 'page')", name="ck_curation_scope_type"),
        db.CheckConstraint("polarity IN ('positive', 'negative')", name="ck_curation_polarity"),
        db.CheckConstraint("status IN ('active', 'retracted', 'superseded', 'expired')", name="ck_curation_status"),
        db.CheckConstraint(
            "(polarity = 'negative' AND reason IN ('promotional', 'affiliate_farm', "
            "'automated_link_placement', 'low_quality', 'off_topic')) OR "
            "(polarity = 'positive' AND reason IN ('featured', 'official', 'editor_pick'))",
            name="ck_curation_reason",
        ),
        # at most one active judgement per (scope, polarity, reason)
        db.Index("uq_curation_active", "scope_type", "scope_id", "polarity", "reason",
                 unique=True, postgresql_where=db.text("status = 'active'")),
        db.Index("ix_curation_updated_at", "updated_at", "id"),
        db.Index("ix_curation_scope", "scope_type", "scope_id"),
        db.Index("ix_curation_scope_path", "scope_wiki_id", "scope_path"),
    )

    curator = db.relationship("User", foreign_keys=[curator_user_id])


class PageAnnotation(db.Model):
    """A reader comment on a page, optionally anchored to a quoted passage
    (wikihub-3add). See app/annotations.py.

    Keyed durably by (wiki_id, page_path): page ids change when a wiki is
    reindexed with reset, so page_id here is informational only. Rows are
    never re-scoped: owner_only is decided once, at creation, and never
    cleared -- a comment on an owner-only (private band) passage stays
    owner-only whatever later edits do to the page.
    """
    __tablename__ = "page_annotations"

    id = db.Column(db.Integer, primary_key=True)
    wiki_id = db.Column(db.Integer, db.ForeignKey("wikis.id", ondelete="CASCADE"), nullable=False)
    page_path = db.Column(db.Text, nullable=False)
    page_id = db.Column(db.Integer, nullable=True)  # page row id at creation (informational)
    author_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    request_id = db.Column(db.String(36), nullable=False)  # client UUID, retry dedup
    body = db.Column(db.Text, nullable=False)
    quote = db.Column(db.Text, nullable=False, default="", server_default="")  # "" = whole page
    owner_only = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    revision = db.Column(db.String(64), nullable=True)  # pages.content_hash the selection was made on
    # Rendered-text context around the commented occurrence (identifies it
    # among copies of the same words). Server-side only, never serialized.
    anchor_prefix = db.Column(db.Text, nullable=True)
    anchor_suffix = db.Column(db.Text, nullable=True)
    # [{"n", "wiki_id", "path", "quote"}] -- resolved per viewer at read time.
    citations = db.Column(db.JSON, nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow, server_default=db.func.now())

    __table_args__ = (
        db.UniqueConstraint("author_id", "request_id", name="uq_page_annotations_author_request"),
        db.Index("ix_page_annotations_page", "wiki_id", "page_path", "created_at", "id"),
    )


class LiveDraft(db.Model):
    """Only the editable projection, tied to a page revision and its access rules."""
    __tablename__ = "live_drafts"

    page_id = db.Column(db.Integer, db.ForeignKey("pages.id", ondelete="CASCADE"), primary_key=True)
    base_hash = db.Column(db.String(64), nullable=False)
    scope = db.Column(db.String(64), nullable=False)
    payload = db.Column(db.JSON, nullable=False)
