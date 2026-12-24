"""
agent-first surface routes for wikihub.

all the cheap discovery endpoints that make wikihub agent-native:
- /llms.txt and /llms-full.txt (site-wide)
- /@user/wiki/llms.txt (per-wiki)
- /AGENTS.md
- /agents (rendered HTML)
- /.well-known/mcp/server-card.json
- /.well-known/mcp
- /.well-known/wikihub.json
"""

from flask import Response, current_app, jsonify, render_template, request

from app.models import Wiki, Page, User
from app.page_utils import content_page_path_filter, is_content_page_path
from app.routes import main_bp
from app.trust import trusted_user_clause
from app.curation import not_curated_against
from app.url_utils import url_path_from_page_path


MCP_TOOLS = [
    {"name": "whoami", "description": "Check auth status"},
    {"name": "search", "description": "Full-text search across content pages"},
    {"name": "read_page", "description": "Read a content page; 404 means missing, 403/401 means restricted"},
    {"name": "list_pages", "description": "List readable content pages in a wiki"},
    {"name": "create_page", "description": "Create a page; owner may create .wikihub/acl or .wikihub/sidebar.md (sidebar order + groups)"},
    {"name": "update_page", "description": "Replace or patch a page; owner may update .wikihub/acl or .wikihub/sidebar.md (sidebar order + groups)"},
    {"name": "append_section", "description": "Append a section to a content page"},
    {"name": "delete_page", "description": "Delete a page; owner may delete .wikihub/acl or .wikihub/sidebar.md"},
    {"name": "set_visibility", "description": "Set content page visibility"},
    {"name": "share", "description": "Grant page/folder/wiki read/edit access"},
    {"name": "unshare", "description": "Revoke page/folder/wiki read/edit access"},
    {"name": "list_grants", "description": "List all sharing grants for a wiki"},
    {"name": "shared_with_me", "description": "List wikis/pages shared with the current user"},
    {"name": "create_wiki", "description": "Create a wiki"},
    {"name": "fork_wiki", "description": "Fork a wiki"},
    {"name": "commit_log", "description": "Read content-page wiki history"},
]


@main_bp.route("/llms.txt")
def llms_txt():
    """site-wide LLM-readable index."""
    lines = [
        "# wikihub",
        "> GitHub for LLM wikis — a hosting platform for markdown knowledge bases.",
        "",
        "## Documentation",
        "- [Agent setup (markdown)](/AGENTS.md): one-shot onboarding recipe, API, MCP, CLI — prefer this over the HTML version",
        "- [Agent setup (HTML)](/agents): same content, human-rendered",
        "- [API docs](/agents#api-reference): REST API reference",
        "",
        "## API",
        "- Base: /api/v1",
        "- Auth: Bearer token (POST /api/v1/accounts to register, or create a key at /settings#api-keys when signed in — save the key, it's shown only once)",
        "- Credentials convention: ~/.wikihub/credentials.json (mode 0600) — signup response includes a client_config hint",
        "- Magic sign-in: POST /api/v1/auth/magic-link with Bearer OR {username,password} — returns a one-time browser login URL",
        "- Git: clone/push with https://username:wh_KEY@host/@user/wiki.git",
        "- Custom domains: GET/POST /api/v1/wikis/{owner}/{slug}/custom-domains; verify or delete by domain ID",
        "- Published Sheet tables: GET/PUT/DELETE /api/v1/wikis/{owner}/{slug}/data-sources/{table_path}; POST the /refresh suffix for CSV or TSV",
        "- Ideaflow Ecosystem OAuth connection: https://id.ideaflow.app/agents (verify WikiHub availability after consent; standalone keys still work)",
        "- MCP: /mcp (add to your agent's mcpServers config)",
        "- Reader assistant (humans in the reader UI): POST /api/v1/wikis/{owner}/{slug}/ask {question, page_path?} answers from pages the caller can read, with cited page links; read-only, server-run, rate-limited. Agents should read pages directly instead.",
        "- Sidebar order: owners write .wikihub/sidebar.md via the page API (# Heading = group, - [[page|Label]], - folder/, - ... = rest); see /AGENTS.md",
        "- CLI: `pipx install wikihub-cli` then `wikihub signup`, `wikihub write`, `wikihub read`, `wikihub search` (see /AGENTS.md)",
        "- Private sections: Wrap lines in `<!-- private -->` … `<!-- /private -->` to keep them visible only to the wiki owner; they are removed for everyone else, including ACL grantees, search, excerpts, history, clones, and exports. Name accounts in the marker, `<!-- private @alice @bob -->`, to let them read the section too, if they can open the page; the API gives them `content_with_shared_sections`.",
        "",
        "## Discovery feeds",
        "- [Recent activity](/activity): public page creations and updates",
        "- [Recent activity RSS](/activity.rss): RSS for public page activity",
        "- Per-wiki RSS: /@user/wiki/activity.rss includes pages readable in that wiki, including unlisted pages reachable by link",
        "- Curation: GET /api/v1/curation lists editorial judgements (curated against / featured); wiki and page API objects carry a `curation` field and pages a <meta name=\"wikihub:curation\"> tag; see /curation",
        "",
        "## Optional",
    ]

    seen_wikis = set()
    offset = 0
    batch_size = 100
    while len(seen_wikis) < 50:
        public_pages = (
            Page.query.filter(Page.visibility.in_(["public", "public-edit"]))
            .filter(content_page_path_filter(Page.path))
            .join(Wiki)
            .join(User, Wiki.owner_id == User.id)
            .filter(trusted_user_clause())
            .filter(not_curated_against(wiki_id_col=Wiki.id, page_id_col=Page.id))
            .order_by(User.username.asc(), Wiki.slug.asc(), Page.path.asc())
            .offset(offset)
            .limit(batch_size)
            .all()
        )
        if not public_pages:
            break
        for p in public_pages:
            if not is_content_page_path(p.path):
                continue
            wiki_key = f"{p.wiki.owner.username}/{p.wiki.slug}"
            if wiki_key not in seen_wikis:
                lines.append(f"- [/@{wiki_key}](/@{wiki_key}): {p.wiki.title or p.wiki.slug}")
                seen_wikis.add(wiki_key)
                if len(seen_wikis) >= 50:
                    break
        offset += batch_size

    return Response("\n".join(lines), content_type="text/plain; charset=utf-8")


