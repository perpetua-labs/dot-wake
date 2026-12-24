#!/usr/bin/env python3
"""Label reconciler for the work queue in every issue repository of perpetua-labs.

Enforces the label invariants of the work system (docs/work-system.md of the work system
spec) on the open issues of every issue repository of the org (item 21: every repository with
Issues on that is not archived, the same set as command repo-list of the ledger repository's
README) and fixes what it can. Standard library only.

The logs of this repository are public: output contains issue keys, label names and counts
only, never titles, bodies or comments. An issue key names the repository only when the org
list says it is public; any other repository is named `repo-<id>` (its numeric GitHub id,
which tells nothing to anyone without access), and its errors show type and HTTP status
only (log_name, Target).

After the labels it wakes the dot at most once (comment `wake` on dot-wake PR #1) when an
open `go` issue got a body edit or label change after the newest wake (owner Q50 part 2;
wake_step). The reference is the newest of the last wake file, the newest comment on PR #1
and the start of the newest ledger run. The ledger lock in the ledger repository must not be
held, and the change must come from another account than the dot's. Unknown actor: no wake.

At the end of a full pass over every issue repository of the org without any error (not in a
dry run, only on a GitHub Actions runner and only with the workflow token DOT_WAKE_TOKEN) it
writes state/reconcile-pass.json on the branch reconcile-pass of dot-wake (PASS_PATH,
PASS_BRANCH): the start and end time of the pass, the blob SHA of this file and, per open issue
that carries the label parallel, whether an owner login set it (record_pass; item 13 phase 3, the
Dot's money and publication approval; item 22 A2c, the owner's parallel label). STOP is checked
again right before that write.

Before any write it checks STOP on main of perpetua-labs/dot-wake and of the ledger
repository; when either has STOP or cannot be read, it does nothing
(cannot be read: exit code 1, a token permission is missing).
An error on one issue is logged and the run continues; the exit code is 1 then.

Accounts and the ledger repository come from the environment only (repository variables of
dot-wake, passed by reconcile.yml), so this public file names no login and no private
repository: OWNER_LOGINS (comma-separated owner logins), DOT_LOGIN (the dot's account) and
LEDGER_REPO (the ledger repository, ORG/NAME). Fail closed: without LEDGER_REPO nothing runs
(STOP cannot be verified); without OWNER_LOGINS no label is changed and no pass record is
written (no owner, so no owner approval and no go); without DOT_LOGIN there is no edit wake.
Each case logs one error line and ends the run red, never silent.

Usage:
  reconcile.py [--dry-run] [--gh] [--org ORG] [--repo NAME ...]
    --dry-run  plan only, write nothing
    --gh       use the gh CLI as transport (local runs) instead of LIBRARY_TOKEN
    --repo     only these issue repositories of the org (repeatable; NAME or ORG/NAME)
"""

import argparse
import base64
import datetime
import hashlib
import http.client
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

STATUS = ["clarify", "go", "blocked", "done", "verified", "archived", "parked/hold", "future"]
TYPES = ["bug", "feature", "optimization", "chore", "question"]
PRIORITIES = ["critical", "high"]

# Section headings that make an issue "formatted" (issue form of the work system spec,
# .github/ISSUE_TEMPLATE/item.yml). Parent, Model and effort (wish) (old issues: Model tier),
# ui and clarify_owner are optional.
REQUIRED_SECTIONS = [
    "Requirement (verbatim)",
    "Success Criteria (= DoD)",
    "Created by",
    "Type",
    "Priority",
    "Target repo",
    "Owner gate",
    "Implemented",
    "Verify",
    "History",
]

# Every comment the reconciler posts carries this marker, so its own comments (posted
# with the owner's token) never count as owner approval.
RECONCILER_MARKER = "<!-- reconciler -->"
RAW_COMMENT = (
    "Reconciler: removed status label(s) {labels} - this issue is not formatted yet "
    "(work system spec, docs/work-system.md: raw issues carry no status label). The "
    "formatting agent treats a status label set by the owner as the owner's intent and sets "
    "it again after formatting.\n\n"
    + RECONCILER_MARKER
)
# The posted comments name the spec without its repository: an issue repository may be
# public, and the spec repository is private (21-coldread-47 M1).
# Posted once per issue (the second marker prevents repeats) when an agent issue is held
# because of its Owner gate field: an empty or invalid value (V20). The comment changes
# updated_at, so the dot re-evaluates the issue on its next run and fixes the field (work
# system spec, docs/work-system.md, Owner gate field).
GATE_MARKER = "<!-- reconciler:owner-gate -->"
GATE_COMMENT = (
    "Reconciler: the Owner gate field of this agent issue is {problem}, so it is not "
    "lifted to go. Dot: set a valid value (none, pilot, money, publication), "
    "judged from the issue text; the normal "
    "flow follows (work system spec, docs/work-system.md).\n\n" + GATE_MARKER + "\n"
    + RECONCILER_MARKER
)
# Posted once per issue (marker) when a go at a money or publication gate is reset and
# the newest go label carries an owner login: the owner may have set it, but the reconciler
# (owner token) and the setup tooling label under the same login, so a label proves
# nothing (5-audit-6 B1).
APPROVAL_MARKER = "<!-- reconciler:owner-approval -->"
APPROVAL_COMMENT = (
    "Reconciler: go removed. The Owner gate is {gate}, and a go label is no approval "
    "there (automation labels under the owner login too). The owner approves in a comment; "
    "the dot judges it and writes the line `Owner approval: {gate} <comment URL>`, then "
    "sets go (work system spec, docs/work-system.md, GO).\n\n" + APPROVAL_MARKER + "\n"
    + RECONCILER_MARKER
)

# A form section opens with its heading as GitHub renders the issue form: this prefix and the
# field label, alone on its line (trailing blanks allowed), outside a fenced code block
# (13-audit-2 F8). Any other heading line is text of the section it stands in.
FORM_HEADING = "### "


# ---------------------------------------------------------------- parsing


def _form_heading(line):
    """The form section a line opens ("### <label>", trailing blanks and tabs allowed), or None."""
    if not line.startswith(FORM_HEADING):
        return None
    name = line[len(FORM_HEADING):].rstrip(" \t")
    return name if name in FORM_RANK else None


def _split_sections(body):
    """[(form section, value)] in body order. Only a form heading (_form_heading) outside a fenced
    code block opens a section (fences as in has_backlog_marker); every other line, other headings
    included, is text of the open section, and text before the first section is ignored."""
    out = []
    current = None
    lines = []
    fence = None
    for line in _lf(body).splitlines():
        match = FENCE.match(line)
        name = None
        if fence is None:
            if match and not (match.group(1)[0] == "`" and "`" in match.group(2)):
                fence = match.group(1)
            else:
                name = _form_heading(line)
        elif (match and match.group(1)[0] == fence[0] and len(match.group(1)) >= len(fence)
              and not match.group(2).strip()):
            fence = None
        if name is not None:
            if current is not None:
                out.append((current, _clean("\n".join(lines))))
            current = name
            lines = []
        elif current is not None:
            lines.append(line)
    if current is not None:
        out.append((current, _clean("\n".join(lines))))
    return out


def parse_sections(body):
    """Return {form section: value} of a body in the shape of the issue form: its sections in
    the form's order (FORM_RANK), each at most once. Any other body gives {}, so free text that
    holds the headings out of order or twice is never formatted (13-audit-2 F8; a repeated
    heading was pasted text, 5-audit-6 m1)."""
    pairs = _split_sections(body)
    ranks = [FORM_RANK[name] for name, _ in pairs]
    if any(a >= b for a, b in zip(ranks, ranks[1:])):
        return {}
    return dict(pairs)


# Form sections (issue form of the work system spec); only these names are logged.
FORM_SECTIONS = REQUIRED_SECTIONS + ["Parent", "Model and effort (wish)", "Model tier", "ui",
                                     "clarify_owner"]
# Position of each form section in the form; the old name Model tier holds the place of
# Model and effort (wish), so a body has at most one of the two.
FORM_ORDER = ["Requirement (verbatim)", "Success Criteria (= DoD)", "Created by", "Parent", "Type",
              "Priority", "Target repo", "Model and effort (wish)", "Owner gate", "ui",
              "clarify_owner", "Implemented", "Verify", "History"]
FORM_RANK = {name: rank for rank, name in enumerate(FORM_ORDER)}
FORM_RANK["Model tier"] = FORM_RANK["Model and effort (wish)"]


def duplicate_sections(body):
    """Form section names that occur more than once (other headings are never named,
    the log is public)."""
    names = [name for name, _ in _split_sections(body)]
    return [name for name in FORM_SECTIONS if names.count(name) > 1]


def _clean(text):
    text = text.strip()
    return "" if text == "_No response_" else text


def is_formatted(sections):
    return all(name in sections for name in REQUIRED_SECTIONS)


# A system backlog: an issue whose body automation maintains by this marker line, so it is no
# work item. Two conditions (item 21): the body holds the marker as a line of its own (trailing
# blanks and CR allowed, nothing before it) outside a fenced code block, so quoting the marker in
# prose or code never counts; and the issue author is an owner login, so nobody else can exempt
# an issue by adding the line to its body.
BACKLOG_MARKER = "<!-- perpetua-labs-security-backlog -->"
# CommonMark fence: up to 3 spaces, then at least 3 backticks or at least 3 tildes, then the rest
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


