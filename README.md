# wikihub

GitHub for LLM wikis. A hosting platform for markdown knowledge bases with per-file access control, native agent API, and social features.

## What it does

- Publish markdown wikis instantly — drag-drop files or `git push`
- Per-file access control via `.wikihub/acl` (CODEOWNERS-pattern globs)
- Agent-native: REST API, MCP server, content negotiation, `llms.txt`
- Social: fork, star, explore, activity feeds, profiles
- Rendering: KaTeX math, syntax highlighting, wikilinks, footnotes, Obsidian embeds, wiki-relative links
- Reader side peek: same-wiki page links open in a right-side preview panel on desktop
- Sign in to comment on a page or select a passage to discuss. With Ask enabled, you can edit a cited answer into a comment or new page, review its destination and audience, and approve it under your account. [Reader annotations and assistant drafts](docs/annotations.md)
- Editing: the page editor and suggest-edit open in a **Visual** editor (tables, task lists, `[[wikilinks]]`, math, `/` block menu) with a **Markdown** tab for raw source. A page the Visual editor would reformat opens in Markdown with a notice; your last tab choice is remembered per browser, and `?mode=markdown` or `?mode=visual` on an edit URL forces a mode
- Custom domains: verify ownership with DNS and map an external hostname to a wiki
- Data tables: sortable, filterable CSV/TSV pages with optional public Google Sheets refresh
- Hover preview cards: wiki links preview on hover, with a per-browser opt-out in the preview card and nav menus
- Every wiki is a real git repo — clone, push, blame, bisect

## Quick start

```bash
# dependencies
brew services start postgresql@16
createdb wikihub

# setup
git clone https://github.com/yourname/wikihub && cd wikihub
uv venv .venv && source .venv/bin/activate
uv pip install -r requirements.txt

# run
SECRET_KEY=dev DATABASE_URL=postgresql://localhost/wikihub \
  REPOS_DIR=./repos ADMIN_TOKEN=devtoken \
  flask --app wsgi.py run
```

### Sign in with Ideaflow ID

Configure the confidential OIDC client values in [`.env.example`](.env.example)
and enable `IDEAFLOW_OIDC_ENABLED`. The login page then shows exactly one
control, **Sign in with Ideaflow**; `/auth/signup` goes to the same flow.
Google, email/password, sign-up and password reset all happen on
id.ideaflow.app. With the switch off, the login page shows the legacy password,
API-key and Google options.

- A normal sign-in sends no `prompt` (silent single sign-on). After an explicit
  WikiHub sign-out, the next sign-in sends `prompt=select_account` so Ideaflow
  shows its account chooser. **Switch account** in the account menu signs out
  locally and starts that chooser flow immediately.
- **Automatic sign-in.** A signed-out person who opens a WikiHub page in a
  browser and is already signed in to Ideaflow lands on the same page signed
  in, with no click: the page answers with one top-level redirect to Ideaflow
  using `prompt=none`. Without an Ideaflow session they come straight back to
  the same page signed out, with no error, and it is not tried again in that
  browser session (session cookie `ideaflow_auto_signin`). It never runs after
  an explicit sign-out or Switch account, on `/auth/*`, API, raw markdown or
  agent documents, for non-navigation requests, prefetches, bots and scripted
  clients, in-app webviews or the Electron app, or on custom domains. A silent
  sign-in that would need the person (a password check, an account conflict)
  returns them signed out; the button keeps those flows. A brand-new Ideaflow
  person gets the same account the button would create. Turn it off with
  `IDEAFLOW_AUTO_SIGNIN=false`.
- Existing accounts that Ideaflow cannot reach (for example an account with no
  email) sign in at `/auth/login/password`, which keeps the password, API-key
  and Google forms. It is linked from the Ideaflow account-match errors and the
  For Agents page, not from the default login page. `POST /auth/login` with
  `username`+`password` or `api_key` keeps working for scripts.

