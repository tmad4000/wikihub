# wikihub

GitHub for LLM wikis. Flask + Postgres + bare git.

**When the user describes a feature request or new behavior, always create a beads ticket for it.** Beads is the living record of all product decisions — use `bd create` for new features/bugs, `bd show` for context, `bd close` when done. Do not maintain a separate spec file.

## running locally

```bash
source .venv/bin/activate
SECRET_KEY=dev DATABASE_URL=postgresql://localhost/wikihub REPOS_DIR=./repos ADMIN_TOKEN=devtoken flask --app wsgi.py run
```

postgres must be running (`brew services start postgresql@16`).

## testing

```bash
source .venv/bin/activate && python3 tests/test_e2e.py
```

tests use a separate `wikihub_test` database. create it once: `/opt/homebrew/opt/postgresql@16/bin/createdb wikihub_test`.
Set `DATABASE_URL` and `REPOS_DIR` before running tests when you need an isolated lane; otherwise the harness defaults to `postgresql://localhost/wikihub_test` and `/tmp/wikihub-test-repos`.

tests are intentional — each one verifies a real user flow end-to-end or a browser-facing regression, not isolated helper internals. Core flows include:

1. **agent account creation** — POST /api/v1/accounts, get key, authenticate
2. **wiki lifecycle** — create wiki, add page, read HTML + markdown, update, delete
3. **search** — full-text search via API
4. **social** — star, fork, unstar across two users
5. **zip upload** — create wiki via web form with zip file
6. **agent surfaces** — all discovery endpoints respond (llms.txt, AGENTS.md, .well-known/*)
7. **ACL permissions** — private pages not readable without auth
8. **reader behavior** — sidebar, page controls, side peek, hover previews, live updates, and other browser-facing regressions
9. **activity feeds** — global activity excludes non-public content; RSS links are well-formed and visibility-safe

don't add unit tests for individual functions. if something breaks, add an e2e test that covers the broken flow. tests should run in <10 seconds.

## regression-test rule (wikihub-qzje)

**Every bug fix MUST include a regression test that would have failed before the fix.** No exceptions.

- If you close a `bd type=bug`, the commit that closes it MUST touch `tests/`.
- If the bug lives in a programmatically-untestable layer (browser JS behavior, real OAuth round-trip, real DNS), the fix must EITHER add the testing infrastructure OR file a dependency ticket blocking the bug closure on adding that infra.
- Before saying "done", ask yourself: *"if someone reintroduced the exact bug, would my test catch it?"* If no, the test is insufficient.
- When you ship a bug fix without a test, label the bug `needs-regression-test`. Monthly sweep clears the backlog.

**Why this exists:** without it, agents (me included) keep shipping fixes without tests, and the same bugs re-emerge. Recent examples: `wikihub-35gh` (git-push hook) had no test; `/people` subdomain 404 had no test; the reader share modal has no JS-level test (hence a false-positive audit flag).

The goal (per `wikihub-qzje`): an agent running `python3 tests/test_e2e.py` can be confident that if it passes, no user-facing flow is broken — so Jacob never has to click-test before the agent says "done."

## schema changes

No Alembic. Fresh databases are built with `db.create_all()` at startup. For
existing databases (prod, dev, test) that need DDL changes — new columns,
dropped constraints, new indexes — drop a one-off SQL file in `migrations/`:

```
migrations/YYYY-MM-DD_short_description.sql
```

Make the SQL idempotent (`IF NOT EXISTS`, `DROP CONSTRAINT IF EXISTS`) so it
can be re-run safely. Apply with:

```bash
# Production (GCP):
gcloud compute scp migrations/FILE.sql wikihub-prod:/tmp/ --project=wikihub-prod --zone=us-east1-b \
  && gcloud compute ssh wikihub-prod --project=wikihub-prod --zone=us-east1-b \
       --command='sudo -u postgres psql -d wikihub -f /tmp/FILE.sql'
```

**New tables must end up owned by the app role.** Production applies files as `postgres`, but the
app connects as `wikihub`. A new-table migration must therefore end by transferring the table and its
sequences to the owner of an existing app table: copy the `DO $$` block at the end of
`migrations/2026-11-09_curation_judgements.sql`. It also needs an ownership test (pattern:
`test_curation_migration_preserves_app_owner`). Otherwise every request 500s with "permission denied
for table …", as happened on 2026-11-10. See `docs/deploy.md` → DB migrations for the check to run
after applying.

On the production host, run git as `sudo git -c safe.directory=* …`, because some refs are
root-owned.

The header comment of each migration file should document its why + the exact
apply command. Keep migrations in chronological order. Note: many existing
migration headers (`migrations/2026-04-*.sql`) still reference the old Lightsail
host (`ubuntu@54.145.123.7`) — that's historical. Production is GCP now.

## architecture

- `cli/` — `wikihub-cli` Python CLI package (pip-installable; wraps `/api/v1`)
- `mcp-server/` — standalone TypeScript MCP server (19 tools, stdio + Streamable HTTP transports). Deployed at `https://mcp.wikihub.md/mcp`. Source of truth for the Claude Connector. Ported from `noos/mcp-server/`. See `mcp-server/README.md`.
- `skills/` — checked-in Claude Code skills. `skills/wikihub-build/SKILL.md` is the port of Farza Majeed's `/wiki` skill to WikiHub (hosted storage instead of local files). Users install with `curl … > ~/.claude/skills/wikihub-build/SKILL.md`.
- `app/` — Flask app (factory pattern in `__init__.py`)
- `app/models.py` — SQLAlchemy models (users, wikis, pages, stars, forks, api_keys, wikilinks, audit_log)
- `app/acl.py` — CODEOWNERS-pattern ACL parser for `.wikihub/acl`
- `app/git_backend.py` — git Smart HTTP (clone/push), ported from listhub
- `app/git_sync.py` — DB→git plumbing (does NOT fire hooks), public mirror regeneration
- `app/feeds.py` — pure activity entry, relative time, and RSS formatting helpers
- `app/page_utils.py` — canonical repo-path normalization plus `.wikihub/*` plumbing/content-page checks
- `app/renderer.py` — markdown-it-py with wikilinks, KaTeX, footnotes, Obsidian embeds, wiki-relative link rewriting
- `app/reader_assistant.py` + `app/routes/reader_assistant.py` — reader **Ask** panel (wikihub-1bfx): `POST /api/v1/wikis/<o>/<w>/ask`; UI in `app/templates/_reader_assistant.html` + `app/static/js/reader-assistant.js`. Separate from the Curator (`app/routes/agent_chat.py`, signed-in authoring with write tools)
- `app/annotations.py` + `app/routes/annotations.py` — reader comments, `GET|POST /@<o>/<w>/-/pages/<id>/annotations` (wikihub-3add); contract + release notes in `docs/annotations.md`
- `app/static/js/sidepeek.js` — desktop reader slide-over for same-wiki page links, opened by Shift+click (article, peek, sidebar page rows), the hover "open in side peek" icon, or Shift+Enter; plain click navigates (wikihub-9i28). Fetches rendered body JSON via `?fragment=1`
- `app/auth_utils.py` — password hashing, API key gen/verify, Bearer auth decorators
- `app/routes/` — blueprints: main, auth, api, api_wikis, wiki, agent_surfaces, upload
- `hooks/post-receive` — git→DB sync (installed into each wiki's bare repo)
- `.interface-design/system.md` — design tokens and component patterns

## key invariants

- **git is the source of truth for ALL page content, public and private.** Private pages and private bands live in the authoritative repo (`repos/<user>/<slug>.git`); the public mirror omits private pages and is band-stripped, as are the DB `excerpt`/`search_vector` and every non-owner read surface. Postgres holds a derived index/metadata (`Page` has no content column). Treat the authoritative repo as sensitive in backups; never read it on behalf of a non-owner without a `can_read` check — including for a file with no `Page` row yet (fail closed, wikihub-l5oo) — and route any new read surface through `content_for_viewer` / `read_file_for_viewer` (`app/content_utils.py`, `app/git_sync.py`).
- **private bands are owner-only unless the marker names accounts (wikihub-td1).** `<!-- private -->` … `<!-- /private -->` regions are visible to the wiki owner and nobody else (ACL grantees and public-edit editors included). `<!-- private @alice @bob -->` also shows the band to those accounts, read-only, on exactly two surfaces: rendered reader HTML/fragment (`_render_for_viewer`) and the page API field `content_with_shared_sections`. Both use `shared_view()` after the page's own `can_read` check; everything else keeps stripping every band. A nested open marker only narrows the audience, and `merge_into_bands` rejects a non-owner write that changes any band's text or audience. Usernames given up by a rename or deletion are retired for good (`RetiredUsername`), because sections and ACL grants name people by username. Regression: `test_shared_private_sections`; browser: `tests/browser/private_section.mjs`. Apart from those two, non-owner surfaces never contain `<!-- private` or band text: reader HTML/fragment/markdown, API JSON, excerpts, search, hover cards, llms-full.txt, editor/suggest forms, proposal rows, agent-chat context and tools, history/diff (non-owners read mirror history), zip, clone, fork, backlinks/graph (`wikilinks.in_private_band`). Unclosed band = private to EOF; mirror regeneration skips a file whose stripping fails (fail closed); `render_page(..., mark_private_bands=False)` strips as defence in depth. Regression: `test_private_bands_*`.
- **encrypted sections are encrypted and decrypted only in the browser (wikihub-vha).** Fenced `wikihub-encrypted` blocks hold ciphertext; the passphrase and text exist only inside the sandboxed frame `app/static/encrypted-section.html`. Never add `allow-same-origin` or a network source to that frame, never send its text to the parent page, and keep the blocks out of excerpts and search. Contract: [docs/encrypted-sections.md](docs/encrypted-sections.md). Regression: `test_encrypted_sections`; browser: `tests/browser/encrypted_section.mjs`.
- **non-owner writes are 3-way merged around private bands** (`app/private_bands.py`, `git merge-file`): base = band-stripped current, ours = owner's full content, theirs = submission. Clean merge → write; conflict → no write, HTTP 409 `{"error":"conflict","reason":"private_bands"}` and the submission is saved as a pending suggestion. Accepting a suggestion whose base was stripped merges the same way. Never strip markers from a submission.
- **partial ACL grantees get filtered history.** Non-owners read the band-stripped mirror history, and history, page/folder history and commit diffs are further narrowed to the files the grantee can read now (`_history_readable_paths`); sidebars take the `(use_public, acl_filter_user)` pair as one `access=` argument so the filter cannot be dropped (wikihub-vv7q, wikihub-sk06).
- **only signed-out HTML is cached offline.** The server marks anonymous 200 HTML with `X-WikiHub-Offline-Cache: public` and signed-in HTML `Cache-Control: private`; `static/sw.js` stores only opted-in responses and purges its page cache on sign-out (wikihub-miq4).
- **repo writes are serialized and compare-and-swap.** `apply_repo_changes` and mirror updates hold a per-repo `flock` and move `refs/heads/main` with an expected old value, retrying on a concurrent push (wikihub-xkmk).
- **DB→git sync does NOT fire hooks.** this prevents infinite sync loops.
- **two repos per wiki:** `repos/<user>/<slug>.git` (authoritative) + `repos/<user>/<slug>-public.git` (derived mirror).
- **frontmatter visibility wins over ACL file** (most specific wins).
- **unlisted is readable-by-URL but not globally discoverable.** Link-holders who can read an unlisted page see it inside the wiki's own sidebar/page tree and per-wiki RSS feed; search, explore, global activity/RSS, and profile listings still exclude it.
- **`.wikihub/*` is plumbing, not content.** Only `.wikihub/acl` and `.wikihub/sidebar.md` are exposed through generic page write APIs, and only to the wiki owner (`.wikihub/sidebar.md` writes commit to git only — no reindex, no mirror). ACL writes/replaces/patches/deletes/reverts, zip uploads containing `.wikihub/acl`, and git pushes that change `.wikihub/acl` must reindex inherited `Page.visibility` values and regenerate the public mirror. Other `.wikihub/*` paths are rejected by generic web/API page writes and excluded from page counts, public mirrors, discovery, search, backlinks, sidebars, history/diff, zip exports, and agent-chat context.
- **pinned pages float to the top of the sidebar.** Frontmatter `pinned: true` on a page renders it in a top section of the wiki's left sidebar (subtle divider, then folders/pages alphabetical as usual). Frontmatter-wins, mirroring the visibility precedent. Read permissions still apply — a pinned page the viewer can't read simply doesn't appear. **Pin/unpin via the MCP `wikihub_update_page` tool by setting/removing `pinned: true` in the page's frontmatter — no dedicated tool.** Integrators (e.g. GroupBrain-provisioned wikis) can pin rules / chat-history pages the same way, by writing `pinned: true` frontmatter from their side. Implemented in `_build_sidebar_tree` (`app/routes/wiki.py`) + the shared `render_sidebar` macro (`app/templates/_sidebar_tree.html`) and `app/static/js/sidebar-sort.js`. Regression: `test_pinned_pages_sort_to_top`.
- **custom sidebar order lives in `.wikihub/sidebar.md` (wikihub-hnfm).** GitBook-style Markdown: `# Heading` = group, `- [[page|Label]]`, `- folder/`, two-space nesting, `- [Label](https://…)` external, `- ...` = where unlisted pages go (else appended under "Other pages"; never hidden). Parsed by `app/sidebar_nav.py` and applied to the viewer's already-filtered tree, so unreadable entries drop with their labels and empty groups drop with their headings. Read from the authoritative repo for every viewer (mirror strips `.wikihub/*`). Owner UI: "Edit sidebar" → `/@owner/wiki/-/sidebar`. Unlisted pinned pages still float to the top; listed pages render where the file puts them. Every row of a custom tree carries `order`; the client "Custom" sort and the server must agree (`test_sidebar_custom_sort_client_matches_server`). Write it with the MCP `wikihub_update_page`/`create_page` tools — no dedicated tool.
- **reader sidebar has a fixed Home row (wikihub-e8pj)** outside `#sidebar-tree` so sorting can never move it.
- **empty nav/sidebar surfaces show explicit unconditional copy, never blankness.** A profile with no visible wikis/pages shows "No public pages here — this account may have unlisted content reachable by direct link."; a wiki sidebar with no visible pages shows "No listed pages visible to you." The wording is **identical whether or not unlisted content exists** — no information leak (same no-leak rule as the 403-vs-404 distinction). Zero-case profile wiki count reads "No public wikis". Regressions: `test_empty_sidebar_copy`, `test_empty_profile_copy_no_leak`.
- **the reader assistant is read-only and runs as the visitor (wikihub-1bfx).** Its only model tools are list/search/read pages, all bound to a `ReaderScope` resolved server-side from the request identity (anonymous, grantee or owner) with the same `can_read` + `read_file_for_viewer` rules as the reader/API; unindexed files and `.wikihub/*` are invisible. Citations are server-verified: the model can only cite source ids its own tools returned in that request, and a quote is kept only if it is verbatim in the text that visitor was given (then the link carries a `#:~:text=` fragment). It uses the server's own dedicated model key (`READER_ASSISTANT_API_KEY`; the shared `ANTHROPIC_API_KEY` only with `READER_ASSISTANT_ALLOW_SHARED_KEY=true`), never a visitor's, and is off until that key is set. Cost/capacity ceilings: Postgres rate limits (per visitor incl. IPv6 /64, per wiki, site-wide), same-site Origin only, a per-worker in-flight cap (429 busy), ≤12 tool calls / 120k chars / 75s per question; nginx routes `/ask` through the `ai_per_ip` 300s location. Keep writes in the signed-in reader’s approval flow. See [Reader annotations and assistant drafts](docs/annotations.md). Regression: `test_reader_assistant_scopes_to_visitor_and_cites_sources`; browser: `tests/browser/reader_assistant.mjs`.
- **trust & safety (wikihub-9ras/i8lo/1ug3).** Accounts are *trusted* per `app/trust.py` (admin `users.trusted` flag, a `wiki_limit` grant, the system user, or age ≥ `TRUST_MIN_ACCOUNT_AGE_DAYS` (14) plus a verified email/Google/Ideaflow identity). Untrusted owners' pages still work by link but get `rel="nofollow ugc noopener noreferrer"` on external links, `<meta name="robots" content="noindex">` + `X-Robots-Tag: noindex`, and are excluded from /explore, /activity(+RSS), /people, /llms*.txt, the landing featured list and `GET /api/v1/wikis`. Suspended accounts (`users.suspended_at`) cannot authenticate and every URL they own is 410. Moderate with `flask --app wsgi.py wikihub suspend|unsuspend|trust|abuse-report` (mutations are dry runs without `--execute`). Signup/anon-upload/user-search limits are Postgres-backed (`app/rate_limit.py`) and published in `/api/v1/me/capabilities`. A `/@other/...` path on someone else's subdomain/custom domain redirects to the apex, never renders. The test harness sets `TRUST_GATE_ENABLED=False`; spam tests re-enable it. **Curation (wikihub-f3b7, `app/curation.py`, `docs/curation.md`):** a *judgement* (`curation_judgements`: scope wiki by default, page, or account only with explicit `--scope account`; negative|positive reason; public evidence; affected_version; policy_version; status active|retracted|superseded|expired; review_at/expires_at; reply_url) is separate from *enforcement* (dismissible notice naming "WikiHub editors", the scope and a reply path; server-rendered noindex; link-level nofollow ugc; out of discovery; last in search). Only active, unexpired judgements have effects; a positive never cancels a negative (both shown). Record with `flask --app wsgi.py wikihub flag TARGET --reason R [--evidence] [--supersedes ID] [--execute]` / `unflag` (sets retracted) / `curation-reply` / `curation-list`. `GET /api/v1/curation` is the authoritative export (stable ids, updated_at cursor, retractions included; public: no notes, no private targets). Removal (personal data, malicious payloads) is a separate audited action, never a judgement. Curation applies regardless of `TRUST_GATE_ENABLED`; any new discovery surface (e.g. a future sitemap) must filter with `trusted_user_clause()` and `not_curated_against()`. Regression: `test_negative_curation_*`, `test_curation_*`.
- **API keys start with `wh_`**, SHA-256 hashed in DB, shown once on creation.
- **wiki caps resolve per user.** `User.wiki_limit` overrides `MAX_WIKIS_PER_USER`; enforcement and `/api/v1/me/capabilities` must use `User.effective_wiki_limit()`.
- **Ideaflow ID sign-in:** user-facing setup and account-linking behavior live in [README.md](README.md#sign-in-with-ideaflow-id); `.env.example` owns the configuration reference and `migrations/2026-09-17_external_identities.sql` owns migration operations.

## core product principles

These are design invariants. If you find yourself "fixing" one as a bug, STOP and re-read.

### 1. One-command agent onboarding (wikihub-94dn)

`POST /api/v1/accounts {"username": "my-agent"}` returns an immediately-usable API key. No email, no verification, no browser. Email verification is **enrichment**, never a gate on core use. Reading/writing your own wikis, creating additional keys, sharing with existing users — all work without a verified email. See `wikihub-94dn` for the full spec.

### 2. Anonymous posting is a feature, not a security gap

`/@owner/wiki/new` accepting anonymous GET + POST on **public-edit** wikis is INTENDED. Low-friction contribution is core to the product. Anyone on the internet can land on a public-edit wiki and start writing without signing up.

Anonymous pages are marked `anonymous=True, claimable=True` by default. Any logged-in user can later **claim** an anonymous page as their own (first-come-first-served, abuse risk explicitly accepted per wikihub-7b2r). Owners who want to disable this lock the wiki's visibility (`private`) or set `anonymous=False, claimable=False` via the UI.

**The `can_write` check is correctly gated by `Page.visibility == "public-edit"` or ACL grant — not by login status.** If a code review tool flags "anonymous users can create pages" as a security hole, that's the tool misunderstanding the product.

### 3. Email verification unlocks invite materialization, not basic use

Pending invites (share-by-email-before-signup, wikihub-skp7) materialize when the user's email is verified — either via an invite-link token click (yjsv), Google OAuth auto-verify, or the standard verify-email flow. Basic wiki reading/writing on your own content works regardless.

### 3.5 Restricted (403) is deliberately distinct from not-found (404) (wikihub-dkp8)

A page/wiki that EXISTS but the caller can't read returns a **"This page is restricted"** screen (HTTP 403, or 401 for anonymous agent/markdown requests), NOT a 404. A truly-missing path stays 404. This intentionally leaks the *fact of existence* (never title/content/frontmatter) — the captain accepted that tradeoff for clarity, because private pages reading as 404 made users think the page was never created. The distinction lives in the read paths: `wiki_page` / `wiki_index` / folder handler in `app/routes/wiki.py` (helpers `_render_restricted` / `_restricted_json`) and `read_page` in `app/routes/api_wikis.py`; the MCP `wikihub_get_page` inherits it via the API status code. If a security-review tool flags "existence leak", that's the tool misunderstanding the product. Regression: `test_restricted_vs_not_found_distinction`.

### 4. Collaboration roadmap — phases

Explicit phase ordering (Jacob 2026-04-22):

1. **NOW** — Explicit per-user edit access (already shipped: wikihub-iga9 bulk share, wikihub-skp7 pending invites, wikihub-yjsv invite tokens). **Verify this works end-to-end before anything else.**
2. **NOW** — Public-edit + git behavior must be correct. Anonymous writes on public-edit wikis, git push as a first-class write path (currently blocked by wikihub-35gh).
3. **NOW** — All obvious bugs from the workflow audit (wikihub-i481 folder UX, reader share-modal `invited` handling, etc.). Sweep them.
4. **LATER** — Asynchronous, non-blocking review of suggested changes. For existing page and passage comments, see [Reader annotations](docs/annotations.md).
5. **DEFERRED** — Real-time collaborative editing (Google Docs–style presence, cursors, CRDTs). **Explicitly not a v1 requirement.** Async collaboration via public-edit + suggestions is the product direction.

## deployment

- **Live URL:** https://wikihub.md (legacy alias: https://wikihub.globalbr.ai, still redirects)
- **Server:** GCP Compute Engine `wikihub-prod` (project `wikihub-prod`, zone `us-east1-b`, IP `35.237.163.58`)
- **SSH:** `gcloud compute ssh wikihub-prod --project=wikihub-prod --zone=us-east1-b`
- **If SSH times out on port 22** (`connect to host 35.237.163.58 port 22: Operation timed out`): direct external SSH is firewalled — add `--tunnel-through-iap` to any `gcloud compute ssh`/`scp` command below and it works (verified 2026-07-17). If gcloud says "Reauthentication failed. cannot prompt during non-interactive execution", the human must run `gcloud auth login` first — agents can't.
- **Code on server:** `/opt/wikihub-app`
- **DB:** PostgreSQL 16 `wikihub` database (local to server)
- **Process:** gunicorn on port 5100, managed by systemd (`wikihub.service`)
- **Reverse proxy:** nginx on server (site config at `/etc/nginx/sites-enabled/wikihub`, mirrored from `deploy/nginx/wikihub.conf`), Cloudflare DNS in front (proxied, handles SSL)
- **Static welcome page:** `/var/www/wikihub-static/welcome.html`, source at `deploy/static/welcome.html`
- **Sibling service on same box:** `idea-bank-social` (`/opt/idea-bank-social`, separate)
- **MCP server:** `wikihub-mcp.service` (sibling), see `mcp-server/README.md`

**Deploy:**
```bash
gcloud compute ssh wikihub-prod --project=wikihub-prod --zone=us-east1-b \
  --command='cd /opt/wikihub-app && sudo git pull && sudo systemctl restart wikihub'
# If nginx config (deploy/nginx/wikihub.conf) or welcome.html changed:
gcloud compute ssh wikihub-prod --project=wikihub-prod --zone=us-east1-b \
  --command='sudo cp /opt/wikihub-app/deploy/nginx/wikihub.conf /etc/nginx/sites-enabled/wikihub \
    && sudo cp /opt/wikihub-app/deploy/static/welcome.html /var/www/wikihub-static/welcome.html \
    && sudo nginx -t && sudo systemctl reload nginx'
```

**Apply a SQL migration:**
```bash
gcloud compute scp migrations/FILE.sql wikihub-prod:/tmp/ --project=wikihub-prod --zone=us-east1-b
gcloud compute ssh wikihub-prod --project=wikihub-prod --zone=us-east1-b \
  --command='sudo -u postgres psql -d wikihub -f /tmp/FILE.sql'
```

**Secrets** are in `/opt/wikihub-app/.env` on the server (not in repo). Collaborator access keys are in `wikihub-dev-access/` (gitignored).

### Lightsail (legacy / staging — DO NOT deploy here for prod)

The AWS Lightsail instance `wikihub-dev` (`54.145.123.7`, `ssh -i ~/.ssh/wikihub-dev-key ubuntu@54.145.123.7`) hosted wikihub.md briefly (April–May 2026) and still runs a copy of the Flask app + Postgres. Its DB is **stale** (drifted after DNS was moved back to GCP on 2026-05-30). Treat it as a warm staging / failover box only; do NOT `git pull` here for production deploys. Migration headers in `migrations/*.sql` still reference this host — they were written when Lightsail was prod and are kept for historical context only.

## issue tracking (beads)

`bd` is the issue tracker. all bugs and features are tracked as beads.

```bash
bd list              # all issues (open + closed)
bd list --open       # open issues only
bd show wikihub-xxx  # details on a specific issue
bd close wikihub-xxx -r "reason"   # close with reason
bd create            # create new issue
```

when starting a batch of work, run `bd list` to see open issues. close beads as you fix them with `-r` explaining what was done.

**ticket-first rule:** always create a beads ticket before implementing a feature or fix. close the ticket when done. this is the project's workflow — no exceptions.

**recurring issues:** bugs that keep coming back despite being "fixed". this is the most important pattern in this repo.

how it works:
1. when a bug reappears after being fixed, tag it: `bd label add <id> recurring`
2. before working on code in a recurring-issue area, check: `bd list --label recurring`
3. after making changes in that area, explicitly verify the recurring issues aren't regressed
4. when fixing a recurring bug, add a regression test or comment in the code explaining why it breaks

current recurring issues:
- **wikihub-58c** (sidebar indentation) — child nesting depth breaks after sidebar CSS/template changes
- **wikihub-bnj** (right-hand sidebar disappearing) — TOC, graph, and contextual widgets vanish after reader.html changes. reader.html is fragile — always diff against the last known good state before committing.
- **wikihub-9c8j** (sidebar sort order) — items reorder unexpectedly on click. maintain stable sort.

**why this matters:** multiple agents work on this repo in parallel. agent A fixes the sidebar, agent B modifies the same template for a different feature and accidentally reverts agent A's fix. the recurring label is a canary — if you see it, be extra careful with that file.

## signing into the dev app for visual testing

Because the dev DB doesn't mirror production, use the magic-link flow to create a
fresh test account and log yourself (or agent-browser / chrome-devtools MCP) into
an authenticated session in one shot:

```bash
USER="themetest-$(date +%s)"
KEY=$(curl -s -X POST http://localhost:5100/api/v1/accounts \
  -H 'Content-Type: application/json' \
  -d "{\"username\":\"$USER\",\"password\":\"testpass12345\"}" \
  | python3 -c "import json,sys;print(json.load(sys.stdin)['api_key'])")
URL=$(curl -s -X POST http://localhost:5100/api/v1/auth/magic-link \
  -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"next":"/settings"}' | python3 -c "import json,sys;print(json.load(sys.stdin)['login_url'])")
echo "$URL"   # paste into the browser / navigate in chrome-devtools
```

For prod smoke tests, swap the server URL and use an existing account's password
or API key (jacobcole's key lives in 1Password — see
`~/.claude/projects/-Users-jacobcole-code-wikihub/memory/reference_wikihub_credentials.md`).

## verification: agent-browser is mandatory

**after making any UI or route change, verify it with `agent-browser` against the running dev server.** do not rely solely on e2e tests or curl. the user expects visual confirmation that the change works.

workflow:
1. start the dev server in tmux: `tmux new-session -d -s wikihub "source .venv/bin/activate && SECRET_KEY=dev DATABASE_URL=postgresql://localhost/wikihub REPOS_DIR=./repos ADMIN_TOKEN=devtoken flask --app wsgi.py run --port 5100 --debug"`
2. run e2e tests to catch regressions
3. use `agent-browser` to walk through the actual user flow:
   - `agent-browser open <url>` — open a page
   - `agent-browser snapshot` — read the DOM (find refs for elements)
   - `agent-browser fill <ref> "text"` — type into inputs
   - `agent-browser click <ref>` — click buttons/links
   - `agent-browser eval "js expression"` — check DOM state
   - `agent-browser screenshot /tmp/name.png` — take a screenshot, then `Read` it to visually inspect
4. screenshot the result and visually confirm it looks correct
5. after deploying to production, repeat the smoke test against `https://wikihub.md`

**do not skip agent-browser verification.** backend tests passing does not mean the UI works. the user will test in their browser and find the bug you missed.

## deploy checklist

see `docs/deploy.md` for full details. the short version:

1. `python3 tests/test_e2e.py` — all tests pass
2. `git status` — **every modified file is committed** (most common deploy failure is a missing file)
3. `git push origin main`
4. `gcloud compute ssh wikihub-prod --project=wikihub-prod --zone=us-east1-b --command='cd /opt/wikihub-app && sudo git pull && sudo systemctl restart wikihub'`
5. `curl -s -o /dev/null -w "%{http_code}" https://wikihub.md/` — must be 200, not 502
6. if 502, check logs: `gcloud compute ssh wikihub-prod --project=wikihub-prod --zone=us-east1-b --command='sudo journalctl -u wikihub --no-pager -n 30'`
7. agent-browser smoke test on production for the specific changes made

## agent instruction surfaces (keep in sync)

when changing agent-facing docs or setup instructions, ALL of these must be updated together:

| Surface | Location | What it serves |
|---------|----------|---------------|
| `/AGENTS.md` route | `app/routes/agent_surfaces.py:102` | Plain markdown agent setup (quick start, API, MCP) |
| `/llms.txt` route | `app/routes/agent_surfaces.py:41` | LLM-readable site index |
| `/llms-full.txt` route | `app/routes/agent_surfaces.py:75` | All public pages expanded |
| `/agents` HTML page | `app/templates/agents.html` | Rendered human-readable agent docs |
| `/.well-known/mcp/server-card.json` | `app/routes/agent_surfaces.py:205` | MCP server discovery card |
| `/.well-known/wikihub.json` | `app/routes/agent_surfaces.py:234` | Bootstrap manifest |
| `/@user/wiki/llms.txt` | `app/routes/agent_surfaces.py:247` | Per-wiki LLM index |
| Landing page | `app/templates/landing.html` | Homepage with setup instructions |
| `AGENTS.md` (repo) | `AGENTS.md` (this file) | Developer/agent instructions for codebase |
| `MCP_TOOLS` list | `app/routes/agent_surfaces.py:21` | Tool definitions for MCP endpoint |
| CLI README | `cli/README.md` | `wikihub-cli` usage docs |
| CLI subcommand registry | `cli/wikihub_cli/__main__.py` (`build_parser`) | Actual CLI surface — keep in sync with docs |

**rule:** if you add a new API endpoint or change auth flow, update ALL surfaces above.

## design system

obsidian + amber. see `.interface-design/system.md` for tokens. key points:
- warm blacks (#0f0e0c), not GitHub blues
- amber accent (#d4a04a), not blue
- `[[wikihub]]` logo with bracket signature
- borders only, no shadows
- link icon for unlisted (not eye)

## roadmap: agent onboarding (planned, not yet implemented)

The following design is the direction for how any portable agent (OpenClaw, Claude Code, custom) will integrate with WikiHub. Not yet built — listed here so any agent reading the repo learns the model.

### Three-layer model

Adopts the OpenClaw convention verbatim (162 community templates drop-in compatible). Cross-validated against Claude Code memory model, Letta core-memory blocks, ChatGPT Custom Instructions/Memory, and the ID-RAG paper (MIT, 2509.25299). See `~/memory/research/agent-context-structures-2026-04-23.md`.

A user's `@user/portable-self` wiki has this layout:

```
SOUL.md      # Tier 1 — agent identity (~300-500 tok). Stable across users.
USER.md      # Tier 1 — who the human is (~500-1500 tok). Preferences, role, focus.
AGENTS.md    # Tier 1 — operating procedures (~500-1500 tok). NOT named CLAUDE.md.
TOOLS.md     # Tier 1 — tool reach-for guide (~200-500 tok, optional)
MEMORY.md    # Tier 1 — auto-written learnings index (≤200 lines cap)

memory/
  YYYY-MM-DD.md     # Tier 3 — daily logs; today + yesterday auto-read,
                    #          older retrieved via memory_search
  topics/<topic>.md # Tier 3 — auto-written topic detail files
skills/<name>/
  SKILL.md          # Tier 2 — Anthropic's YAML-frontmatter skill spec.
                    #          Metadata always loaded; body on trigger.
  resources/...     # Tier 3 — bundled scripts/refs, read on demand
wiki/               # Tier 3 — RAG-retrievable pages (the bulk of WikiHub content)
```

Aggregate Tier 1 budget: **~3-8K tokens.** Per-file cap: 20K characters (mirrors OpenClaw).

**Why USER.md separate from SOUL.md:** OpenClaw and Letta both split these. Agent identity stays stable when the user changes; user facts can be edited without rewriting the soul. Don't merge them.

Spec: **wikihub-3r5q** (portable-self structure).

### Bootstrap pattern

A single connection string contains everything an agent needs:
```
https://wh_<key>@wikihub.md/
```
(basic-auth-style — preferred over query param because it doesn't leak via referrer or browser history)

Given that string, the agent makes ONE call to `GET /api/v1/me/bootstrap` and receives:

```json
{
  "user": { ... },
  "scope": { ... },
  "always_loaded": {
    "soul":   "<full SOUL.md>",
    "user":   "<full USER.md>",
    "agents": "<full AGENTS.md>",
    "tools":  "<full TOOLS.md or null>",
    "memory": "<MEMORY.md head — first 200 lines>"
  },
  "skills":    [ {"name": "...", "description": "...", "path": "..."} ],
  "wikis":     [ ... per-wiki summaries ... ],
  "discovery": { ... API entrypoints ... }
}
```

The agent stuffs `always_loaded.*` verbatim into its system prompt. Skills go in by metadata only; bodies are fetched via standard page reads when triggered. Wikis are RAG. Spec: **wikihub-4rel** (bootstrap-by-URL+key).

### Scoped keys (DM mode vs group mode)

Mental model: **main key = full access; other keys = restricted access to the same account.**

- A scoped child key is minted from a parent key via `POST /api/v1/keys/scoped` with: `label`, `max_visibility` ceiling (e.g. `public-edit` excludes private + unlisted), `wikis_allowlist` / `wikis_denylist`, `read_only`, `expires_at`
- Revoking the parent cascades to all children
- Audit-logged on every use; visible in /settings; individually revocable
- When a scoped key authenticates a browser session, the UI shows a persistent banner indicating restricted access (so a human never confuses it for their main session)
- Scope dimensions deliberately small: NO path globs, NO grandchildren

Spec: **wikihub-gzlt** (scoped/restricted API keys).

### Why this shape

- Wiki-as-config means the user edits one place (their wiki) to update agent behavior — no separate config file to learn
- Per-page visibility means the same `portable-self` wiki can be public OR scoped — agents see only what their key permits
- Framework-independent: any HTTP client can do this; no Claude/OpenAI/OpenClaw-specific bindings required
- Mirrors `CLAUDE.md` (always loaded) vs Claude skills (metadata + on-demand bodies), so agents that already understand that distinction map onto WikiHub trivially

### When changing this design

Update **all** of: this file, `~/memory/wikihub.md` (Mac Mini), the relevant ticket descriptions (gzlt/4rel/3r5q), and once routes ship: `/AGENTS.md` route, `/llms.txt`, `/agents` HTML, `/.well-known/wikihub.json`, landing page, MCP server tools list, CLI README. (Today only the first two are necessary because the routes don't yet describe this design.)

## Landing the Plane (Session Completion)

**When ending a work session**, you MUST complete ALL steps below. Work is NOT complete until `git push` succeeds.

**MANDATORY WORKFLOW:**

1. **File issues for remaining work** - Create issues for anything that needs follow-up
2. **Run quality gates** (if code changed) - Tests, linters, builds
3. **Update issue status** - Close finished work, update in-progress items
4. **PUSH TO REMOTE** - This is MANDATORY:
   ```bash
   git pull --rebase
   bd sync
   git push
   git status  # MUST show "up to date with origin"
   ```
5. **Clean up** - Clear stashes, prune remote branches
6. **Verify** - All changes committed AND pushed
7. **Hand off** - Provide context for next session

**CRITICAL RULES:**
- Work is NOT complete until `git push` succeeds
- NEVER stop before pushing - that leaves work stranded locally
- NEVER say "ready to push when you are" - YOU must push
- If push fails, resolve and retry until it succeeds
