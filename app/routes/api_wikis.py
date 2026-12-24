"""
wiki + page REST API endpoints.
"""

import json
import os
import secrets
import subprocess

import requests
from flask import Response, current_app, jsonify, request

from app.url_utils import url_path_from_page_path

from app import db
from app.backlinks import get_backlinks_for_page, serialize_backlink
from app.models import CustomDomain, User, Wiki, Page, Star, Fork, Wikilink, WikiSlugRedirect, PendingInvite, utcnow
from app.auth_utils import api_auth_optional, api_auth_required, check_admin_token, rate_limit_writes, security_event
from app.git_backend import init_wiki_repo
from app.git_sync import (
    RefUpdateConflict,
    apply_repo_changes,
    append_event_to_repo,
    list_files_in_repo,
    read_file_from_repo,
    regenerate_public_mirror,
    remove_page_from_repo,
    sync_page_to_repo,
    update_mirror_page,
)
from app.acl import can_read, can_write, is_discoverable, list_all_grants, normalize_page_visibility, remove_grant, resolve_grants, resolve_visibility
from app.email_service import send_share_invite_existing_user, send_share_invite_pending
from app.credentials_hint import resolve_server_url
from app.discovery import discoverable_wiki_ids, viewer_can_read_wiki
from app.curation import curated_against_sort_key, effective as curation_effective
from app.page_utils import content_page_path_filter, is_content_page_path, is_wikihub_plumbing_path
from app.private_bands import CONFLICT_MESSAGE, PrivateBandConflict, create_conflict_proposal, merge_into_bands
from app.content_utils import (
    content_for_viewer,
    shared_view,
    page_reference_aliases,
    parse_markdown_document,
    rewrite_wikilinks,
    set_visibility_in_content,
)
from app.routes import api_bp
from app.wiki_ops import (
    create_wiki_for_user,
    delete_wiki_repos,
    index_repo_pages,
    load_acl_rules,
    reindex_wiki_pages_and_mirror,
    refresh_wikilinks_for_page,
    sync_wiki_counters,
    update_page_metadata,
)
from app.url_utils import page_path_from_url_path, url_path_from_page_path


ACL_FILE_PATH = ".wikihub/acl"
# Owner-writable sidebar order (wikihub-hnfm). Plain git content: no reindex,
# no mirror (the mirror strips .wikihub/*), computed per request by readers.
SIDEBAR_FILE_PATH = ".wikihub/sidebar.md"


def _resolve_owner_username(username):
    owner = User.query.filter_by(username=username).first()
    if owner:
        return owner, None
    redirect = None
    try:
        from app.models import UsernameRedirect
    except Exception:
        UsernameRedirect = None
    if UsernameRedirect:
        redirect = UsernameRedirect.query.filter_by(old_username=username).first()
    if redirect and redirect.expires_at > utcnow():
        return User.query.get(redirect.user_id), redirect
    return None, None


def _get_wiki_or_404(owner_username, slug):
    owner, redirect = _resolve_owner_username(owner_username)
    if not owner:
        return None, None, ({"error": "not_found", "message": "User not found"}, 404)
    wiki = Wiki.query.filter_by(owner_id=owner.id, slug=slug).first()
    if not wiki:
        return None, None, ({"error": "not_found", "message": "Wiki not found"}, 404)
    return owner, wiki, None


def _current_author():
    user = getattr(request, "current_user", None)
    if user:
        return user.username, f"{user.username}@wikihub"
    return "anonymous", "anon@wikihub"


def _current_username():
    user = getattr(request, "current_user", None)
    return user.username if user else None


def _normalize_page_path_param(page_path):
    return page_path_from_url_path(page_path)


def _lookup_page(wiki_id, raw_page_path):
    """Resolve a URL page-path segment to an existing Page row.

    Tries (in order, Gollum 5.0-style — exact match wins):
      1. raw path as-is (preserves underscores)
      2. raw path + ".md"
      3. underscore->space variant
      4. underscore->space + ".md"

    Returns the Page or None. This MUST stay in lockstep with
    `_resolve_markdown_page` in app/routes/wiki.py — both routes resolve the
    same URL space. Centralized so the broken/working endpoint divergence
    (wikihub-wkmg, wikihub-vbug) can't recur. See wikihub-vbug.
    """
    if raw_page_path is None:
        return None
    candidates = [raw_page_path]
    if not raw_page_path.endswith(".md"):
        candidates.append(raw_page_path + ".md")
    if "_" in raw_page_path:
        space = page_path_from_url_path(raw_page_path)
        candidates.append(space)
        if not space.endswith(".md"):
            candidates.append(space + ".md")
    seen = set()
    for cand in candidates:
        if cand in seen:
            continue
        seen.add(cand)
        page = Page.query.filter_by(wiki_id=wiki_id, path=cand).first()
        if page:
            return page
    return None


def _is_acl_file_path(path):
    return (path or "").strip().replace("\\", "/") == ACL_FILE_PATH


def _is_wikihub_plumbing_path(path):
    return is_wikihub_plumbing_path(path)


def _is_sidebar_file_path(path):
    return (path or "").strip().replace("\\", "/") == SIDEBAR_FILE_PATH


def _sidebar_file_forbidden():
    return {"error": "forbidden", "message": "Only the owner can update the wiki sidebar"}, 403


def _write_sidebar_file(owner_user, wiki, content, status=200):
    if content is not None and not isinstance(content, str):
        return {"error": "bad_request", "message": "content must be a string"}, 400
    max_page = current_app.config["MAX_PAGE_SIZE"]
    if len((content or "").encode("utf-8")) > max_page:
        return {"error": "too_large", "message": "Sidebar file is too large"}, 413
    author_name, author_email = _current_author()
    try:
        sync_page_to_repo(
            owner_user.username, wiki.slug, SIDEBAR_FILE_PATH, content or "",
            message="Update .wikihub/sidebar.md", author_name=author_name, author_email=author_email,
        )
    except RefUpdateConflict:
        return {"error": "conflict", "message": "The wiki changed while saving; retry"}, 409
    return jsonify({"path": SIDEBAR_FILE_PATH}), status


def _reject_wikihub_plumbing_path():
    return {"error": "bad_request", "message": ".wikihub/* paths are wiki plumbing"}, 400


def _content_page_count(wiki):
    paths = Page.query.filter_by(wiki_id=wiki.id).with_entities(Page.path).all()
    return sum(1 for (path,) in paths if is_content_page_path(path))


def _current_user_is_owner(wiki):
    user = getattr(request, "current_user", None)
    return bool(user and user.id == wiki.owner_id)


def _write_acl_file_and_reindex(owner_user, wiki, content, message):
    author_name, author_email = _current_author()
    sync_page_to_repo(
        owner_user.username,
        wiki.slug,
        ACL_FILE_PATH,
        content,
        message=message,
        author_name=author_name,
        author_email=author_email,
    )
    reindex_wiki_pages_and_mirror(owner_user.username, wiki.slug, wiki)


def _load_page_content(owner, slug, page_path, public=False):
    return read_file_from_repo(owner, slug, page_path, public=public)


def _merge_non_owner_write(owner_user, wiki, page, submitted, current_full=None):
    """3-way merge a non-owner's submission into the owner's full content so
    private bands survive (see app/private_bands.py). Returns
    (content_to_store, None) or (None, 409 response) after saving the
    submission as a suggestion."""
    if current_full is None:
        current_full = read_file_from_repo(owner_user.username, wiki.slug, page.path, public=False)
    try:
        return merge_into_bands(
            current_full,
            submitted,
            normalize=lambda text: _set_page_visibility_in_content(page.path, text, page.visibility),
        ), None
    except PrivateBandConflict:
        user = getattr(request, "current_user", None)
        proposal = create_conflict_proposal(
            wiki=wiki,
            page=page,
            file_path=page.path,
            base_content=content_for_viewer(current_full, viewer_is_owner=False),
            proposed_content=submitted,
            author_id=user.id if user else None,
            author_name=user.username if user else "anonymous",
        )
        db.session.commit()
        return None, (jsonify({
            "error": "conflict",
            "reason": "private_bands",
            "message": CONFLICT_MESSAGE,
            "proposal_id": proposal.id,
            "proposal_url": f"/@{owner_user.username}/{wiki.slug}/-/proposals/{proposal.id}",
        }), 409)


def _stored_page_visibility(*candidates):
    for candidate in candidates:
        normalized = normalize_page_visibility(candidate)
        if normalized:
            return normalized
    return "private"


def _is_delimited_table_path(path):
    return os.path.splitext(path or "")[1].lower() in {".csv", ".tsv"}


def _set_page_visibility_in_content(path, content, visibility):
    """Keep CSV/TSV bytes valid; their visibility lives in Page metadata."""
    if _is_delimited_table_path(path):
        return content
    return set_visibility_in_content(content, visibility)


def _page_frontmatter(path, content):
    if _is_delimited_table_path(path):
        return {}
    frontmatter, _ = parse_markdown_document(content)
    return frontmatter


# --- wiki endpoints ---

@api_bp.route("/wikis", methods=["GET"])
@api_auth_optional
def list_wikis():
    """list wikis. public/public-edit by default. authed user also sees their own private wikis.

    query params:
      limit (default 50, max 200)
      offset (default 0)
      owner (optional) scope to one user
      q (optional) substring match on title/description
    """
    try:
        limit = int(request.args.get("limit", 50))
    except (TypeError, ValueError):
        limit = 50
    try:
        offset = int(request.args.get("offset", 0))
    except (TypeError, ValueError):
        offset = 0
    limit = max(1, min(limit, 200))
    offset = max(0, offset)

    owner_param = (request.args.get("owner") or "").strip().lstrip("@").lower()
    q_param = (request.args.get("q") or "").strip()

    user = getattr(request, "current_user", None)

    # a wiki is "public" if it has at least one public or public-edit page.
    # same filter as /explore. an authed user additionally sees their own wikis.
    public_wiki_ids = discoverable_wiki_ids(("public", "public-edit"))

    query = Wiki.query.join(User, Wiki.owner_id == User.id)
    if user:
        query = query.filter(
            db.or_(
                Wiki.id.in_(public_wiki_ids),
                Wiki.owner_id == user.id,
            )
        )
    else:
        query = query.filter(Wiki.id.in_(public_wiki_ids))

    if owner_param:
        query = query.filter(User.username == owner_param)

    if q_param:
        like = f"%{q_param}%"
        query = query.filter(
            db.or_(
                Wiki.title.ilike(like),
                Wiki.description.ilike(like),
            )
        )

    query = query.order_by(Wiki.updated_at.desc())

    total = query.count()
    wikis = query.offset(offset).limit(limit).all()

    def _visibility(w):
        # derive a simple wiki-level visibility label based on its pages.
        # matches frontmatter vocabulary: public > public-edit > unlisted > private.
        vs = {p.visibility for p in w.pages.all()}
        for v in ("public", "public-edit", "unlisted", "unlisted-edit"):
            if v in vs:
                return v
        return "private"

    items = []
    for w in wikis:
        items.append({
            "slug": f"@{w.owner.username}/{w.slug}",
            "owner": w.owner.username,
            "name": w.slug,
            "title": w.title,
            "description": w.description,
            "visibility": _visibility(w),
            "updated_at": w.updated_at.isoformat() if w.updated_at else None,
            "curation": curation_effective(owner_id=w.owner_id, wiki_id=w.id),
        })

    return jsonify({
        "wikis": items,
        "total": total,
        "limit": limit,
        "offset": offset,
    })


