# Workflow ownership

Workflow filenames are implementation details; ownership determines what they may change.

| Workflow class | Scope | May write |
| --- | --- | --- |
| provider discovery/sync | one named provider | provider state, provider mirror, scoped publication inputs; may invoke the site publisher for affected bundles |
| audit | repository or selected providers/sites | reports and explicitly reviewed generated corrections |
| site publication/release | one named site | site bundles, feeds, release plans, and assigned assets |
| deploy | one named site | frontend build and deployment output |
| CI | checked-in repository | no persistent runtime state |

Provider workflows may pass a scoped publish plan to the site publisher, which owns site state and release assets. They must not invent release assignments. Site workflows must not parse official sources or mutate provider identity. Deploy workflows consume site feeds rather than raw provider crawl state.

Scheduled non-MOEX providers use matrix callers grouped by source topic. Each caller bounds concurrent provider runs and names each matrix leg by provider. Manual-only sources retain manual wrappers, and MOEX retains its full, probe, and recent-audit procedures. The workflow YAML owns membership, schedules, and timeout budgets; quarantine remains owned by the catalog and does not stop provider syncs.

`_sync-provider.yml` separates sync from publication. The sync job restores the latest mirror cache by provider prefix, saves a fresh run-specific cache after an attempted sync, and retains provider state and its publish plan as an artifact. Its summary records event and paper count changes, unresolved failures, mirrored bytes, and elapsed sync time. Failed public syncs cannot enter publication; provider-only failures may reach the commit guard for diagnosis.

In the scheduled groups, a provider whose sync changed only its dates skips publication. `_record-sync-dates.yml` runs once after the group, commits those dates together, and refreshes the site feed. It leaves out a provider whose committed state changed after its sync started ([decision](../decisions/ADR-2026-12-23-incremental-ci.md)).

Publication jobs and the MOEX writers share a queued concurrency group. Each writer checks out current `main` when it starts. Before applying a provider snapshot, publication compares that provider's committed state with the sync baseline and refuses to overwrite a newer provider update. It preserves changes from other providers, restores the exact sync mirror cache, and downloads affected existing ZIPs using current site assignments. Provider and site state are committed together only after release upload succeeds. Provider-only commits stage no site paths.

Artifact and cache names are carried as sync outputs so a publication-only retry uses the original inputs. Public `mirror-<provider_id>` prereleases provide durable provider recovery where the adapter permits them; Actions cache remains a warm layer. A cache miss during sync restores the latest verified snapshot; an absent Release permits source bootstrap. An exact cache miss during publication restores only the generation and manifest checksum saved by that sync. Missing or corrupt durable inputs stop publication. Attempted syncs save their mirror even when source acquisition fails. After committing a new pointer, the backup helper keeps the current and previous generations plus any generation uploaded in the last 7 days, which a pinned publication retry may still restore, with every chunk their manifests name, and deletes older assets ([decision](../decisions/ADR-2026-11-08-mirror-snapshot-retention.md)). Sync jobs have write permission for permitted backup uploads. Pages reacts to caller completion, with its existing concurrency control and daily backstop.

