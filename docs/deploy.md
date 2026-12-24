# deployment guide

## prerequisites

- `gcloud` access to project `wikihub-prod`
- SSH access to instance `wikihub-prod` in `us-east1-b`; add
  `--tunnel-through-iap` when direct port 22 access is unavailable

## the deploy process

### 1. test locally first

```bash
source .venv/bin/activate && python3 tests/test_e2e.py
```

all e2e tests must pass. do not deploy with failing tests. For parallel or
isolated runs, set `DATABASE_URL` and `REPOS_DIR` before invoking the test
harness.

For worker-runtime changes, also run the real HTTP regression described in
[production workers](#production-workers). For directory/discovery changes,
run the directory scaling regression described there; for reader/history/sidebar
or link-resolution changes, run the reader scaling regression. For changes to
reader access checks or per-path sharing, also run the reader ACL privacy
regression. See
[Runtime CI](../.github/workflows/runtime.yml) for the configured regression
commands and PostgreSQL version.

### 2. commit everything that changed

**check for unstaged files.** the most common deploy failure is forgetting to stage a file. if you changed `models.py` AND `renderer.py` AND `wiki.py`, all three must be committed. one missing file = import error = 502 on production.

```bash
git status          # look at EVERY modified file
git diff            # review what changed
git add <files>     # add specific files, not git add .
git commit
git push origin main
```

### 3. deploy

Preserve the live footer customization and untracked operational files when
fast-forwarding the release checkout. If the host's `main` is not an ancestor of
`origin/main` (as on 2026-11-10, when it sat at the pre-squash `c20bd29`), do not
`git pull`, which would merge: fetch, review `git log origin/main..HEAD`, then move the
branch with `git checkout -B main origin/main`. See `ops/curation-rollout-2026-11.md`
step 3. For worker-runtime changes, apply the
[production worker configuration](#production-workers) before restarting;
pulling the source alone does not update systemd's command.

```bash
gcloud compute ssh wikihub-prod --project=wikihub-prod --zone=us-east1-b \
  --command='cd /opt/wikihub-app && sudo git -c safe.directory=* pull && sudo systemctl restart wikihub'
```

Run git on the host as `sudo git -c safe.directory=* …`. Some refs under
`/opt/wikihub-app/.git` are root-owned, so non-sudo git fails. git's ownership check also refuses
the repository under `sudo` unless `safe.directory` is set.

### 4. verify the deploy worked

```bash
# check it's not 502
curl -s -o /dev/null -w "%{http_code}" https://wikihub.md/

# if 502, check logs immediately
gcloud compute ssh wikihub-prod --project=wikihub-prod --zone=us-east1-b \
  --command='sudo journalctl -u wikihub --no-pager -n 30'
```

common 502 causes:
- **ImportError** — forgot to commit a file. fix: commit the file, push, pull, restart.
- **missing DB extension** — e.g. `pg_trgm`. fix on the instance with
  `sudo -u postgres psql -d wikihub -c "CREATE EXTENSION IF NOT EXISTS pg_trgm;"`.
- **missing DB table** — app calls `db.create_all()` on startup, but if the import fails it never gets there.

### 5. smoke test on production

after confirming the site is up (200), test the specific things you changed:
- if you changed a route, hit it with curl
- if you changed UI, open it in agent-browser against `https://wikihub.md`
- if you changed search, `curl https://wikihub.md/api/v1/search?q=test`

## server details

| what | where |
|---|---|
| code | `/opt/wikihub-app` |
| venv | `/opt/wikihub-app/.venv` |
| env vars | `/opt/wikihub-app/.env` |
| systemd unit | `wikihub.service` |
| process | gunicorn on port 5100 |
| reverse proxy | nginx → gunicorn, Cloudflare in front (SSL) |
| database | PostgreSQL 16 database `wikihub`, local to the instance |
| git repos | `/opt/wikihub-app/repos/` |

## production workers

The versioned [Gunicorn configuration](../deploy/gunicorn.conf.py) owns the
worker topology, bind address and timeout. Each worker must initialize the
application and its PostgreSQL pool after fork: application startup opens live
database connections that must never be inherited through preloading. Request
threads keep capacity available when readers are slow.

The systemd `ExecStart` must load that configuration:

```text
/opt/wikihub-app/.venv/bin/gunicorn -c /opt/wikihub-app/deploy/gunicorn.conf.py wsgi:app
```

Keep the existing service user, working directory and environment file. Remove
old command-line worker/preload flags because they override the configuration.
Use a systemd drop-in with an empty `ExecStart=` followed by the command above;
back up the current unit/drop-ins before applying, then daemon-reload/restart.
Application startup runs the existing idempotent schema/bootstrap operations;
complete initial setup of an empty database once before starting multiple
workers.

[The runtime regression](../tests/test_gunicorn_runtime.py) launches actual
Gunicorn workers using the versioned configuration. It checks independent
worker initialization and PostgreSQL backends, concurrent public and
authenticated private reads, denied anonymous private reads, and request
capacity while readers are held open. It fails under the previous two-worker
preload configuration.

[The directory scaling regression](../tests/test_directory_scaling.py) seeds
120 accounts and bounds directory SELECT queries for anonymous and owner
views. It checks private owner visibility, public-only discovery for other
accounts, `index.md` precedence over `README.md`, directory counts and limit
behavior, and anonymous `/explore` rendering without private excerpts.

[The reader scaling regression](../tests/test_reader_scaling.py) seeds 4,000
pages and exercises reader, history and sidebar routes. It bounds page-object
hydration for the anonymous reader and history flows, while the sidebar manifest
includes all readable metadata. Recent links stream candidates in bounded
batches; sparse grants can require scanning more candidates to fill the panel.
Navigation queries defer full-text search vectors, and link resolution projects
only paths and titles. Private pages remain denied,
unlisted pages remain readable by link, and normalized plumbing stays hidden.

[The reader ACL privacy regression](../tests/test_reader_acl_privacy.py) checks
anonymous readers, unrelated members, partial grantees and owners against the
[per-path access contract](../README.md#access-control). It covers private index
and recent-title denial, fallback navigation, sparse recent-link grants, and
explicit index grants.

Run these regressions with the existing project dependencies and a disposable
PostgreSQL server. `WORKER_TEST_DATABASE_URL` must identify an existing database on that
server, with a user allowed to create databases. Each regression creates and
drops its own uniquely named database; never point these tests at production.

```bash
WORKER_TEST_DATABASE_URL=postgresql://localhost/postgres \
  .venv/bin/python tests/test_gunicorn_runtime.py
WORKER_TEST_DATABASE_URL=postgresql://localhost/postgres \
  .venv/bin/python tests/test_directory_scaling.py
WORKER_TEST_DATABASE_URL=postgresql://localhost/postgres \
  .venv/bin/python tests/test_reader_scaling.py
WORKER_TEST_DATABASE_URL=postgresql://localhost/postgres \
  .venv/bin/python tests/test_reader_acl_privacy.py
```

[Runtime CI](../.github/workflows/runtime.yml) supplies the disposable database
and installs the dependencies from `requirements.txt`.

After deployment, verify public `/`, `/explore`, `/auth/login` and a known
public wiki reader URL; each must return HTTP 200 for an anonymous request.
Inspect worker/database errors and concurrent request latencies. For rollback,
restore the saved service drop-in and reload/restart; the worker configuration
does not alter application data. The old configuration has known pool
inheritance and saturation defects, so prefer correcting a failed rollout.

## useful commands

```bash
# logs (follow)
gcloud compute ssh wikihub-prod --project=wikihub-prod --zone=us-east1-b \
  --command='sudo journalctl -u wikihub -f'

# restart without pulling
gcloud compute ssh wikihub-prod --project=wikihub-prod --zone=us-east1-b \
  --command='sudo systemctl restart wikihub'

# security events (one JSON line each: sign-in/up, password/email changes,
# account deletion, API keys, admin actions, 429s, OAuth callback failures).
# Emitted by app.auth_utils.security_event on the "security" logger -> stderr.
gcloud compute ssh wikihub-prod --project=wikihub-prod --zone=us-east1-b \
  --command='sudo journalctl -u wikihub --since "1 hour ago" --no-pager | grep security_event'

# query production DB
gcloud compute ssh wikihub-prod --project=wikihub-prod --zone=us-east1-b \
  --command='sudo -u postgres psql -d wikihub'

# run a flask CLI command on server (as ubuntu: Flask loads .env itself via python-dotenv;
# do not `source .env` — it is not readable without sudo and has an unquoted `<` on EMAIL_FROM)
gcloud compute ssh wikihub-prod --project=wikihub-prod --zone=us-east1-b \
  --command='cd /opt/wikihub-app && sudo -u ubuntu .venv/bin/flask --app wsgi.py wikihub reindex --all'
```

## custom-domain cutover

The owner-facing settings/API flow proves hostname ownership but does not
provision DNS or TLS. After the domain reaches `verified`:

1. Point the hostname at the `dns_target` returned by the custom-domain API
   (configured with `CUSTOM_DOMAIN_TARGET`, default `domains.wikihub.md`).
2. Provision HTTPS at the edge and origin as required by the hostname's DNS
   provider. Do not activate a hostname that still has certificate errors.
3. Verify the public URL and a representative deep link over HTTPS.
4. Activate it on the production instance:

   ```bash
   gcloud compute ssh wikihub-prod --project=wikihub-prod --zone=us-east1-b \
     --command='cd /opt/wikihub-app && sudo -u ubuntu .venv/bin/flask --app wsgi.py wikihub activate-custom-domain docs.example.org'
   ```

5. Confirm that an anonymous apex URL redirects to the custom hostname, a
   signed-in request remains on `*.wikihub.md`, and the custom hostname serves
   the clean page URL. Activating a replacement demotes the previous active
   hostname for that wiki.

The activation command records a Git-backed audit event and refuses domains
that have not passed ownership verification. Its active TLS status is an
operator assertion, so the HTTPS check above is required before activation.

## DB migrations

Before the first release with [Live Markdown](live-editing.md), apply
`migrations/2026-12-24_live_drafts.sql` in one transaction. Check that
`public.live_drafts` and `public.pages` have the same owner before restarting WikiHub.
The migration preserves existing drafts when you run it again. Leave the table
in place on rollback so that you can recover unpublished edits.

There is no Alembic. `db.create_all()` creates missing tables on app startup but
does not alter existing tables or constraints. Put production DDL in an
idempotent, dated `migrations/*.sql` file and apply that checked-in file:

```bash
gcloud compute scp migrations/FILE.sql wikihub-prod:/tmp/ \
  --project=wikihub-prod --zone=us-east1-b
gcloud compute ssh wikihub-prod --project=wikihub-prod --zone=us-east1-b \
  --command='sudo -u postgres psql -d wikihub -f /tmp/FILE.sql'
```

Each migration header must state why it exists and include the exact production
apply command. Extensions such as `pg_trgm` are created by `app/__init__.py` on
startup when the DB user has permission; otherwise create them manually as the
PostgreSQL superuser.

When a migration creates tables as the PostgreSQL superuser, it must transfer
the new table and any owned sequences to the application role. Derive that role
from an existing application table such as `public.wikis` (see the `DO $$` block
at the end of `migrations/2026-09-15_custom_domains.sql` or
`2026-11-09_curation_judgements.sql`); do not hard-code a deployment-specific
username. Every new-table migration needs a test like
`test_curation_migration_preserves_app_owner`, which runs the file as an
administrator against a table owned by a separate app role.

**Check ownership after applying any new-table migration**, before restarting the app. Every row
must show `wikihub`, the role the app connects as:

```bash
gcloud compute ssh wikihub-prod --project=wikihub-prod --zone=us-east1-b --tunnel-through-iap \
  --command="sudo -u postgres psql -d wikihub -c \"SELECT relname, pg_get_userbyid(relowner) FROM pg_class WHERE relnamespace = 'public'::regnamespace AND pg_get_userbyid(relowner) <> 'wikihub' AND relkind IN ('r','S')\""
# expect zero rows. To repair one table by hand:
#   sudo -u postgres psql -d wikihub -c 'ALTER TABLE <table> OWNER TO wikihub'
#   (ALTER TABLE also moves the sequences owned by its SERIAL columns)
```

Why this matters: on 2026-11-10 the first version of
`2026-11-09_curation_judgements.sql` created its table owned by `postgres`, and every page returned
500 ("permission denied for table curation_judgements") until the table was handed to `wikihub` by
hand. The file now does that itself.

## Ideaflow Ecosystem adapter rollout

Preserve the exact live checkout and footer customization. Apply the additive
nonce-table migration before enabling the new shared adapter. Configure the
separate per-app `IDEAFLOW_CONNECTOR_SECRET` from the authorized secret store;
never print it or replace OIDC/session/API-key credentials. Only then restart
the reviewed release. Check normal public reads and standalone account keys,
then verify shared OAuth identity and a read using an explicitly linked
synthetic reviewer account. Existing users link through their normal account
flow; never use an email match to seed real accounts.

The adapter remains unavailable until configured. Rollback to the previous
code and remove only the adapter setting if needed; leave existing services,
account links and the harmless expiring nonce table intact.


## OAuth pending-state hotfix (wikihub-vwaa)

Pending Google and Ideaflow flows now share a maximum of three records, expire
at ten minutes and consume the submitted record on every callback outcome.
Completed login identity/CSRF state survives. A callback for a legacy undated,
expired or evicted attempt fails closed; start sign-in again. Retained flows
still use Authlib's nonce, PKCE, signature, issuer and audience validation.
The signed-cookie value budget is 3072 bytes; oversized pending contexts are
pruned, and an attempt that cannot fit returns to login instead of redirecting
with missing state. The regression uses real browser-cookie serialization and
Authlib, with only provider transport replaced:

```bash
DATABASE_URL=<disposable-test-db> REPOS_DIR=<task-owned-repos> \
  .venv/bin/python tests/test_oauth_pending.py
```

This hotfix branch deliberately starts at the verified live commit
`ea9ff0f56bb1998632366b1cbce7a61c8dc8eccc`, not the unrelated undeployed commits
on current main. Request exact-head independent review and root deployment GO.
After source merge, fetch and deploy the exact approved hotfix head through the
existing M4/IAP route; do not automatically pull all of origin/main. Before any
switch, recheck live HEAD, tracked drift and nginx hashes. Preserve the live
`app/templates/_footer.html` customization and all untracked operational files.
Back up the checkout identity/footer and record a local rollback ref. The fix
requires no migration, dependency, credential, environment or systemd change.
Restart only `wikihub.service` under root's explicit app deployment GO.

Keep the root-approved `/auth/` nginx buffer mitigation as defense in depth;
app deployment must not copy the repository nginx file over the active site.
Its backup is outside nginx's include directories under
`/var/backups/wikihub-nginx/`. Rollback the app to its recorded prior live ref,
restore only the saved footer if needed, and restart `wikihub.service`. Leave
the nginx mitigation, database and `.env` intact. New pending attempts may need
a fresh sign-in after rollback; never disable nonce/PKCE/replay checks.

Verify public homepage/login 200 and fresh auth starts 302 without following a
real user's identity flow. Use only a separately authorized synthetic account
for authenticated smoke tests. Inspect new nginx header errors and a clean
10–15 minute Cloudflare window; do not claim full recovery from one curl.