@api_bp.route("/wikis", methods=["POST"])
@api_auth_required
def create_wiki():
    user = request.current_user
    data = request.get_json(silent=True) or {}

    slug = data.get("slug", "").strip().lower()
    if not slug:
        return {"error": "bad_request", "message": "slug is required"}, 400

    slug = "".join(c for c in slug if c.isalnum() or c in "-_")
    if not slug:
        return {"error": "bad_request", "message": "invalid slug"}, 400

    if Wiki.query.filter_by(owner_id=user.id, slug=slug).first():
        return {"error": "conflict", "message": f"Wiki '{slug}' already exists"}, 409

    wiki_count = Wiki.query.filter_by(owner_id=user.id).count()
    limit = user.effective_wiki_limit()
    if wiki_count >= limit:
        return {"error": "too_many", "message": f"You've reached the limit of {limit} wikis"}, 429

    template = data.get("template", "structured")
    if template not in ("freeform", "structured"):
        template = "structured"

    wiki = create_wiki_for_user(
        user,
        slug=slug,
        title=data.get("title", slug),
        description=data.get("description", ""),
        scaffold=True,
        template=template,
    )
    db.session.commit()
    append_event_to_repo(user.username, wiki.slug, "wiki.create", actor=user.username)

    return jsonify({
        "id": wiki.id,
        "owner": user.username,
        "slug": wiki.slug,
        "title": wiki.title,
        "clone_url": f"/@{user.username}/{slug}.git",
        "web_url": f"/@{user.username}/{slug}",
    }), 201


@api_bp.route("/wikis/<owner>/<slug>", methods=["GET"])
@api_auth_optional
def get_wiki(owner, slug):
    owner_user, wiki, err = _get_wiki_or_404(owner, slug)
    if err:
        return err
    # A private wiki's title/description/counts are content of something the
    # caller cannot read: 401 (anonymous) / 403 (signed in), never a 404 that
    # pretends the wiki does not exist (plan 3d; wikihub-dkp8 semantics).
    user = getattr(request, "current_user", None)
    if not viewer_can_read_wiki(wiki, user, owner=owner_user):
        return _restricted_wiki_response(user)
    sync_wiki_counters(wiki)

    return jsonify({
        "id": wiki.id,
        "owner": owner_user.username,
        "slug": wiki.slug,
        "title": wiki.title,
        "description": wiki.description,
        "subdomain": wiki.subdomain,
        "star_count": wiki.star_count,
        "fork_count": wiki.fork_count,
        "page_count": _content_page_count(wiki),
        "created_at": wiki.created_at.isoformat(),
        "updated_at": wiki.updated_at.isoformat(),
        "curation": curation_effective(owner_id=owner_user.id, wiki_id=wiki.id),
    })


def _restricted_wiki_response(user):
    """401/403 for a wiki that exists but the caller cannot read. Carries no
    title, description or other wiki fields."""
    if user:
        return {
            "error": "forbidden",
            "message": "This wiki is restricted — it exists but you don't have access.",
            "sign_in_url": "https://wikihub.md/auth/login",
        }, 403
    resp = jsonify({
        "error": "authentication_required",
        "message": "This wiki is restricted — sign in to check your access.",
        "sign_in_url": "https://wikihub.md/auth/login",
    })
    resp.status_code = 401
    resp.headers["WWW-Authenticate"] = 'Bearer realm="wikihub"'
    resp.headers["Cache-Control"] = "no-store"
    return resp


@api_bp.route("/wikis/<owner>/<slug>", methods=["PATCH"])
@api_auth_required
def update_wiki(owner, slug):
    owner_user, wiki, err = _get_wiki_or_404(owner, slug)
    if err:
        return err

    if request.current_user.id != wiki.owner_id:
        return {"error": "forbidden", "message": "Only the owner can update wiki metadata"}, 403

    data = request.get_json(silent=True) or {}
    if "title" in data:
        wiki.title = data["title"]
    if "description" in data:
        wiki.description = data["description"]
    if "subdomain" in data:
        from app.subdomains import validate_wiki_subdomain
        raw = data["subdomain"]
        if raw in (None, ""):
            wiki.subdomain = None
        else:
            new_sub = str(raw).strip().lower()
            if new_sub != (wiki.subdomain or ""):
                err = validate_wiki_subdomain(new_sub, exclude_wiki_id=wiki.id)
                if err:
                    return {"error": "bad_request", "message": err}, 400
                wiki.subdomain = new_sub
    db.session.commit()

    return jsonify({
        "id": wiki.id,
        "title": wiki.title,
        "description": wiki.description,
        "subdomain": wiki.subdomain,
    })


def _serialize_custom_domain(domain):
    from app.custom_domains import verification_name, verification_value
    return {
        "id": domain.id,
        "hostname": domain.hostname,
        "status": domain.status,
        "tls_status": domain.tls_status,
        "verification": {
            "type": "TXT",
            "name": verification_name(domain.hostname),
            "value": verification_value(domain.verification_token),
        },
        "dns_target": current_app.config.get("CUSTOM_DOMAIN_TARGET", "domains.wikihub.md"),
        "created_at": domain.created_at.isoformat(),
        "verified_at": domain.verified_at.isoformat() if domain.verified_at else None,
    }


@api_bp.route("/wikis/<owner>/<slug>/custom-domains", methods=["GET"])
@api_auth_required
def list_custom_domains(owner, slug):
    _, wiki, err = _get_wiki_or_404(owner, slug)
    if err:
        return err
    if request.current_user.id != wiki.owner_id:
        return {"error": "forbidden", "message": "Only the owner can manage custom domains"}, 403
    domains = wiki.custom_domains.order_by(CustomDomain.created_at.asc()).all()
    return jsonify({"custom_domains": [_serialize_custom_domain(domain) for domain in domains]})


@api_bp.route("/wikis/<owner>/<slug>/custom-domains", methods=["POST"])
@api_auth_required
@rate_limit_writes()
def create_custom_domain(owner, slug):
    _, wiki, err = _get_wiki_or_404(owner, slug)
    if err:
        return err
    if request.current_user.id != wiki.owner_id:
        return {"error": "forbidden", "message": "Only the owner can manage custom domains"}, 403
    if wiki.custom_domains.count() >= 4:
        return {"error": "too_many", "message": "A wiki can have up to four custom domains"}, 409

    from app.custom_domains import custom_hostname_conflicts, normalize_custom_hostname
    try:
        hostname = normalize_custom_hostname((request.get_json(silent=True) or {}).get("hostname"))
    except ValueError as exc:
        return {"error": "bad_request", "message": str(exc)}, 400
    if custom_hostname_conflicts(hostname):
        return {"error": "conflict", "message": "That hostname is already connected to a wiki"}, 409

    domain = CustomDomain(
        wiki_id=wiki.id,
        hostname=hostname,
        verification_token=secrets.token_urlsafe(24),
    )
    db.session.add(domain)
    db.session.commit()
    append_event_to_repo(
        wiki.owner.username,
        wiki.slug,
        "custom_domain.create",
        hostname=hostname,
        actor=request.current_user.username,
    )
    return jsonify(_serialize_custom_domain(domain)), 201


@api_bp.route("/wikis/<owner>/<slug>/custom-domains/<int:domain_id>/verify", methods=["POST"])
@api_auth_required
@rate_limit_writes()
def verify_custom_domain(owner, slug, domain_id):
    _, wiki, err = _get_wiki_or_404(owner, slug)
    if err:
        return err
    if request.current_user.id != wiki.owner_id:
        return {"error": "forbidden", "message": "Only the owner can manage custom domains"}, 403
    domain = CustomDomain.query.filter_by(id=domain_id, wiki_id=wiki.id).first()
    if not domain:
        return {"error": "not_found", "message": "Custom domain not found"}, 404

    from app.custom_domains import verify_dns_challenge
    try:
        verified = verify_dns_challenge(domain)
    except (ValueError, requests.RequestException) as exc:
        current_app.logger.warning("custom domain DNS verification failed for %s: %s", domain.hostname, exc)
        return {"error": "dns_unavailable", "message": "DNS could not be checked. Try again shortly."}, 503
    if not verified:
        return {
            "error": "not_verified",
            "message": "The verification TXT record is not visible yet.",
            "custom_domain": _serialize_custom_domain(domain),
        }, 409

    if domain.status != "active":
        domain.status = "verified"
    domain.verified_at = utcnow()
    db.session.commit()
    append_event_to_repo(
        wiki.owner.username,
        wiki.slug,
        "custom_domain.verify",
        hostname=domain.hostname,
        actor=request.current_user.username,
    )
    return jsonify(_serialize_custom_domain(domain))


@api_bp.route("/wikis/<owner>/<slug>/custom-domains/<int:domain_id>", methods=["DELETE"])
@api_auth_required
@rate_limit_writes()
def delete_custom_domain(owner, slug, domain_id):
    _, wiki, err = _get_wiki_or_404(owner, slug)
    if err:
        return err
    if request.current_user.id != wiki.owner_id:
        return {"error": "forbidden", "message": "Only the owner can manage custom domains"}, 403
    domain = CustomDomain.query.filter_by(id=domain_id, wiki_id=wiki.id).first()
    if not domain:
        return {"error": "not_found", "message": "Custom domain not found"}, 404
    hostname = domain.hostname
    db.session.delete(domain)
    db.session.commit()
    append_event_to_repo(
        wiki.owner.username,
        wiki.slug,
        "custom_domain.delete",
        hostname=hostname,
        actor=request.current_user.username,
    )
    return "", 204


def _data_source_path(raw_path):
    from app.page_utils import normalize_repo_path
    # Data files are addressed by their literal repo path. Unlike Markdown
    # reader URLs, underscores in CSV/TSV filenames must not become spaces.
    path = normalize_repo_path(raw_path)
    if os.path.splitext(path)[1].lower() not in {".csv", ".tsv"} or _is_wikihub_plumbing_path(path):
        return None
    return path


@api_bp.route("/wikis/<owner>/<slug>/data-sources/<path:page_path>", methods=["GET"])
@api_auth_required
def get_data_source(owner, slug, page_path):
    owner_user, wiki, err = _get_wiki_or_404(owner, slug)
    if err:
        return err
    if request.current_user.id != wiki.owner_id:
        return {"error": "forbidden", "message": "Only the owner can manage data sources"}, 403
    path = _data_source_path(page_path)
    if not path:
        return {"error": "bad_request", "message": "Published Sheet sources must target a .csv or .tsv file"}, 400
    from app.data_tables import load_data_sources
    source = load_data_sources(owner_user.username, wiki.slug).get(path)
    return jsonify({"path": path, "source": source})


@api_bp.route("/wikis/<owner>/<slug>/data-sources/<path:page_path>", methods=["PUT"])
@api_auth_required
@rate_limit_writes()
def put_data_source(owner, slug, page_path):
    owner_user, wiki, err = _get_wiki_or_404(owner, slug)
    if err:
        return err
    if request.current_user.id != wiki.owner_id:
        return {"error": "forbidden", "message": "Only the owner can manage data sources"}, 403
    path = _data_source_path(page_path)
    if not path:
        return {"error": "bad_request", "message": "Published Sheet sources must target a .csv or .tsv file"}, 400

    from app.data_tables import DATA_SOURCES_PATH, TableSourceError, dump_data_sources, load_data_sources, source_record
    data = request.get_json(silent=True) or {}
    sources = load_data_sources(owner_user.username, wiki.slug)
    try:
        sources[path] = source_record(data.get("source_url"), sources.get(path))
    except TableSourceError as exc:
        return {"error": "bad_request", "message": str(exc)}, 400
    author_name, author_email = _current_author()
    apply_repo_changes(
        owner_user.username,
        wiki.slug,
        [{"action": "write", "path": DATA_SOURCES_PATH, "content": dump_data_sources(sources)}],
        f"Configure published Sheet source for {path}",
        author_name=author_name,
        author_email=author_email,
    )
    append_event_to_repo(owner_user.username, wiki.slug, "data_source.configure", path=path, actor=request.current_user.username)
    return jsonify({"path": path, "source": sources[path]})