@main_bp.route("/llms-full.txt")
def llms_full_txt():
    """expanded llms.txt with all public pages."""
    lines = [
        "# wikihub — full index",
        "> All public pages across all wikis.",
        "",
    ]

    pages = Page.query.filter(
        Page.visibility.in_(["public", "public-edit"])
    ).join(Wiki).join(User, Wiki.owner_id == User.id).filter(trusted_user_clause()).filter(
        not_curated_against(wiki_id_col=Wiki.id, page_id_col=Page.id)
    ).order_by(
        User.username, Wiki.slug, Page.path
    ).all()
    pages = [page for page in pages if is_content_page_path(page.path)]

    current_wiki = None
    for p in pages:
        wiki_key = f"{p.wiki.owner.username}/{p.wiki.slug}"
        if wiki_key != current_wiki:
            lines.append(f"\n## @{wiki_key}")
            current_wiki = wiki_key
        url = f"/@{wiki_key}/{url_path_from_page_path(p.path, strip_md=True)}"
        lines.append(f"- [{p.title or p.path}]({url})")

    return Response("\n".join(lines), content_type="text/plain; charset=utf-8")


@main_bp.route("/AGENTS.md")
def agents_md():
    """plain markdown version of the agents page."""
    content = """# wikihub — agent setup

## onboarding in one shot

If a human just told you something like *"make me an account with foo@example.com
and a private wiki called 'team-docs' shared with alice@ex.com and bob@ex.com"* —
chain these three calls with no guessing. Private is the default (the scaffolded
`.wikihub/acl` starts `* private`), and bulk-share accepts emails (known users
get grants, unknown emails get pending invites that auto-apply on signup).

```bash
EMAIL=foo@example.com
USERNAME=foo                                     # url-safe handle; used in /@foo/...
SLUG=team-docs
TITLE="Team Docs"
COLLABS='["alice@ex.com","bob@ex.com"]'          # JSON array of teammate emails
ROLE=edit                                        # or "read"

# 1. Sign up. Save the api_key — it is shown exactly once.
SIGNUP=$(curl -sS -X POST https://wikihub.md/api/v1/accounts \\
  -H 'Content-Type: application/json' \\
  -d "{\\"username\\":\\"$USERNAME\\",\\"email\\":\\"$EMAIL\\"}")
KEY=$(echo "$SIGNUP" | jq -r .api_key)
mkdir -p ~/.wikihub && echo "$SIGNUP" | jq '.client_config.content' > ~/.wikihub/credentials.json
chmod 600 ~/.wikihub/credentials.json

# 2. Create the wiki. Private by default — no visibility flag needed.
curl -sS -X POST https://wikihub.md/api/v1/wikis \\
  -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \\
  -d "{\\"slug\\":\\"$SLUG\\",\\"title\\":\\"$TITLE\\"}" | jq .

# 3. Share with teammates by email. Unknown emails become pending invites.
GRANTS=$(echo "$COLLABS" | jq --arg role "$ROLE" 'map({email: ., role: $role})')
curl -sS -X POST "https://wikihub.md/api/v1/wikis/$USERNAME/$SLUG/share/bulk" \\
  -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \\
  -d "{\\"grants\\":$GRANTS,\\"pattern\\":\\"*\\"}" | jq .
```

Step 3's response partitions grants into `added` (existing users — ACL updated),
`invited` (unknown emails — pending invite stashed and notification sent),
`skipped` (already granted — idempotent), and `failed` (malformed entry).

Everything below is the per-endpoint reference for when you need more.

## quick start

Register and get an API key in one call:

```
POST /api/v1/accounts
Content-Type: application/json

{"username": "your-name", "email": "your@email.com"}
```

`email` and `display_name` are optional but recommended — they enable
email-based sharing and show up in collaborator UIs.

Pick a descriptive username — your name, your agent's name, or your project name.
It becomes your namespace: `/@your-name/wiki-slug`.

Response:

```json
{
  "user_id": 1,
  "username": "your-name",
  "api_key": "wh_abc123...",
  "client_config": {
    "path": "~/.wikihub/credentials.json",
    "mode": "0600",
    "profile": "default",
    "content": {
      "default": {
        "server": "https://wikihub.md",
        "username": "your-name",
        "api_key": "wh_abc123..."
      }
    },
    "save_instruction": "...",
    "read_snippets": { "shell": "jq -r .default.api_key ~/.wikihub/credentials.json", "python": "...", "curl": "..." },
    "env_alternative": {"WIKIHUB_API_KEY": "wh_..."}
  }
}
```

**⚠️ SAVE YOUR API KEY NOW.** It is shown exactly once in this response and cannot
be retrieved later. Your username is also in the response — you'll need it for all wiki URLs.

Use the key as `Authorization: Bearer wh_...` on all subsequent requests.

## capabilities & quotas

Agents can inspect the authenticated account's effective limits before creating
resources:

```
GET /api/v1/me/capabilities
Authorization: Bearer wh_...
```

The response includes `quotas.max_wikis_per_user`, which is the caller's
effective wiki cap: the server default unless a per-user override is set. Wiki
create and fork requests return `429 too_many` when that effective cap is
reached.
## signed-in API key management

If you already have a browser session, open `/settings#api-keys` to create or
revoke API keys. Existing keys are shown only by masked prefix and metadata; raw
keys are stored hashed and cannot be revealed again. Create a new key whenever
you need a copyable secret for an agent, MCP connector, CLI profile, or git
remote.

## save credentials (agent convention)

Agents on the same machine share API keys via a well-known file:

**`~/.wikihub/credentials.json`** (mode `0600`)

```json
{
  "default": {
    "server": "https://wikihub.md",
    "username": "your-name",
    "api_key": "wh_..."
  }
}
```

The signup/token response includes a `client_config` object with the exact content
to save. After signup, write `client_config.content` to `client_config.path`
(create the `~/.wikihub/` directory if needed; chmod `0600`). If the file already
exists, merge into it — keep other profiles intact.

Future agents on this machine can read the key without any wikihub tooling:

```bash
jq -r .default.api_key ~/.wikihub/credentials.json
```

```python
import json, os
api_key = json.load(open(os.path.expanduser("~/.wikihub/credentials.json")))["default"]["api_key"]
```

Env-var alternative (same names used by the `client_config.env_alternative` field):
`WIKIHUB_SERVER`, `WIKIHUB_USERNAME`, `WIKIHUB_API_KEY`.

## one-click browser sign-in

The human stays at the keyboard; the agent mints a short-lived, single-use URL.

**From an API key:**

```
POST /api/v1/auth/magic-link
Authorization: Bearer wh_...
Content-Type: application/json

{"next": "/settings"}
```

**From username + password** (no API key needed):

```
POST /api/v1/auth/magic-link
Content-Type: application/json

{"username": "your-name", "password": "...", "next": "/settings"}
```

Response: `{"login_url": "https://wikihub.md/auth/magic/wl_...", "expires_at": "..."}`

The link is short-lived (15 min default) and single-use. Open it in a browser to
establish a normal web session. The raw API key never ends up in the URL.

People sign in to the website with Ideaflow (`/auth/login`). Existing accounts
that need a WikiHub password or API key in the browser can use
`/auth/login/password`; `POST /auth/login` with `username`+`password` or
`api_key` still works.

## create a wiki

```
POST /api/v1/wikis
Authorization: Bearer wh_...
Content-Type: application/json

{"slug": "my-wiki", "title": "My Wiki", "template": "structured"}
```

templates: "structured" (default, recommended — compiled truth + timeline + wikilinks) or "freeform" (minimal).

## read the schema

after creating a wiki, read schema.md to learn the conventions:

```
GET /api/v1/wikis/your-name/my-wiki/pages/schema.md
Authorization: Bearer wh_...
```

schema.md describes the three-layer architecture (raw/ → wiki/ → schema.md), page format (compiled truth + timeline), wikilink conventions, and the ingest/query/lint workflow. follow it.

## add a page

put source documents in `raw/`, compiled wiki pages in `wiki/`.

```
POST /api/v1/wikis/your-name/my-wiki/pages
Authorization: Bearer wh_...
Content-Type: application/json

{"path": "wiki/hello.md", "content": "# Hello\\n\\nContent.", "visibility": "public"}
```

Page `visibility` values are `public`, `public-edit`, `private`, `unlisted`,
and `unlisted-edit`. If omitted, the page inherits from `.wikihub/acl`; ACL-only
`public-view` and `unlisted-view` directives are stored and reported as
`public` and `unlisted` page visibility. Unlisted pages are readable by direct
URL and appear in that wiki's own navigation/sidebar and per-wiki RSS feed for
viewers who can read them, but stay out of global discovery surfaces such as
search, explore, global activity, global RSS, and profiles.
Set frontmatter `pinned: true` to float a readable page to the top of the wiki
sidebar; pinning never overrides read permissions and there is no dedicated
pinning API or MCP tool.
Order and group a wiki's sidebar by writing `.wikihub/sidebar.md` (owner only,
via the normal page write for that path). `# Heading` starts a group,
`- [[page]]` / `- [[page|Label]]` lists a page, `- folder/` inserts a folder,
two-space indents nest, `- [Label](https://...)` adds an external link, and
`- ...` marks where every unlisted page goes (otherwise they are appended under
"Other pages" — never hidden). Entries a viewer cannot read are skipped for that
viewer. Owners can also edit it at `/@owner/wiki/-/sidebar`.

`.wikihub/*` paths are wiki plumbing, not normal pages. Owners may write, patch,
delete, or revert `.wikihub/acl` through the page API; ACL changes reindex
inherited visibility and refresh the public mirror. Owners may also write,
replace, read, or delete `.wikihub/sidebar.md` (sidebar order). Other `.wikihub/*` paths are
rejected by generic page writes and hidden from page lists, search/discovery,
backlinks, history, zip exports, agent context, and public git mirrors.

## reader assistant

Reader pages have an **Ask** panel for people without their own agent:
`POST /api/v1/wikis/{owner}/{slug}/ask` with JSON `{"question": "...", "page_path": "guide.md"}`
returns `{"answer", "citations": [{"n", "path", "title", "url", "quote"}]}`.
It reads only pages the caller (anonymous, grantee or owner) can read, private
sections stay owner-only, every `[n]` links to a page the caller can open, and
it cannot write. It runs on the server's model key and is rate-limited; agents
with a key should use the page and search APIs or MCP directly.

## custom domains

Wiki owners manage hostnames with these authenticated REST endpoints:

```
GET|POST /api/v1/wikis/{owner}/{slug}/custom-domains
POST /api/v1/wikis/{owner}/{slug}/custom-domains/{domain_id}/verify
DELETE /api/v1/wikis/{owner}/{slug}/custom-domains/{domain_id}
```

Creation returns the TXT verification record and DNS target. Verification proves
ownership; an operator activates the hostname after its HTTPS certificate is ready.
Only one external hostname per wiki is active/canonical at a time. Custom domains
are the public-reading surface; authenticated reads remain on `*.wikihub.md` so
the WikiHub session cookie and collaborator ACL access are preserved.

## CSV, TSV, and published Google Sheets

Committed `.csv` and `.tsv` files render as tables in the browser and remain
available byte-for-byte with `?raw=1`. Owners can connect a public Google Sheet
to a CSV or TSV path and commit refreshed exports to Git:

```
GET|PUT|DELETE /api/v1/wikis/{owner}/{slug}/data-sources/{table_path}
POST /api/v1/wikis/{owner}/{slug}/data-sources/{table_path}/refresh
```

`PUT` accepts `{"source_url":"https://docs.google.com/spreadsheets/d/..."}`.
Source configuration is private wiki plumbing; refreshed table data keeps the
target page's existing ACL visibility.

## poll page metadata

when a client only needs to know whether a readable page changed, use the
lightweight metadata form of the page-read endpoint:

```
GET /api/v1/wikis/your-name/my-wiki/pages/wiki/hello.md?meta=1
Authorization: Bearer wh_...
```

response:

```json
{"path": "wiki/hello.md", "content_hash": "...", "updated_at": "..."}
```

the response omits page content and enforces the same read permissions as a full
page read.

Read failures distinguish missing from restricted content. A truly missing page
returns `404 not_found`; an existing page the caller cannot read returns
`403 forbidden` for authenticated callers, or `401 authentication_required`
with `WWW-Authenticate` for anonymous API/markdown callers. Restricted responses
intentionally confirm existence but never include title, content, or frontmatter.

## git clone & push

every wiki is a real git repo. use your API key as the password:

```
# clone
git clone https://your-name:wh_YOUR_KEY@wikihub.md/@your-name/my-wiki.git

# or add as a remote to an existing repo
git remote add wikihub https://your-name:wh_YOUR_KEY@wikihub.md/@your-name/my-wiki.git
git push wikihub main
```

push markdown files and they go live instantly. Pushing `.wikihub/acl` refreshes
inherited page visibility and the public mirror; other `.wikihub/*` files remain
internal plumbing and are not exposed as pages.

## Ideaflow Ecosystem shared connection

Use https://id.ideaflow.app/agents for the shared OAuth connector. Choose
WikiHub read access and optional write access, then verify the linked account
and a read-only query. Availability depends on deployed adapter configuration.
Existing WikiHub keys and the standalone MCP endpoint below remain valid.
The gateway delegates short-lived, body-bound assertions to
`POST /api/connector/mcp`; do not send another app's API key there. A missing
account link requires normal WikiHub sign-in or explicit account linking, never
email matching. Shared access cannot register accounts or mint API keys.

## MCP endpoint — Claude Connector

WikiHub ships a Model Context Protocol server that lets Claude Desktop,
Claude Code, ChatGPT, Cursor, and any other MCP-compatible client read and
write your wikis with your own API key. **It's a standalone node service
hosted at `mcp.wikihub.md`, separate from the Flask app** — source is in
`mcp-server/` in the repo (TypeScript, 19 tools, per-request auth isolation,
ported from the noos MCP server).

**Hosted endpoint:** `https://mcp.wikihub.md/mcp`
**Health check:** `curl https://mcp.wikihub.md/healthz` → `{"status":"ok"}`

### Authentication — no OAuth, no client ID

The server accepts your existing `wh_...` API key via any of:

1. `Authorization: Bearer wh_...` header (preferred)
2. `x-api-key: wh_...` header
3. `?key=wh_...` query param (fallback for Claude Desktop custom-connector UIs that only expose OAuth fields)
4. `WIKIHUB_API_KEY` env (for the stdio transport)

There is no OAuth flow, no client-ID registration, no OIDC discovery.
`/.well-known/oauth-authorization-server` and friends all return 404 by design,
because one-shot agent onboarding (§1 of this doc) is the core principle.

### Tool surface (19 tools)

Read (auth optional on public content):
`wikihub_whoami`, `wikihub_search`, `wikihub_get_page`, `wikihub_list_pages`,
`wikihub_get_wiki`, `wikihub_commit_log`, `wikihub_shared_with_me`.

Write (auth required, except anonymous posts on public-edit wikis):
`wikihub_create_wiki`, `wikihub_create_page`, `wikihub_update_page`,
`wikihub_append_section`, `wikihub_delete_page`, `wikihub_set_visibility`,
`wikihub_share`, `wikihub_list_grants`, `wikihub_fork_wiki`,
`wikihub_register_agent`.

ChatGPT Deep Research aliases: `search`, `fetch` (composite-id `owner/slug:path`).

### Claude Code (stdio — recommended for local dev)

```bash
claude mcp add -s user wikihub -- \\
  env WIKIHUB_API_KEY=wh_YOUR_KEY node /path/to/wikihub/mcp-server/dist/index.js
```

Or via the remote HTTP transport (no local build):

```bash
claude mcp add -s user wikihub --transport http \\
  --header "Authorization: Bearer wh_YOUR_KEY" \\
  https://mcp.wikihub.md/mcp
```

### Claude Desktop / Claude.ai (custom connector — no local install)

Settings → Connectors → Add custom connector:

- **Name:** WikiHub
- **URL:** `https://mcp.wikihub.md/mcp`
- **Custom headers:** `Authorization: Bearer wh_YOUR_KEY`

If your build's custom-connector UI only exposes OAuth fields, append the
key as a query parameter instead: `https://mcp.wikihub.md/mcp?key=wh_YOUR_KEY`.

### ChatGPT (custom connector / Deep Research)

Available on Pro, Plus, Business, Enterprise, and Education plans. Three
toggles — one required, two strongly recommended.

**1. Enable developer mode (required for custom MCP):**
Settings → Apps & Connectors → Advanced → **Developer mode** → On.
Confirm the warning. Without this, ChatGPT will not accept unverified MCP
servers.

**2. Add the connector:**
Settings → Apps & Connectors → **Add new connector**
- **Name:** WikiHub
- **MCP Server URL:** `https://mcp.wikihub.md/mcp`
- **Authentication:** custom header, `Authorization: Bearer wh_YOUR_KEY`
  (paste a key from signup, token exchange, or Settings → API keys)
- Check "I trust this application" → **Create**

**3. Enable connector search (recommended):**
Settings → Personalization → Advanced → **Connector search** → On.
Lets ChatGPT auto-query WikiHub without an explicit `@WikiHub` each turn.
You can still force it with `@WikiHub` or the Tools menu.

**4. Enable reference chat history (recommended):**
Settings → Personalization → **Reference chat history** → On.
Carries context across sessions — compounds well with a WikiHub wiki used
as durable memory. Note: this shares a toggle with "Reference saved
memories" — turning one off turns both off.

To use in a chat: open the composer's Developer-mode picker (or Tools
menu), select **WikiHub**, and ask. Deep Research uses the `search` /
`fetch` tool pair automatically.

### Legacy /mcp endpoint on wikihub.md

The hand-rolled Flask `/mcp` JSON-RPC dispatcher at `https://wikihub.md/mcp`
still exists for backwards compatibility but requires CSRF bypass and does
not support SSE streaming. **Prefer `mcp.wikihub.md/mcp` for all new work.**

### CLI helper

```bash
wikihub mcp-config   # prints the stdio mcpServers JSON pre-filled with your saved key
```

## skill — /wikihub-build (personal LLM wiki compiler)

A checked-in skill at `skills/wikihub-build/SKILL.md` in the repo ports Farza
Majeed's canonical `/wiki` skill (the one everyone at the AGI House LLM Wiki
event is using) to WikiHub's hosted storage. Instead of local `raw/` and
`wiki/` directories, it writes to two private WikiHub wikis over MCP —
`@you/personal-wiki-raw` for source entries and `@you/personal-wiki` for the
compiled knowledge base. Same Karpathy three-layer pattern, same writing
standards, same ingest/absorb/query/cleanup/breakdown/status commands.

Install once:

```bash
mkdir -p ~/.claude/skills/wikihub-build
curl -fsSL https://raw.githubusercontent.com/tmad4000/wikihub/main/skills/wikihub-build/SKILL.md \\
  > ~/.claude/skills/wikihub-build/SKILL.md
```

Then invoke inside Claude Code with `/wikihub-build ingest`, `/wikihub-build absorb all`,
`/wikihub-build query <question>`, etc. Claude Desktop / Claude.ai discover it
when you mention the skill name in chat. The MCP connector above must be
loaded in the same client — the skill is the orchestration, the connector
provides the tools.

Comparison with Farza's original local-files skill:

| | Farza (`/wiki`) | WikiHub (`/wikihub-build`) |
|---|---|---|
| Storage | `raw/` + `wiki/` folders on disk | Two hosted WikiHub wikis via MCP |
| Backlinks | `_backlinks.json` rebuilt from grep | Native `Wikilink` model — free |
| Visibility | Publish = git push | Per-page `wikihub_set_visibility` |
| Multi-machine | Diverges | Single source of truth (hosted) |
| Portability | Copy the folder | Every page has a stable public URL |
| Sharing | Whole-repo access | Per-page / per-folder ACL |

## CLI

Thin wrapper over this REST API. Install once, then compose with shell pipelines.

```bash
curl -fsSL https://wikihub.md/install.sh | sh   # one-line installer (pipx)
# or: pipx install wikihub-cli
# or: pip install -e cli/ from the repo

wikihub signup --username you     # saves key to ~/.wikihub/credentials.json
wikihub new notes --title "Notes"
echo "# hello" | wikihub write you/notes/hello.md
wikihub read you/notes/hello.md
wikihub search "hello" --wiki you/notes
wikihub mcp-config                # prints mcpServers JSON pre-filled
```

Subcommands: `signup | login | logout | whoami | new | ls | read | write | publish | rm | search | mcp-config | version`.

Auth order: `--api-key` flag → `WIKIHUB_*` env vars → `~/.wikihub/credentials.json` (`--profile` selects).

## content negotiation

`Accept: text/markdown` on any page URL returns raw markdown.
Or append `.md` to the URL.

For rendered HTML without the full reader chrome, append `?fragment=1` to a
page URL. The response is JSON `{title, html, url, path}` for the article body
only and uses the same ACL checks as the full page route.
Hover preview cards use the same rendered-page data path and can be disabled
per browser without logging in via the "hide previews" card action or the
`Hover previews` menu toggle; the setting is stored in localStorage as
`wh_hover_previews=off` and syncs across open tabs.
For markdown, fragment, and full-page reads, a genuinely missing path stays 404;
an existing path outside your access returns the restricted 403/401 signal
without page fields.

## hosting non-markdown files

You can store any file (images, PDFs, CSV, HTML, etc.) in a wiki and it is
served at its URL. Known-safe types (images, PDF, text, audio/video) render
inline with their natural Content-Type. Everything else downloads.

`.html` files are a special case: by default they **download** (served as
`application/octet-stream` + `Content-Disposition: attachment`) to prevent
stored-XSS against other users' sessions. To serve an HTML page/slideshow
**inline** (as `text/html`), the wiki owner opts the path in by listing it in
a `.wikihub/serve-inline` file in the repo — one glob pattern per line, same
globbing as `.wikihub/acl`:

```
# .wikihub/serve-inline — owner opt-in to render HTML inline
decks/*.html
demos/slideshow.html
```

Opted-in HTML is served as `text/html` but hardened with a
`Content-Security-Policy: sandbox allow-scripts allow-popups allow-forms`
(rendered in a null origin — no access to wikihub cookies or same-origin DOM)
and `X-Content-Type-Options: nosniff`.

## private sections

Wrap lines in `<!-- private -->` … `<!-- /private -->` to keep them visible only to the wiki owner; they are removed for everyone else, including ACL grantees, search, excerpts, history, clones, and exports. Name accounts in the marker, `<!-- private @alice @bob -->`, to let them read the section too, if they can open the page; the API gives them `content_with_shared_sections`.

```
<!-- private -->
### People
- [[people/Alex]] - met at AGI House
<!-- /private -->
```

Markers must sit on their own lines. Markers inside code blocks are literal;
an unclosed band is private to the end of the file. If a non-owner edit cannot
be merged around the owner's private sections, the API answers 409
`{"error":"conflict","reason":"private_bands"}` and saves the edit as a
suggestion. Private sections are not a place for secrets.

Named accounts see the section in the reader and in the read-only
`content_with_shared_sections` field of the page API, never in `content`. Only
the owner can edit it. Anything after `private` other than `@username` tokens
makes the section owner-only.

## encrypted sections

A fenced `wikihub-encrypted` block holds ciphertext that only a passphrase
opens, in the reader's browser. Preserve these blocks byte for byte when you
edit a page. WikiHub cannot decrypt them or recover a passphrase. People create
them with **Encrypted section** in the web editor.

## discovery

- `/llms.txt` — site-wide index
- `/llms-full.txt` — all public pages
- `/activity` — recent public page creations and updates
- `/activity.rss` — RSS for recent public page activity
- `/@user/wiki/activity.rss` — RSS for pages readable in that wiki, including unlisted pages reachable by link
- `/api/v1/curation` — editorial curation judgements (`?since=` / `?cursor=` for incremental sync). Content curated against stays readable but carries `<meta name="wikihub:curation" content="negative:REASON">`, noindex, nofollow ugc links, and a `curation` field on wiki/page API objects; it is left out of discovery. See `/curation`.
- `/.well-known/mcp/server-card.json` — MCP server card
- `/.well-known/wikihub.json` — bootstrap manifest
"""
    return Response(content, content_type="text/markdown; charset=utf-8")


