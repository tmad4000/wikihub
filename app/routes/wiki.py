import difflib
import hashlib
import os
import re
import subprocess
from datetime import timezone
from urllib.parse import quote, unquote, urlparse
from sqlalchemy.orm import defer

from flask import Response, abort, current_app, has_request_context, jsonify, redirect, render_template, render_template_string, request, url_for

from app.url_utils import page_path_from_url_path, url_path_from_page_path
from flask_login import current_user

from app import db
from app.auth_utils import rate_limit_writes
from app.contributions import contribution_mode, contribution_section
from app.acl import can_read, can_write, grants_for_user, matches_serve_inline, normalize_page_visibility, resolve_grants, resolve_visibility
from app.backlinks import get_backlinks_for_page
from app.content_utils import (
    content_for_viewer,
    describe_bands,
    has_private_bands,
    shared_view,
    parse_markdown_document,
    replace_body_keep_frontmatter,
    set_visibility_in_content,
    split_frontmatter_block,
)
from app.discovery import discoverable_page_for_wiki, visible_wikis_for_owner
from app.git_backend import _repo_path
from app.private_bands import CONFLICT_MESSAGE, PrivateBandConflict, create_conflict_proposal, merge_into_bands
from app.git_sync import apply_repo_changes, RefUpdateConflict, RepoPathExists, read_file_for_viewer, read_file_from_repo, read_file_bytes_from_repo, list_files_in_repo, regenerate_public_mirror, remove_page_from_repo, sync_page_to_repo, update_mirror_page
from app.page_utils import content_page_path_filter, is_content_page_path, is_wikihub_plumbing_path, normalize_repo_path
from app.models import (
    Page,
    Proposal,
    ProposalComment,
    ProposalPagePatch,
    ProposalRevision,
    Fork,
    Star,
    User,
    UsernameRedirect,
    Wiki,
    WikiSlugRedirect,
    Wikilink,
    utcnow,
)
from app.sidebar_nav import SIDEBAR_FILE_PATH, apply_nav, default_sidebar_md, parse_sidebar_md
from app.renderer import build_html_embed_figure, extract_toc, render_page
from app.routes import wiki_bp
from app.wiki_ops import index_repo_pages, load_acl_rules, load_page_redirects, load_serve_inline_patterns, refresh_wikilinks_for_page, sync_wiki_counters, update_page_metadata


_UNLISTED_ACTIVITY_VISIBILITIES = ("unlisted", "unlisted-view", "unlisted-edit")


def _recently_updated_pages(wiki, limit=8, public_only=False, exclude_unlisted=False):
    """get the most recently updated pages for a wiki."""
    query = _content_pages_query(wiki)
    if exclude_unlisted:
        query = query.filter(Page.visibility.notin_(_UNLISTED_ACTIVITY_VISIBILITIES))
    if public_only:
        query = query.filter(Page.visibility.in_(('public', 'public-view', 'public-edit')))
    # A grant for one path selects the authoritative repository, but does not
    # authorize every other private page's title in the recent-links panel.
    filter_grants = not public_only and not _is_owner(wiki)
    owner = db.session.get(User, wiki.owner_id) if filter_grants else None
    acl_rules = load_acl_rules(owner.username, wiki.slug) if owner else None
    # Reading a page must not hydrate the entire wiki just to show eight links.
    # Keep the normalized plumbing check before limiting the visible results.
    query = query.order_by(Page.updated_at.desc(), Page.id.desc())
    pages = []
    if limit <= 0:
        return pages
    batch_size = max(64, limit) if filter_grants else 1
    for page in query.yield_per(batch_size):
        if is_content_page_path(page.path) and (not filter_grants or _viewer_can_read_page(wiki, page, acl_rules=acl_rules, owner=owner)):
            pages.append(page)
            if len(pages) == limit:
                break
    return pages


def _is_wikihub_plumbing_path(path):
    return is_wikihub_plumbing_path(path)


def _content_pages_query(wiki):
    # The search vector can dwarf all other metadata. Navigation never uses it.
    return Page.query.options(defer(Page.search_vector)).filter_by(wiki_id=wiki.id).filter(content_page_path_filter(Page.path))


def _content_pages(query):
    return [page for page in query.all() if is_content_page_path(page.path)]


def _content_page_count(wiki):
    paths = db.session.query(Page.path).filter(Page.wiki_id == wiki.id).filter(content_page_path_filter(Page.path))
    return sum(is_content_page_path(path) for (path,) in paths.yield_per(200))


def _stored_page_visibility(*candidates):
    for candidate in candidates:
        normalized = normalize_page_visibility(candidate)
        if normalized:
            return normalized
    return "private"


def _render_for_viewer(owner, wiki, path, content, **kwargs):
    """render_page for the current viewer. ``content`` is what the route
    already resolved for them (owner: full; everyone else: band-stripped), and
    the route has already checked that they can read the page. Sections shared
    with this account are added here, for display only."""
    is_owner = _is_owner(wiki)
    shared = None
    if content is not None and not is_owner and current_user.is_authenticated:
        shared = shared_view(read_file_from_repo(owner.username, wiki.slug, path, public=False), current_user.username)
    return render_page(
        content if shared is None else shared, owner.username, wiki.slug, current_page_path=path,
        mark_private_bands=is_owner or shared is not None, shared_with_viewer=shared is not None, **kwargs,
    )


def _get_backlinks(page, wiki):
    """get pages that link to this page via wikilinks.

    Delegates to app.backlinks.get_backlinks_for_page so the API route and
    reader view stay in lockstep. See that module for resolution semantics
    (including the unresolved-alias forward-ref fallback). Links that live
    only inside an owner-only private band are hidden from non-owners.
    """
    return get_backlinks_for_page(page, include_private_bands=_is_owner(wiki))


def _get_link_graph(page, wiki, viewer_filter=True):
    """get wikilink graph centered on a page (outgoing + incoming links).

    When ``viewer_filter`` is True (default), neighboring pages the viewer
    cannot read are excluded from the graph, along with their edges. The
    center page is assumed already authorized by the caller (it would not
    have rendered otherwise). (wikihub-8888.2)
    """
    if not page or not hasattr(page, 'id') or not page.id:
        return {"nodes": [], "links": []}

    nodes = {}
    links = []
    page_url = _page_url(wiki.owner.username, wiki.slug, page.path)
    nodes[page.id] = {"id": page.id, "title": page.title or page.path.replace('.md', ''), "url": page_url, "current": True}

    viewer_is_owner = _is_owner(wiki)
    apply_filter = viewer_filter and not viewer_is_owner
    acl_rules = None
    owner_obj = None
    if apply_filter:
        owner_obj = db.session.get(User, wiki.owner_id)
        acl_rules = load_acl_rules(owner_obj.username, wiki.slug)

    def _neighbor_visible(neighbor_page):
        if not is_content_page_path(neighbor_page.path):
            return False
        if not apply_filter:
            return True
        return _viewer_can_read_page(wiki, neighbor_page, acl_rules=acl_rules, owner=owner_obj)

    # outgoing links
    outgoing_query = Wikilink.query.filter_by(source_page_id=page.id)
    if not viewer_is_owner:
        outgoing_query = outgoing_query.filter(Wikilink.in_private_band.is_(False))
    for wl in outgoing_query.all():
        if not wl.target_page_id:
            continue
        if wl.target_page_id not in nodes:
            tgt = db.session.get(Page, wl.target_page_id)
            if not tgt or not _neighbor_visible(tgt):
                continue
            nodes[tgt.id] = {"id": tgt.id, "title": tgt.title or tgt.path.replace('.md', ''), "url": _page_url(wiki.owner.username, wiki.slug, tgt.path), "current": False}
        if wl.target_page_id in nodes:
            links.append({"source": page.id, "target": wl.target_page_id})

    # incoming links (backlinks)
    incoming_query = Wikilink.query.filter_by(target_page_id=page.id)
    if not viewer_is_owner:
        incoming_query = incoming_query.filter(Wikilink.in_private_band.is_(False))
    for wl in incoming_query.all():
        if wl.source_page_id not in nodes:
            src = db.session.get(Page, wl.source_page_id)
            if not src or not _neighbor_visible(src):
                continue
            nodes[src.id] = {"id": src.id, "title": src.title or src.path.replace('.md', ''), "url": _page_url(wiki.owner.username, wiki.slug, src.path), "current": False}
        if wl.source_page_id in nodes:
            links.append({"source": wl.source_page_id, "target": page.id})

    return {"nodes": list(nodes.values()), "links": links}


def _get_full_graph(wiki, viewer_filter=True):
    """get full wikilink graph for an entire wiki.

    When ``viewer_filter`` is True (default), filters nodes to pages the
    current viewer can read, and only includes edges where BOTH endpoints
    are visible to the viewer. An edge from a private page to a public page
    would otherwise reveal the private page's existence (wikihub-8888.2).
    """
    pages = _content_pages(_content_pages_query(wiki))
    owner = db.session.get(User, wiki.owner_id)

    visible_ids = None
    if viewer_filter and not _is_owner(wiki):
        acl_rules = load_acl_rules(owner.username, wiki.slug)
        visible_ids = {
            p.id for p in pages
            if _viewer_can_read_page(wiki, p, acl_rules=acl_rules, owner=owner)
        }
        pages = [p for p in pages if p.id in visible_ids]

    # build node map, skip index.md from being a hub (still a node, just filter its links)
    nodes = {}
    index_ids = set()
    for p in pages:
        url = _page_url(owner.username, wiki.slug, p.path)
        dir_path = p.path.rsplit("/", 1)[0] if "/" in p.path else ""
        nodes[p.id] = {
            "id": p.id,
            "title": p.title or p.path.replace(".md", "").rsplit("/", 1)[-1],
            "url": url,
            "dir": dir_path,
        }
        if p.path in ("index.md", "README.md") or p.path.endswith("/index.md"):
            index_ids.add(p.id)

    page_ids = [p.id for p in pages]
    link_filters = [
        Wikilink.source_page_id.in_(page_ids),
        Wikilink.target_page_id.isnot(None),
    ]
    if not _is_owner(wiki):
        link_filters.append(Wikilink.in_private_band.is_(False))
    all_links = Wikilink.query.filter(*link_filters).all()

    # exclude index pages entirely — they link to everything and create a useless hub
    links = []
    for wl in all_links:
        if wl.source_page_id in index_ids or wl.target_page_id in index_ids:
            continue
        if wl.target_page_id in nodes:
            links.append({"source": wl.source_page_id, "target": wl.target_page_id})

    # remove index nodes from the graph
    for idx_id in index_ids:
        nodes.pop(idx_id, None)

    # count links per node
    link_count = {}
    for l in links:
        link_count[l["source"]] = link_count.get(l["source"], 0) + 1
        link_count[l["target"]] = link_count.get(l["target"], 0) + 1

    # only include nodes that have at least 1 link (skip orphans for cleaner graph)
    connected_ids = set(link_count.keys())
    filtered_nodes = [n for n in nodes.values() if n["id"] in connected_ids]

    return {"nodes": filtered_nodes, "links": links}


def _resolve_owner(username):
    owner = User.query.filter_by(username=username).first()
    if owner:
        return owner, None

    redirect_row = UsernameRedirect.query.filter_by(old_username=username).first()
    if redirect_row and redirect_row.expires_at > utcnow():
        return redirect_row.user, redirect_row
    return None, None


def _get_owner_and_wiki_or_404(username, slug):
    owner, redirect_row = _resolve_owner(username)
    if not owner:
        abort(404)
    wiki = Wiki.query.filter_by(owner_id=owner.id, slug=slug).first()
    if not wiki:
        # check for slug redirect
        slug_redir = WikiSlugRedirect.query.filter_by(owner_id=owner.id, old_slug=slug).first()
        if slug_redir and slug_redir.wiki:
            return owner, slug_redir.wiki, slug_redir
        abort(404)
    return owner, wiki, redirect_row


def _is_owner(wiki):
    return current_user.is_authenticated and current_user.id == wiki.owner_id


def _use_public_repo(wiki, acl_rules=None):
    """Should we read from the public mirror? False if owner or has ACL grants."""
    if _is_owner(wiki):
        return False
    if current_user.is_authenticated and acl_rules:
        if grants_for_user(acl_rules, current_user.username):
            return False
    return True


def _repo_access(wiki, acl_rules=None):
    """Return (use_public, acl_filter_user) tuple for repo reads.

    - Owner: (False, None) — full access to authoritative repo
    - ACL grantee: (False, username) — authoritative repo, filtered by can_read
    - Everyone else: (True, None) — public mirror only
    """
    if _is_owner(wiki):
        return False, None
    if current_user.is_authenticated and acl_rules:
        uname = current_user.username
        if grants_for_user(acl_rules, uname):
            return False, uname
    return True, None


def _viewer_can_read_page(wiki, page, acl_rules=None, owner=None):
    """Can the current viewer read this Page?

    Canonical reader-route logic, extracted for reuse by history / commit /
    graph / tag routes (wikihub-8888).

    - Owner of the wiki: always True
    - Otherwise: gate on can_read(path, acl_rules, username, page.visibility)

    Page is a Page row OR an object exposing .path and .visibility.
    """
    if page is None:
        return False
    if _is_wikihub_plumbing_path(page.path):
        return False
    if _is_owner(wiki):
        return True
    if acl_rules is None:
        if owner is None:
            owner = db.session.get(User, wiki.owner_id)
        acl_rules = load_acl_rules(owner.username, wiki.slug)
    user_name = current_user.username if current_user.is_authenticated else None
    return can_read(page.path, acl_rules, user_name, page.visibility)


def _viewer_can_see_any_page(wiki, acl_rules=None, owner=None):
    """Does the viewer have read access to ANY page in this wiki?

    Used to gate wiki-level surfaces (history, commit diff) where access to
    one page implies access to the historical record. Owners and ACL grantees
    see authoritative; anonymous users who can read at least one public page
    see the public mirror; viewers with no access at all get a permission error.
    """
    if _is_owner(wiki):
        return True
    if acl_rules is None:
        if owner is None:
            owner = db.session.get(User, wiki.owner_id)
        acl_rules = load_acl_rules(owner.username, wiki.slug)
    # Anyone can see public/public-view/public-edit and unlisted-* pages.
    public_visibilities = ("public", "public-view", "public-edit", "unlisted", "unlisted-view", "unlisted-edit")
    paths = db.session.query(Page.path).filter(Page.wiki_id == wiki.id).filter(
        content_page_path_filter(Page.path), Page.visibility.in_(public_visibilities))
    has_public = any(is_content_page_path(path) for (path,) in paths.yield_per(100))
    if has_public:
        return True
    # ACL grantee with a per-user grant against any page → can see authoritative
    if current_user.is_authenticated and acl_rules:
        if grants_for_user(acl_rules, current_user.username):
            return True
    return False


def _sibling_wikis(owner, current_wiki):
    """other wikis by the same owner, for cross-wiki nav in sidebar."""
    from app.discovery import visible_wikis_for_owner
    wikis = visible_wikis_for_owner(owner, current_user)
    return [w for w in wikis if w.id != current_wiki.id]


def _render_permission_error(owner, wiki, status_code=None):
    if status_code is None:
        status_code = 401 if not current_user.is_authenticated else 403
    return render_template("permission_error.html", owner=owner, wiki=wiki), status_code


def _render_restricted(owner, wiki):
    """wikihub-dkp8: the resource EXISTS but the viewer can't read it.

    Renders the distinct "This page is restricted" screen with 403 semantics
    (existence acknowledged, no content/title/frontmatter leaked). Contrast with
    a genuinely-missing path, which stays a plain 404 (`error.html`).
    """
    return render_template("permission_error.html", owner=owner, wiki=wiki, restricted=True), 403


def _restricted_json():
    """wikihub-dkp8: agent/markdown-facing counterpart to `_render_restricted`.

    Existence acknowledged with 403 (authed) / 401 (anon) so agents can tell
    "restricted" apart from a 404 "does not exist". Never leaks page fields.
    """
    from flask import jsonify, make_response
    status = 401 if not current_user.is_authenticated else 403
    body = {
        "error": "authentication_required" if status == 401 else "forbidden",
        "message": "This page is restricted — it exists but you don't have access.",
        "sign_in_url": "https://wikihub.md/auth/login",
    }
    resp = make_response(jsonify(body), status)
    resp.headers["Cache-Control"] = "no-store"
    if status == 401:
        resp.headers["WWW-Authenticate"] = 'Bearer realm="wikihub"'
    return resp


def _normalize_folder_path(raw_path):
    clean = (raw_path or "").replace("\\", "/").strip().strip("/")
    clean = clean.removesuffix("/index.md").removesuffix("/index").removesuffix(".md")
    segments = [segment for segment in clean.split("/") if segment]
    if not segments or any(segment in {".", ".."} for segment in segments):
        return None
    return "/".join(segments)