def has_backlog_marker(body):
    """The marker line outside a fenced code block. Fences as in CommonMark: an opening backtick
    fence has no backtick in its info string; a fence closes only with the same character, at
    least as long, and nothing but blanks after it; an unclosed fence runs to the end."""
    fence = None
    for line in _lf(body).split("\n"):
        match = FENCE.match(line)
        if fence is None:
            if match and not (match.group(1)[0] == "`" and "`" in match.group(2)):
                fence = match.group(1)
            elif line.rstrip() == BACKLOG_MARKER:
                return True
        elif (match and match.group(1)[0] == fence[0] and len(match.group(1)) >= len(fence)
              and not match.group(2).strip()):
            fence = None
    return False


def is_backlog(issue):
    """A system backlog: the marker line (has_backlog_marker) in an issue an owner login opened."""
    return has_backlog_marker(issue.get("body")) and is_owner((issue.get("user") or {}).get("login"))


def created_by_agent(sections):
    """The form field `Created by: agent`. Q19 a names "Created by agent + parent": the
    Parent field records the cause when there is one ("none" allowed), it is no condition
    for go (5-audit-6 n3). The field is body text anyone can write, so the lift to go also
    needs an owner login as author (lifted_by_agent, 21-coldread-47 M2)."""
    return sections.get("Created by", "").strip().lower().startswith("agent")


# The owner logins: the repository variable OWNER_LOGINS (comma-separated), passed by
# reconcile.yml. No default, so this public file names no login. Empty or unset: no owner
# is known, and run() changes no label (fail closed, no_owner_logins).
OWNER_LOGINS = tuple(o.strip() for o in os.environ.get(
    "OWNER_LOGINS", "").split(",") if o.strip())


def is_owner(login, owners=OWNER_LOGINS):
    """GitHub logins are case-insensitive; a missing login is no owner."""
    return bool(login) and login.lower() in {o.lower() for o in owners}


def is_agent_issue(issue, sections):
    """Agent issue for the invalid-gate comment and for clarify without status. The
    immutable author (user.login) counts too (fail-safe). Automation writes under the
    owner login, so for its issues only the field counts; therefore the money and
    publication gates do not depend on this test and hold on every issue (5-audit-6 m3).
    Lifting to go uses lifted_by_agent(), so an issue the agent account opened for the
    owner is not lifted without the owner's GO."""
    author = (issue.get("user") or {}).get("login")
    return created_by_agent(sections) or not is_owner(author)


def lifted_by_agent(issue, sections):
    """An agent issue the reconciler may lift to go: the field `Created by: agent` and, as
    author, an owner login or the dot's account (DOT_LOGIN), the two logins automation
    opens agent issues under (README, Gate rules). The same body from any other author
    (an outsider, no author) is not lifted (21-coldread-47 M2)."""
    author = (issue.get("user") or {}).get("login")
    return created_by_agent(sections) and (is_owner(author) or is_dot(author))


def is_dot(login):
    """The dot's account (DOT_LOGIN, compared without case); nobody while DOT_LOGIN is empty."""
    return bool(login) and bool(DOT_LOGIN) and login.lower() == DOT_LOGIN


# Owner gates (rule A6 of the central agent rules). pilot is accepted after the build (done ->
# verified), so a pilot issue may be built. money and publication wait for the owner.
# An invalid or empty value is reported and handled like money (fail-safe:
# never lifted to go); an agent issue gets one GATE_COMMENT so the dot fixes it.
# There is no rights gate (owner Q45, 2026-12-21): rights is an invalid value.
# A formatted owner issue without status goes to clarify once, so the dot judges
# it for GO (5-audit-5 M1). The form field clarify_owner is informational only:
# the reconciler ignores it; the only waits are the Owner gate values (Q11).
# A go at a waiting gate (any issue, any author) stays only with the owner's approval
# for exactly that gate value (owner_approved_go); otherwise it goes back to clarify,
# also when the gate changed after the go (5-audit-6 B1). The approval must also
# postdate the last change of the gate into its current value (gate_since, from the
# body edit history; 13-audit-7 A7-2).
GATES_BUILDABLE = ("none", "pilot")
GATES_WAITING = ("money", "publication")
GATES_APPROVABLE = ("money", "publication")
APPROVAL_LINE = re.compile(r"^Owner approval:[ \t]*([A-Za-z]+)[ \t]+(\S+)[ \t]*$", re.MULTILINE)
COMMENT_ID = re.compile(r"#issuecomment-(\d+)$")


def owner_gate(sections, duplicates=()):
    """Normalized Owner gate field: one of the values, or None when invalid
    (a repeated Owner gate heading is invalid, 5-audit-6 m1)."""
    if "Owner gate" in duplicates:
        return None
    value = sections.get("Owner gate", "").strip().lower()
    return value if value in GATES_BUILDABLE + GATES_WAITING else None


def _lf(text):
    """Normalize CRLF and CR line endings (bodies edited on Windows or via the API)."""
    return (text or "").replace("\r\n", "\n").replace("\r", "\n")


def newest_go(events):
    """The newest `labeled` event for go, or None."""
    gos = [ev for ev in events
           if ev.get("event") == "labeled" and (ev.get("label") or {}).get("name") == "go"]
    return max(gos, key=lambda ev: ev.get("created_at", "")) if gos else None


def _gate_of(text):
    """Normalized Owner gate of a body text (None when missing, invalid or repeated)."""
    return owner_gate(parse_sections(text), duplicate_sections(text))


def gate_since(edits, body, created_at, gate):
    """ISO time the Owner gate got its current value `gate`, or None (fail closed).

    edits: the body edits of the issue (GitHub userContentEdits: editedAt, diff). The
    diff is the full body after that edit (checked against library: the newest diff is
    the current body). The time is, in this order (V26, 5-audit-8 A8-2):
    - the last recorded change into `gate` (the previous recorded body had another value);
    - else the first recorded edit: the body before it is not recorded, so it may have
      set the gate (fail safe);
    - else created_at (no body edit); a missing created_at gives None (#6 cold read 13
      F16), never an empty string that every comment time would pass.
    A line-only edit never moves the time (V31, #6 cold read 12 B1): an edit whose text
    differs from the previous recorded text only by `Owner approval` lines, or a first
    recorded edit that holds such a line (the dot writes the line in a body write of its
    own, state README step 6 b, so the body before it is the same text without the line).
    So the approval the dot writes in step 6 b still holds in step 7 of the same run.
    None when an edit has no time or text, or when the history does not end at the
    current body (an edit ran in between; the next run reads it again).
    """
    ordered = sorted(edits, key=lambda e: e.get("editedAt") or "")
    if any(not e.get("editedAt") or not isinstance(e.get("diff"), str) for e in ordered):
        return None
    texts = [_lf(e["diff"]) for e in ordered]
    if texts and texts[-1] != _lf(body):
        return None
    since, prev = created_at or None, None
    for i, (edit, text) in enumerate(zip(ordered, texts)):
        value = _gate_of(text)
        if i == 0:
            if not APPROVAL_LINE.search(text):
                since = edit["editedAt"]
        elif (_without_approval(text) != _without_approval(texts[i - 1])
              and value == gate and prev != gate):
            since = edit["editedAt"]
        prev = value
    return since


def _without_approval(text):
    """Body lines without `Owner approval` lines and blank lines, line ends stripped: two
    texts that differ only by such lines compare equal (V31)."""
    return [line.rstrip() for line in text.split("\n")
            if line.strip() and not APPROVAL_LINE.match(line)]


def owner_approved_go(body, gate, events, comments_fn, since_fn, owners=OWNER_LOGINS):
    """True when the newest `go` at a money or publication gate carries the owner's
    approval for exactly that gate: the body has a line
    `Owner approval: <gate> <comment URL>` (the agent judges the comment, A6 a, and
    writes the line) with gate equal to the current field value. The cited comment
    must exist on this issue, be by an owner login, not be a reconciler comment
    (marker), predate the go and be newer than the last change of the gate into its
    current value (since_fn, see gate_since; None means unknown, not approved). A go
    label never counts, whoever set it: the reconciler (owner token), the setup tooling
    and the owner all label under the owner login (5-audit-6 B1). The comment text is
    not read here."""
    if gate not in GATES_APPROVABLE:
        return False
    last = newest_go(events)
    if last is None:
        return False
    ids = set()
    for line_gate, url in APPROVAL_LINE.findall(_lf(body)):
        m = COMMENT_ID.search(url)
        if m and line_gate.lower() == gate:
            ids.add(m.group(1))
    if not ids:
        return False
    since = since_fn()
    if since is None:
        return False
    when = last.get("created_at", "")
    for c in comments_fn():
        if (str(c.get("id")) in ids
                and is_owner((c.get("user") or {}).get("login"), owners)
                and RECONCILER_MARKER not in (c.get("body") or "")
                and since < c.get("created_at", "") <= when):
            return True
    return False


