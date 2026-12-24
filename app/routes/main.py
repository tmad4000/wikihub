from types import SimpleNamespace
from collections import defaultdict

from sqlalchemy import or_

from app.postgres_git import repo_directory
from flask import current_app, flash, jsonify, redirect, render_template, request, url_for
from flask_login import login_required, logout_user, current_user

from app import db
from app.auth_utils import security_event, set_user_email
from app.acl import grants_for_user, list_all_grants, parse_acl
from app.discovery import DISCOVERABLE_VISIBILITIES, discoverable_page_for_wiki, discoverable_wiki_ids, visible_wikis_for_owner
from app.git_sync import read_file_from_repo
from app.models import Wiki, Page, ApiKey, User, Star, Fork, MagicLoginToken, RetiredUsername, UsernameRedirect, ExternalIdentity, utcnow
from app.page_utils import content_page_path_filter, is_content_page_path
from app.routes import main_bp
from app.trust import trusted_user_clause
from app.curation import not_curated_against, positive_wiki_ids
import os
import shutil
from app.wiki_ops import delete_wiki_repos


@main_bp.route("/")
def index():
    from app.models import Wiki, Page
    # agent content negotiation: if the client asks for markdown, serve AGENTS.md
    # directly instead of the human landing page. wikihub-55jv
    accept = request.headers.get("Accept", "")
    if "text/markdown" in accept and "text/html" not in accept:
        from app.routes.agent_surfaces import agents_md
        return agents_md()

    visible_ids = discoverable_wiki_ids()
    featured = (
        Wiki.query.filter(Wiki.id.in_(visible_ids))
        .order_by(Wiki.star_count.desc(), Wiki.updated_at.desc())
        .limit(3)
        .all()
    ) if visible_ids else []
    resp = current_app.make_response(render_template("landing.html", featured_wikis=featured))
    # agent discovery: HTTP Link header pointing at /AGENTS.md. wikihub-5764
    resp.headers["Link"] = (
        '</AGENTS.md>; rel="alternate"; type="text/markdown"; title="Agent setup", '
        '</llms.txt>; rel="alternate"; type="text/plain"; title="LLM index"'
    )
    return resp


# Served identically on the apex, every user/wiki subdomain and custom domain
# (/robots.txt is a global path in SubdomainMiddleware), so the auth rules
# cover all hosts.
_ROBOTS_TXT = """User-agent: *
# Sign-in/sign-up endpoints start an OAuth round trip at id.ideaflow.app;
# crawlers following them only generate authorize traffic.
Disallow: /auth/
Disallow: /login
Disallow: /signup
Disallow: /logout
"""


@main_bp.route("/robots.txt")
def robots_txt():
    return current_app.response_class(_ROBOTS_TXT, mimetype="text/plain")


@main_bp.route("/curation")
def curation_policy():
    """What a "Curated against" notice means (wikihub-f3b7)."""
    return render_template("curation.html")


@main_bp.route("/roadmap")
def roadmap():
    return render_template("roadmap.html")


@main_bp.route("/offline.html")
def offline_page():
    """PWA offline fallback. Service worker hands this out when navigation fetch fails."""
    return render_template("offline.html"), 200


@main_bp.route("/explore")
def explore():
    # Editorial picks: the official wiki, then wikis with a positive curation
    # judgement (featured / official / editor_pick; wikihub-f3b7, wikihub-b8i).
    # Picks must still be discoverable, so a negative judgement or an
    # untrusted owner removes a pick.
    _EDITORIAL_PICKS = [
        ("wikihub", "wikihub"),
    ]
    public_wiki_ids = discoverable_wiki_ids(("public", "public-edit"))
    editorial = []
    for owner_name, slug in _EDITORIAL_PICKS:
        wiki = (
            Wiki.query.join(User, Wiki.owner_id == User.id)
            .filter(User.username == owner_name, Wiki.slug == slug)
            .first()
        )
        if wiki:
            editorial.append(wiki)
    picked = [wid for wid in positive_wiki_ids() if wid in public_wiki_ids]
    if picked:
        by_id = {w.id: w for w in Wiki.query.filter(Wiki.id.in_(picked)).all()}
        seen = {w.id for w in editorial}
        editorial.extend(by_id[wid] for wid in picked if wid in by_id and wid not in seen)
    # All wikis with at least one public page, excluding editorial
    editorial_ids = {wiki.id for wiki in editorial}
    all_wikis = (
        Wiki.query.filter(Wiki.id.in_(public_wiki_ids))
        .order_by(Wiki.updated_at.desc())
        .all()
    )
    all_wikis = [w for w in all_wikis if w.id not in editorial_ids]

    people = _people_directory(limit=6)

    return render_template(
        "explore.html",
        editorial=editorial,
        recent_wikis=all_wikis,
        people=people,
    )


