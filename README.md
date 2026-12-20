# dot-wake
Public wake channel for perpetua-labs-dot. No project memory, no project content.

- Every new comment on PR #1 wakes the dot (the workflow records each one as a wake); the usual comment is `wake`. The comment is only a signal; content runs through credo.
- `.github/workflows/wake.yml` checks every 10 minutes and wakes only if the last wake was at least 30 minutes ago. Every wake, including one from the credo bridge, is recorded in `state/last-wake.json` with time, source and counter; these commits also keep the repo active. Manual wakes (bridge, mailbox, comment) work at any time.
- Public so that the runner minutes cost nothing. Issues, wiki and projects are off. If the repo becomes private again, only the hourly schedule remains (minute 17, about 720 of the 2,000 free minutes per month).
- Do not lock PR #1: a lock also blocks the workflow's comment (HTTP 403, tested 2026-12-20).
- Manual start: `gh workflow run wake.yml -R perpetua-labs/dot-wake [-f force=true]`.

## Reconciler

`.github/workflows/reconcile.yml` checks the label rules of the work queue in `perpetua-labs/library` and corrects them (`tools/reconcile.py`; tests: `python3 -m unittest discover -s tools`, including the Not-Aus probe for `wake.yml` with a gh stub in `tools/test_wake_stop.py`). The trigger is the dot starting the workflow at the beginning of each run via `workflow_dispatch`; the 10-minute schedule is only a fallback, because GitHub can delay or skip scheduled runs. Specification: `docs/work-system.md` in library. The log is public and contains only issue numbers and label names. It needs the secret `LIBRARY_TOKEN` (see `docs/owner-setup.md` in library for the setup); if the secret is missing, the run ends green with "skip". With `STOP` in this repo or in `perpetua-labs/state`, it does nothing; if it cannot read `state`, it reports "cannot verify STOP", likewise does nothing and ends red (secret set, but the right is missing). An issue (any author) at the money or publication gate that carries `go` is set back to `clarify`, unless the line `Owner approval: <gate> <comment URL>` names the current gate and points to an owner comment on the issue that is no reconciler comment, is not newer than the `go` and is newer than the gate time (`gate_since`: the last recorded change of the gate into its value, else the first recorded body edit, else the creation; an edit that only writes this line does not count). A `go` label alone never counts, also not under the owner login. The rights collection issue (gate `rights` with title `Rights collection`) never stays in `go`. A `rights` gate on any other issue is a misuse: VIOLATION in the log, held like an invalid value (never `go`; an agent issue gets the one comment below). An agent issue with an empty or invalid gate never goes to `go` (money fail-safe); instead it writes one comment per issue (marker `reconciler:owner-gate`) so that the dot corrects the field in the next run. A formatted owner issue without a status label (the form sets none) is set once to `clarify`, so that the dot can judge it for a GO. It does not evaluate the form field `clarify_owner`. An issue whose author is not an owner login counts as an agent issue. An error on one issue does not abort the run; the other issues continue, and the run then ends red. CRLF line endings are read like LF.

Tests: `.github/workflows/tests.yml` runs them on every push and PR (workflow token read-only). The fixture equality (`FixtureSyncTests`) needs a library checkout (`../library` or `PERPETUA_LIBRARY`). Only on a push to `main` with `LIBRARY_TOKEN` set does the workflow check out library with it, and the drift tests must run (`PERPETUA_LIBRARY_REQUIRED`, no skipping). PRs and other branches have no secret; there the tests are skipped (known gap, checkable locally with a sibling checkout).

## Emergency stop (Not-Aus)

The file `STOP` in the repo is the switch. It is created and removed only through the workflow `.github/workflows/kill-switch.yml` (or by hand in the web editor). This section is the one place for the procedure (rule: core `AGENTS.md` A1; what the dot does on `STOP`: `perpetua-labs/state` README, section Kill switch). The private repo `perpetua-labs/state` has the same switch: the same workflow `kill-switch` (on click only, about one private Actions minute per run, no third-party actions, default token read-only) and the same fallback with `STOP` in `state`; everything below applies there in the same way.

- Stop: GitHub, Actions tab, workflow `kill-switch`, Run workflow, action `stop`. The same works in the GitHub app via Actions (not yet tested there; if the button is missing, use the web editor or Actions in the browser).
- Resume: the same path with action `resume`.
- Fallback c: In the web editor, create the file `STOP` (content does not matter) or delete it. The workflow is not needed for this.
- With `STOP`, the dot first ends its running agents and Codex tasks on every run, then itself. The wake job does not wake the dot. `wake.yml` posts no comment on schedule or on manual start and writes `stopped` to the log. This applies to `STOP` in `dot-wake` and to `STOP` in `state`; the wake job reads `state` with the secret `LIBRARY_TOKEN` and first proves read access via the file listing of `state` (a private repo also answers with 404 without access). If this access is missing or a status cannot be read, the wake job does not wake and ends red (fail closed). Comments on PR #1 are recorded as before; the dot therefore starts only to see `STOP`, and ends at once.
- Resume: after `STOP` is removed, everything starts up again automatically, the wake job included. No further step is needed.
- Both actions are idempotent: `stop` with `STOP` present and `resume` without `STOP` do nothing and report success.
- Note: In public repos GitHub disables schedules after 60 days without activity. During a stop there are no wake commits. After a stop longer than 60 days, re-enable the schedule in Actions.

## Renew the interaction limit

Outsiders are locked out by a GitHub interaction limit to collaborators only (no comments, issues or PRs). GitHub allows at most 6 months.

- Set: 2026-12-20
- **Expires: 2027-06-20** (renew beforehand and update this date)
- Renew: `gh api -X PUT repos/perpetua-labs/dot-wake/interaction-limits -f limit=collaborators_only -f expiry=six_months`