def field_choice(sections, name, allowed):
    value = sections.get(name, "").strip().lower()
    return value if value in allowed else None


# ---------------------------------------------------------------- planning


def latest_labeled(events, candidates):
    """Name of the candidate label added last according to the issue events."""
    best = None
    for ev in events:
        if ev.get("event") != "labeled":
            continue
        name = (ev.get("label") or {}).get("name")
        if name in candidates and (best is None or ev.get("created_at", "") >= best[0]):
            best = (ev.get("created_at", ""), name)
    return best[1] if best else None


# Several status labels without known order: the most cautious one wins, so nothing is
# built twice or past a hold; go loses to every other status (5-audit-6 m2).
STATUS_PRECEDENCE = ("archived", "verified", "done", "parked/hold", "future", "blocked",
                     "clarify", "go")


def plan_issue(issue, events_fn, comments_fn=lambda: [], edits_fn=lambda: []):
    """Return (actions, notes) for one issue.

    actions: list of ("add"|"remove", label) or ("comment", text)
    notes:   short strings with label names only (safe for public logs)
    events_fn, comments_fn, edits_fn: callables returning the issue events, comments
    and body edits (gate history), only called when needed
    """
    labels = [lbl["name"] for lbl in issue.get("labels", [])]
    sections = parse_sections(issue.get("body"))
    status = [name for name in labels if name in STATUS]
    types = [name for name in labels if name in TYPES]
    prios = [name for name in labels if name in PRIORITIES]
    actions, notes = [], []

    if is_backlog(issue):
        # a system backlog is no work item: no label rule, no comment, no violation
        return actions, ["system backlog, skipped"]
    if not is_formatted(sections):
        notes.append("raw")
        if status:
            for name in status:
                actions.append(("remove", name))
            actions.append(("comment", RAW_COMMENT.format(labels=", ".join(status))))
            notes.append("status label on raw issue removed: " + ",".join(status))
        return actions, notes

    dups = duplicate_sections(issue.get("body"))
    for name in dups:
        notes.append("VIOLATION duplicate section: " + name)
    agent = lifted_by_agent(issue, sections)  # lifts to go
    claimed = created_by_agent(sections) and not agent  # the field without an owner author
    gated = is_agent_issue(issue, sections)  # invalid-gate comment, clarify without status

    # status: exactly one; compute the target, then diff against the labels
    current = status[0] if len(status) == 1 else None
    if len(status) > 1:
        current = latest_labeled(events_fn(), status)
        if current is None:
            current = next(s for s in STATUS_PRECEDENCE if s in status)
            notes.append("several status labels, latest unknown, kept by precedence: " + current)
        else:
            notes.append("several status labels, latest: " + current)
    target = current
    gate = owner_gate(sections, dups)
    waiting = gate not in GATES_BUILDABLE  # money, publication or invalid
    label = gate or "invalid"
    problem = hint = None
    if gated and gate is None:
        notes.append("VIOLATION agent issue with invalid Owner gate, handled like money")
        if current in (None, "clarify", "go"):
            problem = "empty or invalid"
    if current is None:
        if agent and not waiting:
            target = "go"
            notes.append("agent issue without status -> go")
        elif gated and waiting:
            target = "clarify"
            notes.append("agent issue at %s gate without status -> clarify" % label)
        elif claimed:
            target = "clarify"
            notes.append("agent field on an issue not opened by an owner login or the dot account, not lifted "
                         "-> clarify")
        else:
            # owner issue in the form without status (the form sets none): clarify
            # once, so the dot judges the owner's text for GO (ledger README, step 6 b)
            target = "clarify"
            notes.append("formatted owner issue without status -> clarify (GO judgement)")
    elif current == "clarify" and agent and not waiting:
        target = "go"
        notes.append("agent issue in clarify -> go")
    elif current == "go" and waiting:
        events = events_fn()

        def since_fn():
            return gate_since(edits_fn(), issue.get("body"), issue.get("created_at"), gate)

        if owner_approved_go(issue.get("body"), gate, events, comments_fn, since_fn):
            notes.append("issue at %s gate in go, approved by owner" % label)
        else:
            target = "clarify"
            notes.append("issue at %s gate in go without owner approval -> clarify" % label)
            last = newest_go(events)
            if (gate in GATES_APPROVABLE and last is not None
                    and is_owner((last.get("actor") or {}).get("login"))
                    and not any(APPROVAL_MARKER in (c.get("body") or "")
                                for c in comments_fn())):
                hint = APPROVAL_COMMENT.format(gate=gate)
    for name in status:
        if name != target:
            actions.append(("remove", name))
    if target and target not in status:
        actions.append(("add", target))
    if problem and not any(GATE_MARKER in (c.get("body") or "") for c in comments_fn()):
        actions.append(("comment", GATE_COMMENT.format(problem=problem)))
        notes.append("owner gate comment posted (once)")
    if hint:
        actions.append(("comment", hint))
        notes.append("owner approval hint posted (once)")

    # type: exactly one, taken from the form field when missing
    field_type = field_choice(sections, "Type", TYPES)
    if not types:
        if field_type:
            actions.append(("add", field_type))
            notes.append("type label from field: " + field_type)
        else:
            notes.append("VIOLATION no type label and no valid Type field")
    elif len(types) > 1:
        keep = field_type if field_type in types else latest_labeled(events_fn(), types)
        if keep is None:
            notes.append("VIOLATION several type labels: " + ",".join(types))
        else:
            for name in types:
                if name != keep:
                    actions.append(("remove", name))
            notes.append("several type labels, kept: " + keep)

    # priority: at most one, from the form field when missing
    field_prio = field_choice(sections, "Priority", PRIORITIES)
    if not prios and field_prio:
        actions.append(("add", field_prio))
        notes.append("priority label from field: " + field_prio)
    elif len(prios) > 1:
        keep = field_prio if field_prio in prios else "critical"
        for name in prios:
            if name != keep:
                actions.append(("remove", name))
        notes.append("several priority labels, kept: " + keep)

    return actions, notes


# ---------------------------------------------------------------- transport


GRAPHQL_URL = "https://api.github.com/graphql"
# The Owner gate is body text and issue events carry no body edits, so the time of a
# gate change comes from the body edit history (read-only; 13-audit-7 A7-2).
EDITS_QUERY = (
    "query($owner: String!, $name: String!, $number: Int!, $after: String) {"
    " repository(owner: $owner, name: $name) { issue(number: $number) {"
    " userContentEdits(first: 100, after: $after) {"
    " pageInfo { hasNextPage endCursor } nodes { editedAt diff } } } } }"
)
EDIT_PAGES = 50


def _edit_nodes(graphql, repo, number):
    """All body edits of an issue (editedAt, diff), read in pages. Errors carry no
    answer content, so a failed read is logged by type and number only."""
    owner, _, name = repo.partition("/")
    nodes, after = [], None
    for _ in range(EDIT_PAGES):
        data = graphql({"query": EDITS_QUERY, "variables": {
            "owner": owner, "name": name, "number": number, "after": after}})
        if not isinstance(data, dict) or data.get("errors"):
            raise ApiError("GraphQL read of body edits failed on issue %d" % number)
        repo_data = (data.get("data") or {}).get("repository") or {}
        conn = (repo_data.get("issue") or {}).get("userContentEdits")
        if not isinstance(conn, dict) or not isinstance(conn.get("nodes"), list):
            raise ApiError("GraphQL answer without body edits on issue %d" % number)
        nodes.extend(conn["nodes"])
        page = conn.get("pageInfo") or {}
        if not page.get("hasNextPage"):
            return nodes
        after = page.get("endCursor")
        if not after:
            raise ApiError("GraphQL page without cursor on issue %d" % number)
    raise ApiError("too many body edit pages on issue %d" % number)


# Recent changes of one issue (owner Q50 part 2, A8-2, 13-audit-9 N2): the newest
# RECENT_CHANGES body edits and the newest RECENT_CHANGES label changes, one GraphQL call per
# issue (bounded cost). Comments, close, reopen and title changes are not asked for: they never
# wake. RECENT_CHANGES or more changes of one kind since the last wake: only the newest are read.
# A full window (RECENT_CHANGES entries of one kind) adds the entry (oldest time of that kind,
# WINDOW_FULL); when that time lies after the reference, older changes since the reference may
# be unread, and wake_step wakes fail-safe (13-audit-10 R1). WINDOW_FULL is no GitHub login
# (logins hold no "<"), so it never matches an account.
RECENT_CHANGES = 50
WINDOW_FULL = "<window full>"
WINDOW_EDGE_UNKNOWN = "9999-12-31T23:59:59Z"  # a full window whose nodes carry no time
RECENT_CHANGES_QUERY = (
    "query($owner: String!, $name: String!, $number: Int!) {"
    " repository(owner: $owner, name: $name) { issue(number: $number) {"
    " userContentEdits(last: %d) { nodes { editedAt editor { login } } }"
    " timelineItems(last: %d, itemTypes: [LABELED_EVENT, UNLABELED_EVENT]) { nodes { __typename"
    " ... on LabeledEvent { createdAt actor { login } }"
    " ... on UnlabeledEvent { createdAt actor { login } } } } } } }"
) % (RECENT_CHANGES, RECENT_CHANGES)