def _visible_files(username, slug, wiki, public=False, acl_filter_user=None, pages_by_path=None):
    """List visible files in a wiki repo.

    Args:
        public: If True, read from public mirror.
        acl_filter_user: If set, read from authoritative repo but filter
            through can_read for this username (for ACL grantees who aren't owners).
        pages_by_path: Pre-loaded {path: Page} dict to avoid duplicate DB queries.
    """
    files = list_files_in_repo(username, slug, public=public)
    if not public and (acl_filter_user or (has_request_context() and _is_owner(wiki))):
        # Authoritative-repo viewers (owner / ACL grantee): union git with the
        # DB page index (wikihub-325p). The DB is the derived index of git, so
        # in a healthy repo this adds nothing; when the authoritative repo is
        # unreadable (permissions, dangling HEAD, moved dir) git returns []
        # and the owner used to see "(none yet)" while the API reported pages.
        # Git still contributes non-markdown assets that have no Page row.
        # Only the real owner (no filtering needed) or an ACL grantee (every
        # path still gated by can_read below) gets the union; a public=False
        # call for anyone else never gains DB-only pages. The public-mirror
        # branch is deliberately NOT unioned: the mirror is the no-leak
        # boundary for anonymous viewers.
        if pages_by_path is None:
            pages_by_path = {p.path: p for p in _content_pages(_content_pages_query(wiki))}
        files = list(dict.fromkeys(list(files) + [path for path in pages_by_path if is_content_page_path(path)]))
    if not public and not acl_filter_user:
        # owner view — everything
        return [path for path in files if not path.startswith(".wikihub/") and not path.endswith(".gitkeep")]

    if acl_filter_user:
        # non-owner with ACL grants — read authoritative repo, filter by can_read.
        # Fail closed on unindexed markdown (wikihub-l5oo): a .md in git with
        # no Page row may carry private frontmatter we have not resolved, so a
        # partial grantee never sees it listed (or in history narrowing).
        acl_rules = load_acl_rules(username, slug)
        return [
            path
            for path in files
            if not _is_wikihub_plumbing_path(path)
            and not path.endswith(".gitkeep")
            and not (path.lower().endswith(".md") and path not in pages_by_path)
            and can_read(path, acl_rules, acl_filter_user, (pages_by_path[path].visibility if path in pages_by_path else None))
        ]

    # Anonymous / public-mirror viewer. The sidebar is in-wiki navigation, not a
    # discovery surface: 'unlisted' governs search/explore/profile listings, but a
    # viewer who already possesses the wiki link and can_read a page must see it in
    # the wiki's own page tree (wikihub #17). Gate on can_read (which admits public,
    # public-edit, and unlisted), NOT is_discoverable. The public mirror already
    # excludes private pages, so files here are readable-by-URL by construction.
    acl_rules = load_acl_rules(username, slug)
    if pages_by_path is None:
        pages_by_path = {p.path: p for p in _content_pages(_content_pages_query(wiki))}
    return [
        path
        for path in files
        if not path.startswith(".wikihub/")
        and not path.endswith(".gitkeep")
        and can_read(path, acl_rules, None, (pages_by_path[path].visibility if path in pages_by_path else None))
    ]


def _owner_content_fallback(owner, wiki, page):
    """Owner-only degraded read when the authoritative repo is unreadable.

    wikihub-325p: a Page row exists (the DB index knows the page) but git
    returned nothing for the owner. Prefer the public mirror's copy (present
    for public/unlisted pages); otherwise render the indexed excerpt with an
    explicit notice. Either way log a warning so ops learn the repo is broken
    instead of the owner seeing a silent 404.
    """
    current_app.logger.warning(
        "authoritative repo read failed for %s/%s:%s; serving owner fallback",
        owner.username, wiki.slug, page.path,
    )
    content = read_file_from_repo(owner.username, wiki.slug, page.path, public=True)
    if content is not None:
        return content
    excerpt = (page.excerpt or "").strip()
    notice = (
        "> **This page's stored content could not be read right now.** "
        "Only the indexed excerpt is shown. The wiki's repository may need repair; "
        "the problem has been logged.\n\n"
    )
    return notice + (excerpt + "\n" if excerpt else "")


def _folder_url(username, slug, folder_path):
    clean = folder_path.strip("/")
    if not clean:
        return f"/@{username}/{slug}"
    return f"/@{username}/{slug}/{url_path_from_page_path(clean, strip_md=False)}/"


def _page_url(username, slug, page_path):
    return f"/@{username}/{slug}/{url_path_from_page_path(page_path, strip_md=True)}"


_SIDEBAR_NON_CONTENT_ROOTS = {
    "-",
    "commit",
    "activity",
    "graph",
    "graph.json",
    "history",
    "llms.txt",
    "preview",
    "reindex",
    "settings",
    "sidebar.json",
    "tag",
}


def _resolve_markdown_page(wiki, raw_page_path):
    """Resolve a clean URL path to an existing markdown Page row."""
    page_path = page_path_from_url_path(raw_page_path)
    raw_file_path = raw_page_path if raw_page_path.endswith(".md") else raw_page_path + ".md"
    file_path = raw_file_path
    page = Page.query.filter_by(wiki_id=wiki.id, path=file_path).first()
    if page is None and "_" in raw_page_path:
        space_path = page_path if page_path.endswith(".md") else page_path + ".md"
        page = Page.query.filter_by(wiki_id=wiki.id, path=space_path).first()
        if page:
            file_path = space_path
    return page, file_path


def _latest_proposal_patch(proposal):
    revision = proposal.revisions.order_by(None).order_by(ProposalRevision.revision_number.desc()).first()
    if not revision:
        return None, None
    return revision, revision.patches.first()


def _proposal_diff(base_content, proposed_content, path):
    return list(difflib.unified_diff(
        (base_content or "").splitlines(),
        (proposed_content or "").splitlines(),
        fromfile=f"a/{path}",
        tofile=f"b/{path}",
        lineterm="",
    ))


def _proposal_targets_plumbing(proposal, patch=None):
    if patch is None:
        _, patch = _latest_proposal_patch(proposal)
    return (
        _is_wikihub_plumbing_path(proposal.page_path)
        or bool(patch and _is_wikihub_plumbing_path(patch.page_path))
    )


def _proposal_participant_can_view(proposal, current_page, owner, wiki, patch):
    if not patch or _proposal_targets_plumbing(proposal, patch):
        return False
    if _is_owner(wiki):
        return True
    if current_user.is_authenticated and proposal.author_id == current_user.id:
        return True
    acl_rules = load_acl_rules(owner.username, wiki.slug)
    username_for_acl = current_user.username if current_user.is_authenticated else None
    return bool(current_page and can_read(patch.page_path, acl_rules, username_for_acl, current_page.visibility))


def _proposal_patch_or_404(proposal):
    revision, patch = _latest_proposal_patch(proposal)
    if not patch or _proposal_targets_plumbing(proposal, patch):
        abort(404)
    return revision, patch


def _proposal_participant_name():
    return current_user.username if current_user.is_authenticated else "anonymous"


def _add_proposal_comment(proposal, body, event="comment"):
    body = (body or "").strip()
    if not body:
        return None
    comment = ProposalComment(
        proposal_id=proposal.id,
        author_id=current_user.id if current_user.is_authenticated else None,
        author_name=_proposal_participant_name(),
        body=body,
        event=event,
    )
    db.session.add(comment)
    return comment


def _normalize_sidebar_current_path(current_path):
    if current_path is None:
        return None

    path = unquote((current_path or "").strip())
    if not path or path == "/":
        return None

    path = path.lstrip("/")
    if path.endswith("/"):
        return _normalize_folder_path(path)
    return path.removesuffix("/")


def _sidebar_current_path_from_referrer(username, slug):
    if not request.referrer:
        return None

    parsed = urlparse(request.referrer)
    prefix = f"/@{username}/{slug}"
    if parsed.path == prefix or parsed.path == prefix + "/":
        return "index.md"
    if not parsed.path.startswith(prefix + "/"):
        return None

    relative = unquote(parsed.path[len(prefix) + 1 :])
    if not relative:
        return "index.md"
    if relative.endswith("/"):
        return _normalize_folder_path(page_path_from_url_path(relative.rstrip("/")))

    parts = [part for part in relative.split("/") if part]
    if not parts:
        return "index.md"
    if parts[0] in _SIDEBAR_NON_CONTENT_ROOTS:
        return None
    if parts[-1] in {"edit", "history"} and len(parts) > 1:
        parts = parts[:-1]

    page_path = page_path_from_url_path("/".join(parts))
    if not page_path:
        return None
    if "." not in os.path.basename(page_path):
        page_path = f"{page_path}.md"
    return page_path


def _sidebar_current_path_from_request(username, slug):
    explicit_current = _normalize_sidebar_current_path(request.args.get("current"))
    if explicit_current:
        return explicit_current
    return _sidebar_current_path_from_referrer(username, slug)


def _build_sidebar_tree(username, slug, wiki, public=False, current_path=None, acl_filter_user=None):
    current_path = _normalize_sidebar_current_path(current_path)
    root = {"children": {}}
    pages_by_path = {p.path: p for p in _content_pages(_content_pages_query(wiki))}

    for path in sorted(_visible_files(username, slug, wiki, public=public, acl_filter_user=acl_filter_user, pages_by_path=pages_by_path)):
        parts = path.split("/")
        cursor = root["children"]
        for depth, part in enumerate(parts[:-1]):
            folder_path = "/".join(parts[: depth + 1])
            folder_is_current = current_path == folder_path
            node = cursor.setdefault(
                ("folder", folder_path),
                {
                    "kind": "folder",
                    "name": part,
                    "path": folder_path,
                    "url": _folder_url(username, slug, folder_path),
                    "active": folder_is_current,
                    "current": folder_is_current,
                    "ancestor_of_current": False,
                    "children": {},
                },
            )
            cursor = node["children"]

        filename = parts[-1]
        if filename in {"index.md", "README.md"} and len(parts) > 1:
            continue

        page = pages_by_path.get(path)
        updated = page.updated_at.isoformat() if page and page.updated_at else None
        # Pinned pages (frontmatter `pinned: true`) float to a top section of the
        # sidebar. Frontmatter-wins mirrors the visibility precedent. Integrators
        # (e.g. GroupBrain) can pin rules / chat-history pages the same way.
        page_pinned = bool(page and (page.frontmatter_json or {}).get("pinned")) if page else False
        page_is_current = current_path == path
        # HTML decks open in the embedded viewer (deck inside reader chrome) rather
        # than replacing the wiki page with the bare standalone deck. The viewer is
        # the same _page_url with ?view=1 — the route falls back to raw serving when
        # the path isn't serve-inline-opted-in. (wikihub-ntpc)
        page_url = _page_url(username, slug, path)
        if path.lower().endswith((".html", ".htm")):
            page_url = page_url + "?view=1"
        cursor[("page", path)] = {
            "kind": "page",
            "name": filename.replace(".md", ""),
            "path": path,
            "url": page_url,
            "active": page_is_current,
            "current": page_is_current,
            "ancestor_of_current": False,
            "visibility": page.visibility if page else "private",
            "pinned": page_pinned,
            "updated_at": updated,
            "children": {},
        }

    def normalize(children):
        items = list(children.values())
        for item in items:
            if item["kind"] == "folder":
                item["children"] = normalize(item["children"])
                item["ancestor_of_current"] = any(child["active"] for child in item["children"])
                item["active"] = item["current"] or item["ancestor_of_current"]
                child_dates = [c["updated_at"] for c in item["children"] if c.get("updated_at")]
                item["updated_at"] = max(child_dates) if child_dates else None
            else:
                item.setdefault("updated_at", None)
        # Pinned pages first (top section), then folders, then alphabetical pages.
        return sorted(
            items,
            key=lambda item: (
                not item.get("pinned", False),
                item["kind"] != "folder",
                item["name"].lower(),
                item["path"],
            ),
        )

    tree = normalize(root["children"])
    nav_text = _sidebar_nav_text(username, slug)
    if nav_text:
        tree, _applied = apply_nav(parse_sidebar_md(nav_text), tree)
    return tree


def _sidebar_nav_text(username, slug):
    """Read `.wikihub/sidebar.md` from the AUTHORITATIVE repo (the public mirror
    strips .wikihub/*), cached per request. Visibility filtering happens in
    apply_nav against the viewer's already-filtered tree, so reading the file
    for every viewer is safe (wikihub-hnfm)."""
    if not has_request_context():
        return read_file_from_repo(username, slug, SIDEBAR_FILE_PATH, public=False)
    cache = request.environ.setdefault("wikihub.sidebar_nav", {})
    key = (username, slug)
    if key not in cache:
        cache[key] = read_file_from_repo(username, slug, SIDEBAR_FILE_PATH, public=False)
    return cache[key]


def _sidebar_is_custom(items):
    return bool(items) and any(item.get("order") is not None for item in items)


def _activity_time(value):
    if value is None:
        return utcnow()
    return value


def _viewer_can_see_proposal(proposal, owner, wiki):
    revision, patch = _latest_proposal_patch(proposal)
    if not patch:
        return False
    # A suggestion/comment is activity about all its target pages. A readable
    # unlisted target must not re-enter discovery through a proposal title.
    paths = [proposal.page_path, *[p.page_path for p in revision.patches.all()]]
    if db.session.query(Page.id).filter(Page.wiki_id == wiki.id, Page.path.in_(paths),
                                     Page.visibility.in_(_UNLISTED_ACTIVITY_VISIBILITIES)).first():
        return False
    page = Page.query.filter_by(wiki_id=wiki.id, path=patch.page_path).first()
    return _proposal_participant_can_view(proposal, page, owner, wiki, patch)


def _wiki_activity_pages_query(wiki, acl_rules):
    query = _content_pages_query(wiki).filter(Page.visibility.notin_(_UNLISTED_ACTIVITY_VISIBILITIES))
    has_acl_grants = current_user.is_authenticated and acl_rules and grants_for_user(acl_rules, current_user.username)
    if not _is_owner(wiki) and not has_acl_grants:
        query = query.filter(Page.visibility.in_(("public", "public-view", "public-edit")))
    return query


def _wiki_activity_items(owner, wiki, acl_rules, limit=60):
    """Build a mixed recent-activity feed from existing durable rows.

    This intentionally avoids a new event table. Page rows, proposals, stars,
    and forks already capture the product events users care about, and each item
    excludes unlisted targets before applying reader/history ACL checks. Unlisted
    is readable by link, but does not belong in activity discovery, even for owners.
    """
    items = []
    visible_pages = []
    query = _wiki_activity_pages_query(wiki, acl_rules).order_by(Page.updated_at.desc(), Page.id.desc())
    for page in query.yield_per(100):
        if is_content_page_path(page.path) and _viewer_can_read_page(wiki, page, acl_rules=acl_rules, owner=owner):
            visible_pages.append(page)
            verb = "created" if abs((_activity_time(page.updated_at) - _activity_time(page.created_at)).total_seconds()) < 2 else "updated"
            items.append({
                "kind": "page",
                "label": f"Page {verb}",
                "title": page.title or page.path.replace(".md", "").rsplit("/", 1)[-1],
                "detail": page.path,
                "url": _page_url(owner.username, wiki.slug, page.path),
                "actor": page.author if not page.anonymous else "anonymous",
                "timestamp": _activity_time(page.updated_at),
                "visibility": page.visibility,
            })
            if len(visible_pages) == 120:
                break

    if _is_owner(wiki) or current_user.is_authenticated:
        proposals = (
            Proposal.query.filter_by(wiki_id=wiki.id)
            .order_by(Proposal.updated_at.desc(), Proposal.id.desc())
            .yield_per(100)
        )
        visible_proposals = 0
        for proposal in proposals:
            if not _viewer_can_see_proposal(proposal, owner, wiki):
                continue
            items.append({
                "kind": "proposal",
                "label": f"Suggestion {proposal.status.replace('_', ' ')}",
                "title": proposal.title,
                "detail": proposal.page_path,
                "url": url_for("wiki.proposal_detail", username=owner.username, slug=wiki.slug, proposal_id=proposal.id),
                "actor": proposal.author_name or "anonymous",
                "timestamp": _activity_time(proposal.updated_at),
                "visibility": "private" if proposal.status != "accepted" else None,
            })
            comment = proposal.comments.order_by(None).order_by(ProposalComment.created_at.desc()).first()
            if comment:
                items.append({
                    "kind": "comment",
                    "label": comment.event.replace("_", " ").title(),
                    "title": proposal.title,
                    "detail": (comment.body or "")[:140],
                    "url": url_for("wiki.proposal_detail", username=owner.username, slug=wiki.slug, proposal_id=proposal.id),
                    "actor": comment.author_name or "anonymous",
                    "timestamp": _activity_time(comment.created_at),
                    "visibility": None,
                })
            visible_proposals += 1
            if visible_proposals == 50:
                break

    if visible_pages:
        user_ids = set()
        stars = Star.query.filter_by(wiki_id=wiki.id).order_by(Star.created_at.desc()).limit(25).all()
        forks = Fork.query.filter_by(source_wiki_id=wiki.id).order_by(Fork.created_at.desc()).limit(25).all()
        user_ids.update(star.user_id for star in stars)
        user_ids.update(fork.user_id for fork in forks)
        users = {u.id: u for u in User.query.filter(User.id.in_(user_ids)).all()} if user_ids else {}

        for star in stars:
            actor = users.get(star.user_id)
            items.append({
                "kind": "star",
                "label": "Wiki starred",
                "title": wiki.title or wiki.slug,
                "detail": f"@{actor.username}" if actor else "Someone",
                "url": f"/@{owner.username}/{wiki.slug}",
                "actor": actor.username if actor else None,
                "timestamp": _activity_time(star.created_at),
                "visibility": None,
            })

        for fork in forks:
            actor = users.get(fork.user_id)
            forked_wiki = db.session.get(Wiki, fork.forked_wiki_id)
            fork_url = f"/@{actor.username}/{forked_wiki.slug}" if actor and forked_wiki else f"/@{owner.username}/{wiki.slug}"
            items.append({
                "kind": "fork",
                "label": "Wiki forked",
                "title": wiki.title or wiki.slug,
                "detail": f"@{actor.username}/{forked_wiki.slug}" if actor and forked_wiki else "Fork created",
                "url": fork_url,
                "actor": actor.username if actor else None,
                "timestamp": _activity_time(fork.created_at),
                "visibility": None,
            })

    return sorted(items, key=lambda item: item["timestamp"], reverse=True)[:limit]