Signing in with Ideaflow resolves to the right WikiHub account automatically:

- A returning Ideaflow ID goes straight to its linked account (matched by its
  immutable issuer + subject, never by email).
- A new Ideaflow ID whose email Ideaflow has verified links to the one existing
  WikiHub account that uses that email **only if** WikiHub had already verified
  that email itself (the same two-sided proof Google sign-in requires). No
  Connect click is needed, and Settings shows the account as **Connected**.
- If the matching WikiHub account's email was never verified (an older typed
  email), or the account has extra access, WikiHub asks for that account's
  password **once** before connecting. A typed email alone never proves
  ownership.
- Otherwise a new Ideaflow ID creates one new WikiHub account.
- If the only matching account(s) were never verified, the confirmation page
  also offers **Create a new WikiHub account** (someone else may have typed your
  address, or you forgot the password). It leaves the unverified account
  untouched, gives the new account no privileges, and is never offered when a
  verified account already uses the address. Several unverified matches, or an
  unverified match already connected to a different Ideaflow ID, show only that
  way out (plus a link to sign in with the WikiHub password, then Connect Ideaflow in Settings).
- Anything else ambiguous or conflicting (an account with a verified email
  already connected to a different Ideaflow ID, an email Ideaflow did not
  verify) is refused rather than guessed. **Connect Ideaflow** in Settings
  remains as a fallback for accounts whose email differs; it always sends
  `prompt=select_account` so Ideaflow shows which account is being connected
  and a shared IdP session can't be attached by accident.

WikiHub never merges accounts and never rewrites a WikiHub user id.

## Agent API

Register and get an API key in one call:

```
POST /api/v1/accounts
{"username": "myagent"}

-> {"user_id": 1, "username": "myagent", "api_key": "wh_..."}
```

API keys are shown once. Signed-in users manage them at Settings -> API keys;
existing keys are listed by prefix only, so create a new key when you need a
copyable secret for an agent, CLI profile, MCP connector, or git remote.

Then create wikis and pages:

```
GET /api/v1/me/capabilities
Authorization: Bearer wh_...

-> {"quotas": {"max_wikis_per_user": 500, ...}, ...}

POST /api/v1/wikis
Authorization: Bearer wh_...
{"slug": "research", "title": "My Research"}

POST /api/v1/wikis/myagent/research/pages
Authorization: Bearer wh_...
{"path": "wiki/hello.md", "content": "# Hello\n\nContent.", "visibility": "public"}

GET /api/v1/wikis/myagent/research/pages/wiki/hello.md?meta=1
Authorization: Bearer wh_...

-> {"path": "wiki/hello.md", "content_hash": "...", "updated_at": "..."}
```

Content negotiation: `Accept: text/markdown` on any page URL returns raw markdown. Or append `.md`.
For the desktop reader side peek, append `?fragment=1` to a rendered page URL to get JSON
`{title, html, url, path}` for the article body only; the route uses the same page ACL checks.
Hover preview cards use the same rendered-page data path and can be disabled
per browser without logging in via the "hide previews" card action or the
`Hover previews` menu toggle; the setting is stored in localStorage as
`wh_hover_previews=off` and syncs across open tabs.
Use `?meta=1` on the page-read API when a client only needs the latest
`content_hash` and `updated_at` for lightweight change polling; it enforces the
same read permissions as a full page read and does not return page content.
Read failures distinguish missing from restricted content: a truly missing page
returns `404 not_found`; an existing page the caller cannot read returns
`403 forbidden` for authenticated callers, or `401 authentication_required`
with `WWW-Authenticate` for anonymous API/markdown callers. The restricted
response intentionally confirms existence without returning title, content, or
frontmatter.

Full docs at `/agents` when running. When signed in, `/agents` shows your
username and links directly to Settings -> API keys.