def _recent_changes(graphql, repo, number):
    """[(time, login)] of the recent body edits and label changes of an issue, any order.
    login is None when the actor is unknown (no actor, a deleted account)."""
    owner, _, name = repo.partition("/")
    data = graphql({"query": RECENT_CHANGES_QUERY, "variables": {
        "owner": owner, "name": name, "number": number}})
    if not isinstance(data, dict) or data.get("errors"):
        raise ApiError("GraphQL read of the recent changes failed on issue %d" % number)
    issue = ((data.get("data") or {}).get("repository") or {}).get("issue")
    if not isinstance(issue, dict):
        raise ApiError("GraphQL answer without issue %d" % number)
    entries = []
    for field, time_key, actor_key in (("userContentEdits", "editedAt", "editor"),
                                       ("timelineItems", "createdAt", "actor")):
        nodes = (issue.get(field) or {}).get("nodes") or []
        kind = [(node.get(time_key), (node.get(actor_key) or {}).get("login"))
                for node in nodes]
        kind = [(when, login) for when, login in kind if when]
        entries.extend(kind)
        if len(nodes) >= RECENT_CHANGES:
            # the oldest known time; a node without a time can only make the true edge older,
            # so this edge errs towards a wake. No time at all: an edge after any reference.
            oldest = min((when for when, _ in kind), key=_utc, default=WINDOW_EDGE_UNKNOWN)
            entries.append((oldest, WINDOW_FULL))
    return entries


def _file_text(answer):
    """Text of a file from the GitHub contents answer (base64). Errors carry no content."""
    if (not isinstance(answer, dict) or answer.get("encoding") != "base64"
            or not isinstance(answer.get("content"), str)):
        raise ApiError("unexpected contents answer for a file")
    try:
        return base64.b64decode(answer["content"]).decode("utf-8")
    except ValueError:  # binascii.Error and UnicodeDecodeError are ValueError
        raise ApiError("file content is not base64 UTF-8 text") from None


def _put_payload(text, message, sha, branch="main"):
    """Body of a contents API write on branch; sha names the blob it replaces (None: new
    file)."""
    payload = {"message": message, "branch": branch,
               "content": base64.b64encode(text.encode("utf-8")).decode("ascii")}
    if sha:
        payload["sha"] = sha
    return payload


class ApiError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def _redact(path, repo, log_name):
    """path without query; when log_name is set and differs from the repository name, every
    path segment equal to that name (any case) reads <log_name>. Whole segments only, so the
    text around it tells nothing about the name."""
    where = path.split("?")[0]
    name = repo.rpartition("/")[2].lower()
    if log_name is None or not name or name == log_name:
        return where
    return "/".join("<%s>" % log_name if seg.lower() == name else seg
                    for seg in where.split("/"))


class HttpApi:
    """GitHub REST over urllib with a token (used in Actions). log_name: the name of the
    repository in the public log (Target); error texts use it instead of the real name."""

    def __init__(self, repo, token, log_name=None):
        self.repo = repo
        self.token = token
        self.log_name = log_name

    def _where(self, path):
        return _redact(path, self.repo, self.log_name)

    def _call(self, method, path, payload=None):
        url = path if path.startswith("https://") else "https://api.github.com/" + path
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", "Bearer " + self.token)
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = resp.read()
                link = resp.headers.get("Link", "")
        except urllib.error.HTTPError as exc:
            raise ApiError("HTTP %s on %s %s" % (exc.code, method, self._where(path)),
                           exc.code) from None
        except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as exc:
            # network error or timeout; the type name only, no request content
            raise ApiError("%s on %s %s" % (type(exc).__name__, method, self._where(path))) from None
        return (json.loads(body) if body else None), link

    def _paged(self, path):
        out = []
        while path:
            page, link = self._call("GET", path)
            out.extend(page)
            m = re.search(r'<([^>]+)>;\s*rel="next"', link or "")
            path = m.group(1) if m else None
        return out

    def open_issues(self):
        """The one list read of a repository per reconcile (one request per 100 open issues
        and PRs)."""
        return self._paged("repos/%s/issues?state=open&per_page=100" % self.repo)

    def org_repos(self, org):
        """The org repository list, the same read as command repo-list of the ledger README
        (one request per 100 repositories)."""
        return self._paged("orgs/%s/repos?type=all&per_page=100" % org)

    def events(self, number):
        return self._paged("repos/%s/issues/%d/events?per_page=100" % (self.repo, number))

    def comments(self, number):
        return self._paged("repos/%s/issues/%d/comments?per_page=100" % (self.repo, number))

    def graphql(self, payload):
        return self._call("POST", GRAPHQL_URL, payload)[0]

    def edits(self, number):
        return _edit_nodes(self.graphql, self.repo, number)

    def root_names(self, repo):
        """File names in the root of main of repo (proves Contents read access)."""
        page, _ = self._call("GET", "repos/%s/contents?ref=main" % repo)
        if not isinstance(page, list):
            raise ApiError("unexpected contents answer for " + repo)
        return [entry.get("name") for entry in page]

    def add_labels(self, number, names):
        self._call("POST", "repos/%s/issues/%d/labels" % (self.repo, number), {"labels": names})

    def remove_label(self, number, name):
        try:
            self._call("DELETE", "repos/%s/issues/%d/labels/%s"
                       % (self.repo, number, urllib.parse.quote(name, safe="")))
        except ApiError as exc:
            if exc.status != 404:  # 404: label already gone, the goal is reached
                raise

    def newest_comment_time(self, number):
        """created_at of the newest comment of issue or PR `number`, None without comments.
        Two reads at most: the Link header of a one-per-page list names the last page, and
        that page holds the newest comment (comments are listed oldest first)."""
        first, link = self._call("GET", "repos/%s/issues/%d/comments?per_page=1"
                                 % (self.repo, number))
        last = re.search(r'<([^>]+)>;\s*rel="last"', link or "")
        if last:
            first, _ = self._call("GET", last.group(1))
        if not isinstance(first, list):
            raise ApiError("unexpected comments answer on issue %d" % number)
        return first[-1]["created_at"] if first else None

    def _contents(self, repo, path, ref="main"):
        return self._call("GET", "repos/%s/contents/%s?ref=%s"
                          % (repo, urllib.parse.quote(path), urllib.parse.quote(ref)))[0]

    def _get(self, path):
        return self._call("GET", path)[0]

    def _post(self, path, payload):
        return self._call("POST", path, payload)[0]

    def ensure_branch(self, repo, branch, base="main"):
        """Make branch from the head of base when it does not exist (needs Contents write).
        Returns True when it was made. Any other error than a 404 on the branch raises."""
        try:
            self._get("repos/%s/git/ref/heads/%s" % (repo, urllib.parse.quote(branch)))
            return False
        except ApiError as exc:
            if exc.status != 404:
                raise
        head = self._get("repos/%s/git/ref/heads/%s" % (repo, urllib.parse.quote(base)))
        target = head.get("object") if isinstance(head, dict) else None
        sha = target.get("sha") if isinstance(target, dict) else None
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise ApiError("unexpected ref answer for " + base)
        self._post("repos/%s/git/refs" % repo, {"ref": "refs/heads/" + branch, "sha": sha})
        return True

    def file_text(self, repo, path):
        """Text of a file on main of repo (needs Contents read on repo)."""
        return _file_text(self._contents(repo, path))

    def file_entry(self, repo, path, ref="main"):
        """(text, blob sha) of a file at ref (default main) of repo; the sha is needed to
        update it."""
        answer = self._contents(repo, path, ref)
        return _file_text(answer), answer.get("sha")

    def put_file(self, repo, path, text, message, sha=None, branch="main"):
        """Create or update a file on branch (default main) of repo (needs Contents write)."""
        self._call("PUT", "repos/%s/contents/%s" % (repo, urllib.parse.quote(path)),
                   _put_payload(text, message, sha, branch))

    def recent_changes(self, number):
        """[(time, login)] of the recent body edits and label changes of issue `number`."""
        return _recent_changes(self.graphql, self.repo, number)

    def comment(self, number, text):
        self._call("POST", "repos/%s/issues/%d/comments" % (self.repo, number), {"body": text})