def _folder_listing(username, slug, wiki, folder_path="", public=False, acl_filter_user=None):
    prefix = folder_path.strip("/")
    files = _visible_files(username, slug, wiki, public=public, acl_filter_user=acl_filter_user)
    pages_by_path = {page.path: page for page in _content_pages(_content_pages_query(wiki))}
    seen = set()
    items = []

    # collect pages per folder so we can derive folder visibility from children
    folder_pages = {}  # child_path -> list of Page objects

    for path in files:
        if prefix:
            if not path.startswith(prefix + "/"):
                continue
            relative = path[len(prefix) + 1 :]
        else:
            relative = path

        if "/" in relative:
            child = relative.split("/", 1)[0]
            child_path = f"{prefix}/{child}".strip("/")
            page = pages_by_path.get(path)
            if page:
                folder_pages.setdefault(child_path, []).append(page)
            if child_path in seen:
                continue
            seen.add(child_path)
            items.append(
                {
                    "kind": "folder",
                    "name": child,
                    "path": child_path,
                    "url": _folder_url(username, slug, child_path),
                    "_folder_key": child_path,
                }
            )
            continue

        if relative in {"index.md", "README.md"} and prefix:
            continue

        page = pages_by_path.get(path)
        items.append(
            {
                "kind": "page",
                "name": relative.replace(".md", ""),
                "path": path,
                "url": _page_url(username, slug, path),
                "visibility": page.visibility if page else resolve_visibility(path, load_acl_rules(username, slug)),
                "updated_at": page.updated_at if page else None,
            }
        )

    acl_rules = load_acl_rules(username, slug)
    for item in items:
        if item.get("_folder_key"):
            children = folder_pages.get(item["_folder_key"], [])
            if children:
                vis_set = {p.visibility for p in children}
                item["visibility"] = vis_set.pop() if len(vis_set) == 1 else "mixed"
                item["updated_at"] = max((p.updated_at for p in children if p.updated_at), default=None)
            else:
                item["visibility"] = resolve_visibility(item["_folder_key"], acl_rules)
                item["updated_at"] = None
            del item["_folder_key"]

    return sorted(items, key=lambda item: (item["kind"] != "folder", item["name"].lower()))


def _folder_index_content(username, slug, folder_path, public=False, *, wiki, acl_rules=None):
    candidates = []
    clean = folder_path.strip("/")
    if clean:
        candidates = [f"{clean}/index.md", f"{clean}/README.md"]
    else:
        candidates = ["index.md", "README.md"]

    filter_grants = not public and not _is_owner(wiki)
    if filter_grants and acl_rules is None:
        acl_rules = load_acl_rules(username, slug)
    user_name = current_user.username if current_user.is_authenticated else None
    for candidate in candidates:
        if filter_grants:
            visibility = db.session.query(Page.visibility).filter_by(wiki_id=wiki.id, path=candidate).scalar()
            if not can_read(candidate, acl_rules, user_name, visibility):
                continue
        content = read_file_for_viewer(username, slug, candidate, public=public, viewer_is_owner=_is_owner(wiki))
        if content is not None:
            return candidate, content
    return None, None


def _git_history(username, slug, public=False, path=None, limit=50, offset=0):
    from app.git_backend import _repo_path

    if _is_wikihub_plumbing_path(path):
        return []

    repo = _repo_path(username, slug, public=public)
    if not os.path.isdir(repo):
        return []

    cmd = [
        "git", "-C", repo, "log",
        f"--max-count={limit}", f"--skip={offset}",
        "--format=%H%x1f%an%x1f%aI%x1f%s",
        "--name-only",
    ]
    if path:
        cmd += ["--", path]
    else:
        cmd += ["--", ".", ":(exclude).wikihub", ":(exclude).wikihub/**"]

    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        return []

    # parse: each commit is a format line followed by a blank line, then file names, then another blank line
    # format line has exactly 3 \x1f separators; file lines have none
    commits = []
    current = None
    for line in result.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split("\x1f")
        if len(parts) == 4:
            # this is a format line = start of a new commit
            if current:
                commits.append(current)
            sha, author, date, message = parts
            current = {
                "sha": sha,
                "author": author,
                "date": date,
                "message": message,
                "files_changed": [],
            }
        elif current:
            # this is a filename belonging to the current commit
            if not _is_wikihub_plumbing_path(line):
                current["files_changed"].append(line)
    if current:
        commits.append(current)

    return [commit for commit in commits if commit["files_changed"]]


def _diff_pathspec(path=None, paths=None):
    if paths is not None:
        return ["--"] + [f":(literal){p}" for p in paths]
    if path:
        return ["--", path]
    return ["--", ".", ":(exclude).wikihub", ":(exclude).wikihub/**"]


def _git_diff(username, slug, sha, public=False, path=None, paths=None):
    """get the diff for a specific commit.

    `paths` (a list) restricts the diff to exactly those files, matched
    literally; an empty list means "nothing visible" and returns None.
    """
    from app.git_backend import _repo_path

    if _is_wikihub_plumbing_path(path):
        return None
    if paths is not None and not paths:
        return None

    repo = _repo_path(username, slug, public=public)
    if not os.path.isdir(repo):
        return None

    # verify the sha exists in this repo
    verify = subprocess.run(
        ["git", "-C", repo, "cat-file", "-t", sha],
        capture_output=True, text=True, check=False,
    )
    if verify.returncode != 0:
        return None

    # check if this commit has a parent
    parent_check = subprocess.run(
        ["git", "-C", repo, "rev-parse", "--verify", f"{sha}~1"],
        capture_output=True, text=True, check=False,
    )

    if parent_check.returncode == 0:
        cmd = ["git", "-C", repo, "diff", f"{sha}~1", sha, "--no-color"]
        cmd += _diff_pathspec(path, paths)
        result = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if result.returncode != 0:
            return None
        return result.stdout or None

    # first commit / no parent — use diff-tree --root which works in bare repos
    cmd = ["git", "-C", repo, "diff-tree", "-p", "--no-color", "--root", sha]
    cmd += _diff_pathspec(path, paths)
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        return None
    return result.stdout or None


def _history_readable_paths(owner, wiki, access):
    """Paths a partial ACL grantee may see in authoritative history (wikihub-vv7q).

    Owners (`(False, None)`) and public-mirror viewers (`(True, None)`) need no
    filter: the owner sees everything and the mirror only ever contains
    publicly readable files. A grantee reads the AUTHORITATIVE repo, whose
    history includes private pages they were never granted, so every history
    or diff surface must be narrowed to the files they can read *now*.
    Deleted files are deliberately excluded (fail closed: their visibility
    can no longer be resolved from a Page row).
    """
    use_public, acl_filter_user = access
    if use_public or not acl_filter_user:
        return None
    return set(_visible_files(owner.username, wiki.slug, wiki, public=False, acl_filter_user=acl_filter_user))


def _filter_history_commits(commits, readable_paths):
    """Drop files (and then whole commits) a grantee cannot read."""
    if readable_paths is None:
        return commits
    filtered = []
    for commit in commits:
        files = [path for path in commit["files_changed"] if path in readable_paths]
        if files:
            filtered.append({**commit, "files_changed": files})
    return filtered


def _git_commit_files(username, slug, sha, public=False):
    """Files touched by one commit (vs its first parent, or the empty tree for a root commit)."""
    from app.git_backend import _repo_path

    repo = _repo_path(username, slug, public=public)
    if not os.path.isdir(repo):
        return []
    result = subprocess.run(
        ["git", "-C", repo, "diff-tree", "--no-commit-id", "--name-only", "-r", "--root", "-z", sha, "--"],
        capture_output=True, text=True, check=False,
    )
    if result.returncode != 0:
        return []
    return [path for path in result.stdout.split("\0") if path]


@wiki_bp.route("/@<username>", strict_slashes=False)
def user_profile(username):
    owner, redirect_row = _resolve_owner(username)
    if not owner:
        abort(404)
    if redirect_row:
        return redirect(url_for("wiki.user_profile", username=owner.username), code=302)

    personal_wiki = Wiki.query.filter_by(owner_id=owner.id, slug=owner.username).first()
    all_wikis = Wiki.query.filter_by(owner_id=owner.id).order_by(Wiki.updated_at.desc()).all()
    wikis = visible_wikis_for_owner(owner, current_user)
    for wiki in all_wikis:
        sync_wiki_counters(wiki)
    total_stars = sum(w.star_count for w in wikis)

    personal_content = None
    personal_rendered_html = None
    personal_sidebar = []
    is_owner = bool(personal_wiki and _is_owner(personal_wiki))

    if personal_wiki:
        use_public = not is_owner
        personal_index_path, personal_content = _folder_index_content(owner.username, personal_wiki.slug, "", public=use_public, wiki=personal_wiki)
        if personal_content is None and is_owner:
            # wikihub-325p: authoritative repo unreadable → the mirror's copy
            # of a public index is still better than an empty profile.
            personal_index_path, personal_content = _folder_index_content(owner.username, personal_wiki.slug, "", public=True, wiki=personal_wiki)
        if personal_content:
            # nofollow ugc must also honour a curation judgement on the index page itself (wikihub-f3b7)
            from app.moderation import content_needs_ugc
            personal_rendered_html = _render_for_viewer(
                owner, personal_wiki, personal_index_path, personal_content,
                ugc_links=content_needs_ugc(owner.username, personal_wiki.slug, personal_index_path))
            personal_sidebar = _build_sidebar_tree(owner.username, personal_wiki.slug, personal_wiki, public=use_public, current_path="index.md")
        elif any(wiki.id == personal_wiki.id for wiki in wikis):
            personal_sidebar = _build_sidebar_tree(owner.username, personal_wiki.slug, personal_wiki, public=not is_owner)

    other_wikis = [wiki for wiki in wikis if wiki.slug != owner.username]
    profile_page = discoverable_page_for_wiki(personal_wiki.id, viewer_is_owner=is_owner) if personal_wiki else None
    personal_visible = bool(personal_wiki and (is_owner or profile_page or personal_sidebar))
    return render_template(
        "profile.html",
        owner=owner,
        wikis=other_wikis,
        total_stars=total_stars,
        personal_wiki=personal_wiki,
        personal_rendered_html=personal_rendered_html,
        sidebar_items=personal_sidebar,
        personal_excerpt=(profile_page and (profile_page.frontmatter_json or {}).get("bio")) or (profile_page.excerpt if profile_page else None),
        personal_is_public=bool(profile_page),
        visible_wiki_count=len(other_wikis) + (1 if personal_visible else 0),
        is_owner=is_owner,
    )


@wiki_bp.route("/@<username>/<slug>/llms.txt")
def wiki_llms_txt(username, slug):
    """per-wiki LLM-readable index."""
    owner = User.query.filter_by(username=username).first_or_404()
    wiki = Wiki.query.filter_by(owner_id=owner.id, slug=slug).first_or_404()
    from app.auth_utils import get_current_user_from_request
    from app.discovery import viewer_can_read_wiki
    viewer = get_current_user_from_request()  # session or Bearer key: owners via API keep access
    if not viewer_can_read_wiki(wiki, viewer, owner=owner):
        # private wiki: say it is restricted (not 404), never print its title
        status = 403 if viewer else 401
        return Response("This wiki is restricted — it exists but you don't have access.\n", status=status,
                        content_type="text/plain; charset=utf-8", headers={"Cache-Control": "no-store"})

    lines = [
        f"# {wiki.title or wiki.slug}",
        f"> {wiki.description or 'A wiki on wikihub.'}",
        f"",
        f"Owner: @{owner.username}",
        f"URL: /@{owner.username}/{wiki.slug}",
        f"",
        "## Pages",
    ]

    pages = _content_pages(_content_pages_query(wiki).filter(
        Page.visibility.in_(["public", "public-view", "public-edit"])
    ).order_by(Page.path))

    for p in pages:
        url = _page_url(owner.username, wiki.slug, p.path)
        lines.append(f"- [{p.title or p.path}]({url})")

    if not pages:
        lines.append("(no public pages)")

    return Response(
        "\n".join(lines),
        content_type="text/plain; charset=utf-8",
    )


@wiki_bp.route("/@<username>/<slug>.zip")
def wiki_zip(username, slug):
    owner, wiki, redirect_row = _get_owner_and_wiki_or_404(username, slug)
    if redirect_row:
        return redirect(url_for("wiki.wiki_zip", username=owner.username, slug=wiki.slug), code=302)

    from app.git_backend import _repo_path

    repo = _repo_path(owner.username, wiki.slug, public=not _is_owner(wiki))
    if not os.path.isdir(repo):
        abort(404)

    proc = subprocess.run(
        ["git", "archive", "--format=zip", "HEAD", "--", ".", ":(exclude).wikihub", ":(exclude).wikihub/**"],
        cwd=repo,
        capture_output=True,
    )
    if proc.returncode != 0:
        abort(500)

    return Response(
        proc.stdout,
        content_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{slug}.zip"'},
    )


SIDEBAR_ASYNC_THRESHOLD = 200  # wikis with more pages than this get client-side sidebar


def _sidebar_for_wiki(username, slug, wiki, *, access=None, current_path=None):
    """return sidebar items, or None if the wiki is too large (use sidebar.json instead).

    `access` is the `(use_public, acl_filter_user)` tuple from `_repo_access`.
    It is deliberately one argument (wikihub-sk06): passing `use_public=False`
    without the matching `acl_filter_user` makes `_visible_files` take the
    owner branch and lists every private page to a partial ACL grantee. When
    omitted it is derived from the current viewer, so callers cannot get it
    wrong by forgetting it.
    """
    page_count = _content_page_count(wiki)
    if page_count > SIDEBAR_ASYNC_THRESHOLD:
        return None  # template will fetch sidebar.json client-side
    if access is None:
        access = _repo_access(wiki, load_acl_rules(username, slug))
    use_public, acl_filter_user = access
    return _build_sidebar_tree(username, slug, wiki, public=use_public, current_path=current_path, acl_filter_user=acl_filter_user)


@wiki_bp.route("/@<username>/<slug>/sidebar.json")
def sidebar_json(username, slug):
    """lightweight JSON manifest for client-side sidebar rendering."""
    owner, wiki, _ = _get_owner_and_wiki_or_404(username, slug)
    acl_rules = load_acl_rules(owner.username, wiki.slug)
    use_public, acl_filter_user = _repo_access(wiki, acl_rules)
    tree = _build_sidebar_tree(
        owner.username,
        wiki.slug,
        wiki,
        public=use_public,
        current_path=_sidebar_current_path_from_request(owner.username, wiki.slug),
        acl_filter_user=acl_filter_user,
    )
    resp = jsonify(tree)
    # Array payload kept for existing consumers; custom order is also
    # discoverable from per-item `order` (wikihub-hnfm).
    resp.headers["X-Wikihub-Sidebar-Custom"] = "1" if _sidebar_is_custom(tree) else "0"
    return resp


@wiki_bp.route("/@<username>/<slug>/settings", strict_slashes=False)
def wiki_settings(username, slug):
    """wiki settings page — subdomain, visibility, danger zone."""
    owner, wiki, _ = _get_owner_and_wiki_or_404(username, slug)
    if not _is_owner(wiki):
        return _render_permission_error(owner, wiki)
    return render_template("wiki_settings.html", owner=owner, wiki=wiki)