@api_bp.route("/wikis/<owner>/<slug>/data-sources/<path:page_path>", methods=["DELETE"])
@api_auth_required
@rate_limit_writes()
def delete_data_source(owner, slug, page_path):
    owner_user, wiki, err = _get_wiki_or_404(owner, slug)
    if err:
        return err
    if request.current_user.id != wiki.owner_id:
        return {"error": "forbidden", "message": "Only the owner can manage data sources"}, 403
    path = _data_source_path(page_path)
    if not path:
        return {"error": "bad_request", "message": "Published Sheet sources must target a .csv or .tsv file"}, 400
    from app.data_tables import DATA_SOURCES_PATH, dump_data_sources, load_data_sources
    sources = load_data_sources(owner_user.username, wiki.slug)
    if path not in sources:
        return "", 204
    del sources[path]
    author_name, author_email = _current_author()
    apply_repo_changes(
        owner_user.username,
        wiki.slug,
        [{"action": "write", "path": DATA_SOURCES_PATH, "content": dump_data_sources(sources)}],
        f"Remove published Sheet source for {path}",
        author_name=author_name,
        author_email=author_email,
    )
    append_event_to_repo(owner_user.username, wiki.slug, "data_source.delete", path=path, actor=request.current_user.username)
    return "", 204


@api_bp.route("/wikis/<owner>/<slug>/data-sources/<path:page_path>/refresh", methods=["POST"])
@api_auth_required
@rate_limit_writes()
def refresh_data_source(owner, slug, page_path):
    owner_user, wiki, err = _get_wiki_or_404(owner, slug)
    if err:
        return err
    if request.current_user.id != wiki.owner_id:
        return {"error": "forbidden", "message": "Only the owner can refresh data sources"}, 403
    path = _data_source_path(page_path)
    if not path:
        return {"error": "bad_request", "message": "Published Sheet sources must target a .csv or .tsv file"}, 400

    from app.data_tables import (
        DATA_SOURCES_PATH,
        TableSourceError,
        dump_data_sources,
        fetch_sheet_csv,
        load_data_sources,
        mark_source_synced,
    )
    sources = load_data_sources(owner_user.username, wiki.slug)
    source = sources.get(path)
    if not source:
        return {"error": "not_found", "message": "No published Sheet source is configured for this table"}, 404
    try:
        table_bytes = fetch_sheet_csv(
            source.get("source_url"),
            destination_extension=os.path.splitext(path)[1],
        )
    except TableSourceError as exc:
        return {"error": "source_error", "message": str(exc)}, 422

    sources[path] = mark_source_synced(source)
    author_name, author_email = _current_author()
    changed = apply_repo_changes(
        owner_user.username,
        wiki.slug,
        [
            {"action": "write", "path": path, "content": table_bytes},
            {"action": "write", "path": DATA_SOURCES_PATH, "content": dump_data_sources(sources)},
        ],
        f"Refresh {path} from published Google Sheet",
        author_name=author_name,
        author_email=author_email,
    )
    index_repo_pages(owner_user.username, wiki.slug, wiki, reset=False)
    regenerate_public_mirror(owner_user.username, wiki.slug, load_acl_rules(owner_user.username, wiki.slug))
    db.session.commit()
    append_event_to_repo(owner_user.username, wiki.slug, "data_source.refresh", path=path, actor=request.current_user.username)
    return jsonify({
        "path": path,
        "changed": bool(changed),
        "bytes": len(table_bytes),
        "source": sources[path],
        "url": f"/@{owner_user.username}/{wiki.slug}/{url_path_from_page_path(path, strip_md=False)}",
    })


@api_bp.route("/wikis/<owner>/<slug>", methods=["DELETE"])
@api_auth_required
def delete_wiki(owner, slug):
    owner_user, wiki, err = _get_wiki_or_404(owner, slug)
    if err:
        return err

    if request.current_user.id != wiki.owner_id:
        return {"error": "forbidden", "message": "Only the owner can delete a wiki"}, 403
    if wiki.slug == owner_user.username:
        return {"error": "forbidden", "message": "Personal wikis cannot be deleted"}, 403

    db.session.delete(wiki)
    db.session.commit()
    delete_wiki_repos(owner_user.username, wiki.slug)
    return "", 204


@api_bp.route("/wikis/<owner>/<slug>/rename", methods=["POST"])
@api_auth_required
@rate_limit_writes()
def rename_wiki(owner, slug):
    owner_user, wiki, err = _get_wiki_or_404(owner, slug)
    if err:
        return err
    if request.current_user.id != wiki.owner_id:
        return {"error": "forbidden", "message": "Only the owner can rename a wiki"}, 403
    if wiki.slug == owner_user.username:
        return {"error": "forbidden", "message": "Personal wikis cannot be renamed"}, 403

    data = request.get_json(silent=True) or {}
    new_slug = data.get("slug", "").strip().lower()
    new_slug = "".join(c for c in new_slug if c.isalnum() or c in "-_")
    if not new_slug or len(new_slug) < 2:
        return {"error": "invalid", "message": "Slug must be at least 2 characters"}, 400
    if new_slug == wiki.slug:
        return {"error": "invalid", "message": "New slug is the same as the current one"}, 400
    if Wiki.query.filter_by(owner_id=wiki.owner_id, slug=new_slug).first():
        return {"error": "conflict", "message": f"Wiki '{new_slug}' already exists"}, 409
    # clear redirect if it points to this same wiki (renaming back)
    existing_redir = WikiSlugRedirect.query.filter_by(owner_id=wiki.owner_id, old_slug=new_slug).first()
    if existing_redir:
        if existing_redir.wiki_id == wiki.id:
            db.session.delete(existing_redir)
        else:
            return {"error": "conflict", "message": f"Slug '{new_slug}' is reserved by another wiki's redirect"}, 409

    old_slug = wiki.slug
    repos_dir = current_app.config["REPOS_DIR"]
    safe_user = "".join(c for c in owner_user.username if c.isalnum() or c in "-_")

    # rename git repos on disk
    for suffix in ["", "-public"]:
        old_path = os.path.join(repos_dir, safe_user, f"{old_slug}{suffix}.git")
        new_path = os.path.join(repos_dir, safe_user, f"{new_slug}{suffix}.git")
        if os.path.isdir(old_path):
            os.rename(old_path, new_path)
            # update hook config if present
            hook_conf = os.path.join(new_path, "hooks", "wikihub.conf")
            if os.path.exists(hook_conf):
                with open(hook_conf, "w") as f:
                    f.write(f"username={owner_user.username}\nslug={new_slug}\n")

    # update DB
    wiki.slug = new_slug
    if data.get("title"):
        wiki.title = data["title"]

    # create redirect from old slug
    WikiSlugRedirect.query.filter_by(owner_id=wiki.owner_id, old_slug=old_slug).delete()
    db.session.add(WikiSlugRedirect(owner_id=wiki.owner_id, old_slug=old_slug, wiki_id=wiki.id))
    db.session.commit()

    return jsonify({"slug": wiki.slug, "old_slug": old_slug, "url": f"/@{owner_user.username}/{wiki.slug}"})


# --- fork / star ---

@api_bp.route("/wikis/<owner>/<slug>/fork", methods=["POST"])
@api_auth_required
def fork_wiki(owner, slug):
    """server-side git clone --bare into caller's namespace."""
    owner_user, source_wiki, err = _get_wiki_or_404(owner, slug)
    if err:
        return err

    user = request.current_user
    if Wiki.query.filter_by(owner_id=user.id, slug=slug).first():
        return {"error": "conflict", "message": f"You already have a wiki called '{slug}'"}, 409

    wiki_count = Wiki.query.filter_by(owner_id=user.id).count()
    limit = user.effective_wiki_limit()
    if wiki_count >= limit:
        return {"error": "too_many", "message": f"You've reached the limit of {limit} wikis"}, 429

    # Forking copies title/description/content: only for callers who can read
    # the source (plan 3d). The checks above reveal nothing about it.
    if not viewer_can_read_wiki(source_wiki, user, owner=owner_user):
        return _restricted_wiki_response(user)

    # clone the public mirror (or authoritative if owner)
    is_owner = user.id == source_wiki.owner_id
    from app.git_backend import _repo_path
    src_repo = _repo_path(owner, slug, public=not is_owner)
    dst_repo = _repo_path(user.username, slug)

    os.makedirs(os.path.dirname(dst_repo), exist_ok=True)
    subprocess.run(["git", "clone", "--bare", src_repo, dst_repo], check=True, capture_output=True)

    # create wiki record (visibility reset to private per spec)
    forked_wiki = Wiki(
        owner_id=user.id,
        slug=slug,
        title=source_wiki.title,
        description=source_wiki.description,
        forked_from_id=source_wiki.id,
    )
    db.session.add(forked_wiki)

    # create fork record
    fork_record = Fork(
        source_wiki_id=source_wiki.id,
        forked_wiki_id=0,  # placeholder, set after flush
        user_id=user.id,
    )
    db.session.flush()
    fork_record.forked_wiki_id = forked_wiki.id
    db.session.add(fork_record)

    # init public mirror for the fork
    pub_repo = _repo_path(user.username, slug, public=True)
    if not os.path.isdir(pub_repo):
        subprocess.run(["git", "init", "--bare", pub_repo], check=True, capture_output=True)
        subprocess.run(["git", "symbolic-ref", "HEAD", "refs/heads/main"],
                       cwd=pub_repo, check=True, capture_output=True)

    sync_page_to_repo(user.username, slug, ".wikihub/acl", "* private\n", message="Reset ACL to private after fork")
    index_repo_pages(user.username, slug, forked_wiki, reset=True)
    regenerate_public_mirror(user.username, slug, load_acl_rules(user.username, slug))
    append_event_to_repo(user.username, slug, "wiki.fork", actor=user.username, forked_from=f"{owner_user.username}/{source_wiki.slug}")
    sync_wiki_counters(source_wiki)
    db.session.commit()

    return jsonify({
        "id": forked_wiki.id,
        "owner": user.username,
        "slug": slug,
        "forked_from": f"{owner}/{slug}",
        "web_url": f"/@{user.username}/{slug}",
    }), 201


@api_bp.route("/wikis/<owner>/<slug>/star", methods=["POST"])
@api_auth_required
def star_wiki(owner, slug):
    owner_user, wiki, err = _get_wiki_or_404(owner, slug)
    if err:
        return err

    user = request.current_user
    existing = Star.query.filter_by(user_id=user.id, wiki_id=wiki.id).first()
    if existing:
        return {"error": "conflict", "message": "Already starred"}, 409

    star = Star(user_id=user.id, wiki_id=wiki.id)
    db.session.add(star)
    db.session.flush()
    sync_wiki_counters(wiki)
    db.session.commit()

    return jsonify({"starred": True, "star_count": wiki.star_count}), 201


@api_bp.route("/wikis/<owner>/<slug>/star", methods=["DELETE"])
@api_auth_required
def unstar_wiki(owner, slug):
    owner_user, wiki, err = _get_wiki_or_404(owner, slug)
    if err:
        return err

    user = request.current_user
    star = Star.query.filter_by(user_id=user.id, wiki_id=wiki.id).first()
    if not star:
        return {"error": "not_found", "message": "Not starred"}, 404

    db.session.delete(star)
    db.session.flush()
    sync_wiki_counters(wiki)
    db.session.commit()

    return jsonify({"starred": False, "star_count": wiki.star_count})


# --- page endpoints ---