def _global_activity_query():
    """Pages across PUBLIC wikis only, newest activity first.

    Strict no-leak: filtered at the query level to DISCOVERABLE_VISIBILITIES
    (public / public-view / public-edit). Unlisted, private, and
    public-edit-private-page content never appears here. Joined to Wiki + User
    so callers get owner/wiki without N+1 lookups.
    """
    from app.discovery import DISCOVERABLE_VISIBILITIES

    return (
        db.session.query(Page, Wiki, User)
        .join(Wiki, Page.wiki_id == Wiki.id)
        .join(User, Wiki.owner_id == User.id)
        .filter(Page.visibility.in_(DISCOVERABLE_VISIBILITIES))
        .filter(content_page_path_filter(Page.path))
        .filter(trusted_user_clause())
        .filter(not_curated_against(wiki_id_col=Wiki.id, page_id_col=Page.id))
        .order_by(Page.updated_at.desc(), Page.id.desc())
    )


def _content_activity_window(query, offset, limit):
    results = []
    content_seen = 0
    sql_offset = 0
    batch_size = 100
    needed = offset + limit

    while len(results) < limit:
        batch = query.offset(sql_offset).limit(batch_size).all()
        if not batch:
            break

        for page, wiki, user in batch:
            if not is_content_page_path(page.path):
                continue
            if content_seen < offset:
                content_seen += 1
                continue
            results.append((page, wiki, user))
            content_seen += 1
            if len(results) >= limit:
                break

        sql_offset += len(batch)
        if len(batch) < batch_size:
            break
        if content_seen >= needed and len(results) >= limit:
            break

    return results


@main_bp.route("/activity")
def activity():
    """Site-wide activity feed across public wikis. Paginated."""
    from app.feeds import activity_entry

    try:
        page_num = max(1, int(request.args.get("page", 1)))
    except (TypeError, ValueError):
        page_num = 1
    per_page = 40

    query = _global_activity_query()
    start = (page_num - 1) * per_page
    window = _content_activity_window(query, start, per_page + 1)
    rows = window[:per_page]
    has_next = len(window) > per_page
    pages = page_num + 1 if has_next else (page_num if rows else max(page_num - 1, 0))
    pagination = SimpleNamespace(
        items=rows,
        page=page_num,
        pages=pages,
        has_prev=page_num > 1,
        has_next=has_next,
        prev_num=page_num - 1,
        next_num=page_num + 1,
    )
    entries = [
        activity_entry(page, wiki, user.username, request.host_url)
        for (page, wiki, user) in pagination.items
    ]
    return render_template(
        "activity.html",
        entries=entries,
        pagination=pagination,
        rss_url="/activity.rss",
    )


@main_bp.route("/activity.rss")
def activity_rss():
    """RSS 2.0 feed for the global public activity feed."""
    from app.feeds import activity_entry, render_rss

    rows = _content_activity_window(_global_activity_query(), 0, 50)
    entries = [
        activity_entry(page, wiki, user.username, request.host_url)
        for (page, wiki, user) in rows
    ]
    site = request.host_url.rstrip("/")
    xml = render_rss(
        feed_title="WikiHub — recent activity",
        feed_link=f"{site}/activity",
        self_url=f"{site}/activity.rss",
        description="Recent page creations and updates across public WikiHub wikis.",
        entries=entries,
    )
    return current_app.response_class(xml, mimetype="application/rss+xml")


PEOPLE_SORTS = (
    ("recent", "Recently edited"),
    ("pages", "Most pages"),
    ("stars", "Most stars"),
    ("newest", "Newest"),
    ("name", "A–Z"),
)
_PEOPLE_SORT_KEYS = {key for key, _label in PEOPLE_SORTS}