@wiki_bp.route("/@<username>/<slug>", strict_slashes=False)
def wiki_index(username, slug):
    owner, wiki, redirect_row = _get_owner_and_wiki_or_404(username, slug)
    if redirect_row:
        return redirect(url_for("wiki.wiki_index", username=owner.username, slug=wiki.slug), code=302)

    # Personal wiki: redirect to profile page
    if slug == owner.username:
        return redirect(url_for("wiki.user_profile", username=owner.username), code=302)

    acl_rules = load_acl_rules(owner.username, wiki.slug)
    use_public, acl_filter_user = _repo_access(wiki, acl_rules)
    recently_updated = _recently_updated_pages(wiki, public_only=use_public and not acl_filter_user)
    page_path, content = _folder_index_content(owner.username, wiki.slug, "", public=use_public, wiki=wiki, acl_rules=acl_rules)
    siblings = _sibling_wikis(owner, wiki)
    if content is None:
        items = _folder_listing(owner.username, wiki.slug, wiki, "", public=use_public, acl_filter_user=acl_filter_user)
        if use_public and not items:
            # wikihub-dkp8: the wiki row EXISTS. If it has any pages this viewer
            # simply can't see → restricted (403). Only a genuinely empty wiki
            # (no pages at all) falls back to the ambiguous 404.
            if _content_page_count(wiki) > 0:
                return _render_restricted(owner, wiki)
            return render_template("permission_error.html", owner=owner, wiki=wiki), 404
        return render_template(
            "folder.html",
            owner=owner,
            wiki=wiki,
            items=items,
            sidebar_items=_sidebar_for_wiki(owner.username, wiki.slug, wiki, access=(use_public, acl_filter_user)),
            folder_path="",
            rendered_html=None,
            breadcrumb=[],
            recently_updated=recently_updated,
            sibling_wikis=siblings,
        )

    page = Page.query.filter_by(wiki_id=wiki.id, path=page_path).first()
    if page is None:
        page = type("Page", (), {"path": page_path, "title": wiki.title, "visibility": "private", "updated_at": wiki.updated_at})()

    is_owner = _is_owner(wiki)
    rendered_html = _render_for_viewer(owner, wiki, page_path, content)
    management_items = _folder_listing(owner.username, wiki.slug, wiki, "", public=False) if is_owner else None
    user_name = current_user.username if current_user.is_authenticated else None
    user_can_edit = is_owner or can_write(page_path, acl_rules, user_name, page.visibility if page else None)
    return render_template(
        "reader.html",
        owner=owner,
        wiki=wiki,
        page=page,
        rendered_html=rendered_html,
        toc=extract_toc(rendered_html),
        backlinks=_get_backlinks(page, wiki),
        link_graph=_get_link_graph(page, wiki),
        full_graph_url=f"/@{owner.username}/{wiki.slug}/graph",
        recently_updated=recently_updated,
        sidebar_items=_sidebar_for_wiki(owner.username, wiki.slug, wiki, access=(use_public, acl_filter_user), current_path=page_path),
        json_ld_author=owner.display_name or owner.username,
        management_items=management_items,
        sibling_wikis=siblings,
        user_can_edit=user_can_edit,
    )


@wiki_bp.route("/@<username>/<slug>/-/sidebar", methods=["GET", "POST"])
def edit_sidebar(username, slug):
    """Owner-only editor for `.wikihub/sidebar.md` (wikihub-hnfm).

    A dedicated plain-text form rather than the page editor: the file is git
    plumbing (no Page row, no frontmatter, no visibility), not wiki content.
    """
    owner, wiki, redirect_row = _get_owner_and_wiki_or_404(username, slug)
    if redirect_row:
        return redirect(url_for("wiki.edit_sidebar", username=owner.username, slug=wiki.slug), code=302)
    if not _is_owner(wiki):
        return _render_permission_error(owner, wiki)
    wiki_url = f"/@{owner.username}" if wiki.slug == owner.username else f"/@{owner.username}/{wiki.slug}"
    if request.method == "POST":
        try:
            _save_sidebar_form(owner, wiki)
        except RefUpdateConflict:
            return Response("The wiki changed while saving; reload and try again.", status=409, content_type="text/plain; charset=utf-8")
        return redirect(wiki_url)
    existing = read_file_from_repo(owner.username, wiki.slug, SIDEBAR_FILE_PATH, public=False)
    if existing is None:
        content = default_sidebar_md(_build_sidebar_tree(owner.username, wiki.slug, wiki, public=False))
    else:
        content = existing
    return render_template("sidebar_edit.html", owner=owner, wiki=wiki, content=content, has_file=existing is not None, wiki_url=wiki_url)


def _save_sidebar_form(owner, wiki):
    """Write or reset `.wikihub/sidebar.md` from the owner form."""
    if request.form.get("reset"):
        if read_file_from_repo(owner.username, wiki.slug, SIDEBAR_FILE_PATH, public=False) is not None:
            remove_page_from_repo(owner.username, wiki.slug, SIDEBAR_FILE_PATH)
    else:
        content = request.form.get("content", "").replace("\r\n", "\n")
        if len(content.encode("utf-8")) > current_app.config["MAX_PAGE_SIZE"]:
            abort(413)
        sync_page_to_repo(
            owner.username, wiki.slug, SIDEBAR_FILE_PATH, content,
            message="Update .wikihub/sidebar.md",
            author_name=current_user.username, author_email=f"{current_user.username}@wikihub",
        )


_CONTENT_HASH_RE = re.compile(r"\A[0-9a-f]{64}\Z")


def _build_suggested_content(current_content, posted_body, page):
    """Contributor body + the CURRENT file's frontmatter (wikihub-k7k5 D6).

    Suggestions never change frontmatter, visibility or path. The re-attached
    block is kept byte-for-byte unless its visibility disagrees with the page.
    """
    proposed = replace_body_keep_frontmatter(current_content, posted_body)
    fm_block, _ = split_frontmatter_block(proposed)
    meta, _ = parse_markdown_document(proposed)
    if fm_block and meta.get("visibility") == page.visibility:
        return proposed
    return set_visibility_in_content(proposed, page.visibility)


def _started_base_hash(page):
    """The page version the contributor's editor was opened on (posted by the form)."""
    posted = (request.form.get("base_content_hash") or "").strip().lower()
    if _CONTENT_HASH_RE.match(posted):
        return posted
    return page.content_hash


def _proposal_base_changed(proposal, patch):
    """True when the contributor started from an older version than the diff base."""
    return bool(
        proposal.base_content_hash
        and patch.base_content_hash
        and proposal.base_content_hash != patch.base_content_hash
    )


@wiki_bp.route("/@<username>/<slug>/-/suggest/<path:page_path>", methods=["GET", "POST"])
def suggest_edit(username, slug, page_path):
    if _is_wikihub_plumbing_path(page_path):
        abort(404)
    owner, wiki, _ = _get_owner_and_wiki_or_404(username, slug)
    page, file_path = _resolve_markdown_page(wiki, page_path)
    if not page or _is_wikihub_plumbing_path(file_path):
        abort(404)

    acl_rules = load_acl_rules(owner.username, wiki.slug)
    is_owner = _is_owner(wiki)
    username_for_acl = current_user.username if current_user.is_authenticated else None
    if not is_owner and not can_read(file_path, acl_rules, username_for_acl, page.visibility):
        return render_template("permission_error.html", owner=owner, wiki=wiki), 404

    user_can_write = is_owner or can_write(file_path, acl_rules, username_for_acl, page.visibility)
    read_public = not user_can_write and _use_public_repo(wiki, acl_rules)
    # Band-stripped for non-owners: the form never shows private bands and the
    # stored ProposalPagePatch.base_content never contains them.
    content = read_file_for_viewer(owner.username, wiki.slug, file_path, public=read_public, viewer_is_owner=is_owner)
    if content is None:
        abort(404)
    if request.method == "POST":
        # The suggest editor only ever shows the page body; frontmatter is
        # held server-side and re-attached from the CURRENT file, so
        # contributors can neither see nor change it (wikihub-k7k5 D6).
        proposed_content = _build_suggested_content(content, request.form.get("content", ""), page)
        started_hash = _started_base_hash(page)
        base_changed = bool(started_hash and page.content_hash and started_hash != page.content_hash)
        note = request.form.get("note", "").strip()
        title = request.form.get("title", "").strip() or f"Suggested edit to {page.title or file_path}"
        author_name = current_user.username if current_user.is_authenticated else (
            request.form.get("author_name", "").strip() or "anonymous"
        )

        proposal = Proposal(
            wiki_id=wiki.id,
            page_id=page.id,
            page_path=file_path,
            author_id=current_user.id if current_user.is_authenticated else None,
            author_name=author_name,
            title=title,
            status="pending",
            # The version the contributor started from; the patch below keeps
            # the current hash as the diff base. A mismatch is shown to the
            # owner and accept requires confirmation.
            base_content_hash=started_hash,
        )
        db.session.add(proposal)
        db.session.flush()

        revision = ProposalRevision(proposal_id=proposal.id, revision_number=1, note=note)
        db.session.add(revision)
        db.session.flush()

        db.session.add(ProposalPagePatch(
            revision_id=revision.id,
            page_path=file_path,
            base_content_hash=page.content_hash,
            base_content=content,
            proposed_content=proposed_content,
        ))
        if note:
            _add_proposal_comment(proposal, note, event="submitted")
        db.session.commit()
        detail_args = {"stale": 1} if base_changed else {}
        return redirect(url_for(
            "wiki.proposal_detail",
            username=owner.username,
            slug=wiki.slug,
            proposal_id=proposal.id,
            **detail_args,
        ))

    _, body = split_frontmatter_block(content)
    return render_template(
        "suggest_edit.html",
        owner=owner,
        wiki=wiki,
        page=page,
        page_path=file_path,
        content=body.lstrip("\n"),
        base_content_hash=page.content_hash or "",
        is_authenticated=current_user.is_authenticated,
    )


@wiki_bp.route("/@<username>/<slug>/-/proposals")
def proposal_list(username, slug):
    owner, wiki, _ = _get_owner_and_wiki_or_404(username, slug)
    if not _is_owner(wiki):
        return render_template("permission_error.html", owner=owner, wiki=wiki), 403

    proposals = [
        proposal for proposal in (
        Proposal.query
        .filter_by(wiki_id=wiki.id)
        .order_by(Proposal.status.asc(), Proposal.created_at.desc())
        .all()
        )
        if not _proposal_targets_plumbing(proposal)
    ]
    return render_template("proposals.html", owner=owner, wiki=wiki, proposals=proposals)


@wiki_bp.route("/@<username>/<slug>/-/proposals/<int:proposal_id>")
def proposal_detail(username, slug, proposal_id):
    owner, wiki, _ = _get_owner_and_wiki_or_404(username, slug)
    proposal = Proposal.query.filter_by(id=proposal_id, wiki_id=wiki.id).first_or_404()
    revision, patch = _proposal_patch_or_404(proposal)

    current_page = Page.query.filter_by(wiki_id=wiki.id, path=patch.page_path).first()
    if not _proposal_participant_can_view(proposal, current_page, owner, wiki, patch):
        return render_template("permission_error.html", owner=owner, wiki=wiki), 403

    stale = bool(current_page and patch.base_content_hash and current_page.content_hash != patch.base_content_hash)
    can_resubmit = current_user.is_authenticated and proposal.author_id == current_user.id and proposal.status == "changes_requested"
    band_conflict = None
    if _is_owner(wiki) and request.args.get("conflict") and current_page:
        # Owner-only: the diff3 text includes the owner's private bands.
        current_full = read_file_from_repo(owner.username, wiki.slug, current_page.path, public=False)
        try:
            merge_into_bands(current_full, patch.proposed_content, base=patch.base_content,
                             normalize=lambda text: set_visibility_in_content(text, current_page.visibility))
        except PrivateBandConflict as conflict:
            band_conflict = conflict.diff3
    return render_template(
        "proposal_detail.html",
        owner=owner,
        wiki=wiki,
        proposal=proposal,
        revision=revision,
        patch=patch,
        revisions=proposal.revisions.order_by(None).order_by(ProposalRevision.revision_number.desc()).all(),
        comments=proposal.comments.order_by(ProposalComment.created_at.asc()).all(),
        diff_lines=_proposal_diff(patch.base_content, patch.proposed_content, patch.page_path),
        stale=stale,
        base_changed=_proposal_base_changed(proposal, patch),
        resubmit_body=split_frontmatter_block(patch.proposed_content)[1].lstrip("\n"),
        current_hash=(current_page.content_hash if current_page else "") or "",
        is_owner=_is_owner(wiki),
        can_resubmit=can_resubmit,
        band_conflict=band_conflict,
    )


@wiki_bp.route("/@<username>/<slug>/-/proposals/<int:proposal_id>/accept", methods=["POST"])
def accept_proposal(username, slug, proposal_id):
    owner, wiki, _ = _get_owner_and_wiki_or_404(username, slug)
    if not _is_owner(wiki):
        return render_template("permission_error.html", owner=owner, wiki=wiki), 403

    proposal = Proposal.query.filter_by(id=proposal_id, wiki_id=wiki.id).first_or_404()
    _, patch = _proposal_patch_or_404(proposal)
    if proposal.status != "pending":
        return redirect(url_for("wiki.proposal_detail", username=owner.username, slug=wiki.slug, proposal_id=proposal.id))

    page = Page.query.filter_by(wiki_id=wiki.id, path=patch.page_path).first()
    if not page:
        abort(404)
    if patch.base_content_hash and page.content_hash != patch.base_content_hash:
        return redirect(url_for("wiki.proposal_detail", username=owner.username, slug=wiki.slug, proposal_id=proposal.id, stale="1"))
    if _proposal_base_changed(proposal, patch) and request.form.get("confirm_base_changed") != "1":
        return redirect(url_for("wiki.proposal_detail", username=owner.username, slug=wiki.slug, proposal_id=proposal.id, stale="1"))

    proposed = patch.proposed_content
    current_full = read_file_from_repo(owner.username, wiki.slug, page.path, public=False)
    if current_full is not None and patch.base_content is not None and patch.base_content != current_full:
        # The author saw a band-stripped base (non-owner); merge their change
        # into the owner's full content so private bands survive.
        try:
            proposed = merge_into_bands(current_full, proposed, base=patch.base_content,
                                        normalize=lambda text: set_visibility_in_content(text, page.visibility))
        except PrivateBandConflict:
            return redirect(url_for("wiki.proposal_detail", username=owner.username, slug=wiki.slug, proposal_id=proposal.id, conflict="1"))
    content = set_visibility_in_content(proposed, page.visibility)
    frontmatter, _ = parse_markdown_document(content)
    page.visibility = _stored_page_visibility(frontmatter.get("visibility"), page.visibility)
    page.author = proposal.author_name
    update_page_metadata(page, content, frontmatter)
    refresh_wikilinks_for_page(page, content)

    author_name = proposal.author_name or "anonymous"
    author_email = f"{author_name}@wikihub"
    sync_page_to_repo(
        owner.username,
        wiki.slug,
        page.path,
        content,
        message=f"Accept suggestion #{proposal.id} for {page.path}",
        author_name=author_name,
        author_email=author_email,
    )
    update_mirror_page(owner.username, wiki.slug, page.path, load_acl_rules(owner.username, wiki.slug))

    proposal.status = "accepted"
    proposal.reviewed_by_id = current_user.id
    proposal.reviewed_at = utcnow()
    db.session.commit()
    return redirect(_page_url(owner.username, wiki.slug, page.path))


@wiki_bp.route("/@<username>/<slug>/-/proposals/<int:proposal_id>/reject", methods=["POST"])
def reject_proposal(username, slug, proposal_id):
    owner, wiki, _ = _get_owner_and_wiki_or_404(username, slug)
    if not _is_owner(wiki):
        return render_template("permission_error.html", owner=owner, wiki=wiki), 403

    proposal = Proposal.query.filter_by(id=proposal_id, wiki_id=wiki.id).first_or_404()
    _proposal_patch_or_404(proposal)
    if proposal.status == "pending":
        proposal.status = "rejected"
        proposal.reviewed_by_id = current_user.id
        proposal.reviewed_at = utcnow()
        db.session.commit()
    return redirect(url_for("wiki.proposal_detail", username=owner.username, slug=wiki.slug, proposal_id=proposal.id))


@wiki_bp.route("/@<username>/<slug>/-/proposals/<int:proposal_id>/comment", methods=["POST"])
def comment_proposal(username, slug, proposal_id):
    owner, wiki, _ = _get_owner_and_wiki_or_404(username, slug)
    proposal = Proposal.query.filter_by(id=proposal_id, wiki_id=wiki.id).first_or_404()
    _, patch = _proposal_patch_or_404(proposal)
    current_page = Page.query.filter_by(wiki_id=wiki.id, path=patch.page_path).first()
    if not _proposal_participant_can_view(proposal, current_page, owner, wiki, patch):
        return render_template("permission_error.html", owner=owner, wiki=wiki), 403

    _add_proposal_comment(proposal, request.form.get("body"), event="comment")
    db.session.commit()
    return redirect(url_for("wiki.proposal_detail", username=owner.username, slug=wiki.slug, proposal_id=proposal.id))


@wiki_bp.route("/@<username>/<slug>/-/proposals/<int:proposal_id>/request-changes", methods=["POST"])
def request_proposal_changes(username, slug, proposal_id):
    owner, wiki, _ = _get_owner_and_wiki_or_404(username, slug)
    if not _is_owner(wiki):
        return render_template("permission_error.html", owner=owner, wiki=wiki), 403

    proposal = Proposal.query.filter_by(id=proposal_id, wiki_id=wiki.id).first_or_404()
    _proposal_patch_or_404(proposal)
    if proposal.status == "pending":
        proposal.status = "changes_requested"
        proposal.reviewed_by_id = current_user.id
        proposal.reviewed_at = utcnow()
        _add_proposal_comment(proposal, request.form.get("body"), event="changes_requested")
        db.session.commit()
    return redirect(url_for("wiki.proposal_detail", username=owner.username, slug=wiki.slug, proposal_id=proposal.id))