GEPT and CPC continue scheduled acquisition with cache-only recovery while their
adapters prohibit public mirror snapshots. Their publication holds remain
independent of sync. Keep a verified local mirror and revision journal because an
Actions cache can expire; see the [recovery procedure](recovery.md#durable-provider-mirror-backup).
A cold runner skips journaled originals it cannot hold for these providers; a
changed original, or a new revision without its previous bytes, still fails.

TOCFL runs by manual dispatch only (`sync-tocfl-cert`): its mirror stays out of
public storage, and an Actions cache never holds the retained attachments that
sync does not re-acquire, so no runner can verify them.
Refresh it from the local mirror with `uv run python -m app sync-full --provider tocfl_cert`
([decision](../decisions/ADR-2026-11-09-tocfl-manual-sync.md)).

MOEA, Taipower, Kaohsiung, SFI, WDASEC and Chunghwa Post have no sync workflow. Their sources
block GitHub-hosted runners but serve Taiwan, so each adapter sets
`hosted_runner_reachable = False`, and the maintainer refreshes and publishes
them locally with the [runbook](runbook.md#refresh-one-provider)
([decision](../decisions/ADR-2026-11-09-local-sync-for-blocked-sources.md),
[Chunghwa Post](../decisions/ADR-2026-12-23-post-recruit-local-sync.md)).

Hakka runs by manual dispatch only (`sync-hakka-cert`) and writes no public
snapshot or new warm-cache entry. The mirror backup operation rejects public
Hakka saves before packing files, writing cache outputs, or calling GitHub;
another caller cannot bypass that restriction by enabling its backup input.
The MOEX incremental workflow reports stale hosted bytes with no source changes
as a persistent-input recovery duty. Its cold runner has no publication ZIPs
to upload; the [recovery procedure](recovery.md#scenario-4-publication-or-release-coverage-differs)
uses the audited local republication operation.
`verify-archives` downloads every release
shard on the 2nd of each month and checks each ZIP's contents against the
catalog.

## Generated-state commit guard

`.github/scripts/commit-and-push.sh` runs `scripts/check_sync_floor.py` and
`scripts/validate_publication.py` before committing generated data. The floor
guard resolves provider IDs from staged `data/providers/<provider_id>/` paths
and refuses event or paper counts below the reviewed `local_state` floor in
`catalog/source-inventory.json`. The publication preflight rejects unresolved
sync failures, discovery-manifest drift, and provider/site eligibility drift.
This is required because pushes made with `GITHUB_TOKEN` do not start the
normal push CI workflow; CI's catalog job runs after the sync workflow completes
instead. Source growth is allowed only while the resulting
tree remains deployable. A genuine reviewed removal requires updating the
inventory floor; a transiently incomplete sync must be rerun.

A failed sync may write partial state inside its runner so the shared guard can
diagnose it, but that state is not committed to `main`. A provider workflow
that publishes site bundles commits provider and site state together only after
its release upload succeeds. The failed Actions run and, for scheduled
workflows, its single workflow-health issue retain the operational evidence
while the last deployable provider state stays checked in. Pages deploys after
completed sync runs, including runs with failed matrix legs; cancelled runs are
skipped. The daily Pages backstop deploys the current site feed. Any Pages run
except a manual one stops early when its commit is already live. A deploy is tried
up to three times, because GitHub can list the uploaded artifact late. CI and the generated-state commit guard own the Python and catalog gates.

## Health reporting

`workflow-health` runs once daily. It inspects the latest run of CI and each
active scheduled workflow and keeps one labelled issue for a failure, timeout, or cancellation
that lasted at least the workflow's largest configured timeout, including matrix budgets. Short cancellations from
superseded Pages deployments are ignored. A later success closes a failure
issue; repeated failures do not add notification comments. A new failure replaces
an older staleness or slow-run explanation in the same issue, so clearing
staleness cannot hide a newer failed run. Failure issues list failed job names,
including provider matrix legs, and refresh their body when the latest failed
run changes.

A successful run also raises an issue when its duration exceeds three times
the median of at least three prior successful runs (up to ten are checked).
Duration counts the minutes the run's jobs spent executing steps, so time a job
waits for the shared site-publication lock does not count as slowness.
A run over that limit is then compared with earlier runs that executed the same
steps, when at least three exist, so a sync that found new papers is not judged
against checks that found nothing.
The issue points to the latest slow run; the next normal-duration success
closes it.

`.github/known-outages.json` lists sources that are known to be down. A sync that
ends with exactly the listed error leaves its group green, keeps the existing
data, and publishes nothing. Any other failure, or the same one after `review_by`,
fails as usual. The daily pass opens a `known-outage-review` issue when the review
date passes or the source syncs again
([decision](../decisions/ADR-2026-12-24-fresher-steadier-syncs.md)).

The same pass keeps a `held-papers-review` issue while an exam from this year or
last year has papers that are stored but not on the site, because their category or
level needs a decision. It comments when another exam joins the list. Quarantined
providers and older exams are left out.

`live-check` opens the published site every day, follows it to its data, and
downloads a rotating sample of 30 ZIPs to compare with their committed checksums.

The same pass uses each workflow's schedule to set a staleness window and
accepts a successful full manual rerun on `main` as recovery. Provider-only
pilots that skip other sync jobs do not clear whole-workflow health or enter
its timing baseline. Branch experiments are excluded. This also detects
workflows that stop completing their full provider scope.
New workflows get their full staleness window before a missing success is
reported. The daily audit closes a premature staleness issue during that
window, while retaining any failure or slow-run issue. It also closes health
issues for workflows whose schedule has been removed from the checked-in
workflow files. Checked-in scheduled workflows disabled by inactivity or by
hand remain staleness candidates; their issues include the GitHub state and
instructions to re-enable the workflow and dispatch a full manual run.

Manual diagnosis uses:

```bash
uv run python scripts/check_sync_floor.py --repo-root . -- data/providers/<provider_id>/papers/<year>.json
```

## Change checklist

When adding or changing a workflow:

1. Name its provider or site owner explicitly.
2. Use scoped provider and site paths.
3. Keep permissions least-privileged and secrets limited to the step that needs them.
4. Preserve strict catalog, source-inventory, publication, history, release-plan, and documentation gates.
5. Add or update `tests/test_workflows.py` for structural workflow contracts.
6. Update the [runbook](runbook.md) and [recovery guide](recovery.md) when operator behavior changes.

Use [CI/CD and release](ci-cd-and-release.md) for gate and release topology details.
