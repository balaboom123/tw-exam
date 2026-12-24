# ADR-2026-12-24: check sources more often and survive temporary faults

- Status: implemented
- Owners: the scheduled sync workflows, `deploy-pages.yml`, `ci.yml`,
  `live-check.yml`, `.github/known-outages.json`,
  `.github/scripts/workflow_health.py`, `.github/scripts/live_check.py`
- Scope: scheduled syncs, Pages deploys, workflow health; extends
  [ADR-2026-12-23](ADR-2026-12-23-incremental-ci.md)

## Problem

Measured over the 30 days before 2026-12-23:

- New papers waited for the schedule, not for the runs. Sources were checked
  weekly, and GitHub started scheduled runs a median of 10 hours late, at worst
  24 hours. Most papers that scheduled syncs found came from MOEX.
- 9 of 57 Pages deploys failed. GitHub did not list the uploaded artifact yet,
  and `actions/deploy-pages` looks only once
  ([issue 451](https://github.com/actions/deploy-pages/issues/451)).
- Tainan's site timed out in all 6 education runs, so that group was always red
  and could not show a new failure.
- One failed GitHub API read ended the daily health check 3 times.

## Decision

1. MOEX is checked twice a day, because a check that finds nothing takes about
   2 minutes. The other groups are checked twice a week. Several of them
   download every file on each check, so more would burden the source sites.
2. A deploy is tried up to three times, waiting 20 and then 90 seconds. The last
   try fails the job, so a lasting error still shows.
3. Each sync's follow-up CI run is independent. A later sync that changed nothing
   skips the catalog gates and must not cancel the checks of an earlier one.
4. `.github/known-outages.json` lists a source that is known to be down, with its
   exact error and a review date. Only that error keeps the leg green, and the
   leg never publishes. After the review date it fails again. Workflow health
   opens an issue when the date passes or when the source syncs again.
5. The slow-run check compares a run that did heavy work with earlier runs that
   executed the same steps. With too few such runs, the plain comparison stays.
6. `live-check` opens the published site every day and downloads a different 30
   ZIPs, comparing each with the committed checksum.
7. Education and admissions sync six sources at once instead of three.

## Evidence

- Simulated from 60 real start times, the average wait falls from 84 to 7.5
  hours for MOEX and to 43 hours for the groups. The longest gap falls from 188
  to 34 and 114 hours.
- With the artifact listed 0, 5, 45 or 90 seconds late, the three tries deploy.
  Before, only 0 worked. A fixed 10-second wait fails at 45 seconds.
- Publication loaded whole provider histories 66 times for 11 providers. Loading
  each once cut an empty publication from 65 to 26 seconds on the maintainer's
  machine, with identical output.

## Consequences

A new group paper can still wait about 5 days. Deploys still do not wait for the
follow-up CI run; the commit guard runs before every commit. Real start times
decide the actual gain, so compare the next month of runs with these figures.