@api_bp.route("/wikis/<owner>/<slug>/pages", methods=["POST"])
@api_auth_optional
@rate_limit_writes()
def create_page(owner, slug):
    owner_user, wiki, err = _get_wiki_or_404(owner, slug)
    if err:
        return err

    data = request.get_json(silent=True) or {}
    path = data.get("path", "").strip()
    content = data.get("content", "")
    requested_visibility = data.get("visibility")
    anonymous = bool(data.get("anonymous", False))
    # when anonymous, claimable defaults to True per wikihub-7b2r spec
    claimable = bool(data.get("claimable", True)) if anonymous else False

    if not path:
        return {"error": "bad_request", "message": "path is required"}, 400

    max_page = current_app.config["MAX_PAGE_SIZE"]
    if len(content.encode("utf-8")) > max_page:
        return {"error": "too_large", "message": f"Page content exceeds {max_page // (1024*1024)}MB limit"}, 413

    if _is_acl_file_path(path):
        if not _current_user_is_owner(wiki):
            return {"error": "forbidden", "message": "Only the owner can update wiki ACL"}, 403
        _write_acl_file_and_reindex(owner_user, wiki, content, "Update .wikihub/acl")
        db.session.commit()
        return jsonify({"path": ACL_FILE_PATH, "reindexed": True}), 201
    if _is_sidebar_file_path(path):
        if not _current_user_is_owner(wiki):
            return _sidebar_file_forbidden()
        return _write_sidebar_file(owner_user, wiki, content, status=201)
    if _is_wikihub_plumbing_path(path):
        return _reject_wikihub_plumbing_path()

    if Page.query.filter_by(wiki_id=wiki.id, path=path).first():
        return {"error": "conflict", "message": f"Page '{path}' already exists"}, 409

    acl_rules = load_acl_rules(owner_user.username, wiki.slug)
    user = getattr(request, "current_user", None)
    is_owner = bool(user and user.id == wiki.owner_id)
    if not is_owner:
        inherited_visibility = resolve_visibility(path, acl_rules)
        if not can_write(path, acl_rules, _current_username(), inherited_visibility):
            return {"error": "forbidden", "message": "You need edit access to this page"}, 403

    if is_owner and requested_visibility:
        content = _set_page_visibility_in_content(path, content, requested_visibility)

    frontmatter = _page_frontmatter(path, content)
    visibility = (
        frontmatter.get("visibility")
        or (requested_visibility if is_owner else None)
        or resolve_visibility(path, acl_rules)
    )
    if not is_owner and visibility != resolve_visibility(path, acl_rules):
        visibility = resolve_visibility(path, acl_rules)
        content = _set_page_visibility_in_content(path, content, visibility)

    # Store the page-level enum, not an ACL-file token. resolve_visibility() can
    # return `unlisted-view`/`public-view`; persist `unlisted`/`public` so the DB
    # column and list_pages report valid page visibilities (wikihub issue #15).
    visibility = _stored_page_visibility(visibility, resolve_visibility(path, acl_rules))

    page = Page(
        wiki_id=wiki.id,
        path=path,
        visibility=visibility,
        author=_current_username(),
        anonymous=anonymous,
        claimable=claimable,
    )
    update_page_metadata(page, content, frontmatter)
    db.session.add(page)
    db.session.flush()
    refresh_wikilinks_for_page(page, content)
    if anonymous:
        author_name, author_email = "Anonymous", "anonymous@wikihub.md"
    else:
        author_name, author_email = _current_author()
    sync_page_to_repo(owner_user.username, wiki.slug, path, content, message=f"Create {path}", author_name=author_name, author_email=author_email)
    append_event_to_repo(owner_user.username, wiki.slug, "page.create", path=path, visibility=page.visibility, actor=_current_username())
    update_mirror_page(owner_user.username, wiki.slug, path, acl_rules)
    db.session.commit()

    return jsonify({
        "id": page.id,
        "path": page.path,
        "title": page.title,
        "visibility": page.visibility,
        "anonymous": page.anonymous,
        "claimable": page.claimable,
        "author": None if page.anonymous else page.author,
        "url": f"/@{owner_user.username}/{wiki.slug}/{url_path_from_page_path(path, strip_md=True)}",
    }), 201


@api_bp.route("/wikis/<owner>/<slug>/pages", methods=["GET"])
@api_auth_optional
def list_pages(owner, slug):
    owner_user, wiki, err = _get_wiki_or_404(owner, slug)
    if err:
        return err

    acl_rules = load_acl_rules(owner_user.username, wiki.slug)
    user = getattr(request, "current_user", None)
    username = user.username if user else None
    is_owner = bool(user and user.id == wiki.owner_id)

    pages = []
    for page in Page.query.filter_by(wiki_id=wiki.id).order_by(Page.path.asc()).all():
        if _is_wikihub_plumbing_path(page.path):
            continue
        # wikihub-mnjc: a listing is discovery. Non-owners see public pages
        # plus pages explicitly granted to them — never unlisted ones, which
        # stay readable only by direct link.
        if is_owner or is_discoverable(page.path, acl_rules, page.visibility) or (
            username and any(u == username for u, _r in resolve_grants(page.path, acl_rules))
            and can_read(page.path, acl_rules, username, page.visibility)
        ):
            pages.append({
                "path": page.path,
                "title": page.title,
                "visibility": page.visibility,
                "updated_at": page.updated_at.isoformat(),
                "curation": curation_effective(owner_id=owner_user.id, wiki_id=wiki.id, page_id=page.id),
            })
    return jsonify({"pages": pages, "total": len(pages)})


@api_bp.route("/wikis/<owner>/<slug>/pages/<path:page_path>", methods=["GET"])
@api_auth_optional
def read_page(owner, slug, page_path):
    owner_user, wiki, err = _get_wiki_or_404(owner, slug)
    if err:
        return err

    normalized_page_path = _normalize_page_path_param(page_path)
    if _is_sidebar_file_path(normalized_page_path) and _current_user_is_owner(wiki):
        content = read_file_from_repo(owner_user.username, wiki.slug, SIDEBAR_FILE_PATH, public=False)
        if content is None:
            return {"error": "not_found", "message": "No sidebar file"}, 404
        return jsonify({"path": SIDEBAR_FILE_PATH, "content": content})
    if _is_wikihub_plumbing_path(normalized_page_path):
        return {"error": "not_found", "message": "Page not found"}, 404

    page = _lookup_page(wiki.id, page_path)
    if not page:
        return {"error": "not_found", "message": "Page not found"}, 404

    # check read permission
    user = getattr(request, "current_user", None)
    is_owner = bool(user and user.id == wiki.owner_id)
    acl_rules = load_acl_rules(owner_user.username, wiki.slug)
    if not is_owner:
        if not can_read(page.path, acl_rules, user.username if user else None, page.visibility):
            # wikihub-dkp8: the page EXISTS but the caller lacks read access.
            # Return 403 (authed) / 401 (anon) so agents — including
            # wikihub_get_page — can tell "restricted" apart from a 404
            # "does not exist". Never leak title/content/frontmatter here.
            if user:
                return {
                    "error": "forbidden",
                    "message": "This page is restricted — it exists but you don't have access.",
                    "sign_in_url": "https://wikihub.md/auth/login",
                }, 403
            resp = jsonify({
                "error": "authentication_required",
                "message": "This page is restricted — sign in to check your access.",
                "sign_in_url": "https://wikihub.md/auth/login",
            })
            resp.status_code = 401
            resp.headers["WWW-Authenticate"] = 'Bearer realm="wikihub"'
            resp.headers["Cache-Control"] = "no-store"
            return resp

    # Lightweight liveness poll (reader "page updated" indicator, wikihub live-reload).
    # Returns only the content_hash + updated_at without reading the file from the
    # repo — the cheapest surface that lets a viewer detect fresh content. ACL has
    # already been enforced above, so this leaks nothing a full read wouldn't.
    # Distinct param name from the sidepeek `?fragment=1` JSON endpoint to avoid
    # conflicting once that branch lands.
    if request.args.get("meta") == "1":
        resp = jsonify({
            "path": page.path,
            "content_hash": page.content_hash,
            "updated_at": page.updated_at.isoformat(),
        })
        if page.content_hash:
            resp.headers["ETag"] = f'"{page.content_hash}"'
        resp.headers["Cache-Control"] = "no-store"
        return resp

    use_public_repo = not is_owner and page.visibility != "private"
    content = read_file_from_repo(owner_user.username, wiki.slug, page.path, public=use_public_repo)
    if content is None and page.visibility == "private" and user:
        content = read_file_from_repo(owner_user.username, wiki.slug, page.path, public=False)
    # Private bands are owner-only (grantees of private pages read the
    # authoritative repo above). Fail closed: a stripping error raises.
    content = content_for_viewer(content, viewer_is_owner=is_owner)

    etag = f'"{page.content_hash}"' if page.content_hash else None

    wants_markdown = "text/markdown" in request.headers.get("Accept", "")
    if wants_markdown:
        resp = Response(
            content or "",
            content_type="text/markdown; charset=utf-8",
            headers={"Vary": "Accept"},
        )
        if etag:
            resp.headers["ETag"] = etag
        return resp

    body_payload = {
        "id": page.id,
        "path": page.path,
        "title": page.title,
        "visibility": page.visibility,
        "content": content,
        "excerpt": page.excerpt,
        "frontmatter": page.frontmatter_json,
        "content_hash": page.content_hash,
        "anonymous": page.anonymous,
        "claimable": page.claimable,
        "author": None if page.anonymous else page.author,
        "updated_at": page.updated_at.isoformat(),
        "curation": curation_effective(owner_id=owner_user.id, wiki_id=wiki.id, page_id=page.id),
    }

    # Sections shared with this account (wikihub-td1). A separate read-only
    # field: `content` stays the text a non-owner may edit and send back.
    shared = None
    if user and not is_owner:
        shared = shared_view(read_file_from_repo(owner_user.username, wiki.slug, page.path, public=False), user.username)
    if shared is not None:
        body_payload["content_with_shared_sections"] = shared

    # Optional include=backlinks (comma-separated for forward compatibility:
    # ?include=backlinks,outgoing_links could be supported later in the same shape).
    includes = {tok.strip() for tok in (request.args.get("include") or "").split(",") if tok.strip()}
    if "backlinks" in includes:
        sources = [src for src in get_backlinks_for_page(page, include_private_bands=is_owner) if not _is_wikihub_plumbing_path(src.path)]
        # Apply ACL: do not surface a private backlink source to a viewer who
        # can't read it. The fact that it links here is itself information.
        viewer_username = user.username if user else None
        body_payload["backlinks"] = [
            serialize_backlink(src)
            for src in sources
            if is_owner or can_read(src.path, acl_rules, viewer_username, src.visibility)
        ]

    resp = jsonify(body_payload)
    if etag:
        resp.headers["ETag"] = etag
    if shared is not None:
        resp.headers["Cache-Control"] = "private, no-store"
    return resp


@api_bp.route("/wikis/<owner>/<slug>/pages/<path:page_path>/backlinks", methods=["GET"])
@api_auth_optional
def page_backlinks(owner, slug, page_path):
    """List pages in this wiki that wikilink to the given page.

    Intra-wiki only for v1 — see app/backlinks.py for the resolution strategy
    (primary target_page_id match + alias-based fallback for forward refs).
    """
    owner_user, wiki, err = _get_wiki_or_404(owner, slug)
    if err:
        return err

    normalized_page_path = _normalize_page_path_param(page_path)
    if _is_wikihub_plumbing_path(normalized_page_path):
        return {"error": "not_found", "message": "Page not found"}, 404

    page = _lookup_page(wiki.id, page_path)
    if not page:
        return {"error": "not_found", "message": "Page not found"}, 404

    user = getattr(request, "current_user", None)
    is_owner = bool(user and user.id == wiki.owner_id)
    acl_rules = load_acl_rules(owner_user.username, wiki.slug)
    viewer_username = user.username if user else None
    if not is_owner and not can_read(page.path, acl_rules, viewer_username, page.visibility):
        return {"error": "not_found", "message": "Page not found"}, 404

    sources = [src for src in get_backlinks_for_page(page, include_private_bands=is_owner) if not _is_wikihub_plumbing_path(src.path)]
    visible = [
        src for src in sources
        if is_owner or can_read(src.path, acl_rules, viewer_username, src.visibility)
    ]
    return jsonify({
        "target": {"path": page.path, "title": page.title},
        "backlinks": [serialize_backlink(p) for p in visible],
        "total": len(visible),
    })