@wiki_bp.route("/@<username>/<slug>/-/proposals/<int:proposal_id>/resubmit", methods=["POST"])
def resubmit_proposal(username, slug, proposal_id):
    owner, wiki, _ = _get_owner_and_wiki_or_404(username, slug)
    proposal = Proposal.query.filter_by(id=proposal_id, wiki_id=wiki.id).first_or_404()
    if not current_user.is_authenticated or proposal.author_id != current_user.id:
        return render_template("permission_error.html", owner=owner, wiki=wiki), 403
    if proposal.status != "changes_requested":
        return redirect(url_for("wiki.proposal_detail", username=owner.username, slug=wiki.slug, proposal_id=proposal.id))
    _proposal_patch_or_404(proposal)

    page = Page.query.filter_by(wiki_id=wiki.id, path=proposal.page_path).first()
    if not page:
        abort(404)
    acl_rules = load_acl_rules(owner.username, wiki.slug)
    if not can_read(proposal.page_path, acl_rules, current_user.username, page.visibility):
        return render_template("permission_error.html", owner=owner, wiki=wiki), 403

    user_can_write = can_write(proposal.page_path, acl_rules, current_user.username, page.visibility)
    read_public = not user_can_write and _use_public_repo(wiki, acl_rules)
    base_content = read_file_for_viewer(owner.username, wiki.slug, proposal.page_path, public=read_public, viewer_is_owner=_is_owner(wiki))
    if base_content is None:
        abort(404)

    # Same frontmatter lock as the suggest flow: the form edits the body only.
    proposed_content = _build_suggested_content(base_content, request.form.get("content", ""), page)
    started_hash = _started_base_hash(page)
    note = request.form.get("note", "").strip()
    latest_revision = proposal.revisions.order_by(None).order_by(ProposalRevision.revision_number.desc()).first()
    next_number = (latest_revision.revision_number if latest_revision else 0) + 1

    revision = ProposalRevision(proposal_id=proposal.id, revision_number=next_number, note=note)
    db.session.add(revision)
    db.session.flush()
    db.session.add(ProposalPagePatch(
        revision_id=revision.id,
        page_path=proposal.page_path,
        base_content_hash=page.content_hash,
        base_content=base_content,
        proposed_content=proposed_content,
    ))
    proposal.status = "pending"
    proposal.base_content_hash = started_hash
    proposal.reviewed_by_id = None
    proposal.reviewed_at = None
    _add_proposal_comment(proposal, note or f"Submitted revision {next_number}.", event="resubmitted")
    db.session.commit()
    return redirect(url_for("wiki.proposal_detail", username=owner.username, slug=wiki.slug, proposal_id=proposal.id))


@wiki_bp.route("/@<username>/<slug>/<path:page_path>/graph.json")
def page_graph_json(username, slug, page_path):
    """return wikilink graph data for a page as JSON.

    wikihub-8888.2: ACL-gate the central page, and filter the neighborhood
    through the viewer's read access.
    """
    raw_page_path = page_path
    page_path = page_path_from_url_path(page_path)
    if _is_wikihub_plumbing_path(page_path):
        return jsonify({"nodes": [], "links": []}), 404
    owner, wiki, _ = _get_owner_and_wiki_or_404(username, slug)
    raw_file_path = raw_page_path if raw_page_path.endswith(".md") else raw_page_path + ".md"
    file_path = raw_file_path
    page = Page.query.filter_by(wiki_id=wiki.id, path=file_path).first()
    if page is None and "_" in raw_page_path:
        space_path = page_path if page_path.endswith(".md") else page_path + ".md"
        page = Page.query.filter_by(wiki_id=wiki.id, path=space_path).first()
    from flask import jsonify
    if page is None:
        return jsonify({"nodes": [], "links": []}), 404
    acl_rules = load_acl_rules(owner.username, wiki.slug)
    if not _viewer_can_read_page(wiki, page, acl_rules=acl_rules, owner=owner):
        status = 401 if not current_user.is_authenticated else 403
        return jsonify({"error": "forbidden", "nodes": [], "links": []}), status
    return jsonify(_get_link_graph(page, wiki))


@wiki_bp.route("/@<username>/<slug>/graph.json")
def wiki_graph_json(username, slug):
    """return full wikilink graph for a wiki as JSON. wikihub-8888.2: filter to visible pages."""
    owner, wiki, _ = _get_owner_and_wiki_or_404(username, slug)
    if not _viewer_can_see_any_page(wiki, owner=owner):
        return _restricted_json()
    from flask import jsonify
    return jsonify(_get_full_graph(wiki))


@wiki_bp.route("/@<username>/<slug>/graph")
def wiki_graph(username, slug):
    """full-screen interactive graph view. wikihub-8888.2: filter to visible pages."""
    owner, wiki, _ = _get_owner_and_wiki_or_404(username, slug)
    # graph.html names the wiki: no title for a viewer who cannot read it (plan 3d)
    if not _viewer_can_see_any_page(wiki, owner=owner):
        return _render_permission_error(owner, wiki)
    return render_template(
        "graph.html",
        owner=owner,
        wiki=wiki,
        graph_data=_get_full_graph(wiki),
    )


@wiki_bp.route("/@<username>/<slug>/tag/<tag_name>")
def wiki_tag_index(username, slug, tag_name):
    """Tag index. wikihub-8888.3: filter pages to those the viewer can read."""
    owner, wiki, _ = _get_owner_and_wiki_or_404(username, slug)
    # JSON (not JSONB) — filter in Python after pulling pages for this wiki.
    # Volume per-wiki is bounded; this avoids JSONB-only operators.
    candidates = _content_pages(_content_pages_query(wiki).order_by(Page.title.asc()))
    pages = []
    for p in candidates:
        fm = p.frontmatter_json or {}
        tags = fm.get("tags") if isinstance(fm, dict) else None
        if isinstance(tags, str):
            tags = [tags]
        if not isinstance(tags, (list, tuple)):
            continue
        if tag_name in tags:
            pages.append(p)
    if not _is_owner(wiki):
        acl_rules = load_acl_rules(owner.username, wiki.slug)
        pages = [
            p for p in pages
            if _viewer_can_read_page(wiki, p, acl_rules=acl_rules, owner=owner)
        ]
    return render_template("folder.html", owner=owner, wiki=wiki, items=[
        {
            "kind": "page",
            "name": page.title or page.path,
            "path": page.path,
            "url": _page_url(owner.username, wiki.slug, page.path),
            "visibility": page.visibility,
            "updated_at": page.updated_at,
        }
        for page in pages
    ], sidebar_items=_sidebar_for_wiki(owner.username, wiki.slug, wiki), folder_path=f"tag:{tag_name}", rendered_html=None, breadcrumb=[("Tags", None), (tag_name, None)])


@wiki_bp.route("/@<username>/<slug>/history")
def wiki_history(username, slug):
    """Wiki history. wikihub-8888.1: ACL-gate; only owners/grantees see authoritative."""
    owner, wiki, _ = _get_owner_and_wiki_or_404(username, slug)
    acl_rules = load_acl_rules(owner.username, wiki.slug)
    if not _viewer_can_see_any_page(wiki, acl_rules=acl_rules, owner=owner):
        return _render_permission_error(owner, wiki)
    access = _repo_access(wiki, acl_rules)
    use_public, _ = access
    # Authoritative history carries every past revision of private bands; only
    # the owner may read it. Grantees get the band-stripped mirror history,
    # further limited to the paths they can read now (wikihub-vv7q).
    raw_commits = _git_history(owner.username, wiki.slug, public=not _is_owner(wiki))
    raw_commits = _filter_history_commits(raw_commits, _history_readable_paths(owner, wiki, access))
    # filter out internal event log commits (noise)
    commits = [c for c in raw_commits if not c["message"].startswith("Log ")]
    return render_template("folder.html", owner=owner, wiki=wiki, items=[], sidebar_items=_sidebar_for_wiki(owner.username, wiki.slug, wiki, access=access), folder_path="history", rendered_html=None, breadcrumb=[("History", None)], history_commits=commits)


@wiki_bp.route("/@<username>/<slug>/activity")
def wiki_activity(username, slug):
    """Recent wiki activity, filtered to what the current viewer may know."""
    owner, wiki, _ = _get_owner_and_wiki_or_404(username, slug)
    acl_rules = load_acl_rules(owner.username, wiki.slug)
    if not _viewer_can_see_any_page(wiki, acl_rules=acl_rules, owner=owner):
        return _render_permission_error(owner, wiki)
    use_public, acl_filter_user = _repo_access(wiki, acl_rules)
    return render_template(
        "activity.html",
        owner=owner,
        wiki=wiki,
        activity_items=_wiki_activity_items(owner, wiki, acl_rules),
        sidebar_items=_sidebar_for_wiki(owner.username, wiki.slug, wiki, access=(use_public, acl_filter_user), current_path="activity"),
        recently_updated=_recently_updated_pages(wiki, public_only=use_public and not acl_filter_user, exclude_unlisted=True),
        sibling_wikis=_sibling_wikis(owner, wiki),
    )


@wiki_bp.route("/@<username>/<slug>/activity.rss")
def wiki_activity_rss(username, slug):
    """Per-wiki RSS feed.

    Activity is discovery: unlisted pages never appear, even for owners.
    Anonymous readers see public pages; owners/grantees may additionally see
    private pages via the existing ACL checks. Direct-link read policy is unchanged.
    """
    from app.feeds import activity_entry, render_rss

    owner, wiki, _ = _get_owner_and_wiki_or_404(username, slug)
    acl_rules = load_acl_rules(owner.username, wiki.slug)
    if not _viewer_can_see_any_page(wiki, acl_rules=acl_rules, owner=owner):
        return _render_permission_error(owner, wiki)
    query = _wiki_activity_pages_query(wiki, acl_rules)
    query = query.order_by(Page.updated_at.desc(), Page.id.desc())
    visible = []
    offset = 0
    batch_size = 200
    while len(visible) < 50:
        candidates = query.offset(offset).limit(batch_size).all()
        if not candidates:
            break
        for p in candidates:
            if _viewer_can_read_page(wiki, p, acl_rules=acl_rules, owner=owner):
                visible.append(p)
                if len(visible) == 50:
                    break
        offset += batch_size
    entries = [
        activity_entry(p, wiki, owner.username, request.host_url) for p in visible
    ]
    site = request.host_url.rstrip("/")
    wiki_url = f"{site}/@{owner.username}/{wiki.slug}"
    xml = render_rss(
        feed_title=f"{wiki.title or wiki.slug} — activity",
        feed_link=wiki_url,
        self_url=f"{wiki_url}/activity.rss",
        description=f"Recent page activity in {wiki.title or wiki.slug}.",
        entries=entries,
    )
    return Response(xml, mimetype="application/rss+xml")


@wiki_bp.route("/@<username>/<slug>/<path:folder_path>/history")
def page_history(username, slug, folder_path):
    """Page/folder history. wikihub-8888.1: ACL-gate against the specific page when one exists."""
    raw_folder_path = folder_path
    folder_path = page_path_from_url_path(folder_path)
    owner, wiki, _ = _get_owner_and_wiki_or_404(username, slug)
    candidates = list(dict.fromkeys((raw_folder_path, folder_path)))
    page = next(
        (
            match
            for candidate in candidates
            if (match := Page.query.filter_by(wiki_id=wiki.id, path=candidate).first()) is not None
        ),
        None,
    )
    if page is None:
        markdown_candidates = [candidate if candidate.endswith(".md") else f"{candidate}.md" for candidate in candidates]
        page = next(
            (
                match
                for candidate in markdown_candidates
                if (match := Page.query.filter_by(wiki_id=wiki.id, path=candidate).first()) is not None
            ),
            None,
        )
    path = page.path if page is not None else (
        raw_folder_path if raw_folder_path.endswith(".md") else f"{raw_folder_path}.md"
    )
    if _is_wikihub_plumbing_path(path):
        abort(404)
    acl_rules = load_acl_rules(owner.username, wiki.slug)
    # If there's a Page row at this exact path, gate on it. If not (folder
    # history, deleted page), fall back to the wiki-level "any visible page"
    # check.
    if page is not None:
        if not _viewer_can_read_page(wiki, page, acl_rules=acl_rules, owner=owner):
            return _render_permission_error(owner, wiki)
    elif not _viewer_can_see_any_page(wiki, acl_rules=acl_rules, owner=owner):
        return _render_permission_error(owner, wiki)
    access = _repo_access(wiki, acl_rules)
    use_public, _ = access
    raw_commits = _git_history(owner.username, wiki.slug, public=not _is_owner(wiki), path=path)
    raw_commits = _filter_history_commits(raw_commits, _history_readable_paths(owner, wiki, access))
    commits = [c for c in raw_commits if not c["message"].startswith("Log ")]
    return render_template("folder.html", owner=owner, wiki=wiki, items=[], sidebar_items=_sidebar_for_wiki(owner.username, wiki.slug, wiki, access=access, current_path=path), folder_path=f"{path} history", rendered_html=None, breadcrumb=[("History", None)], history_commits=commits)


@wiki_bp.route("/@<username>/<slug>/commit/<sha>")
def wiki_commit(username, slug, sha):
    """show diff for a single commit. wikihub-8888.1: never fall back to authoritative for non-owner/non-grantee."""
    # Only object ids reach git argv (no refs, no option-looking strings).
    if not re.fullmatch(r"[0-9a-fA-F]{4,64}", sha or ""):
        abort(404)
    owner, wiki, _ = _get_owner_and_wiki_or_404(username, slug)
    acl_rules = load_acl_rules(owner.username, wiki.slug)
    if not _viewer_can_see_any_page(wiki, acl_rules=acl_rules, owner=owner):
        return _render_permission_error(owner, wiki)
    access = _repo_access(wiki, acl_rules)
    use_public, _ = access
    readable_paths = _history_readable_paths(owner, wiki, access)

    # Owners/grantees read authoritative directly; everyone else is hard-gated
    # to the public mirror (no fallback — falling back leaks private diffs).
    history_public = not _is_owner(wiki)  # private bands: owner-only authoritative diffs
    # Partial grantees only see the files of this commit they can read now
    # (wikihub-vv7q); a commit touching none of them is a 404. Files, diff and
    # history all come from the same repo so commit ids line up.
    visible_paths = None
    if readable_paths is not None:
        visible_paths = [p for p in _git_commit_files(owner.username, wiki.slug, sha, public=history_public) if p in readable_paths]
    diff_text = _git_diff(owner.username, wiki.slug, sha, public=history_public, paths=visible_paths)
    if diff_text is None:
        abort(404)

    # parse diff into structured hunks for rendering
    diff_lines = []
    skipping_plumbing = False
    for line in diff_text.splitlines():
        if line.startswith("diff --git"):
            # Defense in depth (review of PR #46): the git pathspec already
            # excludes .wikihub/*, but never render a plumbing file section
            # (e.g. .wikihub/sidebar.md labels) even via a rename/copy header.
            paths = [part[2:] for part in line.split()[2:4] if part[:2] in ("a/", "b/")]
            skipping_plumbing = any(_is_wikihub_plumbing_path(p) for p in paths)
        if skipping_plumbing:
            continue
        if line.startswith("+++") or line.startswith("---"):
            diff_lines.append(("meta", line))
        elif line.startswith("@@"):
            diff_lines.append(("hunk", line))
        elif line.startswith("+"):
            diff_lines.append(("add", line))
        elif line.startswith("-"):
            diff_lines.append(("del", line))
        elif line.startswith("diff --git"):
            diff_lines.append(("file", line))
        else:
            diff_lines.append(("ctx", line))

    # get commit metadata
    history = _filter_history_commits(_git_history(owner.username, wiki.slug, public=history_public, limit=200), readable_paths)
    commit = next((c for c in history if c["sha"] == sha), None)

    return render_template(
        "diff.html",
        owner=owner,
        wiki=wiki,
        sha=sha,
        commit=commit,
        diff_lines=diff_lines,
        # wikihub-8vwd: _sidebar_for_wiki returns None for large wikis (client
        # fetches sidebar.json). diff.html iterates sidebar_items directly, so
        # coalesce to [] here AND guard the template loop to prevent
        # 'NoneType is not iterable'.
        sidebar_items=_sidebar_for_wiki(owner.username, wiki.slug, wiki, access=access) or [],
    )