class GhApi(HttpApi):
    """Same interface over the gh CLI (local runs, no token handling here)."""

    def __init__(self, repo, log_name=None):
        self.repo = repo
        self.log_name = log_name

    def _gh(self, args, payload=None, lines=False):
        cmd = ["gh", "api"] + args
        res = subprocess.run(
            cmd, input=json.dumps(payload) if payload is not None else None,
            capture_output=True, text=True, check=False,
        )
        if res.returncode != 0:
            # gh names the HTTP status on API errors; no response content is kept
            code = re.search(r"HTTP (\d{3})", res.stderr or "")
            raise ApiError("gh api failed on " + self._where(args[-1]),
                           int(code.group(1)) if code else None)
        if lines:
            return [json.loads(line) for line in res.stdout.splitlines() if line.strip()]
        return json.loads(res.stdout) if res.stdout.strip() else None

    def _paged(self, path):
        # one compact JSON object per line; works with old gh releases (no --slurp)
        return self._gh(["--paginate", "--jq", ".[]", path], lines=True)

    def graphql(self, payload):
        return self._gh(["-X", "POST", "--input", "-", "graphql"], payload)

    def add_labels(self, number, names):
        self._gh(["-X", "POST", "--input", "-", "repos/%s/issues/%d/labels" % (self.repo, number)],
                 {"labels": names})

    def root_names(self, repo):
        page = self._gh(["repos/%s/contents?ref=main" % repo])
        if not isinstance(page, list):
            raise ApiError("unexpected contents answer for " + repo)
        return [entry.get("name") for entry in page]

    def newest_comment_time(self, number):
        comments = self._paged("repos/%s/issues/%d/comments?per_page=100" % (self.repo, number))
        return comments[-1]["created_at"] if comments else None

    def _contents(self, repo, path, ref="main"):
        return self._gh(["repos/%s/contents/%s?ref=%s"
                         % (repo, urllib.parse.quote(path), urllib.parse.quote(ref))])

    def _get(self, path):
        return self._gh([path])

    def _post(self, path, payload):
        return self._gh(["-X", "POST", "--input", "-", path], payload)

    def put_file(self, repo, path, text, message, sha=None, branch="main"):
        self._gh(["-X", "PUT", "--input", "-",
                  "repos/%s/contents/%s" % (repo, urllib.parse.quote(path))],
                 _put_payload(text, message, sha, branch))

    def remove_label(self, number, name):
        try:
            self._gh(["-X", "DELETE", "repos/%s/issues/%d/labels/%s"
                      % (self.repo, number, urllib.parse.quote(name, safe=""))])
        except ApiError as exc:
            if exc.status != 404:  # 404: label already gone, the goal is reached
                raise

    def comment(self, number, text):
        self._gh(["-X", "POST", "--input", "-", "repos/%s/issues/%d/comments" % (self.repo, number)],
                 {"body": text})


# ---------------------------------------------------------------- run


# Not-Aus (rule A1 of the central agent rules): STOP on main of either repository stops the
# reconciler. The ledger repository (private, the run ledger and the second STOP) comes from
# the repository variable LEDGER_REPO (ORG/NAME), passed by reconcile.yml, so this public file
# never names it; the public log calls it LEDGER_LABEL (repo_label) and its API errors read
# <ledger> in place of its name (LEDGER_LOG_NAME, public_text). Empty, malformed or unset:
# main() runs nothing, because STOP cannot be verified (ledger_problem).
LEDGER_REPO = os.environ.get("LEDGER_REPO", "").strip()
LEDGER_LABEL = "the ledger repository"
LEDGER_LOG_NAME = "ledger"
STOP_REPOS = ("perpetua-labs/dot-wake", LEDGER_REPO)
ERRORS = (ApiError, ValueError, OSError, http.client.HTTPException)


def repo_label(repo):
    """The name of a STOP repository in the public log: the ledger repository by its role."""
    return LEDGER_LABEL if LEDGER_REPO and repo.lower() == LEDGER_REPO.lower() else repo


def public_text(text):
    """text with the ledger repository's full name replaced by <ledger> (any case): a last
    guard for error texts that did not come through a redacting api."""
    if not LEDGER_REPO:
        return text
    return re.sub(re.escape(LEDGER_REPO), "<%s>" % LEDGER_LOG_NAME, text, flags=re.IGNORECASE)


def ledger_problem():
    """None when LEDGER_REPO names a usable ledger repository, else the reason (log text):
    unset, not of the form ORG/NAME, or this repository itself."""
    if not LEDGER_REPO:
        return "repository variable LEDGER_REPO not set"
    owner, sep, name = LEDGER_REPO.partition("/")
    if not sep or owner.lower() != ORG.lower() or not re.fullmatch(r"[A-Za-z0-9._-]+", name) \
            or name in (".", ".."):
        return "repository variable LEDGER_REPO is not of the form %s/NAME" % ORG
    if LEDGER_REPO.lower() == STOP_REPOS[0].lower():
        return "repository variable LEDGER_REPO names this repository"
    return None


def no_owner_logins():
    """The log line when OWNER_LOGINS is empty or unset (fail closed), else None."""
    if OWNER_LOGINS:
        return None
    return ("error: repository variable OWNER_LOGINS not set, no owner login known: no label "
            "changed, no pass record written")


def stop_check(sources, out=print, after="nothing reconciled"):
    """sources: [(repo, api)]. Returns "ok", "stop" or "unverified". after: the end of the
    log line (what is not done).

    The root listing proves Contents read access, so a missing STOP is never
    confused with a missing permission (a private repo answers 404 for both).
    "stop" and "unverified" both mean: reconcile nothing. "unverified" with a
    configured token is a setup fault, so main() ends red then.
    """
    for repo, api in sources:
        try:
            names = api.root_names(repo)
        except ERRORS as exc:
            out("error: cannot verify STOP in %s (%s), %s"
                % (repo_label(repo), public_text(str(exc)), after))
            return "unverified"
        if "STOP" in names:
            out("stopped: STOP file present in %s, %s" % (repo_label(repo), after))
            return "stop"
    return "ok"


class Target:
    """One issue repository of a run: its api, its name in the public log and its full
    name (only to keep it out of the log). log_name "" gives the bare `#<N>` of a run over
    one api (run(api)). hidden: the public decision of the org list (discover passes
    `not public`), so a private repository named like `repo-<its id>` is hidden too
    (21-coldread-47 N2)."""

    def __init__(self, api, log_name, full_name=None, hidden=False):
        self.api = api
        self.log_name = log_name
        self.full_name = full_name
        self._hidden = hidden

    @property
    def hidden(self):
        """True when the log must not carry the repository name: the repository is not public,
        or (fail closed for a Target built by hand) log_name is not its name."""
        name = (self.full_name or "").rpartition("/")[2].lower()
        return self._hidden or (bool(name) and name != self.log_name)

    def key(self, number):
        return "%s#%d" % (self.log_name, number)

    def error_text(self, exc):
        """Error text for the log: the message for a public repository (it carries paths and
        statuses, never content); for a hidden one only type and HTTP status, so no message
        can leak the name, whatever raised it."""
        if not self.hidden:
            return str(exc)
        status = getattr(exc, "status", None)
        return type(exc).__name__ + (" HTTP %d" % status if isinstance(status, int) else "")


def log_name(entry):
    """Name of a repository of the org list in the public log: the lower-case name (as in the
    issue key) only when the API answer says public on both fields (`private` false and
    `visibility` public); else `repo-<id>`, the numeric repository id, or `repo-private`
    without a usable id (fail closed: missing, internal or contradicting visibility)."""
    if is_public(entry):
        return entry["name"].lower()
    rid = _repo_id(entry)
    return "repo-private" if rid is None else "repo-%d" % rid


def is_public(entry):
    """Public on both fields of the org list entry (`private` false, `visibility` public)."""
    return entry.get("private") is False and entry.get("visibility") == "public"


def _repo_id(entry):
    rid = entry.get("id")
    return rid if isinstance(rid, int) and not isinstance(rid, bool) else None


def discover(reader, org, only, repo_api, out):
    """The issue repositories of org, as command repo-list of the ledger README: every entry
    of the org list with has_issues true and archived false (one list read). only: names
    from --repo (NAME or ORG/NAME, any case); empty means all. repo_api(full name, log name)
    makes the api of one repository. Returns (targets, errors). A failed list read raises
    (the caller does nothing then); an entry without a usable name and a --repo name that is
    no issue repository are counted as errors, never named."""
    errors = 0
    wanted = set()  # with --repo names, only these, even when every one is refused
    for name in only:
        owner, _, rest = name.rpartition("/")
        if owner and owner.lower() != org.lower():
            errors += 1
            out("error: a --repo name of another owner, refused")
            continue
        wanted.add(rest.lower())
    found, targets, bad = set(), [], 0
    for entry in reader.org_repos(org):
        if not isinstance(entry, dict):
            bad += 1
            continue
        name = entry.get("name")
        if not isinstance(name, str) or not name or "/" in name:
            bad += 1
            continue
        if entry.get("has_issues") is not True or entry.get("archived") is not False:
            continue
        if only and name.lower() not in wanted:
            continue
        found.add(name.lower())
        shown = log_name(entry)
        full = "%s/%s" % (org, name)
        public = is_public(entry)
        rid = _repo_id(entry)
        # order: public names first by name, then hidden ones by numeric id, then those
        # without an id: the order shows no name
        order = (not public, not public and rid is None,
                 rid if not public and rid is not None else -1, shown)
        targets.append((order, Target(repo_api(full, shown), shown, full, hidden=not public)))
    if bad:
        errors += 1
        out("error: %d org list entry without a usable name, skipped" % bad)
    if wanted - found:
        errors += 1
        out("error: %d --repo name(s) are no issue repository of the org" % len(wanted - found))
    targets.sort(key=lambda pair: pair[0])
    return [target for _, target in targets], errors