@api_bp.route("/wikis/<owner>/<slug>/pages/<path:page_path>", methods=["PUT"])
@api_auth_optional
@rate_limit_writes()
def replace_page(owner, slug, page_path):
    owner_user, wiki, err = _get_wiki_or_404(owner, slug)
    if err:
        return err

    normalized_page_path = _normalize_page_path_param(page_path)
    if _is_acl_file_path(normalized_page_path):
        if not _current_user_is_owner(wiki):
            return {"error": "forbidden", "message": "Only the owner can update wiki ACL"}, 403
        data = request.get_json(silent=True) or {}
        content = data.get("content", "")
        _write_acl_file_and_reindex(owner_user, wiki, content, "Update .wikihub/acl")
        db.session.commit()
        return jsonify({"path": ACL_FILE_PATH, "reindexed": True})
    if _is_sidebar_file_path(normalized_page_path):
        if not _current_user_is_owner(wiki):
            return _sidebar_file_forbidden()
        return _write_sidebar_file(owner_user, wiki, (request.get_json(silent=True) or {}).get("content", ""))
    if _is_wikihub_plumbing_path(normalized_page_path):
        return _reject_wikihub_plumbing_path()

    page = _lookup_page(wiki.id, page_path)
    if not page:
        return {"error": "not_found", "message": "Page not found"}, 404

    user = getattr(request, "current_user", None)
    is_owner = bool(user and user.id == wiki.owner_id)
    acl_rules = load_acl_rules(owner_user.username, wiki.slug)
    if not is_owner:
        if not can_write(page.path, acl_rules, _current_username(), page.visibility):
            return {"error": "forbidden", "message": "You need edit access to this page"}, 403

    # optimistic locking: reject if client's ETag doesn't match current content_hash
    if_match = request.headers.get("If-Match")
    if if_match:
        expected = if_match.strip().strip('"')
        if expected != page.content_hash:
            return {"error": "conflict", "message": "Page was modified since you last read it (ETag mismatch). Re-fetch and retry."}, 409

    data = request.get_json(silent=True) or {}
    content = data.get("content", "")
    new_visibility = data.get("visibility")

    if new_visibility and not is_owner:
        return {"error": "forbidden", "message": "Only the owner can change visibility"}, 403
    if is_owner and new_visibility:
        content = _set_page_visibility_in_content(page.path, content, new_visibility)
    elif not is_owner:
        content = _set_page_visibility_in_content(page.path, content, page.visibility)
        content, conflict_response = _merge_non_owner_write(owner_user, wiki, page, content)
        if conflict_response is not None:
            return conflict_response

    frontmatter = _page_frontmatter(page.path, content)
    page.visibility = _stored_page_visibility(frontmatter.get("visibility"), new_visibility, page.visibility, resolve_visibility(page.path, acl_rules))
    update_page_metadata(page, content, frontmatter)
    page.author = _current_username()
    refresh_wikilinks_for_page(page, content)
    author_name, author_email = _current_author()
    sync_page_to_repo(owner_user.username, wiki.slug, page.path, content, message=f"Update {page.path}", author_name=author_name, author_email=author_email)
    update_mirror_page(owner_user.username, wiki.slug, page.path, acl_rules)
    db.session.commit()

    return jsonify({"id": page.id, "path": page.path, "title": page.title, "visibility": page.visibility})


@api_bp.route("/wikis/<owner>/<slug>/pages/<path:page_path>", methods=["PATCH"])
@api_auth_optional
@rate_limit_writes()
def patch_page(owner, slug, page_path):
    owner_user, wiki, err = _get_wiki_or_404(owner, slug)
    if err:
        return err

    normalized_page_path = _normalize_page_path_param(page_path)
    if _is_acl_file_path(normalized_page_path):
        if not _current_user_is_owner(wiki):
            return {"error": "forbidden", "message": "Only the owner can update wiki ACL"}, 403
        data = request.get_json(silent=True) or {}
        if data.get("new_path"):
            return {"error": "bad_request", "message": ".wikihub/acl cannot be renamed"}, 400
        if data.get("append_section"):
            return {"error": "bad_request", "message": "append_section is not supported for .wikihub/acl"}, 400
        content = data.get("content")
        if content is None:
            content = read_file_from_repo(owner_user.username, wiki.slug, ACL_FILE_PATH, public=False) or ""
        _write_acl_file_and_reindex(owner_user, wiki, content, "Update .wikihub/acl")
        db.session.commit()
        return jsonify({"path": ACL_FILE_PATH, "reindexed": True})
    if _is_sidebar_file_path(normalized_page_path):
        if not _current_user_is_owner(wiki):
            return _sidebar_file_forbidden()
        data = request.get_json(silent=True) or {}
        if data.get("new_path") or data.get("append_section"):
            return {"error": "bad_request", "message": ".wikihub/sidebar.md supports content replacement only"}, 400
        content = data.get("content")
        if content is None:
            content = read_file_from_repo(owner_user.username, wiki.slug, SIDEBAR_FILE_PATH, public=False) or ""
        return _write_sidebar_file(owner_user, wiki, content)
    if _is_wikihub_plumbing_path(normalized_page_path):
        return _reject_wikihub_plumbing_path()

    page = _lookup_page(wiki.id, page_path)
    if not page:
        return {"error": "not_found", "message": "Page not found"}, 404

    user = getattr(request, "current_user", None)
    is_owner = bool(user and user.id == wiki.owner_id)
    acl_rules = load_acl_rules(owner_user.username, wiki.slug)
    if not is_owner:
        if not can_write(page.path, acl_rules, _current_username(), page.visibility):
            return {"error": "forbidden", "message": "You need edit access to this page"}, 403

    # optimistic locking: reject if client's ETag doesn't match current content_hash
    if_match = request.headers.get("If-Match")
    if if_match:
        expected = if_match.strip().strip('"')
        if expected != page.content_hash:
            return {"error": "conflict", "message": "Page was modified since you last read it (ETag mismatch). Re-fetch and retry."}, 409

    data = request.get_json(silent=True) or {}
    new_path = data.get("new_path")
    content = data.get("content")
    append_section = data.get("append_section")
    requested_visibility = data.get("visibility")

    if requested_visibility and not is_owner:
        return {"error": "forbidden", "message": "Only the owner can change visibility"}, 403

    current_content = read_file_from_repo(owner_user.username, wiki.slug, page.path, public=False) or ""
    updated_content = current_content

    if content is not None:
        updated_content = content
        if not is_owner:
            # Non-owners only ever see the band-stripped text; merge their
            # replacement back into the owner's full content.
            updated_content = _set_page_visibility_in_content(page.path, updated_content, page.visibility)
            updated_content, conflict_response = _merge_non_owner_write(owner_user, wiki, page, updated_content, current_full=current_content)
            if conflict_response is not None:
                return conflict_response
    elif append_section:
        heading = append_section.get("heading", "").strip()
        section_content = append_section.get("content", "").rstrip()
        if not heading or not section_content:
            return {"error": "bad_request", "message": "append_section requires heading and content"}, 400
        updated_content = current_content.rstrip() + f"\n\n## {heading}\n\n{section_content}\n"

    visibility_path = new_path or page.path
    if is_owner and requested_visibility:
        updated_content = _set_page_visibility_in_content(visibility_path, updated_content, requested_visibility)
    elif not is_owner:
        updated_content = _set_page_visibility_in_content(visibility_path, updated_content, page.visibility)

    author_name, author_email = _current_author()

    if new_path:
        if _is_wikihub_plumbing_path(new_path):
            return _reject_wikihub_plumbing_path()
        if Page.query.filter_by(wiki_id=wiki.id, path=new_path).first():
            return {"error": "conflict", "message": f"Path '{new_path}' already exists"}, 409

        old_path = page.path
        old_aliases = page_reference_aliases(old_path, page.title)
        rewritten_pages = []
        repo_changes = [{"action": "delete", "path": old_path}]

        for candidate in Page.query.filter_by(wiki_id=wiki.id).all():
            if _is_wikihub_plumbing_path(candidate.path):
                continue
            candidate_content = read_file_from_repo(owner_user.username, wiki.slug, candidate.path, public=False) or ""
            if candidate.id == page.id:
                candidate_content = updated_content
            rewritten = rewrite_wikilinks(candidate_content, old_aliases, new_path)
            if candidate.id == page.id or rewritten != candidate_content:
                target_path = new_path if candidate.id == page.id else candidate.path
                repo_changes.append({"action": "write", "path": target_path, "content": rewritten})
                rewritten_pages.append((candidate, target_path, rewritten))

        apply_repo_changes(
            owner_user.username,
            wiki.slug,
            repo_changes,
            f"Rename {old_path} -> {new_path}",
            author_name=author_name,
            author_email=author_email,
        )
        append_event_to_repo(owner_user.username, wiki.slug, "page.rename", old_path=old_path, new_path=new_path, actor=_current_username())

        for candidate, target_path, rewritten in rewritten_pages:
            candidate.path = target_path
            frontmatter = _page_frontmatter(target_path, rewritten)
            candidate.visibility = _stored_page_visibility(frontmatter.get("visibility"), resolve_visibility(target_path, acl_rules))
            candidate.author = _current_username() if candidate.id == page.id else candidate.author
            update_page_metadata(candidate, rewritten, frontmatter)
        db.session.flush()
        for candidate, _, rewritten in rewritten_pages:
            refresh_wikilinks_for_page(candidate, rewritten)
    else:
        frontmatter = _page_frontmatter(page.path, updated_content)
        page.visibility = _stored_page_visibility(frontmatter.get("visibility"), requested_visibility, page.visibility, resolve_visibility(page.path, acl_rules))
        page.author = _current_username()
        update_page_metadata(page, updated_content, frontmatter)
        db.session.flush()
        refresh_wikilinks_for_page(page, updated_content)
        sync_page_to_repo(
            owner_user.username,
            wiki.slug,
            page.path,
            updated_content,
            message=f"Update {page.path}",
            author_name=author_name,
            author_email=author_email,
        )
        append_event_to_repo(owner_user.username, wiki.slug, "page.update", path=page.path, visibility=page.visibility, actor=_current_username())

    update_mirror_page(owner_user.username, wiki.slug, page.path, acl_rules)
    db.session.commit()

    return jsonify({"id": page.id, "path": page.path, "title": page.title, "visibility": page.visibility})


@api_bp.route("/wikis/<owner>/<slug>/pages/<path:page_path>", methods=["DELETE"])
@api_auth_required
@rate_limit_writes()
def delete_page(owner, slug, page_path):
    owner_user, wiki, err = _get_wiki_or_404(owner, slug)
    if err:
        return err

    normalized_page_path = _normalize_page_path_param(page_path)
    if _is_acl_file_path(normalized_page_path):
        if not _current_user_is_owner(wiki):
            return {"error": "forbidden", "message": "Only the owner can delete wiki ACL"}, 403
        remove_page_from_repo(owner_user.username, wiki.slug, ACL_FILE_PATH)
        reindex_wiki_pages_and_mirror(owner_user.username, wiki.slug, wiki)
        db.session.commit()
        return "", 204
    if _is_sidebar_file_path(normalized_page_path):
        if not _current_user_is_owner(wiki):
            return _sidebar_file_forbidden()
        try:
            remove_page_from_repo(owner_user.username, wiki.slug, SIDEBAR_FILE_PATH)
        except RefUpdateConflict:
            return {"error": "conflict", "message": "The wiki changed while saving; retry"}, 409
        return "", 204
    if _is_wikihub_plumbing_path(normalized_page_path):
        return _reject_wikihub_plumbing_path()

    page = _lookup_page(wiki.id, page_path)
    if not page:
        return {"error": "not_found", "message": "Page not found"}, 404

    if request.current_user.id != wiki.owner_id:
        return {"error": "forbidden", "message": "Only the owner can delete pages"}, 403

    page_path_for_mirror = page.path
    remove_page_from_repo(owner_user.username, wiki.slug, page.path)
    append_event_to_repo(owner_user.username, wiki.slug, "page.delete", path=page.path, actor=request.current_user.username)
    db.session.delete(page)
    db.session.commit()

    acl_rules = load_acl_rules(owner_user.username, wiki.slug)
    update_mirror_page(owner_user.username, wiki.slug, page_path_for_mirror, acl_rules, deleted=True)

    return "", 204