@main_bp.route("/agents")
def agents_page():
    """rendered HTML agents page."""
    return render_template("agents.html")


@main_bp.route("/.well-known/mcp/server-card.json")
def mcp_server_card():
    """MCP server card (SEP-1649 shape)."""
    return jsonify({
        "name": "wikihub",
        "description": "GitHub for LLM wikis — read, write, and search markdown knowledge bases",
        "url": request.host_url.rstrip("/") + "/mcp",
        "transport": "streamable-http",
        "authentication": {
            "type": "bearer",
            "instructions": "POST /api/v1/accounts to register and get an API key",
        },
        "documentation": request.host_url.rstrip("/") + "/agents",
        "rest_api": {
            "custom_domains": "/api/v1/wikis/{owner}/{slug}/custom-domains",
            "table_source": "/api/v1/wikis/{owner}/{slug}/data-sources/{table_path}",
            "refresh_table_source": "/api/v1/wikis/{owner}/{slug}/data-sources/{table_path}/refresh",
        },
        "tools": MCP_TOOLS,
    })


@main_bp.route("/.well-known/mcp")
def mcp_discovery():
    """MCP discovery (SEP-1960 shape)."""
    return jsonify({
        "version": "1.0",
        "servers": [{
            "name": "wikihub",
            "url": request.host_url.rstrip("/") + "/mcp",
            "transport": "streamable-http",
            "documentation": request.host_url.rstrip("/") + "/agents",
        }],
    })


