# Revision-specific notices in WikiHub

This offline prototype answers one question. Given a verified snapshot, which opinions could WikiHub show for this public page version?

Run `python -IS tests/test_notice_policy.py` from the repository root with Python 3.12.
The tests use synthetic records and an explicit UTC clock. They need no database, account, telemetry or network.
The module has no route and sends nothing. Its result is a preview. It cannot alter search or discovery.

## Existing judgments

[WikiHub curation](curation.md) already supports account, wiki and page judgments.
An active negative row can affect several surfaces immediately. A page row can follow a path through a reindex.
Keep those rules intact for existing rows. Never insert pilot assessments into that active set.
The prototype copies the reason vocabulary. Only an explicit assessment can say “Possible spam.”
An existing promotional label cannot supply that finding.

## What a trusted adapter must supply

- Use an opaque opinion ID and immutable version. A correction, new finding or change of curator requires a new version.
  Supply the entire history and retained withdrawal records, including after a restore.
  The highest version wins within one opinion. Conflicting records for that version suppress it.
  A withdrawal suppresses its version and all earlier versions. Separate opinions remain visible side by side.
- Supply stable page and owner IDs, a digest of the verified public content and a public generation.
  Advance the generation on public edits, public renames, ownership changes, visibility transitions and restores.
  Keep it unchanged for private-only edits. A new page at an old path gets a fresh identity.
  A digest alone cannot distinguish a revert from an untouched page.
- Recheck visibility and permission to disclose the reason at every read.
  Check evidence separately for the exact version and public audience. The prototype accepts one fixed evidence label.
  It omits private references, free text, counts, digests and internal IDs.
- Authenticate curator handles and check reviewer conflicts upstream. A different handle alone cannot establish independence.
  Pass only verified independent attestations. The model rejects self-attestation and labels the default basis as single.
- Pass current, affirmative decisions only. A simulated owner receipt must precede each decision for the same version,
  revision, owner, policy and surface. Each receipt stands for a private test outbox acknowledgement.
  A banner needs its own decision. Search demotion also needs a separate search decision and a negative assessment.
  Never infer permission from a report.
- Use UTC. Review falls within 14 days of creation and expiry within 30 days. The first deadline ends eligibility.
  A public edit ends the notice immediately. A new version needs fresh decisions and owner receipts.

## Integration boundary

The tests inject the source records. They do not implement durable generation tracking, an outbox writer or a review queue.
A future adapter must send invalidated assessments to private review and record each change in search visibility
in a synthetic owner outbox. It must preserve withdrawal history independently of page restores.
The fixed link currently points to existing reply instructions. It carries no case ID.
The accessible notice and the private appeal form still need integration.