@api_bp.route("/wikis/<owner>/<slug>/pages/<path:page_path>/visibility", methods=["POST"])
@api_auth_required
@rate_limit_writes()
def set_page_visibility(owner, slug, page_path):
    owner_user, wiki, err = _get_wiki_or_404(owner, slug)
    if err:
        return err
    if request.current_user.id != wiki.owner_id:
        return {"error": "forbidden", "message": "Only the owner can change visibility"}, 403

    normalized_page_path = _normalize_page_path_param(page_path)
    if _is_wikihub_plumbing_path(normalized_page_path):
        return _reject_wikihub_plumbing_path()

    page = _lookup_page(wiki.id, page_path)
    if not page:
        return {"error": "not_found", "message": "Page not found"}, 404

    data = request.get_json(silent=True) or {}
    visibility = data.get("visibility")
    if not visibility:
        return {"error": "bad_request", "message": "visibility is required"}, 400

    content = read_file_from_repo(owner_user.username, wiki.slug, page.path, public=False) or ""
    content = _set_page_visibility_in_content(page.path, content, visibility)
    frontmatter = _page_frontmatter(page.path, content)
    page.visibility = _stored_page_visibility(frontmatter.get("visibility"), visibility)
    update_page_metadata(page, content, frontmatter)
    refresh_wikilinks_for_page(page, content)
    sync_page_to_repo(owner_user.username, wiki.slug, page.path, content, message=f"Set visibility for {page.path}")
    append_event_to_repo(owner_user.username, wiki.slug, "page.visibility", path=page.path, visibility=page.visibility, actor=request.current_user.username)
    regenerate_public_mirror(owner_user.username, wiki.slug, load_acl_rules(owner_user.username, wiki.slug))
    db.session.commit()

    return jsonify({"path": page.path, "visibility": page.visibility})


@api_bp.route("/wikis/<owner>/<slug>/bulk-visibility", methods=["POST"])
@api_auth_required
@rate_limit_writes()
def bulk_visibility(owner, slug):
    """change visibility for multiple pages at once."""
    owner_user, wiki, err = _get_wiki_or_404(owner, slug)
    if err:
        return err
    if request.current_user.id != wiki.owner_id:
        return {"error": "forbidden", "message": "Only the owner can change visibility"}, 403

    data = request.get_json(silent=True) or {}
    paths = data.get("paths", [])
    visibility = data.get("visibility")
    if not paths or not visibility:
        return {"error": "bad_request", "message": "paths and visibility are required"}, 400

    # expand folder prefixes into page paths
    expanded = set()
    for p in paths:
        if _is_wikihub_plumbing_path(p):
            continue
        if p.endswith("/"):
            for page in Page.query.filter_by(wiki_id=wiki.id).filter(Page.path.startswith(p)).all():
                if not _is_wikihub_plumbing_path(page.path):
                    expanded.add(page.path)
        else:
            expanded.add(p)

    acl_rules = load_acl_rules(owner_user.username, wiki.slug)
    repo_changes = []
    updated = []

    for page_path in expanded:
        page = Page.query.filter_by(wiki_id=wiki.id, path=page_path).first()
        if not page:
            continue
        content = read_file_from_repo(owner_user.username, wiki.slug, page.path, public=False) or ""
        content = _set_page_visibility_in_content(page.path, content, visibility)
        frontmatter = _page_frontmatter(page.path, content)
        page.visibility = _stored_page_visibility(frontmatter.get("visibility"), visibility)
        update_page_metadata(page, content, frontmatter)
        refresh_wikilinks_for_page(page, content)
        repo_changes.append({"action": "write", "path": page.path, "content": content})
        updated.append(page.path)

    if repo_changes:
        apply_repo_changes(owner_user.username, wiki.slug, repo_changes,
                           f"Bulk set visibility to {visibility} for {len(updated)} pages")
        append_event_to_repo(owner_user.username, wiki.slug, "bulk.visibility",
                             visibility=visibility, count=len(updated),
                             actor=request.current_user.username)
        regenerate_public_mirror(owner_user.username, wiki.slug, acl_rules)
        db.session.commit()

    return jsonify({"updated": updated, "visibility": visibility})


@api_bp.route("/wikis/<owner>/<slug>/bulk-delete", methods=["POST"])
@api_auth_required
@rate_limit_writes()
def bulk_delete(owner, slug):
    """delete multiple pages (supports folder prefixes)."""
    owner_user, wiki, err = _get_wiki_or_404(owner, slug)
    if err:
        return err
    if request.current_user.id != wiki.owner_id:
        return {"error": "forbidden", "message": "Only the owner can delete pages"}, 403

    data = request.get_json(silent=True) or {}
    paths = data.get("paths", [])
    if not paths:
        return {"error": "bad_request", "message": "paths is required"}, 400

    # expand folder prefixes into page paths
    expanded = set()
    for p in paths:
        if _is_wikihub_plumbing_path(p):
            continue
        if p.endswith("/"):
            for page in Page.query.filter_by(wiki_id=wiki.id).filter(Page.path.startswith(p)).all():
                if not _is_wikihub_plumbing_path(page.path):
                    expanded.add(page.path)
        else:
            expanded.add(p)

    repo_changes = []
    deleted = []
    for page_path in expanded:
        page = Page.query.filter_by(wiki_id=wiki.id, path=page_path).first()
        if not page:
            continue
        repo_changes.append({"action": "delete", "path": page.path})
        deleted.append(page.path)
        db.session.delete(page)

    if repo_changes:
        apply_repo_changes(owner_user.username, wiki.slug, repo_changes,
                           f"Bulk delete {len(deleted)} pages")
        append_event_to_repo(owner_user.username, wiki.slug, "bulk.delete",
                             count=len(deleted), actor=request.current_user.username)
        acl_rules = load_acl_rules(owner_user.username, wiki.slug)
        regenerate_public_mirror(owner_user.username, wiki.slug, acl_rules)
        db.session.commit()

    return jsonify({"deleted": deleted})


@api_bp.route("/wikis/<owner>/<slug>/pages/<path:page_path>/claim", methods=["POST"])
@api_auth_required
@rate_limit_writes()
def claim_page(owner, slug, page_path):
    """Claim authorship of an anonymous+claimable page. (wikihub-7b2r)
    Any authenticated user can claim — first-come-first-served."""
    owner_user, wiki, err = _get_wiki_or_404(owner, slug)
    if err:
        return err

    normalized_page_path = _normalize_page_path_param(page_path)
    if _is_wikihub_plumbing_path(normalized_page_path):
        return {"error": "not_found", "message": "Page not found"}, 404

    page = _lookup_page(wiki.id, page_path)
    if not page:
        return {"error": "not_found", "message": "Page not found"}, 404

    if not page.anonymous:
        return {"error": "not_claimable", "message": "Page is not anonymous"}, 409
    if not page.claimable:
        return {"error": "not_claimable", "message": "Page is anonymous but not claimable"}, 409

    claimer = request.current_user
    page.author = claimer.username
    page.anonymous = False
    page.claimable = False
    db.session.commit()

    return jsonify({
        "id": page.id,
        "path": page.path,
        "title": page.title,
        "visibility": page.visibility,
        "anonymous": False,
        "claimable": False,
        "author": claimer.username,
    })


@api_bp.route("/wikis/<owner>/<slug>/pages/<path:page_path>/share", methods=["POST"])
@api_auth_required
def share_page(owner, slug, page_path):
    owner_user, wiki, err = _get_wiki_or_404(owner, slug)
    if err:
        return err
    if request.current_user.id != wiki.owner_id:
        return {"error": "forbidden", "message": "Only the owner can manage sharing"}, 403

    page_path = _normalize_page_path_param(page_path)

    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip().lower()
    email = (data.get("email") or "").strip().lower()
    role = (data.get("role") or "").strip().lower()
    if not username and email:
        target = User.query.filter_by(email=email).first()
        if not target:
            return {"error": "not_found", "message": f"No user found with email '{email}'"}, 404
        username = target.username
    if not username or role not in {"read", "edit"}:
        return {"error": "bad_request", "message": "username (or email) and role (read|edit) are required"}, 400

    acl_text = read_file_from_repo(owner_user.username, wiki.slug, ".wikihub/acl", public=False) or "* private\n"
    acl_line = f"{page_path} @{username}:{role}"
    if acl_line not in acl_text.splitlines():
        acl_text = acl_text.rstrip() + f"\n{acl_line}\n"
        sync_page_to_repo(owner_user.username, wiki.slug, ".wikihub/acl", acl_text, message=f"Share {page_path} with @{username}:{role}")
        append_event_to_repo(owner_user.username, wiki.slug, "page.share", path=page_path, grant=f"@{username}:{role}", actor=request.current_user.username)
        reindex_wiki_pages_and_mirror(owner_user.username, wiki.slug, wiki)
        db.session.commit()

    return jsonify({"path": page_path, "grant": f"@{username}:{role}"})


# --- general share / unshare / list-grants -----------------------------------

@api_bp.route("/wikis/<owner>/<slug>/share", methods=["POST"])
@api_auth_required
def share_wiki(owner, slug):
    """grant access at page, folder, or wiki level.
    body: {"pattern": "*"|"folder/*"|"page.md", "username": "...", "role": "read|edit"}"""
    owner_user, wiki, err = _get_wiki_or_404(owner, slug)
    if err:
        return err
    if request.current_user.id != wiki.owner_id:
        return {"error": "forbidden", "message": "Only the owner can manage sharing"}, 403

    data = request.get_json(silent=True) or {}
    pattern = (data.get("pattern") or "").strip()
    username = (data.get("username") or "").strip().lower()
    email = (data.get("email") or "").strip().lower()
    role = (data.get("role") or "").strip().lower()
    if not pattern or role not in {"read", "edit"}:
        return {"error": "bad_request", "message": "pattern and role (read|edit) are required"}, 400
    if not username and not email:
        return {"error": "bad_request", "message": "username or email is required"}, 400

    # resolve email → username if an account already exists
    if not username and email:
        existing = User.query.filter_by(email=email).first()
        if existing:
            username = existing.username

    ctx = _email_share_context(owner_user, wiki, request.current_user)

    # no resolvable username yet — stash as a pending invite by email
    if not username:
        row, _ = _upsert_pending_invite(
            wiki_id=wiki.id, pattern=pattern, email=email, role=role,
            invited_by_id=request.current_user.id,
        )
        db.session.commit()
        _notify_pending_email(email=email, role=role, ctx=ctx, token=row.token)
        return jsonify({"pattern": pattern, "invited": email, "role": role})

    target = User.query.filter_by(username=username).first()
    if not target:
        return {"error": "not_found", "message": f"User '{username}' not found"}, 404

    acl_text = read_file_from_repo(owner_user.username, wiki.slug, ".wikihub/acl", public=False) or "* private\n"
    acl_line = f"{pattern} @{username}:{role}"
    newly_granted = acl_line not in acl_text.splitlines()
    if newly_granted:
        acl_text = acl_text.rstrip() + f"\n{acl_line}\n"
        sync_page_to_repo(owner_user.username, wiki.slug, ".wikihub/acl", acl_text,
                          message=f"Share {pattern} with @{username}:{role}")
        append_event_to_repo(owner_user.username, wiki.slug, "page.share",
                             pattern=pattern, grant=f"@{username}:{role}",
                             actor=request.current_user.username)
        reindex_wiki_pages_and_mirror(owner_user.username, wiki.slug, wiki)
        db.session.commit()
    if newly_granted and target.id != request.current_user.id:
        _notify_existing_user(target_username=username, role=role, ctx=ctx)

    return jsonify({"pattern": pattern, "grant": f"@{username}:{role}"})


def _email_share_context(owner_user, wiki, inviter_user):
    """Gather the shared fields every share-invite email needs."""
    return {
        "inviter_name": inviter_user.display_name or inviter_user.username,
        "wiki_owner": owner_user.username,
        "wiki_slug": wiki.slug,
        "wiki_title": wiki.title or wiki.slug,
        "server_url": resolve_server_url(current_app, request),
    }


