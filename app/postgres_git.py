"""Request-scoped Git checkouts backed by the same PostgreSQL transaction as WikiHub's ORM."""
import hashlib
import os
from pathlib import Path
import re
import subprocess
import tempfile

from flask import current_app, g, has_request_context, request
from flask_sqlalchemy.session import Session
from sqlalchemy import text


class WikiSession(Session):
    def get_bind(self, mapper=None, clause=None, bind=None, **kwargs):
        if has_request_context() and getattr(g, "wiki_connection", None) is not None:
            return g.wiki_connection
        return super().get_bind(mapper=mapper, clause=clause, bind=bind, **kwargs)


def repo_directory():
    if has_request_context() and getattr(g, "wiki_checkout", None) is not None:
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


def restore(conn, root):
    repos = conn.execute(text("SELECT owner_name,repository,head_ref,refs FROM git_repositories ORDER BY owner_name,repository"))
    for owner, name, head, refs in repos:
        directory = tree_path(root, owner, name)
        directory.mkdir(parents=True)
        git(directory, "init", "--bare", "--quiet")
        objects = conn.execute(text("SELECT oid,kind,bytes FROM git_objects WHERE owner_name=:owner AND repository=:name"),
                               {"owner": owner, "name": name})
        for oid, kind, data in objects:
            if git(directory, "hash-object", "-w", "-t", kind, "--stdin", data=bytes(data)).decode().strip() != oid:
                raise ValueError("Git object differs from PostgreSQL")
        for ref, oid in refs.items():
            git(directory, "check-ref-format", ref)
            git(directory, "update-ref", ref, oid)
        git(directory, "check-ref-format", head)
        git(directory, "symbolic-ref", "HEAD", head)


def persist(conn, root):
    import json
    present = set()
    for folder in sorted(Path(root).glob("*/*.git")):
        if folder.is_symlink() or folder.parent.is_symlink() or not folder.is_dir():
            raise ValueError("unexpected Git checkout path")
        owner, name = check_name(folder.parent.name), check_name(folder.stem)
        present.add((owner, name))
        head = git(folder, "symbolic-ref", "HEAD").decode().strip()
        refs = dict(line.split(" ", 1) for line in git(folder, "for-each-ref", "--format=%(refname) %(objectname)").decode().splitlines())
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
    for owner,name in conn.execute(text("SELECT owner_name,repository FROM git_repositories")).all():
        if (owner,name) not in present:
            conn.execute(text("DELETE FROM git_repositories WHERE owner_name=:owner AND repository=:name"), {"owner":owner,"name":name})


def install(app, db):
    @app.before_request
    def begin_checkout():
        if request.endpoint in ("static","wiki_stage.health","wiki_stage.login"):
            return
        # Each native request can call db.session.commit() several times. Those commits
        # release savepoints. Only finish_checkout publishes Git refs and relational edits.
        # The original API records key use and its login links can consume a
        # challenge on GET. Only the explicitly enrolled staging reader set is
        # known to make its GETs side-effect free.
        writing = (os.environ.get("WIKIHUB_STAGE") != "1"
                   or request.method not in ("GET","HEAD")
                   or request.endpoint == "wiki_stage.callback")
        g.wiki_writing = writing
        conn = db.engine.connect().execution_options(isolation_level="READ COMMITTED" if writing else "REPEATABLE READ")
        g.wiki_connection = conn
        g.wiki_tx = conn.begin()
        if writing:
            conn.execute(text("SELECT pg_advisory_xact_lock(713596421)"))
        else:
            conn.execute(text("SET TRANSACTION READ ONLY"))
        g.wiki_checkout = tempfile.TemporaryDirectory(prefix="wiki-request-")
        restore(conn,g.wiki_checkout.name)

    @app.after_request
    def finish_checkout(response):
        tx=getattr(g,"wiki_tx",None)
        if tx is None or not tx.is_active:
            return response
        db.session.remove()
        if g.wiki_writing and response.status_code<400:
            persist(g.wiki_connection,g.wiki_checkout.name)
            tx.commit()
        else:
            tx.rollback()
        return response

    @app.teardown_request
    def close_checkout(_error):
        db.session.remove()
        conn=getattr(g,"wiki_connection",None)
        if conn is not None:conn.close()
        directory=getattr(g,"wiki_checkout",None)
        if directory is not None:directory.cleanup()
