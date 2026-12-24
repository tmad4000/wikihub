# Live Markdown editing (wikihub-2cpm)

On a saved Markdown page, open **Edit live** in the editor. It opens the server draft or the latest Git version in another tab. Save any standard-editor draft first. People with
edit access can join using the same live URL. Signed-in editors share their
username and caret. Anonymous editors appear as Anonymous. Presence expires
after 12 seconds without a heartbeat.

The shared buffer contains only the Markdown body visible to collaborators.
Even the owner uses that view. Change properties and private sections in the
standard editor. A live edit that would change frontmatter, create a private
band or expose existing private text stops with a conflict. The download is a
copy of the shared body, so take care where you store it.

## Saving a draft and publishing to Git

Apply `migrations/2026-12-24_live_drafts.sql` before starting the updated app.
The server locks the page row and stores a single shared draft per page.
The draft includes the editable body and a bounded operation log.
The server acknowledges the update after the database commit.
The ordinary page, Git history and search keep the published version.

**Save to Git** or Command/Ctrl-S publishes immediately.
Live editor requests also publish after two idle minutes or 15 minutes of continuous edits.
If every tab closes, the next authorized live session checks whether publication is due.
The draft survives without a connected editor. There is no background timer.
A page deletion removes its draft with the page row.

A standard save waits for the live draft. If an external change or a new permissions
scope invalidates a draft, the owner can download and discard that version.
No automatic merge crosses that boundary. Use the standard editor on pages
with encrypted blocks. New private bands cannot enter the shared buffer.

## Persistence and conflicts

The browser uses the existing CSRF-protected edit form URL with
`?mode=live`. The standard Milkdown editor remains available. The earlier
wikihub-w0s4 proposal involved a new WebSocket service and a rich-text document
format. This implementation uses operational transformation on Markdown source
and the existing Flask workers. The draft table is the only required migration. The app uses the existing services and packages.

* Positions count Unicode scalars. Each operation consumes the entire previous
  body using positive retains, negative deletes and literal inserts. Retained
  line breaks keep their original bytes. The first existing body line ending
  determines the style of new lines, defaulting to LF.
* The server orders changes with a page row lock, the existing repository
  lock and a single expected-head Git compare-and-swap. The browser requests batched checkpoints. Each acknowledged edit first
  reaches PostgreSQL or a completed Git checkpoint. A separate client that sends
  an operation without the defer flag requests an immediate Git save.
  A checkpoint updates metadata, wikilinks and the public mirror. PUT and PATCH lock the same page before
  checking If-Match. Unconditional API replacements can still supersede edits.
* Each sync checks identity and current read and write access. Clients with a
  stale revision get intervening operations. They transform local work over
  those operations and retry. Committed insertions win ties. Overlapping
  replacements retain both insertions and may require human cleanup. Undo
  restores the local selection and can reintroduce previously deleted words.
* The authoritative bare repository contains private files named
  `wikihub-live-<page-id>.json` and a disposable `.presence` sibling outside
  Git history. The journal includes inserted text, including deleted passages,
  and must receive the same protection as the repository. No automatic purge
  runs when a single page is deleted. A Git clone does not include the journal.
  Workers must share the repository filesystem and its locks.
* The journal is atomically replaced and synced before Git CAS. After a worker
  failure the next live request can repair metadata and the mirror if Git
  matches the prepared result and the index matches its predecessor. A retry
  with the original revision replays the acknowledgement. Other mismatches
  fail closed. Normal Git push indexing still has to finish.
* The browser saves unsent work in tab session storage when available, scoped
  to the page and account. A reload offers resumption after an authorized
  join. Closing the tab, losing storage or clearing site data can lose unsent
  work. The draft is plaintext and can persist in a restored tab. Download
  pending work before leaving a stopped editor. A changed file, permissions,
  or expired history can require manual comparison. A clean tab refreshes
  after an external edit.

## Verification on Linux

The isolated checks used base revision `5d48f4b` and the working changes.
No production services or data were involved.

* `node tests/browser/live_replicas.mjs` passed 5,000 seeded three-client
  sessions with Unicode, intermittent delivery, undo/redo and overlap.
* A temporary harness connected three actual JavaScript replicas over pipes
  to CSRF-protected Flask test clients and temporary bare Git repositories.
  Overlapping selections, a dropped acknowledgement, queued typing, selective
  undo, private content and mirror checks passed.
* The new `test_live_markdown` flow ran in a temporary Flask fixture with
  SQLite metadata, a text stand-in for PostgreSQL search vectors and real
  Git. It passed checks for presence, retry, mid-save worker failure, a Git
  write during CAS, API replacement and stale If-Match, YAML and line ending
  preservation, privacy, explicit grants and revocation. This fixture does
  not exercise PostgreSQL row locks or full application startup.

## PostgreSQL and browser verification on macOS

The new live editing test passed against local PostgreSQL and temporary Git
repositories. Two independent Chromium contexts passed the browser test.
A separate agent-browser check confirmed the editor link, a visible remote
caret, overlapping replacements and offline edits that survived reconnection.
Both clients agreed with the saved Git file.

For browser verification, run `node tests/browser/live_edit.mjs` with
`BASE_URL` set to an isolated loopback dev server, `PLAYWRIGHT_PATH` pointing
to Playwright and optionally `SCREENSHOT` set to an output file. The test
creates a disposable account and wiki. It checks two independent browser
contexts, cursor presence, offline overlapping edits, convergence and reload.
Also verify the Edit live link, caret alignment and draft recovery visually
with agent-browser.

Idle tabs poll about every 450 ms. The implementation limits a room to 64
active clients, replay to 512 batches with a size bound, requests to 512 KiB
and submitted shared content to 1 MB. Throughput, long-session Git history
growth, mobile input and browser layout remain unverified.
