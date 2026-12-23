# ADR-2026-12-23: sync `post_recruit` from the maintainer's machine

- Status: implemented
- Owners: `hosted_runner_reachable` in `app/providers/post_recruit/provider.py`;
  the employment sync matrix
- Scope: `post_recruit`; extends
  [ADR-2026-11-09](ADR-2026-11-09-local-sync-for-blocked-sources.md)

## Problem

Chunghwa Post served two hosted runs on 2026-11-09, then closed the connection
without a response on every weekly run from 2026-11-14 to 2026-12-19, six in a
row. On 2026-12-23 the same adapter discovered normally from the maintainer's
machine in Taiwan. A leg that fails every week keeps the employment health
issue open and hides new failures behind it.

## Decision

Treat it like the five sources in ADR-2026-11-09: set
`hosted_runner_reachable = False`, remove its matrix row and its manual option,
and refresh and publish it locally with the runbook.

## Consequences

Its updates depend on the maintainer's local runs. When hosted runs work again,
restore the row and option and remove the flag together.