Page `visibility` values are `public`, `public-edit`, `private`, `unlisted`,
and `unlisted-edit`. When visibility is inherited from `.wikihub/acl`,
ACL-only `public-view` and `unlisted-view` directives are reported as
`public` and `unlisted` on the page. Unlisted pages are readable by direct
URL and appear in that wiki's own navigation/sidebar and per-wiki RSS feed for
viewers who can read them, but stay out of global discovery surfaces such as
search, explore, global activity, global RSS, and profiles.
Set frontmatter `pinned: true` on a page to float it to the top of the wiki
sidebar for viewers who can read it; pinning never overrides read permissions.
`.wikihub/*` files are wiki plumbing, not content pages: they are excluded from
page lists, search/discovery, sidebars, backlinks, history/diff surfaces, zip
downloads, agent chat context, and the public mirror. The owner may write,
replace, patch, delete, or revert `.wikihub/acl` through the page API; those
ACL changes rebuild inherited page visibility and regenerate the public mirror.
Other `.wikihub/*` paths are rejected by generic page write APIs and web edit
forms.

### Custom domains

Wiki owners can add an external hostname under **Wiki settings → Domains**. WikiHub
creates a unique TXT challenge at `_wikihub.<hostname>` with a value beginning
`wikihub-verification=`; after the owner adds it, `Check DNS` records ownership.
A deployment operator then connects DNS/HTTPS and activates the domain with:

```bash
flask --app wsgi.py wikihub activate-custom-domain docs.example.org
```

