"""Request-scoped Git checkouts backed by the same PostgreSQL transaction as WikiHub's ORM."""
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import re
import subprocess
import tempfile
import zlib

from flask import current_app, g, has_app_context, has_request_context, request
from flask_sqlalchemy.session import Session
from sqlalchemy import text


def session_scope():
    if has_request_context():
        return ("request", id(request._get_current_object()))
    if getattr(g, "wiki_command", None) is not None:
        return ("command", id(g.wiki_command))
    return ("app", id(g._get_current_object()))


class WikiSession(Session):
    def get_bind(self, mapper=None, clause=None, bind=None, **kwargs):
        if has_app_context() and getattr(g, "wiki_connection", None) is not None:
            return g.wiki_connection
        return super().get_bind(mapper=mapper, clause=clause, bind=bind, **kwargs)


def repo_directory(owner=None, name=None):
    if has_app_context() and getattr(g, "wiki_checkout", None) is not None:
        restore(g.wiki_connection, g.wiki_checkout.name, owner, name)
        return g.wiki_checkout.name
    return current_app.config["REPOS_DIR"]


def git(repo, *args, data=None):
    return subprocess.run(["git", "--no-optional-locks", "-C", str(repo), *args], input=data,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, timeout=20).stdout


def check_name(value):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise ValueError("unsupported repository name")
    return value


def tree_path(root, owner, name):
    return Path(root) / check_name(owner) / (check_name(name) + ".git")


def restore(conn, root, owner, name):
    # An ordinary page touches one bare repository. Account renames and deletions
    # request an owner's full directory before enumerating it.
    if owner is not None and name is not None and (owner,name) in g.wiki_loaded:
        return
    clauses, params = [], {}
    if owner is not None:
        clauses.append("owner_name=:owner")
        params["owner"] = owner
    if name is not None:
        clauses.append("repository=:name")
        params["name"] = name
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    repos = conn.execute(text("SELECT owner_name,repository,head_ref,refs FROM git_repositories" + where),params)
    if owner is not None and name is not None:
        # A missing repo is also resolved for this transaction.
        queried = (owner,name)
    else:
        queried = None
    for owner, name, head, refs in repos:
        key = (owner,name)
        if key in g.wiki_loaded:
            continue
        g.wiki_loaded.add(key)
        g.wiki_original_refs[key] = (head,refs)
        directory = tree_path(root, owner, name)
        directory.mkdir(parents=True)
        git(directory, "init", "--bare", "--quiet")
        objects = conn.execute(text("SELECT oid,kind,bytes FROM git_objects WHERE owner_name=:owner AND repository=:name"),
                               {"owner": owner, "name": name})
        for oid, kind, data in objects:
            if kind not in ("blob","tree","commit","tag"):
                raise ValueError("Unknown Git object type")
            # A loose Git object stores the compressed type, length and bytes.
            # Verify the content address before using it as a filesystem path.
            raw = kind.encode("ascii") + b" " + str(len(data)).encode("ascii") + b"\0" + bytes(data)
            if hashlib.sha1(raw).hexdigest() != oid:
                raise ValueError("Git object differs from PostgreSQL")
            path = directory / "objects" / oid[:2] / oid[2:]
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(zlib.compress(raw, 1))
        for ref, oid in refs.items():
            git(directory, "check-ref-format", ref)
            git(directory, "update-ref", ref, oid)
        git(directory, "check-ref-format", head)
        git(directory, "symbolic-ref", "HEAD", head)
    if queried is not None:
        g.wiki_loaded.add(queried)