@main_bp.route("/people")
def people_index():
    # wikihub-hnp4: URL-driven sort so links are shareable; invalid → recent.
    sort = request.args.get("sort", "recent")
    if sort not in _PEOPLE_SORT_KEYS:
        sort = "recent"
    return render_template("people.html", people=_people_directory(sort=sort), sort=sort, sorts=PEOPLE_SORTS)


@main_bp.route("/settings")
@login_required
def settings():
    api_keys = ApiKey.query.filter_by(user_id=current_user.id).order_by(ApiKey.created_at.desc()).all()
    personal_wiki = Wiki.query.filter_by(owner_id=current_user.id, slug=current_user.username).first()
    project_count = (
        Wiki.query.filter(Wiki.owner_id == current_user.id, Wiki.slug != current_user.username)
        .count()
    )
    ideaflow_identity = ExternalIdentity.query.filter_by(
        user_id=current_user.id, issuer=current_app.config["IDEAFLOW_OIDC_ISSUER"]
    ).first()
    return render_template(
        "settings.html",
        api_keys=api_keys,
        personal_wiki=personal_wiki,
        project_count=project_count,
        ideaflow_identity=ideaflow_identity,
    )


@main_bp.route("/claim-email", methods=["POST"])
@login_required
def claim_email_web():
    data = request.get_json(silent=True) or {}
    email = (data.get("email") or request.form.get("email") or "").strip().lower()
    if not email:
        return {"error": "bad_request", "message": "email is required"}, 400
    existing = User.query.filter_by(email=email).first()
    if existing and existing.id != current_user.id:
        return {"error": "conflict", "message": "Email already claimed"}, 409
    email_changed = set_user_email(current_user, email)
    db.session.commit()
    if email_changed:
        security_event("account.email_change", "success", user_id=current_user.id, via="web", email=email)

    if email_changed:
        from app.routes.auth import send_verification_if_needed

        send_verification_if_needed(current_user)
    if request.is_json:
        return jsonify({"email": current_user.email})
    return jsonify({"email": current_user.email})


@main_bp.route("/shared")
@login_required
def shared():
    username = current_user.username

    # --- Shared by me: grants I've given + my unlisted pages ---
    shared_by_me = []
    my_wikis = Wiki.query.filter_by(owner_id=current_user.id).all()
    for wiki in my_wikis:
        acl_text = read_file_from_repo(username, wiki.slug, ".wikihub/acl", public=False)
        rules = parse_acl(acl_text) if acl_text else []
        grants = list_all_grants(rules)
        # unlisted pages
        unlisted = Page.query.filter(
            Page.wiki_id == wiki.id,
            Page.visibility.in_(("unlisted", "unlisted-edit")),
        ).all()
        unlisted = [page for page in unlisted if is_content_page_path(page.path)]
        if grants or unlisted:
            shared_by_me.append({
                "wiki": wiki,
                "grants": [{"pattern": p, "username": u, "role": r} for p, u, r in grants],
                "unlisted": unlisted,
            })

    # --- Shared with me: grants others have given me ---
    shared_with_me = []
    other_wikis = Wiki.query.join(User, Wiki.owner_id == User.id).filter(
        Wiki.owner_id != current_user.id
    ).all()
    for wiki in other_wikis:
        wiki_owner = db.session.get(User, wiki.owner_id)
        if not wiki_owner:
            continue
        acl_text = read_file_from_repo(wiki_owner.username, wiki.slug, ".wikihub/acl", public=False)
        if not acl_text:
            continue
        rules = parse_acl(acl_text)
        user_grants = grants_for_user(rules, username)
        if user_grants:
            shared_with_me.append({
                "wiki": wiki,
                "owner": wiki_owner,
                "grants": [{"pattern": p, "role": r} for p, r in user_grants],
            })

    return render_template(
        "shared.html",
        shared_by_me=shared_by_me,
        shared_with_me=shared_with_me,
    )