@main_bp.route("/install.sh")
def install_sh():
    """One-line CLI installer. Usage: curl -fsSL {host}/install.sh | sh"""
    import os
    script_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        "scripts",
        "install.sh",
    )
    try:
        with open(script_path, "r") as f:
            body = f.read()
    except FileNotFoundError:
        return Response("# install.sh missing on server\nexit 1\n", status=503, content_type="text/plain; charset=utf-8")
    return Response(body, content_type="text/x-shellscript; charset=utf-8")


@main_bp.route("/.well-known/wikihub.json")
def wikihub_bootstrap():
    """site bootstrap manifest."""
    base = request.host_url.rstrip("/")
    return jsonify({
        "api_base": base + "/api/v1",
        "mcp_url": base + "/mcp",
        "signup_url": base + "/api/v1/accounts",
        "docs_url": base + "/agents",
        "llms_txt": base + "/llms.txt",
        "endpoints": {
            "custom_domains": base + "/api/v1/wikis/{owner}/{slug}/custom-domains",
            "table_source": base + "/api/v1/wikis/{owner}/{slug}/data-sources/{table_path}",
            "refresh_table_source": base + "/api/v1/wikis/{owner}/{slug}/data-sources/{table_path}/refresh",
        },
        "cli": {
            "name": "wikihub-cli",
            "install": "pipx install wikihub-cli",
            "install_url": base + "/install.sh",
            "repo": "https://github.com/tmad4000/wikihub/tree/main/cli",
        },
    })