def _notify_existing_user(*, target_username, role, ctx):
    """Fire a share-invite email to an already-registered user; safe no-op if no email."""
    target = User.query.filter_by(username=target_username).first()
    if not target or not target.email:
        return
    send_share_invite_existing_user(to=target.email, role=role, **ctx)


def _notify_pending_email(*, email, role, ctx, token=None):
    send_share_invite_pending(to=email, role=role, token=token, **ctx)


def _upsert_pending_invite(*, wiki_id, pattern, email, role, invited_by_id):
    """Insert or update a PendingInvite row. Returns (row, created_bool).
    Newly-created rows get a random token; existing rows keep theirs so
    re-invites don't invalidate previously-sent emails."""
    existing = PendingInvite.query.filter_by(
        wiki_id=wiki_id, pattern=pattern, email=email
    ).first()
    if existing:
        if existing.role != role:
            existing.role = role
            existing.invited_by_id = invited_by_id
        if not existing.token:
            existing.token = secrets.token_urlsafe(32)
        return existing, False
    row = PendingInvite(
        wiki_id=wiki_id, pattern=pattern, email=email, role=role,
        token=secrets.token_urlsafe(32),
        invited_by_id=invited_by_id,
    )
    db.session.add(row)
    return row, True


@api_bp.route("/wikis/<owner>/<slug>/share/bulk", methods=["POST"])
@api_auth_required
def bulk_share_wiki(owner, slug):
    """grant access to multiple users in one call.
    body: {
      "grants": [{"username"|"email": "...", "role": "read|edit", "pattern"?: "*"}, ...],
      "role"?: "read|edit",    # default for entries without their own
      "pattern"?: "*"          # default for entries without their own
    }
    returns: {"added": [...], "skipped": [...], "failed": [...]}
    - added:   grant(s) appended to the ACL
    - skipped: grant already present (idempotent)
    - failed:  could not resolve (unknown user/email, bad role/pattern, etc.)
    """
    owner_user, wiki, err = _get_wiki_or_404(owner, slug)
    if err:
        return err
    if request.current_user.id != wiki.owner_id:
        return {"error": "forbidden", "message": "Only the owner can manage sharing"}, 403

    data = request.get_json(silent=True) or {}
    grants_in = data.get("grants") or []
    if not isinstance(grants_in, list) or not grants_in:
        return {"error": "bad_request", "message": "grants array required"}, 400

    default_role = (data.get("role") or "").strip().lower()
    default_pattern = (data.get("pattern") or "*").strip() or "*"

    acl_text = read_file_from_repo(owner_user.username, wiki.slug, ".wikihub/acl", public=False) or "* private\n"
    existing_lines = set(acl_text.splitlines())

    added, skipped, failed, invited = [], [], [], []
    new_lines = []
    invite_writes = False

    for item in grants_in:
        if not isinstance(item, dict):
            failed.append({"input": str(item), "error": "entry must be an object"})
            continue
        raw_input = item.get("username") or item.get("email") or ""
        username = (item.get("username") or "").strip().lower()
        email = (item.get("email") or "").strip().lower()
        role = (item.get("role") or default_role or "").strip().lower()
        pattern = (item.get("pattern") or default_pattern).strip() or default_pattern

        if role not in {"read", "edit"}:
            failed.append({"input": raw_input or username or email, "error": "role must be 'read' or 'edit'"})
            continue
        if not pattern:
            failed.append({"input": raw_input or username or email, "error": "pattern required"})
            continue

        if not username and email:
            existing = User.query.filter_by(email=email).first()
            if existing:
                username = existing.username

        # no user yet — stash as pending invite (keyed on email)
        if not username:
            if not email:
                failed.append({"input": raw_input, "error": "username or email required"})
                continue
            _upsert_pending_invite(
                wiki_id=wiki.id, pattern=pattern, email=email, role=role,
                invited_by_id=request.current_user.id,
            )
            invite_writes = True
            invited.append({"pattern": pattern, "email": email, "role": role})
            continue

        target = User.query.filter_by(username=username).first()
        if not target:
            failed.append({"input": username, "error": f"user '{username}' not found"})
            continue

        acl_line = f"{pattern} @{username}:{role}"
        if acl_line in existing_lines:
            skipped.append({"pattern": pattern, "username": username, "role": role})
            continue
        existing_lines.add(acl_line)
        new_lines.append(acl_line)
        added.append({"pattern": pattern, "username": username, "role": role})

    if new_lines:
        acl_text = acl_text.rstrip() + "\n" + "\n".join(new_lines) + "\n"
        sync_page_to_repo(
            owner_user.username, wiki.slug, ".wikihub/acl", acl_text,
            message=f"Share with {len(new_lines)} user(s)",
        )
        for g in added:
            append_event_to_repo(
                owner_user.username, wiki.slug, "page.share",
                pattern=g["pattern"], grant=f"@{g['username']}:{g['role']}",
                actor=request.current_user.username,
            )
        reindex_wiki_pages_and_mirror(owner_user.username, wiki.slug, wiki)
    if new_lines or invite_writes:
        db.session.commit()

    # fire notifications after commit so we never send email on rolled-back state
    ctx = _email_share_context(owner_user, wiki, request.current_user)
    notified_users = set()
    notified_emails = set()
    for g in added:
        if g["username"] == request.current_user.username:
            continue
        if g["username"] in notified_users:
            continue
        notified_users.add(g["username"])
        _notify_existing_user(target_username=g["username"], role=g["role"], ctx=ctx)
    for inv in invited:
        if inv["email"] in notified_emails:
            continue
        notified_emails.add(inv["email"])
        # look up the token we just stashed on the row to embed in the email URL
        row = PendingInvite.query.filter_by(
            wiki_id=wiki.id, pattern=inv["pattern"], email=inv["email"]
        ).first()
        _notify_pending_email(
            email=inv["email"], role=inv["role"], ctx=ctx,
            token=row.token if row else None,
        )

    return jsonify({"added": added, "invited": invited, "skipped": skipped, "failed": failed})


@api_bp.route("/wikis/<owner>/<slug>/share", methods=["DELETE"])
@api_bp.route("/wikis/<owner>/<slug>/pages/<path:page_path>/share", methods=["DELETE"])
@api_auth_required
def unshare(owner, slug, page_path=None):
    """revoke a user's grant. body: {"username": "..."} (and optionally "pattern" for wiki-level endpoint)."""
    owner_user, wiki, err = _get_wiki_or_404(owner, slug)
    if err:
        return err
    if request.current_user.id != wiki.owner_id:
        return {"error": "forbidden", "message": "Only the owner can manage sharing"}, 403

    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip().lower()
    email = (data.get("email") or "").strip().lower()
    if not username and not email:
        return {"error": "bad_request", "message": "username or email is required"}, 400

    if page_path is not None:
        pattern = _normalize_page_path_param(page_path)
    else:
        pattern = (data.get("pattern") or "").strip()
        if not pattern:
            return {"error": "bad_request", "message": "pattern is required"}, 400

    revoked = False

    # revoke a pending invite if addressed by email
    if email:
        q = PendingInvite.query.filter_by(wiki_id=wiki.id, pattern=pattern, email=email)
        hits = q.all()
        if hits:
            for row in hits:
                db.session.delete(row)
            revoked = True

    # revoke an ACL grant if addressed by username
    if username:
        acl_text = read_file_from_repo(owner_user.username, wiki.slug, ".wikihub/acl", public=False)
        if acl_text:
            new_acl = remove_grant(acl_text, pattern, username)
            if new_acl != acl_text:
                sync_page_to_repo(owner_user.username, wiki.slug, ".wikihub/acl", new_acl,
                                  message=f"Unshare {pattern} from @{username}")
                append_event_to_repo(owner_user.username, wiki.slug, "page.unshare",
                                     pattern=pattern, target_user=username,
                                     actor=request.current_user.username)
                reindex_wiki_pages_and_mirror(owner_user.username, wiki.slug, wiki)
                revoked = True

    if revoked:
        db.session.commit()

    return jsonify({"pattern": pattern, "username": username, "email": email, "revoked": revoked})


@api_bp.route("/wikis/<owner>/<slug>/grants", methods=["GET"])
@api_bp.route("/wikis/<owner>/<slug>/pages/<path:page_path>/grants", methods=["GET"])
@api_auth_required
def list_grants(owner, slug, page_path=None):
    """list grants for a wiki or a specific page."""
    owner_user, wiki, err = _get_wiki_or_404(owner, slug)
    if err:
        return err
    if request.current_user.id != wiki.owner_id:
        return {"error": "forbidden", "message": "Only the owner can view grants"}, 403

    acl_rules = load_acl_rules(owner_user.username, wiki.slug)

    if page_path is not None:
        page_path = _normalize_page_path_param(page_path)
        grants = resolve_grants(page_path, acl_rules)
        return jsonify({"path": page_path, "grants": [{"username": u, "role": r} for u, r in grants]})

    all_grants = list_all_grants(acl_rules)
    pending = PendingInvite.query.filter_by(wiki_id=wiki.id).all()
    return jsonify({
        "grants": [{"pattern": p, "username": u, "role": r} for p, u, r in all_grants],
        "pending": [
            {"pattern": row.pattern, "email": row.email, "role": row.role,
             "invited_at": row.created_at.isoformat()}
            for row in pending
        ],
    })


@api_bp.route("/shared-with-me", methods=["GET"])
@api_auth_required
def shared_with_me():
    """list wikis/pages shared with the current user."""
    from app.acl import grants_for_user, parse_acl
    username = request.current_user.username
    results = []
    wikis = Wiki.query.join(User, Wiki.owner_id == User.id).filter(
        Wiki.owner_id != request.current_user.id
    ).all()
    for wiki in wikis:
        wiki_owner = db.session.get(User, wiki.owner_id)
        if not wiki_owner:
            continue
        acl_text = read_file_from_repo(wiki_owner.username, wiki.slug, ".wikihub/acl", public=False)
        if not acl_text:
            continue
        rules = parse_acl(acl_text)
        user_grants = grants_for_user(rules, username)
        if user_grants:
            results.append({
                "wiki": f"{wiki_owner.username}/{wiki.slug}",
                "wiki_title": wiki.title or wiki.slug,
                "owner": wiki_owner.username,
                "grants": [{"pattern": p, "role": r} for p, r in user_grants],
            })
    return jsonify({"shared": results})


@api_bp.route("/wikis/<owner>/<slug>/pages/<path:page_path>/append-section", methods=["POST"])
@api_auth_optional
def append_section(owner, slug, page_path):
    page_path = _normalize_page_path_param(page_path)
    canonical_path = url_path_from_page_path(page_path, strip_md=False)
    payload = request.get_json(silent=True) or {}
    patch_payload = {
        "heading": payload.get("heading"),
        "content": payload.get("content"),
    }
    headers = {}
    auth = request.headers.get("Authorization")
    if auth:
        headers["Authorization"] = auth
    with current_app.test_client() as client:
        resp = client.patch(
            f"/api/v1/wikis/{owner}/{slug}/pages/{canonical_path}",
            json={"append_section": patch_payload},
            headers=headers,
        )
        return (resp.get_data(), resp.status_code, resp.headers.items())


# --- search ---

def _bounded_anonymous_content_results(ordered_query, offset, limit):
    results = []
    visible_seen = 0
    sql_offset = 0
    batch_size = 100
    has_more = False

    while len(results) < limit + 1:
        batch = ordered_query.offset(sql_offset).limit(batch_size).all()
        if not batch:
            break

        for page in batch:
            if not is_content_page_path(page.path):
                continue
            if visible_seen < offset:
                visible_seen += 1
                continue
            results.append(page)
            visible_seen += 1
            if len(results) > limit:
                has_more = True
                break

        sql_offset += len(batch)
        if len(batch) < batch_size:
            break

    if has_more:
        return results[:limit], offset + limit + 1
    return results[:limit], visible_seen


