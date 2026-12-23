"""
git Smart HTTP backend for wikihub.

provides HTTPS clone/pull/push for per-wiki bare repos.
each wiki has two repos:
  - repos/<user>/<slug>.git        (authoritative, owner only)
  - repos/<user>/<slug>-public.git (derived public mirror, non-owners)

ported from listhub's git_backend.py with multi-wiki path generalization.

auth dispatch:
  owner?  -> authoritative repo
  else?   -> public mirror (read-only)
"""

import hashlib
import os
import shutil
import stat
import subprocess
import sys

import bcrypt
from app.postgres_git import repo_directory
from flask import Blueprint, request, Response, abort, current_app, g

from app import db
from app.models import User, ApiKey, UsernameRedirect, utcnow

git_bp = Blueprint("git", __name__)

HOOK_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "hooks")


def _repo_path(username, slug, public=False):
    """return filesystem path for a wiki's bare repo."""
    safe_user = "".join(c for c in username if c.isalnum() or c in "-_")
    safe_slug = "".join(c for c in slug if c.isalnum() or c in "-_")
    suffix = "-public" if public else ""
    repo = os.path.join(repo_directory(safe_user, safe_slug+suffix), safe_user, f"{safe_slug}{suffix}.git")
    # PostgreSQL stores Git objects and refs, never local hook files or credentials.
    # Rebuild the existing app's validation hooks on restored authoritative repos.
    if (not public and getattr(g, "wiki_checkout", None) is not None and
            os.path.isdir(repo) and not os.path.isfile(os.path.join(repo, "hooks", "pre-receive"))):
        _install_hook(repo, safe_user, safe_slug)
    return repo


def _hash_api_key(key):
    return hashlib.sha256(key.encode()).hexdigest()


def _check_basic_auth():
    """validate HTTP Basic Auth. accepts password or API key."""
    auth = request.authorization
    if not auth or not auth.username or not auth.password:
        return None

    from app.auth_utils import security_event

    user = User.query.filter_by(username=auth.username).first()
    if not user:
        security_event("auth.git_basic", "failure", user_id=None, reason="unknown_user")
        return None
    if user.suspended_at is not None:
        security_event("auth.git_basic", "denied", user_id=user.id, reason="suspended")
        return None

    # try bcrypt password
    if user.password_hash:
        try:
            if bcrypt.checkpw(auth.password.encode(), user.password_hash.encode()):
                return user
        except Exception:
            pass

    # try API key
    key_hash = _hash_api_key(auth.password)
    api_key = ApiKey.query.filter_by(key_hash=key_hash, user_id=user.id).first()
    if api_key:
        return user

    security_event("auth.git_basic", "failure", user_id=user.id, reason="bad_credentials")
    return None


def _resolve_username(username):
    user = User.query.filter_by(username=username).first()
    if user:
        return user
    redirect = UsernameRedirect.query.filter_by(old_username=username).first()
    if redirect and redirect.expires_at > utcnow():
        return User.query.get(redirect.user_id)
    return None


def _require_auth_401():
    return Response(
        "Authentication required\n",
        status=401,
        headers={"WWW-Authenticate": 'Basic realm="wikihub Git"'},
    )


def _push_not_owner_403(owner, slug, viewer=None):
    """403 with a human-readable body when a non-owner tries to push.

    Plain text so `git push` can surface it via remote: lines. Points the
    user at the web editor and the fork path — collaborator git push access
    is tracked as wikihub-g7jz (design) and wikihub-7zif (this UX)."""
    base = request.url_root.rstrip("/")
    who = f" You're signed in as @{viewer.username}." if viewer else ""
    body = (
        f"Push rejected — only @{owner} can push to @{owner}/{slug}.git.{who}\n"
        f"\n"
        f"You can:\n"
        f"  - edit via the web editor: {base}/@{owner}/{slug}\n"
        f"  - fork the wiki and push to your own copy: {base}/@{owner}/{slug}/fork\n"
        f"\n"
        f"Collaborator git push access is being designed "
        f"(see wikihub-g7jz). For now, git push is owner-only.\n"
    )
    return Response(body, status=403, content_type="text/plain; charset=utf-8")


def _git_command_path(cmd):
    """find full path to a git sub-command binary."""
    result = subprocess.run(["git", "--exec-path"], capture_output=True, text=True)
    exec_path = result.stdout.strip()
    candidate = os.path.join(exec_path, cmd)
    if os.path.isfile(candidate):
        return candidate
    return cmd