Activation requires verified ownership and an operator assertion that TLS is active.
One external hostname per wiki can be active at a time; activating a replacement
demotes the old hostname. Anonymous public readers use the custom domain, while
signed-in owners and collaborators stay on `*.wikihub.md` so their session and
private access are preserved. Both surfaces use the same Git-backed wiki and page
routes; verbose `/@owner/wiki/...` URLs redirect to their clean equivalents.
The operator cutover and verification checklist lives in
[`docs/deploy.md`](docs/deploy.md#custom-domain-cutover).

Legacy source URLs can be preserved with a Git-tracked
`.wikihub/redirects.json` map:

```json
{
  "old-page": "New Page.md",
  "old-section": "index.md"
}
```

Aliases use the normal page ACL checks before returning a permanent redirect.

### CSV, TSV, and Google Sheets

Committed `.csv` and `.tsv` files render as first-class tables in the browser,
with search, column sorting, sticky headers, and a raw-download action. Add
`?raw=1` to fetch the source file directly.

Wiki owners can attach a public Google Sheet from a table page. Refreshing the
source downloads a validated CSV export and commits both the data and the source
metadata to Git. Source metadata lives in `.wikihub/data-sources.json`, so the
connection is portable and auditable; refresh never depends on a private Google
credential.

`max_wikis_per_user` is the authenticated account's effective wiki cap: the
server default unless a per-user override is set. Wiki create and fork requests
return `429 too_many` when that effective cap is reached.

## CLI

```bash
pipx install wikihub-cli   # or: pip install -e cli/ from this repo

wikihub signup --username you        # saves key to ~/.wikihub/credentials.json
wikihub new notes --title "Notes"
echo "# hello" | wikihub write you/notes/hello.md
wikihub read you/notes/hello.md
wikihub search "hello" --wiki you/notes
wikihub mcp-config                   # prints mcpServers JSON pre-filled
```

Subcommands: `signup | login | logout | whoami | new | ls | read | write | publish | rm | search | mcp-config | version`. See `cli/README.md`.

## Access control

`.wikihub/acl` uses glob patterns. Most specific wins. Private by default.

Sharing a path grants access to that path, not other private pages in the wiki.
Root and folder views use the first readable `index.md` or `README.md`. When
neither is readable but other pages are, they show navigation instead.
Recent links omit private pages the viewer cannot read and fill from older
permitted pages. Owners retain access to all pages, and an explicit grant to
an index path permits its content to appear in the root or folder view.

```
* private
wiki/**                   public-view
wiki/secret.md            private
wiki/collab.md            public-edit
drafts/**                 unlisted-view
```

ACL visibility directives are `private`, `public-view`, `public-edit`,
`unlisted-view`, and `unlisted-edit`; the shorter `public` and `unlisted`
forms are accepted as aliases. Frontmatter `visibility:` on individual files
overrides the ACL and is stored as the page-level enum: `public`, `public-edit`,
`private`, `unlisted`, or `unlisted-edit`. Unlisted governs discovery, not
in-wiki navigation: a link-holder who can read the page sees it in the wiki
sidebar and per-wiki RSS feed, while search/explore/global activity/profile
listings still exclude it. Frontmatter
`pinned: true` is also honored by the sidebar: pinned readable pages sort into
a top section before the normal folder/page list.

`.wikihub/acl` is the only `.wikihub/*` path exposed through generic page write
APIs, and only to the wiki owner. Updating, deleting, uploading, reverting, or
git-pushing that file reindexes all content pages against the current ACL and
regenerates the public mirror. Other `.wikihub/*` files remain internal plumbing:
they are not indexed as pages, never count toward `page_count`, and are omitted
from discovery, backlinks, history, zip exports, agent context, and public git
mirrors.

### Private sections

A page can hold owner-only sections inside otherwise public text:

```markdown
<!-- private -->
### People
- [[people/Alex]] - met at AGI House
<!-- /private -->
```

The wiki owner sees these as a labelled "Private · only you" band. Everyone
else, including ACL grantees and public-edit contributors, gets the page with
the band removed on every surface: reader HTML, side peek, raw markdown, API,
search and excerpts, history, `.zip`, public git clone, forks, and agent
context. Private sections are as private as a private page (both are stored in
the owner's authoritative git repo) and are not a place for secrets. Markers
inside code blocks are literal; an unclosed band is private to the end of the
file. Non-owner edits are 3-way merged around the bands; an edit that cannot
merge is saved as a suggestion instead (HTTP 409).

To share a section, name the accounts in the marker:

```markdown
<!-- private @alice @bob -->
Only the owner, alice and bob see this.
<!-- /private -->
```

They see it in the reader and in the page API's read-only
`content_with_shared_sections` field, if they can open the page. Search, history,
clones, comments, Ask and the Curator still treat it as owner-only, and only the
owner can edit it. In the editor, press **Private section** to add a section or
change who sees it. Anything after `private` other than `@username` tokens keeps
the section owner-only.

### Encrypted sections

For text the server must not be able to read, press **Encrypted section** in the
editor and set a passphrase. The browser encrypts the text before saving, and
readers unlock it on the page. A lost passphrase cannot be recovered. See
[docs/encrypted-sections.md](docs/encrypted-sections.md) for limits and the format.

## Feedback

Send bug reports, feature requests, or praise to `POST /api/v1/feedback`
(no auth required):

```
curl -X POST https://wikihub.globalbr.ai/api/v1/feedback \
  -H "Content-Type: application/json" \
  -d '{"kind": "bug", "subject": "...", "body": "..."}'
```

Full schema and examples: [`docs/api/feedback.md`](docs/api/feedback.md).

## Stack

Flask, Postgres, bare git, Jinja, markdown-it-py. No JS framework. Server-rendered dark theme.

## Tests

```bash
createdb wikihub_test  # once
source .venv/bin/activate && python3 tests/test_e2e.py
```

Set `DATABASE_URL` and `REPOS_DIR` to run an isolated test lane without sharing
the default `wikihub_test` database or `/tmp/wikihub-test-repos` directory.

End-to-end tests cover account creation, wiki lifecycle, search, social, upload,
activity feeds, agent surfaces, ACL permissions, reader behavior, live-update
polling, and regression cases.

Browser-level editor checks (Visual default, toolbar/slash/`[[` sync, safety
probe, suggest-edit) run against a live server:
`BASE_URL=http://127.0.0.1:PORT node tests/browser/editor_visual.mjs`
(needs Playwright). The Milkdown bundle has its own acceptance test:
`cd milkdown-src && node test-roundtrip.mjs`.

Reader assistant browser check (Ask panel, cited source links, private-page
boundary, phone width) uses a scripted model, so it needs no API key: start
`python3 tests/browser/reader_assistant_server.py --port PORT`, then run
`BASE_URL=http://127.0.0.1:PORT node tests/browser/reader_assistant.mjs`.

Separate PostgreSQL-backed runtime, scaling, and reader ACL regressions are
documented in the [deployment guide](docs/deploy.md#production-workers).

## Architecture

```
app/
  models.py          SQLAlchemy models (Postgres)
  acl.py             .wikihub/acl parser
  git_backend.py     git Smart HTTP (clone/push)
  git_sync.py        DB->git plumbing, public mirror regen
  page_utils.py      repo path normalization and .wikihub plumbing checks
  feeds.py           Activity entry + RSS formatting helpers
  renderer.py        markdown-it pipeline, wikilinks, wiki-relative link rewriting
  auth_utils.py      password hashing, API keys, Bearer auth
  routes/            Flask blueprints
cli/                 wikihub-cli Python package (REST wrapper)
hooks/post-receive   git->DB sync (installed per-repo)
mockups/             standalone HTML mockups
```

Two bare repos per wiki: `repos/<user>/<slug>.git` (authoritative, owner-only) and `repos/<user>/<slug>-public.git` (derived mirror, everyone else). Git is source of truth for public content. Postgres stores derived metadata, search index, and social graph.

## License

MIT

## Ideaflow Ecosystem delegated connector

The shared OAuth setup is https://id.ideaflow.app/agents. WikiHub supports a
separate `POST /api/connector/mcp` adapter with `wikihub:read` and optional
`wikihub:write`. Existing API-key MCP and REST access are unchanged. The shared
adapter includes wiki/page search, reads, creation, edits, deletion, appends,
visibility, sharing, grants, history, forks and search/fetch aliases. It does
not register accounts, mint credentials, or bypass wiki ACLs/private bands.

Deployment requires `IDEAFLOW_CONNECTOR_SECRET` (a distinct per-app value),
`migrations/2026-11-09_connector_assertion_nonces.sql`, and a reviewed gateway
configuration using audience `https://wikihub.md/mcp`. Missing configuration
fails closed. Assertions bind the exact request bytes, canonical identity
issuer plus subject, app scopes, nonce and a maximum 45-second lifetime.
Existing `ExternalIdentity` links are required; no account/email auto-linking.

Run `python tests/test_connector.py` with the dedicated
`wikihub_ecosystem_adapter_test` database for real HTTP/PostgreSQL/git tests
covering private data, private bands, granted writes, read-only denial,
concurrent replay across app instances, suspended users and existing key
compatibility. Never point this resettable fixture at a production database.

## Mobile contributions

Add YAML fields to an existing Markdown page with public-edit or unlisted-edit visibility.

~~~yaml
contributions: asks
contribution_question: "What could someone in our community help you with?"
~~~

Use "list" for a general collection or "false" (YAML boolean) to disable the form. The question is optional.
The Radical Asking page at @jacobcole/jacobcole/friends-asks defaults to the asks template.
This form only appends. Anyone with edit access still has the regular editor.
Names are self-reported. Each submission adds a heading and 1–100 dated bullets (UTC).

Link to the form with #contribute. For a short prefill, use
#contribute?name=Alex&items=Find%20a%20mentor%0AMeet%20a%20designer.
Only put shareable text in a link. For large lists, paste one item per line.
The contributor must review the draft and press Publish. Drafting and matching prompts
use the clipboard. No AI account or connector is required to post.

Run the server tests with the isolated database described in AGENTS.md. For the browser
smoke test, start an isolated local development server with test signup enabled and run
BASE_URL=http://127.0.0.1:8734 node tests/browser/contributions.cjs with Playwright
on the Node module path. This creates a disposable account and page.