def persist(conn, root, original_refs):
    import json
    present = set()
    for folder in sorted(Path(root).glob("*/*.git")):
        if folder.is_symlink() or folder.parent.is_symlink() or not folder.is_dir():
            raise ValueError("unexpected Git checkout path")
        owner, name = check_name(folder.parent.name), check_name(folder.stem)
        present.add((owner, name))
        head = git(folder, "symbolic-ref", "HEAD").decode().strip()
        refs = dict(line.split(" ", 1) for line in git(folder, "for-each-ref", "--format=%(refname) %(objectname)").decode().splitlines())
        if original_refs.get((owner,name)) == (head,refs):
            continue
        args = {"owner": owner, "name": name, "head": head, "refs": json.dumps(refs)}
        conn.execute(text("""INSERT INTO git_repositories VALUES(:owner,:name,:head,CAST(:refs AS jsonb))
            ON CONFLICT(owner_name,repository) DO UPDATE SET head_ref=excluded.head_ref,refs=excluded.refs"""), args)
        # Keep only reachable objects. A public wiki's history has its own independent refs and objects.
        reachable = git(folder, "rev-list", "--all", "--objects", "--no-object-names").decode().splitlines()
        known = set(conn.execute(text("SELECT oid FROM git_objects WHERE owner_name=:owner AND repository=:name"), args).scalars())
        for oid in set(reachable) - known:
            if not re.fullmatch("[a-f0-9]{40}", oid):
                raise ValueError("unsupported Git object ID")
            kind = git(folder, "cat-file", "-t", oid).decode().strip()
            if kind not in ("tree", "commit", "blob", "tag"):
                raise ValueError("unsupported Git object kind")
            data = git(folder, "cat-file", kind, oid)
            if hashlib.sha1(kind.encode()+b" "+str(len(data)).encode()+b"\0"+data).hexdigest() != oid:
                raise ValueError("Git object verification failed")
            conn.execute(text("INSERT INTO git_objects VALUES(:owner,:name,:oid,:kind,:data)"),
                         {**args, "oid": oid, "kind": kind, "data": data})
        for oid in known-set(reachable):
            conn.execute(text("DELETE FROM git_objects WHERE owner_name=:owner AND repository=:name AND oid=:oid"), {**args,"oid":oid})
    for owner,name in original_refs:
        if (owner,name) not in present:
            conn.execute(text("DELETE FROM git_repositories WHERE owner_name=:owner AND repository=:name"), {"owner":owner,"name":name})


def begin(writing):
    from app import db
    g.wiki_writing = writing
    isolation = "READ COMMITTED" if writing else "REPEATABLE READ"
    g.wiki_connection = db.engine.connect().execution_options(isolation_level=isolation)
    g.wiki_tx = g.wiki_connection.begin()
    if writing:
        g.wiki_connection.execute(text("SELECT pg_advisory_xact_lock(713596421)"))
    else:
        g.wiki_connection.execute(text("SET TRANSACTION READ ONLY"))
    g.wiki_checkout = tempfile.TemporaryDirectory(prefix="wiki-checkout-")
    g.wiki_original_refs = {}
    g.wiki_loaded = set()


def finish(success):
    from app import db
    if not getattr(g, "wiki_tx", None) or not g.wiki_tx.is_active:
        return
    db.session.remove()
    if success and g.wiki_writing:
        persist(g.wiki_connection, g.wiki_checkout.name, g.wiki_original_refs)
        g.wiki_tx.commit()
    else:
        g.wiki_tx.rollback()


def close():
    from app import db
    db.session.remove()
    connection = g.pop("wiki_connection", None)
    if connection is not None:
        connection.close()
    checkout = g.pop("wiki_checkout", None)
    if checkout is not None:
        checkout.cleanup()
    for key in ("wiki_tx", "wiki_original_refs", "wiki_loaded", "wiki_writing", "wiki_saved_proposal"):
        g.pop(key, None)


@contextmanager
def repository_transaction(writing=True):
    """Run a maintenance operation against the same refs and ORM transaction as HTTP."""
    if os.environ.get("WIKIHUB_STORE") != "postgres" or getattr(g, "wiki_checkout", None) is not None:
        yield
        return
    g.wiki_command = object()
    try:
        begin(writing)
        yield
        finish(True)
    finally:
        close()
        g.pop("wiki_command", None)


def commit_conflict_proposal():
    """A saved private-band suggestion returns 409, even after its ORM commit."""
    from app import db
    db.session.commit()
    if getattr(g, "wiki_tx", None) is not None:
        g.wiki_saved_proposal = True


def install(app, db):
    @app.before_request
    def begin_checkout():
        if request.endpoint in ("static", "wiki_stage.health", "wiki_stage.login"):
            return
        # An API key writes its usage timestamp. get_wiki may sync counters, and
        # login callbacks consume challenges. Only audited GET handlers are pure.
        ordinary_read = request.method in ("GET", "HEAD") and not request.headers.get("Authorization")
        pure_page_read = request.endpoint in ("api.list_pages", "api.read_page")
        enrolled_stage_read = os.environ.get("WIKIHUB_STAGE") == "1" and request.endpoint != "wiki_stage.callback"
        writing = not (ordinary_read and (pure_page_read or enrolled_stage_read))
        begin(writing)

    @app.after_request
    def finish_checkout(response):
        # Only the explicit proposal outcome may commit a conflict response.
        saved = response.status_code == 409 and getattr(g, "wiki_saved_proposal", False)
        finish(response.status_code < 400 or saved)
        return response

    @app.teardown_request
    def close_checkout(_error):
        close()