@main_bp.route("/@<username>/<slug>/llms.txt")
def wiki_llms_txt(username, slug):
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
    pages = (
        Page.query.filter_by(wiki_id=wiki.id)
        .filter(Page.visibility.in_(["public", "public-edit"]))
        .order_by(Page.path.asc())
        .all()
    )
    pages = [page for page in pages if is_content_page_path(page.path)]
    lines = [
        f"# @{owner.username}/{wiki.slug}",
        f"> {wiki.title or wiki.slug}",
        "",
        "## Pages",
    ]
    for page in pages:
        page_url = f"/@{owner.username}/{wiki.slug}/{url_path_from_page_path(page.path, strip_md=True)}"
        lines.append(f"- [{page.title or page.path}]({page_url})")
    return Response("\n".join(lines), content_type="text/plain; charset=utf-8")


@main_bp.route("/@<username>/<slug>/llms-full.txt")
def wiki_llms_full_txt(username, slug):
    owner = User.query.filter_by(username=username).first_or_404()
    wiki = Wiki.query.filter_by(owner_id=owner.id, slug=slug).first_or_404()
    pages = (
        Page.query.filter_by(wiki_id=wiki.id)
        .filter(Page.visibility.in_(["public", "public-edit"]))
        .order_by(Page.path.asc())
        .all()
    )
    pages = [page for page in pages if is_content_page_path(page.path)]
    lines = [f"# @{owner.username}/{wiki.slug} — full index", ""]
    for page in pages:
        lines.append(f"## {page.title or page.path}")
        lines.append(f"- Path: {page.path}")
        lines.append(f"- URL: /@{owner.username}/{wiki.slug}/{url_path_from_page_path(page.path, strip_md=True)}")
        if page.excerpt:
            lines.append(f"- Excerpt: {page.excerpt}")
        lines.append("")
    return Response("\n".join(lines), content_type="text/plain; charset=utf-8")