def reconcile_issue(api, issue, dry_run, out, key=None, cache=None):
    """Plan and apply one issue. Returns (changed 0 or 1, violations). key: the issue key
    in the log (default `#<N>`). cache: a dict for the issue's reads (events "ev"), so the
    caller can reuse them."""
    number = issue["number"]
    key = key or "#%d" % number
    cache = {} if cache is None else cache

    def events_fn():
        if "ev" not in cache:
            cache["ev"] = api.events(number)
        return cache["ev"]

    def comments_fn():
        if "co" not in cache:
            cache["co"] = api.comments(number)
        return cache["co"]

    def edits_fn():
        if "ed" not in cache:
            cache["ed"] = api.edits(number)
        return cache["ed"]

    actions, notes = plan_issue(issue, events_fn, comments_fn, edits_fn)
    violations = 0
    for note in notes:
        out("%s %s" % (key, note))
        if note.startswith("VIOLATION"):
            violations += 1
    if not actions:
        return 0, violations
    adds = [a[1] for a in actions if a[0] == "add"]
    removes = [a[1] for a in actions if a[0] == "remove"]
    out("%s %s add=[%s] remove=[%s]" % (
        key, "plan" if dry_run else "fix", ",".join(adds), ",".join(removes)))
    if not dry_run:
        for name in removes:
            api.remove_label(number, name)
        if adds:
            api.add_labels(number, adds)
        for kind, text in actions:
            if kind == "comment":
                api.comment(number, text)
    return 1, violations


# Edit wake (owner Q50 part 2, decided 2026-12-21 01:27, 01:33 and the audit 8 fix round):
# a body edit or label change on a go issue wakes the dot through the usual wake comment on
# dot-wake PR #1. The reference is the newest of four marks: the last wake in
# state/last-wake.json (written by wake.yml), the reconciler's own last edit wake in
# state/edit-wake.json (written here after each posted wake, 13-audit-9 N1; a separate file, so
# it does not throttle wake.yml), the newest comment on PR #1, and the start of the newest run
# in the ledger. No mark at all: no wake, a warning line (never a wake on every run). Several
# edits within a few minutes give one wake: no wake while PR #1 got a comment in the last
# 5 minutes; the next run catches up. No wake while the ledger lock is held (a running dot sees
# the change at its checkpoints). A wake needs a body edit or label change after the reference
# by a known account other than the dot's (13-audit-9 N2: any such change, not only the newest);
# changes by the dot's account and changes with an unknown actor never wake.
WAKE_REPO = STOP_REPOS[0]
WAKE_PR = 1
WAKE_BODY = "wake"
WAKE_DEBOUNCE = datetime.timedelta(minutes=5)
WAKE_STATE_PATH = "state/last-wake.json"  # {"last_wake", "source", "count"}, written by wake.yml
EDIT_WAKE_PATH = "state/edit-wake.json"  # {"edit_wake", "count"}, written by the reconciler
# The dot's account: the repository variable DOT_LOGIN, passed by reconcile.yml (compared
# without case, is_dot). No default, so this public file names no login. Empty or unset: no
# edit wake (wake_step raises, the run ends red): no change could be told apart from the dot's.
DOT_LOGIN = os.environ.get("DOT_LOGIN", "").strip().lower()
ORG = "perpetua-labs"  # the issue repositories are discovered in this org at runtime
LEDGER_PATH = ".credo/process/state.json"  # "lock": null when free (ledger README)
LEDGER_LEASE_TOLERANCE = datetime.timedelta(minutes=2)  # LEASE_TOLERANCE of the ledger's tools/ledger.py
ISO = "%Y-%m-%dT%H:%M:%SZ"


def _utc(text):
    """A UTC time in ISO; a malformed value raises a fixed message, never the value itself
    (it can come from a file of a private repository, 21-coldread-47 N1)."""
    try:
        return datetime.datetime.strptime(text, ISO).replace(tzinfo=datetime.timezone.utc)
    except (TypeError, ValueError):
        raise ValueError("time not in the form YYYY-MM-DDTHH:MM:SSZ") from None


def edited_go(pairs):
    """[(updated_at, key, target, number)] of the open go issues of [(target, issue)], newest
    first (updated_at changes on a body edit, a label change and a comment). A system backlog
    (is_backlog) never wakes: its body is rewritten by automation and it is no work item."""
    found = [(i["updated_at"], t.key(i["number"]), t, i["number"]) for t, i in pairs
             if "pull_request" not in i and i.get("updated_at") and not is_backlog(i)
             and any(lbl.get("name") == "go" for lbl in i.get("labels", []))]
    return sorted(found, key=lambda f: (f[0], f[1]), reverse=True)


def read_ledger(api):
    """state.json of the ledger repository (LEDGER_REPO), the run ledger. Read with
    LIBRARY_TOKEN (Contents read on the ledger repository, the same right as the STOP
    check)."""
    data = json.loads(api.file_text(LEDGER_REPO, LEDGER_PATH))
    if not isinstance(data, dict) or "lock" not in data:
        raise ValueError("ledger without lock field")
    return data


def lock_held(lock, now):
    """True while the ledger lock (field `lock`, null when free) is held: its lease plus the
    tolerance of ledger.py has not run out. A stale lock counts as free, because acquire takes
    it over (A8-9). A lock without a usable lease_until is malformed (fail closed)."""
    if lock is None:
        return False
    lease = lock.get("lease_until") if isinstance(lock, dict) else None
    if not isinstance(lease, str):
        raise ValueError("ledger lock without lease_until")
    return now < _utc(lease) + LEDGER_LEASE_TOLERANCE


def newest_run_time(ledger):
    """Start of the newest run in the ledger (`time` of its run entry, set at acquire), None
    without runs. Every run entry must carry a valid time."""
    runs = ledger.get("runs")
    if not isinstance(runs, list):
        raise ValueError("ledger without runs list")
    times = []
    for run in runs:
        text = run.get("time") if isinstance(run, dict) else None
        if not isinstance(text, str):
            raise ValueError("ledger run without time")
        _utc(text)  # format check, ValueError when malformed
        times.append(text)
    return max(times, key=_utc) if times else None


def last_wake_time(wake_api):
    """last_wake of state/last-wake.json in dot-wake (written by wake.yml for each wake).
    None while the file does not exist (404); other read errors and a malformed file raise."""
    try:
        text = wake_api.file_text(WAKE_REPO, WAKE_STATE_PATH)
    except ApiError as exc:
        if exc.status == 404:
            return None
        raise
    data = json.loads(text)
    last = data.get("last_wake") if isinstance(data, dict) else None
    if not isinstance(last, str):
        raise ValueError("last-wake file without last_wake")
    _utc(last)  # format check
    return last


def read_edit_wake(wake_api):
    """The reconciler's own last edit wake, state/edit-wake.json in dot-wake:
    {"time", "count", "sha"}. time and sha are None while the file does not exist (404);
    other read errors and a malformed file raise (the run turns red, no wake)."""
    try:
        text, sha = wake_api.file_entry(WAKE_REPO, EDIT_WAKE_PATH)
    except ApiError as exc:
        if exc.status == 404:
            return {"time": None, "count": 0, "sha": None}
        raise
    data = json.loads(text)
    when = data.get("edit_wake") if isinstance(data, dict) else None
    count = data.get("count") if isinstance(data, dict) else None
    if not isinstance(when, str) or not isinstance(count, int) or isinstance(count, bool):
        raise ValueError("edit-wake file without edit_wake or count")
    _utc(when)  # format check
    return {"time": when, "count": count, "sha": sha}


def record_edit_wake(wake_api, mark, now, out):
    """Write the time of the wake just posted to state/edit-wake.json on main of dot-wake
    (contents API, workflow token with contents: write). A failed write is a warning only:
    the wake is out, and this run posts no second one; the next run may wake again."""
    count = mark["count"] + 1
    text = json.dumps({"edit_wake": now, "count": count}) + "\n"
    try:
        wake_api.put_file(WAKE_REPO, EDIT_WAKE_PATH, text, "edit wake #%d" % count, mark["sha"])
    except ERRORS as exc:
        out("wake: warning: edit wake not recorded (%s), the next run may wake again" % exc)
        return False
    out("wake: edit wake recorded in %s" % EDIT_WAKE_PATH)
    return True