@wiki_bp.route("/@<username>/<slug>/<path:page_path>", strict_slashes=False)
def wiki_page(username, slug, page_path):
    raw_page_path = page_path

    # Wikipedia-style URLs: redirect space-encoded URLs to underscore form.
    if " " in raw_page_path:
        canonical_path = url_path_from_page_path(raw_page_path, strip_md=False)
        canonical_url = f"/@{username}/{slug}/{canonical_path}"
        if request.path.endswith("/"):
            canonical_url += "/"
        return redirect(canonical_url, code=301)

    # Normalize: underscores in URL → spaces for filesystem lookup
    page_path = page_path_from_url_path(raw_page_path)

    # WikiHub plumbing is owner-authored control data, not wiki content. It is
    # skipped by indexing and mirrors; direct web routes must not serve it from
    # the authoritative repo just because a broad ACL default is readable.
    if _is_wikihub_plumbing_path(page_path):
        abort(404)

    # root index/README should be served by wiki_index, not as a standalone page
    if page_path.rstrip("/") in ("index", "index.md", "README", "README.md"):
        return redirect(url_for("wiki.wiki_index", username=username, slug=slug), code=302)

    owner, wiki, redirect_row = _get_owner_and_wiki_or_404(username, slug)
    if redirect_row:
        redirect_path = url_path_from_page_path(page_path, strip_md=False)
        return redirect(f"/@{owner.username}/{wiki.slug}/{redirect_path}", code=302)

    siblings = _sibling_wikis(owner, wiki)

    # Non-markdown files: inline preview for known-safe formats, download for everything else.
    # Markdown is the only first-class format (chrome, sidebar, search, graph). Other extensions
    # are second-class: viewable/downloadable but not part of the wiki graph.
    _MARKDOWN_EXTS = {".md", ".markdown", ".mdown", ".mkd"}
    _INLINE_EXTS = {
        # text — served as text/plain (or specific text mime); browsers render inline
        ".txt", ".log", ".csv", ".tsv", ".json", ".xml", ".yaml", ".yml", ".toml",
        # images — browsers render inline
        ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico",
        # PDF — browsers render in built-in viewer
        ".pdf",
        # audio/video — browsers play in built-in player
        ".mp3", ".mp4", ".wav", ".ogg", ".webm",
        # fonts
        ".woff", ".woff2", ".ttf", ".eot",
        # archives — browsers download these naturally via correct mime
        ".zip", ".tar", ".gz",
    }
    # Active-content (HTML) extensions: a *top-level navigation* to one of these
    # executes script in the wiki origin, so they are only served inline when the
    # OWNER explicitly opts the path in via .wikihub/serve-inline (see wikihub-6ag).
    # Default stays attachment to prevent stored-XSS against other wikihub users'
    # session cookies.
    #
    # NOTE: .svg is deliberately NOT here. SVG is in _INLINE_EXTS and served as
    # image/svg+xml so markdown image embeds (![[diagram.svg]] -> <img src>) keep
    # working; an <img>-loaded SVG cannot run scripts. (Gating SVG by default would
    # regress embedded diagrams.) Owners who store script-bearing SVGs as standalone
    # documents accept the same direct-navigation behavior SVG has always had.
    _ACTIVE_EXTS = {".html", ".htm", ".xhtml"}
    ext = os.path.splitext(raw_page_path)[1].lower()
    if ext and ext not in _MARKDOWN_EXTS and not request.path.endswith("/"):
        import mimetypes
        is_owner = _is_owner(wiki)
        acl_rules = load_acl_rules(owner.username, wiki.slug)
        user_name = current_user.username if current_user.is_authenticated else None
        # Non-markdown files can still have a Page row with explicit visibility
        # (set via the API). Page-row visibility wins over the file-path ACL.
        # Exact filenames win so an underscore in a CSV/image name remains an
        # underscore. Fall back to the Wikipedia-style underscore→space path
        # only when the exact repo path does not exist.
        page = Page.query.filter_by(wiki_id=wiki.id, path=raw_page_path).first()
        if page:
            page_path = page.path
        elif raw_page_path != page_path:
            page = Page.query.filter_by(wiki_id=wiki.id, path=page_path).first()
        file_vis = page.visibility if page else resolve_visibility(page_path, acl_rules)
        if not is_owner and not can_read(page_path, acl_rules, user_name, file_vis):
            # wikihub-dkp8: a non-markdown file with an explicit Page row EXISTS
            # but is restricted → 403 restricted screen (agents get JSON). Only a
            # bare path with no Page row (unknown file) falls through to 404.
            if page is not None:
                if "text/html" not in request.headers.get("Accept", ""):
                    return _restricted_json()
                return _render_restricted(owner, wiki)
            abort(404)
        use_public = _use_public_repo(wiki, acl_rules)
        data = read_file_bytes_from_repo(owner.username, wiki.slug, page_path, public=use_public)
        if data is None and page is None and raw_page_path != page_path:
            data = read_file_bytes_from_repo(owner.username, wiki.slug, raw_page_path, public=use_public)
            if data is not None:
                page_path = raw_page_path
                file_vis = resolve_visibility(page_path, acl_rules)
        if data is None and use_public:
            data = read_file_bytes_from_repo(owner.username, wiki.slug, page_path, public=False)
        if data is None:
            # File not in repo with this extension — fall through to markdown path
            # (which will try .md suffix and 404 if nothing matches).
            pass
        else:
            headers = {"Cache-Control": "public, max-age=3600"}
            # CSV/TSV are first-class readable pages in the browser while their
            # byte-for-byte form remains available with ?raw=1. The shared
            # reader chrome keeps navigation, ACL behavior, and history aligned
            # with Markdown pages instead of introducing a parallel file app.
            wants_table_view = (
                ext in {".csv", ".tsv"}
                and request.args.get("raw") != "1"
                and "text/html" in request.headers.get("Accept", "")
            )
            if wants_table_view:
                from app.data_tables import TableSourceError, load_data_sources, parse_delimited_bytes
                try:
                    table = parse_delimited_bytes(data, ext)
                except TableSourceError as exc:
                    return render_template(
                        "permission_error.html",
                        owner=owner,
                        wiki=wiki,
                        message=str(exc),
                    ), 422
                viewer_page = page or type("Page", (), {
                    "path": page_path,
                    "title": os.path.splitext(os.path.basename(page_path))[0],
                    "excerpt": None,
                    "visibility": file_vis,
                    "updated_at": wiki.updated_at,
                })()
                source = load_data_sources(owner.username, wiki.slug).get(page_path)
                source_api_url = (
                    f"/api/v1/wikis/{owner.username}/{wiki.slug}/data-sources/"
                    f"{quote(page_path, safe='/')}"
                )
                rendered_html = render_template(
                    "_data_table.html",
                    page=viewer_page,
                    table=table,
                    extension=ext,
                    source=source,
                    source_api_url=source_api_url,
                    can_manage_table=is_owner,
                )
                use_public_viewer, acl_filter_user_viewer = _repo_access(wiki, acl_rules)
                return render_template(
                    "reader.html",
                    owner=owner,
                    wiki=wiki,
                    page=viewer_page,
                    rendered_html=rendered_html,
                    toc=[],
                    backlinks=[],
                    link_graph={"nodes": [], "edges": []},
                    recently_updated=_recently_updated_pages(wiki, public_only=use_public_viewer and not acl_filter_user_viewer),
                    sidebar_items=_sidebar_for_wiki(owner.username, wiki.slug, wiki, access=(use_public_viewer, acl_filter_user_viewer), current_path=page_path),
                    json_ld_author=owner.display_name or owner.username,
                    sibling_wikis=siblings,
                    page_grants=[],
                    user_can_edit=False,
                    pending_proposals_count=0,
                    data_table=True,
                )
            # Owner opt-in: serve an active-content file (HTML/SVG/etc.) inline as
            # its real type, but ONLY if the path is allowlisted in
            # .wikihub/serve-inline. Hardened with a CSP sandbox + nosniff so the
            # rendered document is isolated (no same-origin DOM/cookie access).
            # Read from the authoritative repo (NOT use_public): .wikihub/* plumbing
            # files are stripped from the public mirror, so passing public=True here
            # always returned [] and the opt-in never applied (wikihub-6ag bug).
            serve_inline_patterns = load_serve_inline_patterns(
                owner.username, wiki.slug
            )
            opted_in = matches_serve_inline(page_path, serve_inline_patterns)
            # Embedded viewer (wikihub-ntpc): ?view=1 on an opted-in HTML deck
            # renders the deck inside the wiki reader chrome via a sandboxed
            # iframe + '↗ open' pop-out, instead of replacing the page with the
            # bare standalone deck (wikihub-6ag, unchanged). The iframe src and
            # pop-out both point at the raw .html URL (no ?view).
            if ext in _ACTIVE_EXTS and request.args.get("view") and opted_in:
                raw_url = f"/@{owner.username}/{wiki.slug}/{url_path_from_page_path(page_path, strip_md=False)}"
                basename = os.path.basename(page_path)
                rendered_html = build_html_embed_figure(raw_url, basename, height=720)
                # reader.html derives its breadcrumb from page.path internally.
                viewer_page = type("Page", (), {
                    "path": page_path,
                    "title": basename,
                    "excerpt": None,
                    "visibility": file_vis,
                    "updated_at": page.updated_at if page else wiki.updated_at,
                })()
                use_public_viewer, acl_filter_user_viewer = _repo_access(wiki, acl_rules)
                return render_template(
                    "reader.html",
                    owner=owner,
                    wiki=wiki,
                    page=viewer_page,
                    rendered_html=rendered_html,
                    toc=[],
                    backlinks=[],
                    link_graph={"nodes": [], "edges": []},
                    recently_updated=_recently_updated_pages(wiki, public_only=use_public_viewer and not acl_filter_user_viewer),
                    sidebar_items=_sidebar_for_wiki(owner.username, wiki.slug, wiki, access=(use_public_viewer, acl_filter_user_viewer), current_path=page_path),
                    json_ld_author=owner.display_name or owner.username,
                    sibling_wikis=siblings,
                    page_grants=[],
                    user_can_edit=False,
                    pending_proposals_count=0,
                )
            if ext in _ACTIVE_EXTS:
                # Stored HTML carries a leading YAML frontmatter block (visibility
                # etc.) that is indexed into the Page row. Strip it before serving
                # so it doesn't render as literal "--- visibility: ... ---" text at
                # the top of the document (or land in a downloaded file). (wikihub-htfm)
                try:
                    from app.content_utils import parse_markdown_document
                    _meta, _body = parse_markdown_document(data.decode("utf-8"))
                    if _meta:
                        data = _body.encode("utf-8")
                except (UnicodeDecodeError, ValueError):
                    pass
                if opted_in:
                    content_type = mimetypes.guess_type(page_path)[0] or "text/html"
                    headers["Content-Disposition"] = f'inline; filename="{os.path.basename(page_path)}"'
                    # Hardening: sandbox the document (scripts may run but in a
                    # null origin — no access to wikihub cookies / same-origin DOM),
                    # and forbid MIME sniffing.
                    headers["Content-Security-Policy"] = "sandbox allow-scripts allow-popups allow-forms"
                    headers["X-Content-Type-Options"] = "nosniff"
                    return Response(data, content_type=content_type, headers=headers)
                # Not opted in: force download. (Default safe behavior.)
                content_type = "application/octet-stream"
                headers["Content-Disposition"] = f'attachment; filename="{os.path.basename(page_path)}"'
                headers["X-Content-Type-Options"] = "nosniff"
                return Response(data, content_type=content_type, headers=headers)
            if ext in _INLINE_EXTS:
                # Known-safe passive types: serve with their natural Content-Type so
                # browsers render/preview them (images, PDF, text, audio/video, ...).
                content_type = mimetypes.guess_type(page_path)[0] or "application/octet-stream"
                # nosniff stops a passive type from being reinterpreted as HTML.
                headers["X-Content-Type-Options"] = "nosniff"
                if content_type == "application/pdf":
                    headers["Content-Disposition"] = f'inline; filename="{os.path.basename(page_path)}"'
            else:
                # Unknown / unrecognized extension: force octet-stream + attachment.
                # Still downloadable, but never executed in the wiki origin.
                content_type = "application/octet-stream"
                headers["Content-Disposition"] = f'attachment; filename="{os.path.basename(page_path)}"'
                headers["X-Content-Type-Options"] = "nosniff"
            return Response(data, content_type=content_type, headers=headers)

    if request.path.endswith("/"):
        acl_rules = load_acl_rules(owner.username, wiki.slug)
        use_public, acl_filter_user = _repo_access(wiki, acl_rules)
        content_path, content = _folder_index_content(owner.username, wiki.slug, page_path, public=use_public, wiki=wiki, acl_rules=acl_rules)
        items = _folder_listing(owner.username, wiki.slug, wiki, page_path, public=use_public, acl_filter_user=acl_filter_user)
        if use_public and not content and not items:
            # wikihub-dkp8: distinguish "folder exists but its pages are
            # restricted" (403) from "no such folder" (404). A folder exists iff
            # any page's path lives under it.
            folder_prefix = page_path.strip("/") + "/"
            has_hidden = _content_pages_query(wiki).filter(
                Page.path.like(folder_prefix.replace("%", r"\%").replace("_", r"\_") + "%", escape="\\")
            ).first() is not None
            if has_hidden:
                return _render_restricted(owner, wiki)
            return render_template("permission_error.html", owner=owner, wiki=wiki), 404
        breadcrumb = []
        running = []
        for segment in page_path.strip("/").split("/"):
            if not segment:
                continue
            running.append(segment)
            breadcrumb.append((segment, _folder_url(owner.username, wiki.slug, "/".join(running))))
        return render_template(
            "folder.html",
            owner=owner,
            wiki=wiki,
            items=items,
            sidebar_items=_sidebar_for_wiki(owner.username, wiki.slug, wiki, access=(use_public, acl_filter_user), current_path=page_path.strip("/")),
            folder_path=page_path.strip("/"),
            rendered_html=_render_for_viewer(owner, wiki, content_path, content) if content else None,
            breadcrumb=breadcrumb,
            sibling_wikis=siblings,
        )

    # Try literal URL path first (preserves underscores in filenames),
    # then fall back to underscore→space (Wikipedia-style convenience).
    # This matches Gollum 5.0's approach: exact match first, lenient fallback second.
    raw_file_path = raw_page_path if raw_page_path.endswith(".md") else raw_page_path + ".md"
    file_path = raw_file_path
    page = Page.query.filter_by(wiki_id=wiki.id, path=file_path).first()

    if page is None and "_" in raw_page_path:
        space_path = page_path if page_path.endswith(".md") else page_path + ".md"
        page = Page.query.filter_by(wiki_id=wiki.id, path=space_path).first()
        if page:
            file_path = space_path

    acl_rules = load_acl_rules(owner.username, wiki.slug)
    user_name = current_user.username if current_user.is_authenticated else None
    is_owner = _is_owner(wiki)

    # Preserve routes from static-site migrations without duplicating pages in
    # the sidebar. Redirects live in hidden Git plumbing so they travel with the
    # wiki and remain reviewable. Never reveal an unreadable target.
    if page is None:
        redirect_target = load_page_redirects(owner.username, wiki.slug).get(raw_page_path.strip("/"))
        if redirect_target:
            target_path, _, fragment = redirect_target.partition("#")
            target_page = Page.query.filter_by(wiki_id=wiki.id, path=target_path).first()
            if target_page and (is_owner or can_read(target_path, acl_rules, user_name, target_page.visibility)):
                target_is_root = target_path in {"index.md", "README.md"}
                target_url = f"/@{owner.username}/{wiki.slug}" if target_is_root else _page_url(owner.username, wiki.slug, target_path)
                if request.environ.get("wikihub.host_kind") in {"wiki", "custom"}:
                    target_url = "/" if target_is_root else "/" + url_path_from_page_path(target_path, strip_md=True)
                if fragment:
                    target_url += "#" + fragment
                return redirect(target_url, code=301)

    if page and not is_owner and not can_read(page.path, acl_rules, user_name, page.visibility):
        # wikihub-dkp8: the page EXISTS but this viewer can't read it. Return a
        # distinct "restricted" signal (403/401) instead of the ambiguous 404 —
        # existence-but-no-access reads very differently from "never created".
        # wikihub-3rjt: agent requests (Accept: text/markdown, or .md suffix
        # with markdown Accept) must NOT receive HTML permission_error — that
        # would be parsed as the page's content. Return JSON 4xx with
        # WWW-Authenticate hint so agents know auth is required.
        wants_markdown_now = "text/markdown" in request.headers.get("Accept", "")
        is_md_url = raw_page_path.endswith(".md") or page_path.endswith(".md")
        if wants_markdown_now or (is_md_url and not request.headers.get("Accept", "").startswith("text/html")):
            return _restricted_json()
        return _render_restricted(owner, wiki)

    use_public, acl_filter_user = _repo_access(wiki, acl_rules)
    # For individual pages: if the page is private, always read from authoritative repo
    if not use_public:
        content = read_file_from_repo(owner.username, wiki.slug, file_path, public=False)
    else:
        page_vis = page.visibility if page else "public"
        if page_vis == "private":
            # Private page but user passed can_read above — read from authoritative repo
            content = read_file_from_repo(owner.username, wiki.slug, file_path, public=False)
        else:
            content = read_file_from_repo(owner.username, wiki.slug, file_path, public=True)
    if content is None and (page is not None or not use_public):
        # fallback: try authoritative repo (handles a stale mirror for an
        # indexed page). Never for an unindexed file viewed through the public
        # mirror: the mirror is the only safe source when there is no Page row.
        content = read_file_from_repo(owner.username, wiki.slug, file_path, public=False)
    if content is not None and page is None and not is_owner:
        # wikihub-l5oo: a .md can exist in git with no Page row (post-receive
        # hook failure, admin row delete, revert of a deleted path, reindex
        # race). The can_read gate above only ran for indexed pages, so resolve
        # visibility from the file itself (frontmatter > ACL) and fail closed.
        # (aliased: wiki_page imports parse_markdown_document locally above)
        from app.content_utils import parse_markdown_document as _parse_unindexed
        unindexed_frontmatter, _ = _parse_unindexed(content)
        unindexed_vis = resolve_visibility(file_path, acl_rules, unindexed_frontmatter.get("visibility"))
        if not can_read(file_path, acl_rules, user_name, unindexed_vis):
            content = None
    if content is None and page is not None and is_owner:
        content = _owner_content_fallback(owner, wiki, page)
    # Private bands are owner-only on every surface (HTML, ?fragment=1,
    # text/markdown). Grantees read the authoritative repo, so `use_public`
    # alone is not enough — strip here for every non-owner.
    content = content_for_viewer(content, viewer_is_owner=is_owner)
    if content is None:
        # wikihub-3rjt: agent-friendly content negotiation on miss. If the
        # client asked for markdown (or used a .md URL without HTML Accept),
        # return JSON 4xx so they can distinguish "missing/private" from
        # "valid markdown page" instead of getting an HTML 404 body.
        wants_markdown_miss = "text/markdown" in request.headers.get("Accept", "")
        is_md_url_miss = raw_page_path.endswith(".md") or page_path.endswith(".md")
        accept_hdr = request.headers.get("Accept", "")
        if wants_markdown_miss or (is_md_url_miss and "text/html" not in accept_hdr):
            from flask import jsonify, make_response
            status = 401 if not current_user.is_authenticated else 404
            body = {
                "error": "authentication_required" if status == 401 else "not_found",
                "message": "Page is private, does not exist, or you lack access",
                "sign_in_url": "https://wikihub.md/auth/login",
            }
            resp = make_response(jsonify(body), status)
            resp.headers["Cache-Control"] = "no-store"
            if status == 401:
                resp.headers["WWW-Authenticate"] = 'Bearer realm="wikihub"'
            return resp
        abort(404)

    wants_markdown = "text/markdown" in request.headers.get("Accept", "")
    html_url_path = url_path_from_page_path(raw_page_path if raw_page_path.endswith(".md") else page_path, strip_md=True)
    md_url_path = url_path_from_page_path(file_path, strip_md=False)

    # .md in URL: browsers get redirected to the clean HTML URL,
    # API clients requesting text/markdown get raw markdown.
    if page_path.endswith(".md") and not wants_markdown:
        redirect_url = f"/@{owner.username}/{wiki.slug}/{html_url_path}"
        if request.args.get("fragment"):
            redirect_url += "?fragment=1"
        return redirect(redirect_url, code=302)
    if wants_markdown:
        return Response(
            content,
            content_type="text/markdown; charset=utf-8",
            headers={
                "Vary": "Accept",
                "Link": f'</@{owner.username}/{wiki.slug}/{html_url_path}>; rel="alternate"; type="text/html"',
            },
        )

    if not page:
        page = type("Page", (), {"path": file_path, "title": os.path.basename(file_path).replace(".md", ""), "visibility": resolve_visibility(file_path, acl_rules), "updated_at": wiki.updated_at})()

    rendered_html = _render_for_viewer(
        owner, wiki, file_path, content,
        ugc_links=True if getattr(page, "anonymous", False) else None,
    )

    # Side peek (wikihub-9k18): ?fragment=1 returns the rendered article body
    # only (no chrome) so a reader can open a same-wiki link in a slide-over
    # panel without navigating away. This flows through the SAME ACL checks
    # above (private pages already abort 404 before reaching here), so the
    # fragment endpoint never leaks private content the full page wouldn't.
    if request.args.get("fragment"):
        from flask import jsonify
        page_title = getattr(page, "title", None) or os.path.basename(file_path).replace(".md", "")
        canonical = f"/@{owner.username}/{wiki.slug}/{html_url_path}"
        resp = jsonify({
            "title": page_title,
            "html": rendered_html,
            "url": canonical,
            "path": html_url_path,
        })
        resp.headers["Cache-Control"] = "no-store"
        return resp

    page_grants = resolve_grants(file_path, acl_rules) if is_owner else []
    user_can_edit = is_owner or can_write(file_path, acl_rules, user_name, page.visibility if page else None)
    pending_proposals_count = 0
    if is_owner:
        pending_proposals_count = Proposal.query.filter_by(
            wiki_id=wiki.id,
            page_path=file_path,
            status="pending",
        ).count()
    spam_report_token = None
    if ("spam_review" in current_app.blueprints and getattr(page, "id", None)
            and current_app.testing and current_app.config.get("PRIVATE_SPAM_REVIEW") is True):
        from app.spam_review import report_token
        spam_report_token = report_token(page, content)
    return render_template(
        "reader.html",
        spam_report_token=spam_report_token,
        owner=owner,
        wiki=wiki,
        page=page,
        rendered_html=rendered_html,
        toc=extract_toc(rendered_html),
        backlinks=_get_backlinks(page, wiki),
        link_graph=_get_link_graph(page, wiki),
        recently_updated=_recently_updated_pages(wiki, public_only=use_public and not acl_filter_user),
        sidebar_items=_sidebar_for_wiki(owner.username, wiki.slug, wiki, access=(use_public, acl_filter_user), current_path=file_path),
        json_ld_author=owner.display_name or owner.username,
        sibling_wikis=siblings,
        page_grants=page_grants,
        contribution_mode=contribution_mode(owner, wiki, page) if user_can_edit else None,
        user_can_edit=user_can_edit,
        pending_proposals_count=pending_proposals_count,
    ), 200, {
        "Vary": "Accept",
        "Link": f'</@{owner.username}/{wiki.slug}/{md_url_path}>; rel="alternate"; type="text/markdown"',
    }