@main_bp.route("/delete-account", methods=["POST"])
@login_required
def delete_account_api():
    """legacy JSON-body delete — /settings/delete-account is the primary path."""
    data = request.get_json(silent=True) or {}
    if data.get("confirm") != current_user.username:
        security_event("account.delete", "failure", user_id=current_user.id, reason="confirm_mismatch")
        return {"error": "bad_request", "message": "Type your username to confirm"}, 400

    user_id = current_user.id
    username = current_user.username

    # delete git repos on disk for every wiki, then the user directory
    wikis = Wiki.query.filter_by(owner_id=user_id).all()
    for wiki in wikis:
        delete_wiki_repos(username, wiki.slug)
    user_dir = os.path.join(repo_directory(username), username)
    if os.path.isdir(user_dir):
        shutil.rmtree(user_dir)

    # clear DB: stars given by this user, stars on their wikis, forks, keys, tokens, redirects
    wiki_ids = [w.id for w in wikis]
    Star.query.filter(Star.user_id == user_id).delete()
    if wiki_ids:
        Star.query.filter(Star.wiki_id.in_(wiki_ids)).delete()
        Fork.query.filter(Fork.source_wiki_id.in_(wiki_ids)).delete()
        Fork.query.filter(Fork.forked_wiki_id.in_(wiki_ids)).delete()
    Fork.query.filter(Fork.user_id == user_id).delete()
    ApiKey.query.filter_by(user_id=user_id).delete()
    MagicLoginToken.query.filter_by(user_id=user_id).delete()
    UsernameRedirect.query.filter_by(user_id=user_id).delete()
    RetiredUsername.query.filter_by(user_id=user_id).update({"user_id": None})
    RetiredUsername.retire(username)

    for wiki in wikis:
        db.session.delete(wiki)

    db.session.delete(current_user._get_current_object())
    db.session.commit()
    security_event("account.delete", "success", user_id=user_id, wikis_deleted=len(wikis))

    logout_user()
    return jsonify({"deleted": True})


@main_bp.route("/settings/llm-key", methods=["POST"])
@login_required
def save_llm_key():
    """Save user's Anthropic API key (encrypted at rest)."""
    import base64, hashlib
    from cryptography.fernet import Fernet

    data = request.get_json(silent=True) or {}
    raw_key = (data.get("key") or "").strip()
    if not raw_key:
        return {"error": "bad_request", "message": "key is required"}, 400
    if not raw_key.startswith("sk-ant-"):
        return {"error": "bad_request", "message": "Key should start with sk-ant-"}, 400

    # Derive encryption key from app SECRET_KEY
    secret = current_app.config["SECRET_KEY"]
    fernet_key = base64.urlsafe_b64encode(hashlib.sha256(secret.encode()).digest())
    f = Fernet(fernet_key)
    encrypted = f.encrypt(raw_key.encode()).decode()

    current_user.llm_api_key_encrypted = encrypted
    db.session.commit()
    return jsonify({"saved": True, "prefix": raw_key[:12] + "..."})


@main_bp.route("/settings/llm-key", methods=["DELETE"])
@login_required
def delete_llm_key():
    """Remove user's stored Anthropic API key."""
    current_user.llm_api_key_encrypted = None
    db.session.commit()
    return jsonify({"deleted": True})


def get_user_llm_key(user):
    """Decrypt and return a user's Anthropic API key, or None."""
    import base64, hashlib
    from cryptography.fernet import Fernet
    from flask import current_app

    if not user or not user.llm_api_key_encrypted:
        return None
    try:
        secret = current_app.config["SECRET_KEY"]
        fernet_key = base64.urlsafe_b64encode(hashlib.sha256(secret.encode()).digest())
        f = Fernet(fernet_key)
        return f.decrypt(user.llm_api_key_encrypted.encode()).decode()
    except Exception:
        return None


def _people_page_stats(visibility, viewer_id):
    """{owner_id: (page_count, last_edit)} over pages the viewer may discover.

    One grouped query (wikihub-hnp4). Anonymous viewers count only
    discoverable page visibilities, so an unlisted/private edit never moves
    someone up "Recently edited"; a signed-in viewer also counts their own.
    """
    from sqlalchemy import func

    page_visibility = Page.visibility.in_(DISCOVERABLE_VISIBILITIES)
    if viewer_id is not None:
        page_visibility = or_(page_visibility, Wiki.owner_id == viewer_id)
    rows = (
        db.session.query(Wiki.owner_id, func.count(Page.id), func.max(Page.updated_at))
        .join(Page, Page.wiki_id == Wiki.id)
        .filter(visibility, page_visibility, content_page_path_filter(Page.path))
        .group_by(Wiki.owner_id)
        .all()
    )
    return {owner_id: (count, last_edit) for owner_id, count, last_edit in rows}


