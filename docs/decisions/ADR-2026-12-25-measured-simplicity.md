# ADR-2026-12-25: index a restored mirror once, and measure code health

- Status: implemented
- Owners: `.github/scripts/mirror_snapshots.py`, `app/storage.py`, `app/probe.py`,
  `app/providers/reviewed.py`, `scripts/check_project.py`, `ci.yml`
- Scope: hosted syncs, provider code sharing, CI; extends
  [ADR-2026-12-23](ADR-2026-12-23-incremental-ci.md)

## Problem

The incremental sync of 2026-12-21 took 69 minutes to add nine files. Saving the
mirror took 36 of them, which ADR-2026-12-23 addresses. The sync step took 19:
the restore had deleted the mirror index, so the first file access hashed the
42 GB mirror again. The log does not time that hashing separately. Four shared
modules also repeated one branch per provider, and nothing stopped such copies
from growing.

## Decision

1. A restore hashes each file while it writes it, and hydration builds the mirror
   index from those hashes. Files that came from an older cache are still read.
2. The probe reads source headers with at most four requests at a time, the limit
   that downloads already use. A provider's lower `max_concurrency` applies.
3. A provider that supplies the shared evidence checks joins a table in
   `app/providers/reviewed.py`. Shared modules read the table for these checks.
4. `scripts/check_project.py` compares complexity, duplicate functions, unused code
   and test time with a committed baseline. CI passes it the report of the test
   run that it already made. Test time is divided by the speed of the machine and
   may double before the check fails; the other limits are exact.

## Evidence

On a copy of five MOEX years (33,541 files, 4.87 GB), the index took 16.7 seconds
from the files and about 2 seconds from the known hashes, and was byte-identical.

## Consequences

Provider evidence modules keep their own identity checks, even where two are equal
today, because each follows its own source. The baseline records those copies.
