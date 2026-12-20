# dot-wake
Public wake channel for perpetua-labs-dot. No project memory, no project content.

- Every new comment on PR #1 wakes the dot (the workflow records each one as a wake); the usual comment is `wake`. The comment is only a signal; content runs through credo.
- `.github/workflows/wake.yml` is scheduled every 10 minutes (GitHub runs schedules best effort, often less often) and wakes only if the last wake was at least 30 minutes ago. Every wake, including one from the credo bridge, is recorded in `state/last-wake.json` with time, source and counter; these commits may also keep the repo active (not measured). Manual wakes (bridge, mailbox, comment) work at any time.
- Public so that the runner minutes cost nothing. Issues, wiki and projects are off. If the repo becomes private again, only the hourly schedule would remain (minute 17, about 720 of the 2,000 free minutes per month); this branch is untested.
- Do not lock PR #1: a lock also blocks the workflow's comment (HTTP 403, tested 2026-12-20).
- Manual start: `gh workflow run wake.yml -R perpetua-labs/dot-wake [-f force=true]`.

## Reconciler

`.github/workflows/reconcile.yml` checks the label rules of the work queue in `perpetua-labs/library` and corrects them (`tools/reconcile.py`; tests: `python3 -m unittest discover -s tools`, including the Not-Aus probe for `wake.yml` with a gh stub in `tools/test_wake_stop.py`). The trigger is the dot starting the workflow at the beginning of each run via `workflow_dispatch`; the 10-minute schedule is only a fallback, because GitHub can delay or skip scheduled runs. Specification: `docs/work-system.md` in library. The log is public and contains only issue numbers and label names. It needs the secret `LIBRARY_TOKEN` (see `docs/owner-setup.md` in library for the setup); if the secret is missing, the run ends green with "skip". With `STOP` in this repo or in `perpetua-labs/state`, it does nothing; if it cannot read `state`, it reports "cannot verify STOP", likewise does nothing and ends red (secret set, but the right is missing). What it enforces: `docs/work-system.md` in library, section Reconciler; the gate mechanics stand below (Gate rules). It does not evaluate the form field `clarify_owner`. An error on one issue does not abort the run; the other issues continue, and the run then ends red. CRLF line endings are read like LF.

Tests: `.github/workflows/tests.yml` runs them on every push and PR (workflow token read-only). The fixture equality (`FixtureSyncTests`) needs a library checkout (`../library` or `PERPETUA_LIBRARY`). Only on a push to `main` with `LIBRARY_TOKEN` set does the workflow check out library with it, and the drift tests must run (`PERPETUA_LIBRARY_REQUIRED`, no skipping). PRs and other branches have no secret; there the tests are skipped (known gap, checkable locally with a sibling checkout).

### Gate rules

This is the one place for the gate mechanics that the reconciler (`tools/reconcile.py`) and the dot (`perpetua-labs/state` README, through `tools/issue_check.py`, which calls the same functions) apply. The rule itself: core `AGENTS.md` A6 and `docs/work-system.md` in library (GO).

- Owner login: a login in `OWNER_LOGINS` of `tools/reconcile.py`, compared case-insensitively (as GitHub does).
- Author: an issue whose author is not an owner login counts as an agent issue (fail-safe) for the held-gate comment and for a formatted issue without status. Lifting to `go` follows `Created by: agent` alone, because automation opens issues under the owner login.
- Approval line: at the money or publication gate (any author) a `go` counts only with a line `Owner approval: <gate> <comment URL>` in the body. It is valid when its gate equals the current `Owner gate` value and the cited comment is on this issue, by an owner login, without the reconciler marker, newer than the gate time and not newer than the newest `go`.
- Gate time (`gate_since`, decision V26): the newest recorded body edit that changed `Owner gate` into its current value; else the first recorded body edit (the body before it is not recorded, so it may have set the gate); else the creation of the issue. An edit that only adds, replaces or removes the line `Owner approval` never counts (decision V31): a later edit is compared with the previous recorded body without such lines, and a first recorded edit that holds the line counts as line-only. Unknown (no approval counts) when an edit has no time or text, when the edit history does not end at the current body, or when the creation time is missing.
- Remaining cases: if one edit both set the gate and wrote the line, and it is the first recorded edit, the gate change goes unnoticed (V31; the dot writes the line in a body write of its own, so it never makes such an edit). A first recorded edit without the line counts as the gate setting even when it did not touch the gate (V26; an older owner comment is then no approval).
- Held gate: an empty, invalid or repeated `Owner gate` is held: never `go`, also not after a GO (money fail-safe, decision V20). The reconciler keeps or sets `clarify`; on an agent issue it writes one comment per issue (marker `reconciler:owner-gate`), so that the dot sets a valid value in its next run.
- Rights (rule: core `AGENTS.md` A6): the rights collection issue (gate `rights` with title `Rights collection`) never stays in `go`. A `rights` gate on any other issue is a misuse: VIOLATION in the log, held (Held gate).

Codes such as V20, V26 or V31 refer to the decision log of the pipeline build.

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