def wake_step(api, wake_api, issues, dry_run, out, now=None, pairs=None, reader=None,
              failed=None):
    """At most one wake comment on PR #1 per run (STOP was checked before). Returns True
    when a wake is posted (or planned in a dry run). issues: the open issues read through api
    (one repository, bare `#<N>`); pairs: [(Target, issue)] of every issue repository instead
    (item 21). reader reads the ledger (default api); wake_api reads and writes
    dot-wake. failed: a list that gets the key of every candidate whose change read failed
    (logged, then the next candidate runs; run() counts them as errors). Every other read
    error raises."""
    failed = [] if failed is None else failed
    if not DOT_LOGIN:  # fail closed: no change could be told apart from the dot's own
        raise ValueError("repository variable DOT_LOGIN not set, no edit wake")
    now = now or datetime.datetime.now(datetime.timezone.utc).strftime(ISO)
    if pairs is None:
        target = Target(api, "")
        pairs = [(target, issue) for issue in issues]
    reader = reader or api
    go_edits = edited_go(pairs)
    if not go_edits:
        out("wake: no open go issue")
        return False
    newest_pr = wake_api.newest_comment_time(WAKE_PR)  # None: no comment on PR #1 yet
    if newest_pr is not None and _utc(newest_pr) > _utc(now) - WAKE_DEBOUNCE:
        out("wake: PR #%d had a comment in the last 5 min, next run" % WAKE_PR)
        return False
    ledger = read_ledger(reader)
    edit_mark = read_edit_wake(wake_api)
    marks = [mark for mark in (last_wake_time(wake_api), edit_mark["time"], newest_pr,
                               newest_run_time(ledger)) if mark]
    if not marks:
        out("wake: warning: no reference time (last wake, edit wake, PR #1 comment, "
            "ledger run), no edit wake")
        return False
    reference = max(marks, key=_utc)
    # candidates: go issues updated after the reference, newest first. updated_at also moves
    # on comments; the actor read below decides on body edits and label changes only.
    candidates = [(key, target, number) for when, key, target, number in go_edits
                  if _utc(when) > _utc(reference)]
    if not candidates:
        out("wake: no go issue changed since the last wake")
        return False
    if lock_held(ledger["lock"], _utc(now)):
        out("wake: ledger lock held, no wake")
        return False
    dot_seen = unknown_seen = False
    for key, target, number in candidates:  # one GraphQL read per candidate, until one wakes
        try:
            changes = target.api.recent_changes(number)
        except ERRORS as exc:
            # counted, and the next candidate still runs: one unreadable issue must not hide
            # an owner edit in another repository (21-coldread-47 M3). error_text keeps the
            # text of a hidden repository's error out of the log.
            failed.append(key)
            out("wake: error: go issue %s: %s" % (key, target.error_text(exc)))
            continue
        since = [login for when, login in changes
                 if _utc(when) > _utc(reference)]  # comments, close, title: not in the list
        if not since:
            continue
        other = any(login is not None and login != WINDOW_FULL and not is_dot(login)
                    for login in since)
        if other or WINDOW_FULL in since:
            if other:
                out("wake: go issue %s changed by another account since the last wake" % key)
            else:  # 13-audit-10 R1: a full window may hide an older change by another account
                out("wake: go issue %s, %d or more changes of one kind since the last wake, "
                    "older ones unread, wake (fail-safe)" % (key, RECENT_CHANGES))
            if dry_run:
                out("wake: plan comment on PR #%d (dry-run)" % WAKE_PR)
                return True
            wake_api.comment(WAKE_PR, WAKE_BODY)
            out("wake: comment posted on PR #%d" % WAKE_PR)
            record_edit_wake(wake_api, edit_mark, now, out)
            return True
        if None in since:  # unknown actor: never wake on a guess
            out("wake: go issue %s, actor of a change unknown, not counted" % key)
            unknown_seen = True
        if any(login is not None for login in since):
            out("wake: go issue %s, changes by the dot's account only" % key)
            dot_seen = True
    if unknown_seen:
        out("wake: no change by another known account since the last wake, no wake")
    elif dot_seen:
        out("wake: every change since the last wake was made by the dot's account, no wake")
    elif failed:
        out("wake: no readable go issue changed by another account, no wake")
    else:
        out("wake: no body edit or label change since the last wake, no wake")
    return False


# Pass record (item 13 phase 3): after a full pass over every issue repository of the org in
# which no read or write failed (all or nothing), the reconciler writes
# state/reconcile-pass.json on the branch reconcile-pass of this repository (workflow token):
# when the pass started, when it ended, and the blob SHA of this file. The Dot reads it
# through its connector at that ref: a go issue at money or publication whose updated_at lies
# before started_at was seen by this pass and kept go, so the reconciler found it approved
# (a not-approved one loses go, which moves updated_at past started_at). A pass with any error
# writes nothing: the old record stays, and its older started_at only makes more issues stale
# for the Dot (fail closed). The file is public and names no repository, not even as a hash
# (a hash of a short name can be confirmed by guessing). Its own branch keeps the history of
# main free of one commit per pass.
PASS_PATH = "state/reconcile-pass.json"
PASS_BRANCH = "reconcile-pass"
# version 2: no repository list; version 3 adds `parallel` (item 22 A2c); the Dot refuses a
# record of any other version (fail closed)
PASS_VERSION = 3
# started_at is the runner clock at the start of the pass minus this margin, so a runner clock
# ahead of GitHub's cannot date a change after the start as before it
PASS_CLOCK_MARGIN = datetime.timedelta(seconds=60)
# Only a GitHub Actions runner writes the record: GitHub keeps its clock in sync. A local clock
# can run any amount ahead, which would date a change after the start as before it.
PASS_RUNNER_VALUE = "true"


def pass_blocker(environ, pass_api):
    """Why a full pass may not write the record, or None. Only a run with GITHUB_ACTIONS
    exactly "true" (a runner) and the workflow token (pass_api: DOT_WAKE_TOKEN, never
    LIBRARY_TOKEN, whose commits would start workflows) writes it."""
    if environ.get("GITHUB_ACTIONS") != PASS_RUNNER_VALUE:
        return "not a GitHub Actions run, only a runner clock is trusted"
    if pass_api is None:
        return "no workflow token DOT_WAKE_TOKEN, the record is written with it only"
    return None