def _run_git_service(cmd, repo, content_type):
    """run a git service command in stateless-rpc mode."""
    input_data = request.get_data()
    proc = subprocess.Popen(
        [cmd, "--stateless-rpc", repo],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    stdout, stderr = proc.communicate(input=input_data)

    if proc.returncode != 0 and not stdout:
        return Response(f"Git error: {stderr.decode()}\n", status=500)

    return Response(
        stdout,
        status=200,
        content_type=content_type,
        headers={"Cache-Control": "no-cache"},
    )


def init_wiki_repo(username, slug):
    """create authoritative + public mirror bare repos for a wiki.
    installs post-receive hook on the authoritative repo."""
    auth_repo = _repo_path(username, slug)
    pub_repo = _repo_path(username, slug, public=True)

    for repo in (auth_repo, pub_repo):
        if not os.path.isdir(repo):
            os.makedirs(repo, exist_ok=True)
            subprocess.run(["git", "init", "--bare", repo], check=True, capture_output=True)
            subprocess.run(
                ["git", "symbolic-ref", "HEAD", "refs/heads/main"],
                cwd=repo, check=True, capture_output=True,
            )
            subprocess.run(
                ["git", "config", "http.receivepack", "true"],
                cwd=repo, check=True, capture_output=True,
            )

    _install_hook(auth_repo, username, slug)
    return auth_repo


def _install_hook(repo_path, username, slug):
    """install post-receive hook into the authoritative bare repo."""
    hooks_dir = os.path.join(repo_path, "hooks")
    os.makedirs(hooks_dir, exist_ok=True)

    for hook_name in ("pre-receive", "post-receive"):
        hook_src = os.path.join(HOOK_DIR, hook_name)
        hook_dst = os.path.join(hooks_dir, hook_name)
        if os.path.isfile(hook_src):
            shutil.copy2(hook_src, hook_dst)
            # The hook imports app.acl → app.__init__ → flask. `/usr/bin/env
            # python3` picks up the system Python with no Flask, so the push
            # fails with ModuleNotFoundError (wikihub-35gh). Rewrite the
            # shebang to this interpreter's absolute path so the hook runs
            # inside the app's venv.
            try:
                with open(hook_dst, "r") as _hf:
                    _content = _hf.read()
                if _content.startswith("#!/usr/bin/env python3"):
                    _rest = _content.split("\n", 1)[1] if "\n" in _content else ""
                    with open(hook_dst, "w") as _hf:
                        _hf.write(f"#!{sys.executable}\n{_rest}")
            except OSError:
                pass
            st = os.stat(hook_dst)
            os.chmod(hook_dst, st.st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)

    config_path = os.path.join(hooks_dir, "wikihub.conf")
    base_url = current_app.config.get("BASE_URL", os.environ.get("BASE_URL", "http://localhost:5000"))
    hook_token = (
        current_app.config.get("HOOK_TOKEN")
        or current_app.config.get("ADMIN_TOKEN")
        or ""
    )
    # Owner-only: the file carries the hook callback token.
    fd = os.open(config_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(f"WIKIHUB_USERNAME={username}\n")
        f.write(f"WIKIHUB_SLUG={slug}\n")
        f.write(f"WIKIHUB_BASE_URL={base_url}\n")
        # Key name kept for compatibility with the shipped post-receive hook.
        f.write(f"WIKIHUB_ADMIN_TOKEN={hook_token}\n")
        f.write(f"WIKIHUB_APP_ROOT={os.path.dirname(os.path.dirname(os.path.abspath(__file__)))}\n")


# --- Smart HTTP routes ---
# pattern: /@<user>/<slug>.git/...


@git_bp.route("/@<username>/<slug>.git/info/refs")
def info_refs(username, slug):
    """smart HTTP discovery. dispatches to authoritative or public mirror based on auth."""
    service = request.args.get("service", "")
    if service not in ("git-upload-pack", "git-receive-pack"):
        abort(400)

    resolved_owner = _resolve_username(username)
    if not resolved_owner:
        abort(404)
    username = resolved_owner.username

    user = _check_basic_auth()
    is_owner = user and user.username == username

    # receive-pack (push) requires owner auth
    if service == "git-receive-pack":
        if not user:
            return _require_auth_401()
        if not is_owner:
            return _push_not_owner_403(username, slug, viewer=user)

    # dispatch: owner -> authoritative, others -> public mirror
    if is_owner:
        repo = _repo_path(username, slug)
    else:
        repo = _repo_path(username, slug, public=True)

    if not os.path.isdir(repo):
        if is_owner:
            init_wiki_repo(username, slug)
            repo = _repo_path(username, slug)
        else:
            abort(404)

    cmd = _git_command_path(service)
    proc = subprocess.Popen(
        [cmd, "--stateless-rpc", "--advertise-refs", repo],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    stdout, stderr = proc.communicate()

    if proc.returncode != 0:
        return Response(f"Git error: {stderr.decode()}\n", status=500)

    service_line = f"# service={service}\n"
    pkt_len = len(service_line) + 4
    pkt = f"{pkt_len:04x}{service_line}"
    body = pkt.encode() + b"0000" + stdout

    return Response(
        body,
        status=200,
        content_type=f"application/x-{service}-advertisement",
        headers={"Cache-Control": "no-cache"},
    )


@git_bp.route("/@<username>/<slug>.git/git-upload-pack", methods=["POST"])
def upload_pack(username, slug):
    """handle git clone / fetch / pull."""
    resolved_owner = _resolve_username(username)
    if not resolved_owner:
        abort(404)
    username = resolved_owner.username
    user = _check_basic_auth()
    is_owner = user and user.username == username

    repo = _repo_path(username, slug) if is_owner else _repo_path(username, slug, public=True)
    if not os.path.isdir(repo):
        abort(404)

    cmd = _git_command_path("git-upload-pack")
    return _run_git_service(cmd, repo, "application/x-git-upload-pack-result")


@git_bp.route("/@<username>/<slug>.git/git-receive-pack", methods=["POST"])
def receive_pack(username, slug):
    """handle git push. owner only."""
    resolved_owner = _resolve_username(username)
    if not resolved_owner:
        abort(404)
    username = resolved_owner.username
    user = _check_basic_auth()
    if not user:
        return _require_auth_401()
    if user.username != username:
        return _push_not_owner_403(username, slug, viewer=user)

    repo = _repo_path(username, slug)
    if not os.path.isdir(repo):
        init_wiki_repo(username, slug)

    cmd = _git_command_path("git-receive-pack")
    return _run_git_service(cmd, repo, "application/x-git-receive-pack-result")