@wiki_bp.route("/@<username>/<slug>/-/contribute/<int:page_id>", methods=["POST"])
@rate_limit_writes()
def contribute(username, slug, page_id):
    owner, wiki, _ = _get_owner_and_wiki_or_404(username, slug)
    page = Page.query.filter_by(wiki_id=wiki.id, id=page_id).with_for_update().first()
    mode = contribution_mode(owner, wiki, page)
    if not mode:
        abort(404)
    rules = load_acl_rules(owner.username, wiki.slug)
    if not can_write(page.path, rules, None, page.visibility):
        abort(403)
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or data.get("mode") != mode:
        return jsonify(message="The form changed. Reload before posting."), 409
    try:
        section = contribution_section(data, mode, utcnow().date().isoformat())
    except ValueError as exc:
        return jsonify(message=str(exc)), 400

    original = read_file_from_repo(owner.username, wiki.slug, page.path)
    if not original or hashlib.sha256(original.encode()).hexdigest() != page.content_hash:
        return jsonify(message="The page changed. Reload before posting."), 409
    if "\n" + section + "\n" in "\n" + original + "\n":
        return jsonify(published=True)
    updated = original + "\n\n" + section
    update_page_metadata(page, updated)
    db.session.flush()
    refresh_wikilinks_for_page(page, updated)
    try:
        written = apply_repo_changes(owner.username, wiki.slug, [{
            "action": "write", "path": page.path, "expected_content": original,
            "content": updated,
        }], f"Append contribution to {page.path}", author_name="anonymous", author_email="anon@wikihub")
    except RefUpdateConflict:
        written = False
    if not written:
        db.session.rollback()
        return jsonify(message="The page changed. Please try again."), 409
    update_mirror_page(owner.username, wiki.slug, page.path, rules)
    db.session.commit()
    return jsonify(published=True)


@wiki_bp.route("/@<username>/<slug>/preview", methods=["POST"])
def preview_page(username, slug):
    owner, wiki, _ = _get_owner_and_wiki_or_404(username, slug)
    content = request.get_json(silent=True) or {}
    markdown = content.get("content", "")
    html = render_page(markdown, owner.username, wiki.slug, mark_private_bands=_is_owner(wiki))
    return {"html": html}


@wiki_bp.route("/@<username>/<slug>/-/private-sections", methods=["POST"])
def describe_private_sections(username, slug):
    """Where the private sections are in the owner's unsaved text. Stores nothing."""
    owner, wiki, _ = _get_owner_and_wiki_or_404(username, slug)
    if not _is_owner(wiki):
        return jsonify(error="forbidden"), 403
    content = (request.get_json(silent=True) or {}).get("content")
    if not isinstance(content, str):
        return jsonify(error="bad_request"), 400
    return jsonify(sections=describe_bands(content))


def _non_owner_visibility_content(page_path, content, acl_rules):
    """wikihub-tq01: contributors cannot choose a new page's visibility.

    Mirrors API `create_page`: a non-owner's `visibility:` frontmatter that
    differs from the ACL default is rewritten to that default, so an anonymous
    contributor on an unlisted-edit wiki cannot publish globally (or hide a
    page from everyone but the owner).
    """
    inherited = resolve_visibility(page_path, acl_rules)
    frontmatter, _ = parse_markdown_document(content)
    if frontmatter.get("visibility") and frontmatter.get("visibility") != inherited:
        return set_visibility_in_content(content, inherited)
    return content


@wiki_bp.route("/@<username>/<slug>/<path:page_path>/edit", methods=["GET", "POST"])
def edit_page(username, slug, page_path):
    raw_page_path = page_path
    page_path = page_path_from_url_path(page_path)
    owner, wiki, _ = _get_owner_and_wiki_or_404(username, slug)
    raw_file_path = raw_page_path if raw_page_path.endswith(".md") else raw_page_path + ".md"
    file_path = raw_file_path
    page = Page.query.filter_by(wiki_id=wiki.id, path=file_path).first()
    if page is None and "_" in raw_page_path:
        space_path = page_path if page_path.endswith(".md") else page_path + ".md"
        page = Page.query.filter_by(wiki_id=wiki.id, path=space_path).first()
        if page:
            file_path = space_path
    if _is_wikihub_plumbing_path(file_path):
        abort(400)
    acl_rules = load_acl_rules(owner.username, wiki.slug)
    is_owner = _is_owner(wiki)
    username_for_acl = current_user.username if current_user.is_authenticated else None

    if not is_owner and not can_write(file_path, acl_rules, username_for_acl, page.visibility if page else None):
        return _render_permission_error(owner, wiki)

    if request.args.get("mode") == "live":
        if not page or not file_path.endswith(".md") or normalize_repo_path(file_path) != file_path:
            abort(404)
        if request.method == "POST":
            from app.live_edit import sync
            return sync(owner, wiki, page)
        return render_template("live_edit.html", owner=owner, wiki=wiki, page=page)

    if request.method == "POST":
        if page:
            from app.models import LiveDraft
            page = Page.query.filter_by(id=page.id, wiki_id=wiki.id, path=file_path).populate_existing().with_for_update().first_or_404()
            if db.session.get(LiveDraft, page.id):
                return "Open Edit live and save the shared draft to Git first.", 409
        content = request.form.get("content", "")
        new_path = request.form.get("path", "").strip()
        if new_path and not new_path.endswith(".md"):
            new_path += ".md"
        target_path = new_path if (is_owner and new_path) else file_path
        if _is_wikihub_plumbing_path(target_path):
            abort(400)
        renamed = target_path != file_path

        visibility = request.form.get("visibility", page.visibility if page else resolve_visibility(target_path, acl_rules))
        if is_owner:
            content = set_visibility_in_content(content, visibility)
        elif page:
            content = set_visibility_in_content(content, page.visibility)
        else:
            content = _non_owner_visibility_content(target_path, content, acl_rules)

        if not is_owner and page:
            # Non-owners edited the band-stripped text; merge it back so the
            # owner's private bands survive. Unmergeable -> 409 + suggestion.
            current_full = read_file_from_repo(owner.username, wiki.slug, file_path, public=False)
            try:
                # Same normalization the submission received above, applied to
                # the merge base and owner content so only real edits differ.
                content = merge_into_bands(current_full, content, normalize=lambda text: set_visibility_in_content(text, page.visibility))
            except PrivateBandConflict:
                proposal = create_conflict_proposal(
                    wiki=wiki,
                    page=page,
                    file_path=file_path,
                    base_content=content_for_viewer(current_full, viewer_is_owner=False),
                    proposed_content=content,
                    author_id=current_user.id if current_user.is_authenticated else None,
                    author_name=current_user.username if current_user.is_authenticated else "anonymous",
                )
                from app.postgres_git import commit_conflict_proposal
                commit_conflict_proposal()
                proposal_url = url_for("wiki.proposal_detail", username=owner.username, slug=wiki.slug, proposal_id=proposal.id)
                if request.accept_mimetypes.best == "application/json" or request.is_json:
                    return jsonify(error="conflict", reason="private_bands", message=CONFLICT_MESSAGE, proposal_id=proposal.id, proposal_url=proposal_url), 409
                return render_template_string(
                    '{% extends "base.html" %}{% block title %}Saved as a suggestion — wikihub{% endblock %}'
                    '{% block body %}<div style="max-width:520px;margin:64px auto;padding:0 16px;">'
                    '<h1 style="font-size:1.25rem;margin-bottom:12px;">Saved as a suggestion</h1>'
                    '<p style="color:var(--text-secondary);margin-bottom:16px;">{{ message }}</p>'
                    '<a href="{{ proposal_url }}">View your suggestion</a></div>{% endblock %}',
                    message=CONFLICT_MESSAGE,
                    proposal_url=proposal_url,
                ), 409

        frontmatter, _ = parse_markdown_document(content)
        page_visibility = _stored_page_visibility(frontmatter.get("visibility"), resolve_visibility(target_path, acl_rules))

        if renamed and page:
            remove_page_from_repo(owner.username, wiki.slug, file_path)
            page.path = target_path
        elif not page:
            page = Page(wiki_id=wiki.id, path=target_path)
            db.session.add(page)

        page.visibility = page_visibility
        page.author = current_user.username if current_user.is_authenticated else None
        update_page_metadata(page, content, frontmatter)
        db.session.flush()
        refresh_wikilinks_for_page(page, content)
        author_name = current_user.username if current_user.is_authenticated else "anonymous"
        author_email = f"{author_name}@wikihub" if current_user.is_authenticated else "anon@wikihub"
        msg = f"Rename {file_path} → {target_path}" if renamed else f"Update {target_path}"
        sync_page_to_repo(owner.username, wiki.slug, target_path, content, message=msg, author_name=author_name, author_email=author_email)
        if renamed:
            regenerate_public_mirror(owner.username, wiki.slug, acl_rules)
        else:
            update_mirror_page(owner.username, wiki.slug, target_path, acl_rules)
        db.session.commit()
        return redirect(_page_url(owner.username, wiki.slug, target_path))

    content = read_file_for_viewer(owner.username, wiki.slug, file_path, public=False, viewer_is_owner=is_owner) or ""
    visibility = page.visibility if page else resolve_visibility(file_path, acl_rules)

    page_grants = resolve_grants(file_path, acl_rules) if is_owner else []
    return render_template(
        "editor.html",
        owner=owner,
        wiki=wiki,
        page_path=file_path,
        content=content,
        visibility=visibility,
        is_owner=is_owner,
        page_grants=page_grants,
        existing_page=bool(page),
        initial_content_hash=(page.content_hash if page else None),
    )


_DRAFT_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9 _.()\-]*$")


def _assistant_draft_path(raw):
    """Validate a simple Markdown page path for an assistant draft
    (wikihub-3add). Returns the canonical repo path or None. No dot
    segments or dot-prefixed names (covers .wikihub/.git), no backslashes,
    no absolute paths, nothing normalization would change."""
    if not isinstance(raw, str):
        return None
    path = raw.strip()
    if not path or len(path) > 200 or "\\" in path or path.startswith("/"):
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in path):
        return None
    if not path.lower().endswith(".md"):
        path += ".md"
    segments = path.split("/")
    if any(not seg or not _DRAFT_SEGMENT_RE.match(seg) or seg.strip() != seg for seg in segments):
        return None
    if segments[-1].lower() == ".md" or normalize_repo_path(path) != path or _is_wikihub_plumbing_path(path):
        return None
    return path


_DRAFT_RESERVED_SEGMENTS = {"edit", "history"}


def _draft_path_problem(owner, wiki, path):
    """Round-trip check for a new page path (wikihub-3add): the page's own
    URL must route back to the reader for exactly this path, and must not
    collide with an existing page that the same URL would resolve to.
    Returns an error message or None."""
    from urllib.parse import unquote
    from werkzeug.exceptions import HTTPException

    segments = path.split("/")
    stems = [seg[:-3] if i == len(segments) - 1 else seg for i, seg in enumerate(segments)]
    if stems[0].lower() in _SIDEBAR_NON_CONTENT_ROOTS or any(stem.lower() in _DRAFT_RESERVED_SEGMENTS for stem in stems):
        return "That name is reserved for wiki pages like history or edit. Choose another."
    if any(seg.lower().endswith(".md") for seg in segments[:-1]):
        return "Folder names can't end in .md."
    if " " in path and "_" in path:
        return "Use either spaces or underscores in a page path, not both."
    if path in {"index.md", "README.md"} and wiki.slug == owner.username:
        return "This address opens the personal profile. Choose a page name."
    if path == "README.md" and read_file_from_repo(owner.username, wiki.slug, "index.md", public=False) is not None:
        return "This address opens the existing wiki index. Choose a page name."
    url = _page_url(owner.username, wiki.slug, path)
    try:
        endpoint, args = current_app.url_map.bind("localhost").match(unquote(url), method="GET")
    except HTTPException:
        return "That page path can't be opened as a URL."
    if endpoint != "wiki.wiki_page" or args.get("username") != owner.username or args.get("slug") != wiki.slug:
        return "That page path can't be opened as a URL."
    raw = args["page_path"]
    resolved = (raw if raw.endswith(".md") else raw + ".md")
    if resolved != path:
        # The reader tries the raw URL path first, then underscores as spaces.
        spaced = page_path_from_url_path(raw)
        spaced = spaced if spaced.endswith(".md") else spaced + ".md"
        if spaced != path:
            return "That page path can't be opened as a URL."
        if Page.query.filter_by(wiki_id=wiki.id, path=resolved).first() is not None:
            return "Another page already uses that address."
    elif "_" in path:
        twin = path.replace("_", " ")
        if Page.query.filter_by(wiki_id=wiki.id, path=twin).first() is not None:
            return "Another page already uses that address."
    return None