def _people_sort_meta(card, sort):
    from app.feeds import relative_time

    if sort == "recent":
        return f"Edited {relative_time(card['last_edit'])}" if card["last_edit"] else "No public edits"
    if sort == "pages":
        n = card["page_count"]
        return f"{n} {'page' if n == 1 else 'pages'}"
    if sort == "stars":
        n = card["total_stars"]
        return f"{n} {'star' if n == 1 else 'stars'}"
    if sort == "newest":
        created = card["user"].created_at
        return f"Joined {created.strftime('%Y-%m')}" if created else ""
    return None


def _people_directory(limit=None, sort=None):
    cards = []
    viewer_id = current_user.id if current_user.is_authenticated else None
    visible_ids = discoverable_wiki_ids()
    visibility = Wiki.id.in_(visible_ids)
    if viewer_id is not None:
        visibility = or_(visibility, Wiki.owner_id == viewer_id)
    # Compute public discovery once per request, then group the visible rows.
    # The previous per-owner helper rescanned the entire page index for every user.
    by_owner = defaultdict(list)
    for wiki in Wiki.query.filter(visibility).order_by(Wiki.updated_at.desc()).all():
        by_owner[wiki.owner_id].append(wiki)

    listed = trusted_user_clause()
    if viewer_id is not None:
        listed = or_(listed, User.id == viewer_id)
    for user in User.query.filter(listed).order_by(User.created_at.asc()).all():
        visible_wikis = by_owner[user.id]
        personal_wiki = next((wiki for wiki in visible_wikis if wiki.slug == user.username), None)
        project_wikis = [wiki for wiki in visible_wikis if wiki.slug != user.username]
        cards.append(
            {
                "user": user,
                "personal_wiki": personal_wiki,
                "project_count": len(project_wikis),
                "visible_wiki_count": len(visible_wikis),
                "total_stars": sum(wiki.star_count for wiki in visible_wikis),
                "profile_excerpt": None,
                "profile_is_public": False,
                "latest_wikis": project_wikis[:3],
            }
        )

    def default_key(card):
        return (-card["visible_wiki_count"], -card["total_stars"], card["user"].username.lower())

    cards.sort(key=default_key)
    if sort:
        stats = _people_page_stats(visibility, viewer_id)
        for card in cards:
            card["page_count"], card["last_edit"] = stats.get(card["user"].id, (0, None))

        def ts(dt):
            return dt.timestamp() if dt else float("-inf")

        sort_keys = {
            "recent": lambda c: (-ts(c["last_edit"]),),
            "pages": lambda c: (-c["page_count"],),
            "stars": lambda c: (-c["total_stars"],),
            "newest": lambda c: (-ts(c["user"].created_at),),
            "name": lambda c: ((c["user"].display_name or c["user"].username).casefold(),),
        }
        primary = sort_keys.get(sort, sort_keys["recent"])
        cards.sort(key=lambda c: primary(c) + default_key(c))
        for card in cards:
            card["sort_meta"] = _people_sort_meta(card, sort)

    if limit is not None:
        cards = cards[:limit]
    personal_ids = [card["personal_wiki"].id for card in cards if card["personal_wiki"]]
    if personal_ids:
        page_visibility = Page.visibility.in_(DISCOVERABLE_VISIBILITIES)
        if viewer_id is not None:
            page_visibility = or_(page_visibility, Wiki.owner_id == viewer_id)
        pages = (Page.query.join(Wiki, Page.wiki_id == Wiki.id)
                 .filter(Page.wiki_id.in_(personal_ids), Page.path.in_(("index.md", "README.md")),
                         page_visibility).all())
        by_wiki = defaultdict(dict)
        for page in pages:
            by_wiki[page.wiki_id][page.path] = page
        for card in cards:
            wiki = card["personal_wiki"]
            candidates = by_wiki[wiki.id] if wiki else {}
            page = candidates.get("index.md") or candidates.get("README.md")
            card["profile_excerpt"] = page.excerpt if page else None
            card["profile_is_public"] = bool(page)
    return cards
