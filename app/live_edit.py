"""Live Markdown body editing on the existing CSRF-protected editor.

The server orders operations by Git CAS. A stale client receives the intervening
operations, transforms its pending edits and retries. A revision is an opaque
random capability for a particular position in the short replay window, never
a substitute for checking current permissions.
"""
import hashlib
import json
import os
import re
import secrets
import subprocess
import tempfile
import time

from flask import abort, jsonify, request
from flask_login import current_user

from app import db
from app.acl import can_read, can_write, resolve_visibility
from app.content_utils import _split_frontmatter_raw, content_for_viewer, parse_markdown_document
from app.git_sync import (
    _apply_repo_changes_once, _git_bytes, _head_commit, _repo_path,
    _repo_write_lock, update_mirror_page,
)
from app.models import Page
from app.private_bands import PrivateBandConflict, merge_into_bands
from app.wiki_ops import load_acl_rules, refresh_wikilinks_for_page, update_page_metadata


def _digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _store(path, room, *, durable=True):
    # Private, outside the Git object graph. Replace before moving main so a
    # process death after CAS leaves sufficient information to repair the index.
    directory = os.path.dirname(path)
    with tempfile.NamedTemporaryFile(dir=directory, mode="w", delete=False) as f:
        try:
            json.dump(room, f, ensure_ascii=False)
            f.flush()
            if durable:
                os.fsync(f.fileno())
            os.replace(f.name, path)
        finally:
            if os.path.exists(f.name):
                os.unlink(f.name)
    if not durable:
        return
    fd = os.open(directory, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _apply(body, op):
    # Positions count Unicode scalars, not UTF-16 units. Keep even mixed EOL
    # styles on retained lines while the browser textarea uses LF.
    raw = re.split(r'(\r\n|\r|\n)', body)
    eol = raw[1] if len(raw) > 1 else '\n'
    chars = []
    for i, part in enumerate(raw):
        if i % 2:
            chars.append(part)
        else:
            chars.extend(part)
    pos = 0
    out = []
    if not isinstance(op, list) or len(op) > 4096:
        abort(400)
    for part in op:
        if isinstance(part, str) and part and '\r' not in part and '\x00' not in part:
            out.append(part.replace('\n', eol))
        elif type(part) is int and part:
            if part > 0:
                out.extend(chars[pos:pos + part])
            pos += abs(part)
            if pos > len(chars):
                abort(400)
        else:
            abort(400)
    if pos != len(chars):
        abort(400)
    return ''.join(out)


def _cursor_after(pos, op):
    if pos is None:
        return None
    result = 0
    for part in op:
        if isinstance(part, str):
            result += len(part)
        else:
            if part > 0:
                result += min(part, pos)
            pos -= abs(part)
            if pos < 0:
                break
    return result


def _index(page, full):
    update_page_metadata(page, full)
    db.session.flush()
    refresh_wikilinks_for_page(page, full)


def _conflict(reason):
    return jsonify(error=reason), 409


def sync(owner, wiki, page):
    if not page or not request.is_json:
        abort(404)
    if request.content_length and request.content_length > 512 * 1024:
        abort(413)
    data = request.get_json()
    if (not isinstance(data, dict) or not isinstance(data.get('client'), str)
            or not re.fullmatch('[a-f0-9]{32}', data['client'])):
        abort(400)
    client = _digest(data['client'])
    actor = current_user.username if current_user.is_authenticated else None
    if data.get('actor') != (current_user.get_id() if actor else ''):
        abort(403)
    username, slug, path = owner.username, wiki.slug, page.path
    repo = _repo_path(username, slug)
    # Match the ordinary editor's DB-before-repo lock order.
    page = (Page.query.filter_by(id=page.id, wiki_id=wiki.id, path=path)
            .populate_existing().with_for_update().first())
    if not page:
        abort(404)
    with _repo_write_lock(repo):
        head = _head_commit(repo)
        rules = load_acl_rules(username, slug)
        owner_edit = actor and current_user.id == wiki.owner_id
        if not owner_edit:
            if not (can_read(path, rules, actor, page.visibility)
                    and can_write(path, rules, actor, page.visibility)):
                abort(403)
        if not head or _head_commit(repo) != head:
            return _conflict('external')
        try:
            full = _git_bytes(repo, 'cat-file', 'blob', f'{head}:{path}').decode()
        except (UnicodeError, OSError, subprocess.CalledProcessError):
            return _conflict('external')
        # A push can change inherited visibility before its hook reindexes.
        metadata, _ = parse_markdown_document(full)
        actual = resolve_visibility(path, rules, metadata.get('visibility'))
        if not owner_edit and not (can_read(path, rules, actor, actual)
                                   and can_write(path, rules, actor, actual)):
            abort(403)
        if '\x00' in full or len(full) > 1_000_000:
            abort(413)
        digest = _digest(full)
        file = os.path.join(repo, f'wikihub-live-{page.id}.json')
        try:
            with open(file) as f:
                room = json.load(f)
        except FileNotFoundError:
            room = {}
        scope = _digest(repr((path, rules, page.visibility)))
        reset = room.get('hash') != digest or room.get('scope') != scope
        if reset:
            room = dict(scope=scope, hash=digest, rev=secrets.token_hex(16), log=[])
        if page.content_hash != digest:
            # Never serve a push whose permissions have not been indexed.
            if not page.content_hash or room.get('previous') != page.content_hash:
                return _conflict('external')
            _index(page, full)
            update_mirror_page(username, slug, path, rules)

        shared = content_for_viewer(full, viewer_is_owner=False)
        prefix, body = _split_frontmatter_raw(shared)
        normalized = body.replace('\r\n', '\n').replace('\r', '\n')
        base = data.get('rev')
        log = room['log']
        changes = []
        if base is None:
            if 'op' in data:
                abort(400)
        elif base != room['rev']:
            start = next((i for i, item in enumerate(log) if item['base'] == base), None)
            if start is None:
                return _conflict('external')
            changes = log[start:]

        now = time.time()
        # Heartbeats are disposable. Keep them separate so idle polling
        # never rewrites or fsyncs a potentially large operation log.
        try:
            with open(file + '.presence') as f:
                presence = json.load(f)
        except FileNotFoundError:
            presence = {}
        peers = {}
        if not reset and presence.get('rev') == room['rev']:
            peers = {k: v for k, v in presence['peers'].items() if v['time'] > now - 12}
        if len(peers) >= 64 and client not in peers:
            abort(429)
        stale = bool(changes)
        if not stale and 'op' in data:
            op = data['op']
            edited = _apply(body, op)
            submitted = prefix + edited
            try:
                if len(submitted.encode()) > 1_000_000:
                    abort(413)
                candidate = merge_into_bands(full, submitted)
            except UnicodeError:
                abort(400)
            except PrivateBandConflict:
                return _conflict('private_bands')
            if content_for_viewer(candidate, viewer_is_owner=False) != submitted:
                return _conflict('private_bands')
            if (_split_frontmatter_raw(candidate)[0] != _split_frontmatter_raw(full)[0]
                    or parse_markdown_document(candidate)[0] != metadata):
                return _conflict('frontmatter')
            if not isinstance(data.get('id'), str) or not re.fullmatch('[a-f0-9-]{36}', data['id']):
                abort(400)
            entry = dict(base=base, id=data['id'], op=op)
            changes = [entry]
            log.append(entry)
            # Bound both tiny keystrokes and large pastes.
            del log[:-512]
            while len(log) > 1 and len(json.dumps(log)) > 2_000_000:
                del log[:max(1, len(log) // 4)]
            room.update(rev=secrets.token_hex(16), previous=digest, hash=_digest(candidate))
            for peer in peers.values():
                peer['cursor'] = _cursor_after(peer['cursor'], op)
            normalized = edited.replace('\r\n', '\n').replace('\r', '\n')
            if candidate != full:
                _index(page, candidate)
            _store(file, room)
            if candidate != full:
                result = _apply_repo_changes_once(
                    repo, [dict(action='write', path=path, content=candidate)],
                    f'Live edit {path}', actor or 'anonymous', f'{actor or "anon"}@wikihub',
                    expected_head=head,
                )
                if not result:
                    db.session.rollback()
                    return _conflict('external')
                update_mirror_page(username, slug, path, rules)
        cursor = data.get('cursor')
        if stale:
            cursor = peers.get(client, {}).get('cursor')
        elif type(cursor) is not int or not 0 <= cursor <= len(normalized):
            cursor = None
        peers[client] = dict(name=actor or 'Anonymous', cursor=cursor, time=now)
        if reset:
            _store(file, room)
        _store(file + '.presence', dict(rev=room['rev'], peers=peers), durable=False)
        db.session.commit()
        peers.pop(client)
        response = jsonify(rev=room['rev'], changes=changes, peers=peers,
                           body=normalized if base is None else None)
        response.headers['Cache-Control'] = 'private, no-store'
        return response