def _draft_plan(owner, wiki, is_owner, acl_rules):
    """Everything the visitor must see before approving an assistant draft,
    computed exactly as the commit will compute it. Returns (plan, error)
    where error is (status, code, message)."""
    import hashlib

    raw_path = request.values.get("path")
    page_path = _assistant_draft_path(raw_path)
    if page_path is None:
        return None, (400, "invalid_path", "Use a simple page path like notes/topic.md (letters, numbers, spaces, - _ . ( ); no leading dots).")
    problem = _draft_path_problem(owner, wiki, page_path)
    if problem:
        return None, (400, "invalid_path", problem)
    username = current_user.username
    if not is_owner and not can_write(page_path, acl_rules, username):
        return None, (403, "forbidden", "You can't create a page at that path.")
    content = request.values.get("content", "")
    if not isinstance(content, str) or not content.strip():
        return None, (400, "invalid_content", "The draft is empty.")
    if len(content.encode("utf-8")) > current_app.config.get("MAX_PAGE_SIZE", 2 * 1024 * 1024):
        return None, (413, "too_large", "The draft is too large.")
    if is_owner:
        content = set_visibility_in_content(content, "private")
    else:
        content = _non_owner_visibility_content(page_path, content, acl_rules)
    frontmatter, _ = parse_markdown_document(content)
    visibility = "private" if is_owner else _stored_page_visibility(
        frontmatter.get("visibility"), resolve_visibility(page_path, acl_rules))
    return {
        "path": page_path,
        "page_path": f"@{owner.username}/{wiki.slug}/{page_path}",
        "url": _page_url(owner.username, wiki.slug, page_path),
        "visibility": visibility,
        "audience_label": _DRAFT_AUDIENCE.get(visibility, visibility),
        "content": content,
        "content_hash": hashlib.sha256(content.encode("utf-8")).hexdigest(),
        "frontmatter": frontmatter,
    }, None


_DRAFT_AUDIENCE = {
    "private": "Private: only the wiki owner and people given access",
    "public": "Public: anyone can read it",
    "public-edit": "Public: anyone can read and edit it",
    "unlisted": "Unlisted: anyone with the link can read it",
    "unlisted-edit": "Unlisted: anyone with the link can read and edit it",
}


def _create_assistant_draft(owner, wiki, is_owner, acl_rules):
    """POST /@owner/wiki/new with assistant_draft=1 (wikihub-3add).

    preview=1 returns the plan without writing: canonical page path, URL,
    audience (visibility + label), and the FINAL Markdown that would be
    written (after visibility rules), with its content_hash.

    The commit needs approved=1 plus previewed_visibility and
    previewed_content_hash from that preview; both, and the ACL, are
    recomputed here and any difference is 409 preview_changed (nothing is
    written). Never overwrites: an existing page or file is 409 exists,
    except this visitor's own identical earlier submission, which is
    answered as success -- including one whose Git write completed but
    whose database commit did not (the page row is recovered).
    The page budget is checked first and charged only after a page was
    actually created."""
    from app.auth_utils import security_event
    from app import rate_limit
    from app.git_sync import last_commit_for_path
    from sqlalchemy.exc import IntegrityError

    wants_json = "application/json" in request.headers.get("Accept", "") or request.form.get("preview") == "1"

    def fail(status, code, message, **extra):
        if wants_json:
            resp = jsonify({"error": code, "message": message, **extra})
            resp.status_code = status
            resp.headers["Cache-Control"] = "no-store"
            return resp
        abort(status)

    def public_plan(plan):
        return {k: v for k, v in plan.items() if k != "frontmatter"}

    def done(page, created, recovered=False):
        url = _page_url(owner.username, wiki.slug, page.path)
        if wants_json:
            resp = jsonify({"path": page.path, "page_id": page.id, "url": url, "visibility": page.visibility,
                            "page_path": f"@{owner.username}/{wiki.slug}/{page.path}",
                            "created": created, "recovered": recovered})
            resp.status_code = 201 if created else 200
            resp.headers["Cache-Control"] = "no-store"
            return resp
        return redirect(url, code=303)

    if not current_user.is_authenticated:
        return fail(401, "authentication_required", "Sign in to save a draft.")
    # The tab must still belong to the identity that previewed the draft.
    viewer_id = request.form.get("viewer_id", "")
    if not re.fullmatch(r"[1-9][0-9]{0,9}", viewer_id):
        return fail(400, "invalid_viewer_id", "viewer_id (the signed-in user's id) is required.")
    if viewer_id != str(current_user.id):
        return fail(409, "viewer_mismatch", "You're signed in as a different account now. Reload and review the draft again.")

    plan, error = _draft_plan(owner, wiki, is_owner, acl_rules)
    if error:
        return fail(*error)
    if request.form.get("preview") == "1":
        resp = jsonify({"preview": public_plan(plan)})
        resp.headers["Cache-Control"] = "no-store"
        return resp

    if request.form.get("approved") != "1":
        return fail(400, "approval_required", "Review the draft and approve it before saving.")
    previewed_visibility = normalize_page_visibility(request.form.get("previewed_visibility") or "")
    if (previewed_visibility != plan["visibility"]
            or request.form.get("previewed_content_hash") != plan["content_hash"]
            or request.form.get("previewed_path") != plan["page_path"]):
        return fail(409, "preview_changed",
                    "The page that would be created differs from the one you reviewed. Review it again.",
                    visibility=plan["visibility"], preview=public_plan(plan))

    page_path, content, content_hash = plan["path"], plan["content"], plan["content_hash"]
    username = current_user.username
    commit_subject = f"Create {page_path} (assistant draft)"

    def existing_outcome():
        page = Page.query.filter_by(wiki_id=wiki.id, path=page_path).first()
        if page is not None:
            if page.author == username and page.content_hash == content_hash:
                return done(page, created=False)  # exact repeat of this submission
            return fail(409, "exists", "A page already exists at that path.")
        current = read_file_from_repo(owner.username, wiki.slug, page_path, public=False)
        if current is None:
            return None
        last = last_commit_for_path(owner.username, wiki.slug, page_path)
        if (current == content and last is not None
                and last == (username, f"{username}@wikihub", commit_subject)):
            return recover()
        return fail(409, "exists", "A file already exists at that path.")

    def recover():
        # Our own earlier submission reached Git but not the database:
        # index it now instead of refusing the visitor's retry.
        page = Page(wiki_id=wiki.id, path=page_path, visibility=plan["visibility"], author=username)
        db.session.add(page)
        update_page_metadata(page, content, plan["frontmatter"])
        try:
            db.session.flush()
        except IntegrityError:
            db.session.rollback()
            page = Page.query.filter_by(wiki_id=wiki.id, path=page_path).first()
            if page is not None and page.author == username and page.content_hash == content_hash:
                return done(page, created=False, recovered=True)
            return fail(409, "exists", "A page already exists at that path.")
        refresh_wikilinks_for_page(page, content)
        update_mirror_page(owner.username, wiki.slug, page_path, acl_rules)
        db.session.commit()
        security_event("assistant_draft.recover", "success", user_id=current_user.id,
                       wiki=f"{owner.username}/{wiki.slug}", path=page_path)
        return done(page, created=False, recovered=True)

    outcome = existing_outcome()
    if outcome is not None:
        return outcome

    budget = [(f"assistant_draft:u:{current_user.id}:h", rate_limit.limit_value("ASSISTANT_DRAFT_MAX_PER_USER_PER_HOUR"), 3600)]
    allowed, retry_after, desc = rate_limit.peek_all(budget)
    if not allowed:
        security_event("rate_limit", "denied", scope="assistant_draft", limit=desc)
        return fail(429, "rate_limited", f"Too many drafts right now. Try again in {retry_after}s.", retry_after=retry_after)

    page = Page(wiki_id=wiki.id, path=page_path)
    db.session.add(page)
    page.visibility = plan["visibility"]
    page.author = username
    update_page_metadata(page, content, plan["frontmatter"])
    try:
        db.session.flush()
    except IntegrityError:
        # A concurrent submission created the page first.
        db.session.rollback()
        outcome = existing_outcome()
        return outcome if outcome is not None else fail(409, "exists", "A page already exists at that path.")
    refresh_wikilinks_for_page(page, content)
    try:
        written = sync_page_to_repo(owner.username, wiki.slug, page_path, content,
                                    message=commit_subject, create_only=True,
                                    author_name=username, author_email=f"{username}@wikihub")
    except RepoPathExists:
        # Someone (possibly our own earlier attempt) wrote the path first.
        db.session.rollback()
        outcome = existing_outcome()
        return outcome if outcome is not None else fail(409, "exists", "A file already exists at that path.")
    if not written:
        db.session.rollback()
        return fail(503, "repository_unavailable", "The page could not be saved.")
    update_mirror_page(owner.username, wiki.slug, page_path, acl_rules)
    db.session.commit()
    rate_limit.charge_all(budget)
    security_event("assistant_draft.create", "success", user_id=current_user.id,
                   wiki=f"{owner.username}/{wiki.slug}", path=page_path, visibility=plan["visibility"])
    return done(page, created=True)


@wiki_bp.route("/@<username>/<slug>/new", methods=["GET", "POST"])
def new_page(username, slug):
    owner, wiki, _ = _get_owner_and_wiki_or_404(username, slug)
    is_owner = _is_owner(wiki)
    acl_rules = load_acl_rules(owner.username, wiki.slug)
    username_for_acl = current_user.username if current_user.is_authenticated else None

    if request.method == "GET" and "assistant_target" in request.args:
        # Destination check for the draft review UI; the full preview (final
        # Markdown + hash) is POST assistant_draft=1&preview=1.
        if not current_user.is_authenticated:
            abort(401)
        path = _assistant_draft_path(request.args["assistant_target"])
        problem = "Choose a simple Markdown page path." if not path else _draft_path_problem(owner, wiki, path)
        if problem:
            return jsonify(message=problem), 400
        if not is_owner and not can_write(path, acl_rules, current_user.username):
            return jsonify(message="You do not have permission to create a page here."), 403
        audience = "private" if is_owner else _stored_page_visibility(resolve_visibility(path, acl_rules))
        response = jsonify(path=path, visibility=audience, page_path=f"@{owner.username}/{wiki.slug}/{path}",
                           url=_page_url(owner.username, wiki.slug, path),
                           audience_label=_DRAFT_AUDIENCE.get(audience, audience))
        response.headers["Cache-Control"] = "no-store"
        return response

    if request.method == "POST" and request.form.get("assistant_draft") == "1":
        return _create_assistant_draft(owner, wiki, is_owner, acl_rules)

    if request.method == "POST":
        page_path = request.form.get("path", "").strip()
        if not page_path.endswith(".md"):
            page_path += ".md"
        if _is_wikihub_plumbing_path(page_path):
            abort(400)
        if not is_owner and not can_write(page_path, acl_rules, username_for_acl):
            return _render_permission_error(owner, wiki)
        content = request.form.get("content", "")

        visibility = request.form.get("visibility", resolve_visibility(page_path, acl_rules))
        if is_owner:
            content = set_visibility_in_content(content, visibility)
        else:
            content = _non_owner_visibility_content(page_path, content, acl_rules)

        frontmatter, _ = parse_markdown_document(content)
        page_visibility = _stored_page_visibility(frontmatter.get("visibility"), resolve_visibility(page_path, acl_rules))

        page = Page(wiki_id=wiki.id, path=page_path)
        db.session.add(page)
        page.visibility = page_visibility
        page.author = current_user.username if current_user.is_authenticated else None
        update_page_metadata(page, content, frontmatter)
        db.session.flush()
        refresh_wikilinks_for_page(page, content)
        author_name = current_user.username if current_user.is_authenticated else "anonymous"
        author_email = f"{author_name}@wikihub" if current_user.is_authenticated else "anon@wikihub"
        sync_page_to_repo(owner.username, wiki.slug, page_path, content, message=f"Create {page_path}", author_name=author_name, author_email=author_email)
        update_mirror_page(owner.username, wiki.slug, page_path, acl_rules)
        db.session.commit()
        return redirect(_page_url(owner.username, wiki.slug, page_path))

    requested_path = request.args.get("path", "").strip()
    if requested_path:
        # If path ends with / it's a folder prefix — generate a new page name inside it
        if requested_path.endswith("/"):
            prefix = requested_path
            base = f"{prefix}new-page"
            page_path = f"{base}.md"
            n = 2
            while Page.query.filter_by(wiki_id=wiki.id, path=page_path).first():
                page_path = f"{base}-{n}.md"
                n += 1
        else:
            page_path = requested_path if requested_path.endswith(".md") else requested_path + ".md"
    else:
        base = "new-page"
        page_path = f"{base}.md"
        n = 2
        while Page.query.filter_by(wiki_id=wiki.id, path=page_path).first():
            page_path = f"{base}-{n}.md"
            n += 1
    if _is_wikihub_plumbing_path(page_path):
        abort(400)
    if not is_owner and not can_write(page_path, acl_rules, username_for_acl):
        return _render_permission_error(owner, wiki)
    default_vis = resolve_visibility(page_path, acl_rules)
    return render_template(
        "editor.html",
        owner=owner,
        wiki=wiki,
        page_path=page_path,
        content="",
        visibility=default_vis,
        is_owner=_is_owner(wiki),
        existing_page=False,
        initial_content_hash=None,
    )


@wiki_bp.route("/@<username>/<slug>/new-folder", methods=["GET", "POST"])
def new_folder(username, slug):
    owner, wiki, _ = _get_owner_and_wiki_or_404(username, slug)
    if not _is_owner(wiki):
        return _render_permission_error(owner, wiki)

    acl_rules = load_acl_rules(owner.username, wiki.slug)
    parent_path = page_path_from_url_path(request.values.get("parent", "").strip().strip("/"))

    if request.method == "POST":
        folder_name = request.form.get("folder_name", "").strip().strip("/")
        if folder_name and parent_path:
            folder_path = _normalize_folder_path(f"{parent_path}/{folder_name}")
        else:
            folder_path = _normalize_folder_path(folder_name)
        if not folder_path:
            return render_template(
                "new_folder.html",
                owner=owner,
                wiki=wiki,
                parent_path=parent_path,
                default_visibility=resolve_visibility(f"{(parent_path + '/' if parent_path else '')}new-folder/index.md", acl_rules),
                error="Enter a valid folder path.",
            ), 400

        file_path = f"{folder_path}/index.md"
        if _is_wikihub_plumbing_path(file_path):
            abort(400)
        existing_content = read_file_from_repo(owner.username, wiki.slug, file_path, public=False)
        if existing_content is not None:
            edit_path = url_path_from_page_path(f"{folder_path}/index", strip_md=True)
            return redirect(f"/@{owner.username}/{wiki.slug}/{edit_path}/edit")

        visibility = request.form.get("visibility") or resolve_visibility(file_path, acl_rules)
        folder_title = folder_path.split("/")[-1].replace("-", " ").replace("_", " ").title()
        content = (
            f"---\n"
            f"title: {folder_title}\n"
            f"visibility: {visibility}\n"
            f"---\n\n"
            f"# {folder_title}\n\n"
        )

        page = Page.query.filter_by(wiki_id=wiki.id, path=file_path).first()
        if not page:
            page = Page(wiki_id=wiki.id, path=file_path)
            db.session.add(page)

        frontmatter, _ = parse_markdown_document(content)
        page.visibility = _stored_page_visibility(frontmatter.get("visibility"), resolve_visibility(file_path, acl_rules))
        page.author = current_user.username
        update_page_metadata(page, content, frontmatter)
        db.session.flush()
        refresh_wikilinks_for_page(page, content)
        sync_page_to_repo(
            owner.username,
            wiki.slug,
            file_path,
            content,
            message=f"Create folder {folder_path}",
            author_name=current_user.username,
            author_email=f"{current_user.username}@wikihub",
        )
        update_mirror_page(owner.username, wiki.slug, file_path, acl_rules)
        db.session.commit()
        edit_path = url_path_from_page_path(f"{folder_path}/index", strip_md=True)
        return redirect(f"/@{owner.username}/{wiki.slug}/{edit_path}/edit")

    default_target = f"{(parent_path + '/' if parent_path else '')}new-folder/index.md"
    return render_template(
        "new_folder.html",
        owner=owner,
        wiki=wiki,
        parent_path=parent_path,
        default_visibility=resolve_visibility(default_target, acl_rules),
        error=None,
    )


@wiki_bp.route("/@<username>/<slug>/reindex", methods=["POST"])
def reindex_wiki(username, slug):
    owner = User.query.filter_by(username=username).first_or_404()
    wiki = Wiki.query.filter_by(owner_id=owner.id, slug=slug).first_or_404()
    if not current_user.is_authenticated or current_user.id != owner.id:
        abort(403)
    if not os.path.isdir(_repo_path(username, slug)):
        return jsonify(ok=False, message="no git repo found for this wiki"), 422
    index_repo_pages(username, slug, wiki, reset=True)
    regenerate_public_mirror(username, slug, load_acl_rules(username, slug))
    db.session.commit()
    return jsonify(ok=True, reindexed=1)


@wiki_bp.route("/@<username>/reindex", methods=["POST"])
def reindex_all_wikis(username):
    owner = User.query.filter_by(username=username).first_or_404()
    if not current_user.is_authenticated or current_user.id != owner.id:
        abort(403)
    wikis = Wiki.query.filter_by(owner_id=owner.id).all()
    count = 0
    for wiki in wikis:
        if not os.path.isdir(_repo_path(username, wiki.slug)):
            continue
        index_repo_pages(username, wiki.slug, wiki, reset=True)
        regenerate_public_mirror(username, wiki.slug, load_acl_rules(username, wiki.slug))
        count += 1
    db.session.commit()
    return jsonify(ok=True, reindexed=count)