def git_blob_sha(data):
    """Git blob SHA-1 of bytes (`blob <length>\\0` and the bytes)."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def own_blob_sha():
    """Blob SHA of the reconcile.py that runs (the workflow runs the file of its commit)."""
    with open(os.path.abspath(__file__), "rb") as fh:
        return git_blob_sha(fh.read())


def _utc_now():
    return datetime.datetime.now(datetime.timezone.utc)


def pass_record(started_at, finished_at, rules_blob, parallel):
    """The pass record: no repository is named (a full pass covers every issue repository).
    parallel: parallel_key -> parallel_entry for every open issue that carries the label."""
    return {"version": PASS_VERSION, "started_at": started_at, "finished_at": finished_at,
            "rules_blob": rules_blob, "parallel": parallel}


# Item 22 A2c (owner Q80 a): the label that orders parallel work (ledger protocol, Terms,
# Parallel order). The Dot's verified issue read gets no issue events, so it cannot see who set
# the label; the pass record keeps that per issue under a hashed key.
PARALLEL_LABEL = "parallel"


def parallel_key(issue_id, updated_at):
    """Key of one issue in the record: sha256 hex of `<id>@<updated_at>`, id the issue's global
    GitHub id (the REST field `id`, in decimal), updated_at as the issue list read gave it. No
    repository name and no issue number go in, so a key confirms no guessed repository name. The
    time binds the entry to the issue as the pass saw it: any later change moves updated_at, and
    the Dot finds no entry (fail closed)."""
    text = "%d@%s" % (issue_id, updated_at)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def parallel_key_of(issue):
    """parallel_key of an issue list entry, or None (no entry) when its id is no integer above 0
    (a bool is none) or its updated_at no text."""
    issue_id, updated_at = issue.get("id"), issue.get("updated_at")
    if type(issue_id) is not int or issue_id <= 0 or not isinstance(updated_at, str):
        return None
    return parallel_key(issue_id, updated_at)


def _newest_labeled(events, name, actor_ok=None):
    """The newest `labeled` event of the label name (with actor_ok, only events whose actor login
    passes it), or None. Events come oldest first: on equal created_at the later event wins (>=),
    the rule of newest_labeled_event in the issue check of the ledger protocol."""
    newest = None
    for ev in events:
        if ev.get("event") == "labeled" and (ev.get("label") or {}).get("name") == name \
                and (actor_ok is None or actor_ok((ev.get("actor") or {}).get("login"))) \
                and (newest is None or (ev.get("created_at") or "") >= (newest.get("created_at") or "")):
            newest = ev
    return newest


def parallel_entry(events, owners=OWNER_LOGINS):
    """The record of one issue that carries parallel: by_owner, true when the newest labeled
    event of it is by an owner login; event, the id (a string) of the newest such event by an
    owner login, else None. The same values as parallel_by_owner and parallel_owner_label_event
    of the issue check of the ledger protocol for an issue that carries the label; no login is kept."""
    newest = _newest_labeled(events, PARALLEL_LABEL)
    owner_event = _newest_labeled(events, PARALLEL_LABEL, lambda login: is_owner(login, owners))
    by_owner = newest is not None and is_owner((newest.get("actor") or {}).get("login"), owners)
    event = None
    if owner_event is not None and owner_event.get("id") is not None:
        event = str(owner_event["id"])
    return {"by_owner": by_owner, "event": event}


def record_pass(wake_api, record, out):
    """Write the pass record to PASS_PATH on PASS_BRANCH of dot-wake (replacing the last one).
    A missing branch is made from main first (one time). Returns True when written. A failed
    read, branch creation or write is an error of the run (red): the old record stays, which
    only makes more issues stale for the Dot (fail closed). A commit or branch made with the
    workflow token starts no workflow."""
    try:
        try:
            _, sha = wake_api.file_entry(WAKE_REPO, PASS_PATH, ref=PASS_BRANCH)
        except ApiError as exc:
            if exc.status != 404:
                raise
            # 404: the file or the whole branch is missing; make the branch if needed
            if wake_api.ensure_branch(WAKE_REPO, PASS_BRANCH, "main"):
                out("pass: branch %s created from main" % PASS_BRANCH)
            sha = None
        text = json.dumps(record, sort_keys=True) + "\n"
        wake_api.put_file(WAKE_REPO, PASS_PATH, text,
                          "reconcile pass %s" % record["finished_at"], sha, branch=PASS_BRANCH)
    except ERRORS as exc:
        out("pass: error: record not written (%s)" % exc)
        return False
    out("pass: recorded in %s on branch %s" % (PASS_PATH, PASS_BRANCH))
    return True


def run(api, dry_run=False, out=print, wake_api=None, now=None, targets=None, reader=None,
        prior_errors=0, record=None, clock=None, write_pass=False, pass_api=None,
        started=None, stop_sources=None):
    """Reconcile all open issues of every target, then the edit wake (when wake_api is
    given). Returns (violations, errors). targets: [Target] (item 21; default: api alone,
    keys `#<N>`); reader reads the ledger for the wake (default api). prior_errors: errors
    counted before the run (discovery), included in the summary and the result.

    One list read per target (open_issues). A target whose list cannot be read is skipped
    whole: no label of it is touched on partial data, the run counts it as unreadable and
    as an error (red). An error on one issue is logged and counted; the other issues still
    run. The edit wake uses the targets that were read: a wake only adds work.

    record: a dict that run() fills with the times of the pass record: started_at (started,
    which main takes before the org list read, else the clock before the first issue list
    read, minus PASS_CLOCK_MARGIN) and finished_at. write_pass: also write the pass record
    with pass_api (main does, only for a full pass over every issue repository of the org on
    a runner with the workflow token; never in a dry run, never without pass_api). All or
    nothing: the record is written only when the pass had no error at all (prior_errors,
    list, issue and wake reads and writes) and stop_sources show no STOP right before the
    write; else the old record stays. clock: a callable giving the current UTC datetime
    (tests).
    """
    clock = clock or _utc_now
    if write_pass and record is None:
        record = {}
    started_at = ((started or clock()) - PASS_CLOCK_MARGIN).strftime(ISO)
    if targets is None:
        targets = [Target(api, "")]
    pairs = []
    changed = violations = unreadable = 0
    errors = prior_errors
    # item 22 A2c: only a pass that may write the record reads the events of parallel issues
    parallel = {} if write_pass and not dry_run and pass_api is not None else None
    # fail closed without owner logins: every issue would count as an agent issue and every
    # owner go would be removed, so no issue is reconciled (the edit wake still runs, it needs
    # no owner) and the error keeps the pass record out
    no_owner = no_owner_logins()
    if no_owner:
        errors += 1
        out(no_owner)
    for target in targets:
        try:
            issues = [i for i in target.api.open_issues() if "pull_request" not in i]
        except ERRORS as exc:
            errors += 1
            unreadable += 1
            out("%s error: issue list unreadable, repository skipped (%s)"
                % (target.log_name or "repository", target.error_text(exc)))
            continue
        for issue in sorted(issues, key=lambda i: i["number"]):
            pairs.append((target, issue))
            if no_owner:
                continue
            key = target.key(issue["number"])
            cache = {}
            try:
                c, v = reconcile_issue(target.api, issue, dry_run, out, key, cache)
                labels = [(label or {}).get("name") for label in issue.get("labels") or []]
                pkey = parallel_key_of(issue)
                if parallel is not None and PARALLEL_LABEL in labels and pkey is not None:
                    if "ev" not in cache:
                        cache["ev"] = target.api.events(issue["number"])
                    parallel[pkey] = parallel_entry(cache["ev"])
            except ERRORS as exc:
                errors += 1
                out("%s error: %s" % (key, target.error_text(exc)))
                continue
            changed += c
            violations += v
    if wake_api is not None:
        failed = []
        try:
            wake_step(api, wake_api, None, dry_run, out, now, pairs=pairs, reader=reader or api,
                      failed=failed)
        except ERRORS as exc:
            errors += 1
            out("wake: error: %s" % public_text(str(exc)))
        errors += len(failed)  # a failed change read of the wake is a read error too
    if record is not None:
        record["started_at"] = started_at
        record["finished_at"] = clock().strftime(ISO)
        if write_pass and not dry_run and pass_api is not None:
            if errors:
                # all or nothing: any error of the pass keeps the old record (fail closed)
                out("pass: not recorded (%d error%s in this pass), the old record stays"
                    % (errors, "" if errors == 1 else "s"))
            else:
                # STOP set during the pass: no record (a STOP read error is an error, red)
                state = (stop_check(stop_sources, out, "no pass record written")
                         if stop_sources else "ok")
                if state == "unverified":
                    errors += 1
                elif state == "ok" and not record_pass(
                        pass_api, pass_record(started_at, record["finished_at"],
                                              own_blob_sha(), parallel or {}), out):
                    errors += 1
    out("summary: repos=%d unreadable=%d open=%d changed=%d violations=%d errors=%d%s" % (
        len(targets), unreadable, len(pairs), changed, violations, errors,
        " (dry-run)" if dry_run else ""))
    return violations, errors


def main(argv=None, out=print, make_api=None, clock=None, environ=None):
    """environ: the environment (tests; default os.environ). make_api (tests): returns
    (reader, dot-wake api, repo_api), or with a fourth item the api of the pass record write
    (None: no workflow token); with three items the dot-wake api writes it."""
    environ = os.environ if environ is None else environ
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--org", default=ORG)
    parser.add_argument("--repo", action="append", default=[],
                        help="only this issue repository of the org (repeatable)")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--gh", action="store_true")
    args = parser.parse_args(argv)
    problem = ledger_problem()
    if problem:  # no ledger repository: STOP cannot be verified (fail closed, red)
        out("error: %s, cannot verify STOP, nothing reconciled" % problem)
        return 1
    if make_api is not None:  # tests: (reader, dot-wake api, repo_api(full name, log name))
        apis = make_api()
        reader, wake_api, repo_api = apis[:3]
        pass_api = apis[3] if len(apis) > 3 else wake_api
        sources = [(repo, wake_api) for repo in STOP_REPOS]
    elif args.gh:
        reader = GhApi(LEDGER_REPO, LEDGER_LOG_NAME)
        sources = [(repo, reader) for repo in STOP_REPOS]
        wake_api = GhApi(WAKE_REPO)
        pass_api = None  # the gh login is no workflow token: no pass record

        def repo_api(full, shown):
            return GhApi(full, shown)
    else:
        secret = environ.get("LIBRARY_TOKEN", "")
        if not secret:
            out("skip: LIBRARY_TOKEN secret not set "
                "(see docs/owner-setup.md of the work system spec)")
            return 0
        # LIBRARY_TOKEN: the org list, the issues of every issue repository and the ledger
        # (Contents read on the ledger repository; without it: cannot verify STOP, do
        # nothing). Its errors read <ledger> in place of its name (public log).
        reader = HttpApi(LEDGER_REPO, secret, LEDGER_LOG_NAME)
        # dot-wake is read with the workflow token
        workflow_token = environ.get("DOT_WAKE_TOKEN", "")
        own = HttpApi(STOP_REPOS[0], workflow_token or secret)
        sources = [(STOP_REPOS[0], own), (STOP_REPOS[1], reader)]
        wake_api = own  # the wake comment on PR #1 needs the workflow token (write)
        # the pass record only with the workflow token: a commit made with LIBRARY_TOKEN (a
        # PAT) on the record branch would start workflows
        pass_api = own if workflow_token else None

        def repo_api(full, shown):
            return HttpApi(full, secret, shown)
    state = stop_check(sources, out)
    if state != "ok":
        # STOP is wanted (green); cannot verify with a set token is a setup fault (red)
        return 1 if state == "unverified" else 0
    clock = clock or _utc_now
    started = clock()  # the start of the pass record: before the org list read
    try:
        targets, list_errors = discover(reader, args.org, args.repo, repo_api, out)
    except ERRORS as exc:  # no org list: nothing is reconciled (fail closed)
        out("error: org repository list unreadable, nothing reconciled (%s)" % exc)
        return 1
    if not targets:
        out("error: no issue repository found in the org, nothing reconciled")
        return 1
    # the pass record needs a pass over every issue repository of the org: none with --repo
    # or another org
    full = not args.repo and args.org.lower() == ORG.lower()
    blocker = pass_blocker(environ, pass_api) if full else None
    if blocker and not args.dry_run:
        out("pass: not recorded (%s), the old record stays" % blocker)
    try:
        _, errors = run(None, dry_run=args.dry_run, out=out, wake_api=wake_api,
                        targets=targets, reader=reader, prior_errors=list_errors,
                        clock=clock, write_pass=full and blocker is None, pass_api=pass_api,
                        started=started, stop_sources=sources)
    except ERRORS as exc:
        out("error: %s" % public_text(str(exc)))
        return 1
    # Violations are reported in the log, not fatal: a red run would only add noise.
    # Write errors are: the run turns red after all issues were tried.
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