@api_bp.route("/search", methods=["GET"])
@api_auth_optional
def search_pages():
    q = request.args.get("q", "").strip()
    if not q:
        return jsonify({"results": [], "total": 0})

    scope = request.args.get("scope", "global")
    wiki_param = request.args.get("wiki")
    tag = request.args.get("tag")
    limit = min(int(request.args.get("limit", 20)), 100)
    offset = int(request.args.get("offset", 0))

    query = Page.query.join(Wiki).join(User, Wiki.owner_id == User.id).filter(User.suspended_at.is_(None))
    public_search_visibilities = ("public", "public-view", "public-edit")

    # scope to specific wiki
    if scope == "wiki" and wiki_param:
        parts = wiki_param.split("/", 1)
        if len(parts) == 2:
            query = query.filter(User.username == parts[0], Wiki.slug == parts[1])

    # scope to author (all wikis by a user)
    author_param = request.args.get("author")
    if scope == "author" and author_param:
        query = query.filter(User.username == author_param)

    # only show pages the user can see
    user = getattr(request, "current_user", None)
    if not user:
        query = query.filter(Page.visibility.in_(public_search_visibilities))

    # tag filter — search tags as text cast of the JSON field
    if tag:
        query = query.filter(
            db.cast(Page.frontmatter_json["tags"], db.String).contains(tag)
        )

    # fuzzy search: combine full-text, ILIKE on title/path, and trigram similarity
    like_pattern = f"%{q}%"
    ts_query = db.func.plainto_tsquery("english", q)
    fuzzy_filter = db.or_(
        Page.search_vector.op("@@")(ts_query),
        Page.title.ilike(like_pattern),
        Page.path.ilike(like_pattern),
    )
    query = query.filter(fuzzy_filter)

    # rank: full-text rank + trigram similarity on title for ordering
    ts_rank = db.func.ts_rank(Page.search_vector, ts_query)
    trgm_sim = db.func.similarity(db.func.coalesce(Page.title, Page.path), q)
    # wikihub-f3b7: content curated against (account, wiki or page) sorts last.
    ordered_query = query.order_by(
        curated_against_sort_key(user_id_col=User.id, wiki_id_col=Wiki.id, page_id_col=Page.id),
        (ts_rank + trgm_sim).desc(),
    )

    if user:
        acl_rules_by_wiki = {}
        visible_results = []
        for page in ordered_query.all():
            if not is_content_page_path(page.path):
                continue
            if page.wiki.owner_id == user.id or page.visibility in public_search_visibilities:
                visible_results.append(page)
                continue

            acl_rules = acl_rules_by_wiki.get(page.wiki_id)
            if acl_rules is None:
                acl_rules = load_acl_rules(page.wiki.owner.username, page.wiki.slug)
                acl_rules_by_wiki[page.wiki_id] = acl_rules

            if any(username == user.username for username, _role in resolve_grants(page.path, acl_rules)):
                visible_results.append(page)

        total = len(visible_results)
        results = visible_results[offset:offset + limit]
    else:
        ordered_query = ordered_query.filter(content_page_path_filter(Page.path))
        results, total = _bounded_anonymous_content_results(ordered_query, offset, limit)

    return jsonify({
        "results": [{
            "wiki": f"{r.wiki.owner.username}/{r.wiki.slug}",
            "page": r.path,
            "title": r.title,
            "excerpt": r.excerpt,
            "visibility": r.visibility,
            "tags": (r.frontmatter_json or {}).get("tags", []),
            "curation": curation_effective(owner_id=r.wiki.owner_id, wiki_id=r.wiki_id, page_id=r.id),
        } for r in results],
        "total": total,
    })


@api_bp.route("/wikis/<owner>/<slug>/history", methods=["GET"])
@api_auth_optional
def wiki_history(owner, slug):
    owner_user, wiki, err = _get_wiki_or_404(owner, slug)
    if err:
        return err

    from app.git_backend import _repo_path

    user = getattr(request, "current_user", None)
    is_owner = bool(user and user.id == wiki.owner_id)
    repo = _repo_path(owner_user.username, wiki.slug, public=not is_owner)
    if not os.path.isdir(repo):
        return jsonify({"commits": [], "total": 0})

    limit = min(int(request.args.get("limit", 20)), 100)
    offset = max(int(request.args.get("offset", 0)), 0)
    path = request.args.get("path")
    if _is_wikihub_plumbing_path(path):
        return {"error": "not_found", "message": "Path not found"}, 404

    cmd = [
        "git",
        "-C",
        repo,
        "log",
        "--format=%H%x1f%an%x1f%aI%x1f%s",
        "--name-only",
        f"--max-count={limit}",
        f"--skip={offset}",
    ]
    if path:
        cmd += ["--", path]
    else:
        cmd += ["--", ".", ":(exclude).wikihub", ":(exclude).wikihub/**"]
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        return {"error": "git_error", "message": result.stderr.strip() or "Unable to read history"}, 500

    # parse: each commit is a format line (4 fields joined by \x1f),
    # followed by zero or more filenames, each on their own line.
    # blank lines separate commits. filenames never contain \x1f.
    commits = []
    current = None
    for line in result.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split("\x1f")
        if len(parts) == 4:
            if current:
                commits.append(current)
            sha, author, date, message = parts
            current = {
                "sha": sha,
                "author": author or "anonymous",
                "date": date,
                "message": message,
                "files_changed": [],
            }
        elif current is not None:
            if not _is_wikihub_plumbing_path(line):
                current["files_changed"].append(line)
    if current:
        commits.append(current)

    commits = [commit for commit in commits if commit["files_changed"]]
    return jsonify({"commits": commits, "total": len(commits)})


@api_bp.route("/wikis/<owner>/<slug>/revert", methods=["POST"])
@api_auth_required
@rate_limit_writes()
def revert_page(owner, slug):
    """revert a file to its content at a given commit SHA."""
    owner_user, wiki, err = _get_wiki_or_404(owner, slug)
    if err:
        return err
    if request.current_user.id != wiki.owner_id:
        return {"error": "forbidden", "message": "Only the owner can revert"}, 403

    data = request.get_json(silent=True) or {}
    sha = data.get("sha", "").strip()
    path = data.get("path", "").strip()
    if not sha or not path:
        return {"error": "invalid", "message": "sha and path are required"}, 400
    normalized_path = _normalize_page_path_param(path)
    if _is_wikihub_plumbing_path(normalized_path) and not _is_acl_file_path(normalized_path):
        return _reject_wikihub_plumbing_path()

    from app.git_backend import _repo_path

    repo = _repo_path(owner_user.username, wiki.slug)
    if not os.path.isdir(repo):
        return {"error": "not_found", "message": "Repo not found"}, 404

    # read file content at the given SHA
    result = subprocess.run(
        ["git", "-C", repo, "cat-file", "blob", f"{sha}:{path}"],
        capture_output=True, check=False,
    )
    if result.returncode != 0:
        return {"error": "not_found", "message": f"File '{path}' not found at commit {sha[:12]}"}, 404

    content = result.stdout.decode("utf-8", errors="replace")

    if _is_acl_file_path(normalized_path):
        _write_acl_file_and_reindex(owner_user, wiki, content, f"Revert .wikihub/acl to {sha[:12]}")
        db.session.commit()
        return jsonify({"path": ACL_FILE_PATH, "reindexed": True})

    # write as new commit
    sync_page_to_repo(
        owner_user.username, wiki.slug, path, content,
        message=f"Revert {path} to {sha[:12]}",
        author_name=request.current_user.username,
        author_email=f"{request.current_user.username}@wikihub",
    )

    # update DB
    page = Page.query.filter_by(wiki_id=wiki.id, path=path).first()
    if page:
        frontmatter = _page_frontmatter(path, content)
        acl_rules = load_acl_rules(owner_user.username, wiki.slug)
        page.visibility = _stored_page_visibility(frontmatter.get("visibility"), page.visibility, resolve_visibility(page.path, acl_rules))
        update_page_metadata(page, content, frontmatter)
        refresh_wikilinks_for_page(page, content)

    acl_rules = load_acl_rules(owner_user.username, wiki.slug)
    update_mirror_page(owner_user.username, wiki.slug, path, acl_rules)
    db.session.commit()

    return jsonify({"path": path, "sha": sha, "message": f"Reverted to {sha[:12]}"})


# --- admin endpoints (called by post-receive hook) ---

# The git hooks authenticate with HOOK_TOKEN; ADMIN_TOKEN stays accepted so
# repos whose hooks/wikihub.conf predates HOOK_TOKEN keep syncing.
_HOOK_TOKEN_KEYS = ("HOOK_TOKEN", "ADMIN_TOKEN")

@api_bp.route("/admin/sync-page", methods=["POST"])
def admin_sync_page():
    """internal endpoint for post-receive hook to upsert page metadata."""
    if not check_admin_token(request, config_keys=_HOOK_TOKEN_KEYS, log_success=False):
        return {"error": "unauthorized"}, 401

    data = request.get_json(silent=True) or {}
    username = data["username"]
    slug = data["slug"]
    path = data["path"]
    if _is_wikihub_plumbing_path(path):
        return "", 204

    owner = User.query.filter_by(username=username).first()
    if not owner:
        return {"error": "not_found", "message": "User not found"}, 404
    wiki = Wiki.query.filter_by(owner_id=owner.id, slug=slug).first()
    if not wiki:
        return {"error": "not_found", "message": "Wiki not found"}, 404

    page = Page.query.filter_by(wiki_id=wiki.id, path=path).first()
    if not page:
        page = Page(wiki_id=wiki.id, path=path)
        db.session.add(page)

    content = data.get("content", "")
    frontmatter = data.get("frontmatter", {})
    page.visibility = _stored_page_visibility(data.get("visibility"))
    update_page_metadata(page, content, frontmatter)
    db.session.flush()
    refresh_wikilinks_for_page(page, content)
    db.session.commit()

    return jsonify({"id": page.id, "path": page.path}), 200


@api_bp.route("/admin/delete-page", methods=["POST"])
def admin_delete_page():
    if not check_admin_token(request, config_keys=_HOOK_TOKEN_KEYS, log_success=False):
        return {"error": "unauthorized"}, 401

    data = request.get_json(silent=True) or {}
    username = data["username"]
    slug = data["slug"]
    path = data["path"]
    if _is_wikihub_plumbing_path(path):
        return "", 204

    owner = User.query.filter_by(username=username).first()
    if not owner:
        return "", 204
    wiki = Wiki.query.filter_by(owner_id=owner.id, slug=slug).first()
    if not wiki:
        return "", 204
    page = Page.query.filter_by(wiki_id=wiki.id, path=path).first()
    if page:
        db.session.delete(page)
        db.session.commit()
    return "", 204


@api_bp.route("/admin/regenerate-mirror", methods=["POST"])
def admin_regenerate_mirror():
    if not check_admin_token(request, config_keys=_HOOK_TOKEN_KEYS, log_success=False):
        return {"error": "unauthorized"}, 401

    data = request.get_json(silent=True) or {}
    username = data["username"]
    slug = data["slug"]

    if data.get("reindex"):
        owner = User.query.filter_by(username=username).first()
        if not owner:
            return {"error": "not_found", "message": "User not found"}, 404
        wiki = Wiki.query.filter_by(owner_id=owner.id, slug=slug).first()
        if not wiki:
            return {"error": "not_found", "message": "Wiki not found"}, 404
        reindex_wiki_pages_and_mirror(username, slug, wiki)
        db.session.commit()
        security_event("admin.action", "success", admin_endpoint=request.endpoint, target_user=username, target_wiki=slug, reindex=True)
        return jsonify({"status": "ok", "reindexed": True})

    acl_rules = load_acl_rules(username, slug)
    regenerate_public_mirror(username, slug, acl_rules)
    return jsonify({"status": "ok", "reindexed": False})