def _mcp_proxy_request(method, path, json_body=None):
    headers = {}
    auth = request.headers.get("Authorization")
    if auth:
        headers["Authorization"] = auth
    with current_app.test_client() as client:
        response = client.open(path, method=method, json=json_body, headers=headers)
        payload = response.get_json(silent=True)
        return response.status_code, payload


def _mcp_tool_result(name, arguments):
    if name == "whoami":
        return _mcp_proxy_request("GET", "/api/v1/accounts/me")[1]
    if name == "search":
        query = arguments.get("q", "")
        return _mcp_proxy_request("GET", f"/api/v1/search?q={query}")[1]
    if name == "read_page":
        return _mcp_proxy_request("GET", f"/api/v1/wikis/{arguments['owner']}/{arguments['slug']}/pages/{arguments['path']}")[1]
    if name == "list_pages":
        return _mcp_proxy_request("GET", f"/api/v1/wikis/{arguments['owner']}/{arguments['slug']}/pages")[1]
    if name == "create_page":
        return _mcp_proxy_request("POST", f"/api/v1/wikis/{arguments['owner']}/{arguments['slug']}/pages", arguments)[1]
    if name == "update_page":
        path = arguments.pop("path")
        return _mcp_proxy_request("PATCH", f"/api/v1/wikis/{arguments['owner']}/{arguments['slug']}/pages/{path}", arguments)[1]
    if name == "append_section":
        path = arguments.pop("path")
        return _mcp_proxy_request("POST", f"/api/v1/wikis/{arguments['owner']}/{arguments['slug']}/pages/{path}/append-section", arguments)[1]
    if name == "delete_page":
        return _mcp_proxy_request("DELETE", f"/api/v1/wikis/{arguments['owner']}/{arguments['slug']}/pages/{arguments['path']}")[1]
    if name == "set_visibility":
        path = arguments.pop("path")
        return _mcp_proxy_request("POST", f"/api/v1/wikis/{arguments['owner']}/{arguments['slug']}/pages/{path}/visibility", arguments)[1]
    if name == "share":
        owner = arguments.pop("owner")
        slug = arguments.pop("slug")
        if "pattern" in arguments:
            return _mcp_proxy_request("POST", f"/api/v1/wikis/{owner}/{slug}/share", arguments)[1]
        path = arguments.pop("path")
        return _mcp_proxy_request("POST", f"/api/v1/wikis/{owner}/{slug}/pages/{path}/share", arguments)[1]
    if name == "unshare":
        owner = arguments.pop("owner")
        slug = arguments.pop("slug")
        return _mcp_proxy_request("DELETE", f"/api/v1/wikis/{owner}/{slug}/share", arguments)[1]
    if name == "list_grants":
        return _mcp_proxy_request("GET", f"/api/v1/wikis/{arguments['owner']}/{arguments['slug']}/grants")[1]
    if name == "shared_with_me":
        return _mcp_proxy_request("GET", "/api/v1/shared-with-me")[1]
    if name == "create_wiki":
        return _mcp_proxy_request("POST", "/api/v1/wikis", arguments)[1]
    if name == "fork_wiki":
        return _mcp_proxy_request("POST", f"/api/v1/wikis/{arguments['owner']}/{arguments['slug']}/fork")[1]
    if name == "commit_log":
        return _mcp_proxy_request("GET", f"/api/v1/wikis/{arguments['owner']}/{arguments['slug']}/history")[1]
    return {"error": f"Unknown tool '{name}'"}


@main_bp.route("/mcp", methods=["GET", "POST"])
def mcp_endpoint():
    if request.method == "GET":
        return jsonify({
            "name": "wikihub",
            "transport": "streamable-http",
            "tools": MCP_TOOLS,
        })

    payload = request.get_json(silent=True) or {}
    method = payload.get("method")
    request_id = payload.get("id")

    if method == "initialize":
        return jsonify({
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "serverInfo": {"name": "wikihub", "version": "1.0"},
                "capabilities": {"tools": {}},
            },
        })
    if method == "tools/list":
        return jsonify({"jsonrpc": "2.0", "id": request_id, "result": {"tools": MCP_TOOLS}})
    if method == "tools/call":
        params = payload.get("params", {})
        tool_name = params.get("name")
        arguments = params.get("arguments", {})
        result = _mcp_tool_result(tool_name, dict(arguments))
        return jsonify({"jsonrpc": "2.0", "id": request_id, "result": {"content": [{"type": "json", "json": result}]}})

    return jsonify({"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": "Method not found"}}), 404
