# ADR-2026-12-23: publish, back up and check only what a sync changed

- Status: implemented
- Owners: `app/state.py` (affected bundles), `.github/scripts/sync_dates.py`,
  `_record-sync-dates.yml`, `.github/scripts/mirror_snapshots.py`, `ci.yml`
- Scope: scheduled syncs, public mirror backups, CI after bot commits; extends
  [ADR-2026-11-08](ADR-2026-11-08-mirror-snapshot-retention.md)

## Problem

In the 30 days before 2026-12-23, GitHub jobs took 979 minutes.

- 75 of the last 85 bot commits changed only sync dates. A re-read event marked
  all its bundles as affected, so each provider ran a full publication (204
  minutes in total).
- Any new MOEX file re-uploaded the whole 21 GB backup (144 minutes).
- Bot pushes start no CI run. A `gept_cert` sync broke a catalog test on
  2026-12-16, and nobody was told.

## Decision

1. A sync affects a bundle only when that bundle's paper records differ before
   and after it. Bundle download addresses are ignored, because publication
   writes them.
2. In the scheduled groups, a provider whose sync changed only
   `sync-status.json` skips publication. One job per group commits those dates
   and refreshes the site feed. A failed sync still commits nothing.
3. Snapshot format v3 is one uncompressed tar stream, cut wherever the top
   folder (the exam year, for most providers) changes. Each piece is named by
   its SHA-256, so a save uploads only the pieces the release lacks. The
   payloads are PDFs and ZIPs; gzip saved 2 to 4 percent of their size.
4. Retention keeps the generations ADR-2026-11-08 names, plus every piece their
   manifests list. If a kept manifest cannot be read, no piece is deleted.
5. CI runs its catalog job after each data-writing workflow completes, and
   `workflow-health` reports a CI failure on `main`. In those runs the job also
   runs the fast tests, because about 60 of them read checked-in data.

## Evidence

On the real MOEX mirror (229,798 files, 42 GB as listed, 21.9 GB unique), on the
maintainer's machine, against a folder standing in for the release: the first
save sent 21.9 GB, an unchanged save sent nothing, and a save with one new paper
sent 0.42 GB. A restore matched the source file for file by SHA-256.

## Consequences

The first v3 save of each provider uploads it in full once. Formats v1 and v2
stay restorable. Code older than this change rejects v3, so merge it before any
v3 save. Changing one file re-sends that year's piece, not only the file.

Running a sync twice locally leaves the second publish plan empty. Publish after
the first run, or use `plan-release` to find bundles that still need publishing.
