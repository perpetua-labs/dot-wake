#!/usr/bin/env python3
"""Label reconciler for the work queue in perpetua-labs/library.

Enforces the label invariants of the work system (library docs/work-system.md)
on open issues and fixes what it can. Standard library only.

The logs of this repository are public: output contains issue numbers, label
names and counts only, never titles, bodies or comments.

After the labels it wakes the dot at most once (comment `wake` on dot-wake PR #1) when an
open `go` issue got a body edit or label change after the newest wake (owner Q50 part 2;
wake_step). The reference is the newest of the last wake file, the newest comment on PR #1
and the start of the newest ledger run. The ledger lock in perpetua-labs/state must not be
held, and the change must come from another account than the dot's. Unknown actor: no wake.

Before any write it checks STOP on main of perpetua-labs/dot-wake and
perpetua-labs/state; when either has STOP or cannot be read, it does nothing
(cannot be read: exit code 1, a token permission is missing).
An error on one issue is logged and the run continues; the exit code is 1 then.

Usage:
  reconcile.py [--dry-run] [--gh] [--repo OWNER/NAME]
    --dry-run  plan only, write nothing
    --gh       use the gh CLI as transport (local runs) instead of LIBRARY_TOKEN
"""

import argparse
import base64
import datetime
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

# Section headings that make an issue "formatted" (issue form library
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
    "(docs/work-system.md, raw issues carry no status label). The formatting agent "
    "treats a status label set by the owner as the owner's intent and sets it again after "
    "formatting.\n\n"
    + RECONCILER_MARKER
)
# Posted once per issue (the second marker prevents repeats) when an agent issue is held
# because of its Owner gate field: an empty or invalid value (V20). The comment changes
# updated_at, so the dot re-evaluates the issue on its next run and fixes the field (library
# docs/work-system.md, Owner gate field).
GATE_MARKER = "<!-- reconciler:owner-gate -->"
GATE_COMMENT = (
    "Reconciler: the Owner gate field of this agent issue is {problem}, so it is not "
    "lifted to go. Dot: set a valid value (none, pilot, money, publication), "
    "judged from the issue text; the normal "
    "flow follows (docs/work-system.md).\n\n" + GATE_MARKER + "\n" + RECONCILER_MARKER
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
    "sets go (docs/work-system.md, GO).\n\n" + APPROVAL_MARKER + "\n" + RECONCILER_MARKER
)

HEADING = re.compile(r"^#{2,3}\s+(.+?)\s*$")


# ---------------------------------------------------------------- parsing


def _split_sections(body):
    """[(heading, value)] for '## X' / '### X' sections, in body order."""
    out = []
    current = None
    lines = []
    for line in _lf(body).splitlines():
        m = HEADING.match(line)
        if m:
            if current is not None:
                out.append((current, _clean("\n".join(lines))))
            current = m.group(1)
            lines = []
        elif current is not None:
            lines.append(line)
    if current is not None:
        out.append((current, _clean("\n".join(lines))))
    return out


def parse_sections(body):
    """Return {heading: value}. A repeated heading keeps its first value (the form
    field comes first; a later copy is pasted text, 5-audit-6 m1)."""
    sections = {}
    for name, value in _split_sections(body):
        sections.setdefault(name, value)
    return sections


# Form sections (library .github/ISSUE_TEMPLATE/item.yml); only these names are logged.
FORM_SECTIONS = REQUIRED_SECTIONS + ["Parent", "Model and effort (wish)", "Model tier", "ui",
                                     "clarify_owner"]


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


def created_by_agent(sections):
    """Agent issues are lifted to go by this field alone. Q19 a names "Created by agent
    + parent": the Parent field records the cause when there is one ("none" allowed),
    it is no condition for go (5-audit-6 n3)."""
    return sections.get("Created by", "").strip().lower().startswith("agent")


# Default: the owner login. Moving it to a repository variable needs an owner step
# (credo item 16), so the default stays for now.
OWNER_LOGINS = tuple(o.strip() for o in os.environ.get(
    "OWNER_LOGINS", "Marcel-Bich").split(",") if o.strip())


def is_owner(login, owners=OWNER_LOGINS):
    """GitHub logins are case-insensitive; a missing login is no owner."""
    return bool(login) and login.lower() in {o.lower() for o in owners}


def is_agent_issue(issue, sections):
    """Agent issue for the invalid-gate comment and for clarify without status. The
    immutable author (user.login) counts too (fail-safe). Automation writes under the
    owner login, so for its issues only the field counts; therefore the money and
    publication gates do not depend on this test and hold on every issue (5-audit-6 m3).
    Lifting to go uses created_by_agent() only, so an issue the agent account opened
    for the owner is not lifted without the owner's GO."""
    author = (issue.get("user") or {}).get("login")
    return created_by_agent(sections) or not is_owner(author)


# Owner gates (core AGENTS.md A6). pilot is accepted after the build (done ->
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
    agent = created_by_agent(sections)  # lifts to go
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
        else:
            # owner issue in the form without status (the form sets none): clarify
            # once, so the dot judges the owner's text for GO (state README step 6 b)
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
# wake. More than RECENT_CHANGES changes of one kind since the last wake: only the newest are read.
RECENT_CHANGES = 50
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
    for node in (issue.get("userContentEdits") or {}).get("nodes") or []:
        entries.append((node.get("editedAt"), (node.get("editor") or {}).get("login")))
    for node in (issue.get("timelineItems") or {}).get("nodes") or []:
        entries.append((node.get("createdAt"), (node.get("actor") or {}).get("login")))
    return [(when, login) for when, login in entries if when]


def _file_text(answer):
    """Text of a file from the GitHub contents answer (base64). Errors carry no content."""
    if (not isinstance(answer, dict) or answer.get("encoding") != "base64"
            or not isinstance(answer.get("content"), str)):
        raise ApiError("unexpected contents answer for a file")
    try:
        return base64.b64decode(answer["content"]).decode("utf-8")
    except ValueError:  # binascii.Error and UnicodeDecodeError are ValueError
        raise ApiError("file content is not base64 UTF-8 text") from None


def _put_payload(text, message, sha):
    """Body of a contents API write on main; sha names the blob it replaces (None: new file)."""
    payload = {"message": message, "branch": "main",
               "content": base64.b64encode(text.encode("utf-8")).decode("ascii")}
    if sha:
        payload["sha"] = sha
    return payload


class ApiError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class HttpApi:
    """GitHub REST over urllib with a token (used in Actions)."""

    def __init__(self, repo, token):
        self.repo = repo
        self.token = token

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
            raise ApiError("HTTP %s on %s %s" % (exc.code, method, path.split("?")[0]),
                           exc.code) from None
        except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as exc:
            # network error or timeout; the type name only, no request content
            raise ApiError("%s on %s %s" % (type(exc).__name__, method, path.split("?")[0])) from None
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
        return self._paged("repos/%s/issues?state=open&per_page=100" % self.repo)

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

    def _contents(self, repo, path):
        return self._call("GET", "repos/%s/contents/%s?ref=main"
                          % (repo, urllib.parse.quote(path)))[0]

    def file_text(self, repo, path):
        """Text of a file on main of repo (needs Contents read on repo)."""
        return _file_text(self._contents(repo, path))

    def file_entry(self, repo, path):
        """(text, blob sha) of a file on main of repo; the sha is needed to update it."""
        answer = self._contents(repo, path)
        return _file_text(answer), answer.get("sha")

    def put_file(self, repo, path, text, message, sha=None):
        """Create or update a file on main of repo (needs Contents write on repo)."""
        self._call("PUT", "repos/%s/contents/%s" % (repo, urllib.parse.quote(path)),
                   _put_payload(text, message, sha))

    def recent_changes(self, number):
        """[(time, login)] of the recent body edits and label changes of issue `number`."""
        return _recent_changes(self.graphql, self.repo, number)

    def comment(self, number, text):
        self._call("POST", "repos/%s/issues/%d/comments" % (self.repo, number), {"body": text})


class GhApi(HttpApi):
    """Same interface over the gh CLI (local runs, no token handling here)."""

    def __init__(self, repo):
        self.repo = repo

    def _gh(self, args, payload=None, lines=False):
        cmd = ["gh", "api"] + args
        res = subprocess.run(
            cmd, input=json.dumps(payload) if payload is not None else None,
            capture_output=True, text=True, check=False,
        )
        if res.returncode != 0:
            # gh names the HTTP status on API errors; no response content is kept
            code = re.search(r"HTTP (\d{3})", res.stderr or "")
            raise ApiError("gh api failed on " + args[-1].split("?")[0],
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

    def _contents(self, repo, path):
        return self._gh(["repos/%s/contents/%s?ref=main" % (repo, urllib.parse.quote(path))])

    def put_file(self, repo, path, text, message, sha=None):
        self._gh(["-X", "PUT", "--input", "-",
                  "repos/%s/contents/%s" % (repo, urllib.parse.quote(path))],
                 _put_payload(text, message, sha))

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


# Not-Aus (core AGENTS.md A1): STOP on main of either repository stops the reconciler.
STOP_REPOS = ("perpetua-labs/dot-wake", "perpetua-labs/state")
ERRORS = (ApiError, ValueError, OSError, http.client.HTTPException)


def stop_check(sources, out=print):
    """sources: [(repo, api)]. Returns "ok", "stop" or "unverified".

    The root listing proves Contents read access, so a missing STOP is never
    confused with a missing permission (a private repo answers 404 for both).
    "stop" and "unverified" both mean: reconcile nothing. "unverified" with a
    configured token is a setup fault, so main() ends red then.
    """
    for repo, api in sources:
        try:
            names = api.root_names(repo)
        except ERRORS as exc:
            out("error: cannot verify STOP in %s (%s), nothing reconciled" % (repo, exc))
            return "unverified"
        if "STOP" in names:
            out("stopped: STOP file present in %s, nothing reconciled" % repo)
            return "stop"
    return "ok"


def reconcile_issue(api, issue, dry_run, out):
    """Plan and apply one issue. Returns (changed 0 or 1, violations)."""
    number = issue["number"]
    cache = {}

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
        out("#%d %s" % (number, note))
        if note.startswith("VIOLATION"):
            violations += 1
    if not actions:
        return 0, violations
    adds = [a[1] for a in actions if a[0] == "add"]
    removes = [a[1] for a in actions if a[0] == "remove"]
    out("#%d %s add=[%s] remove=[%s]" % (
        number, "plan" if dry_run else "fix", ",".join(adds), ",".join(removes)))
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
DOT_LOGIN = "perpetua-git"
LEDGER_REPO = "perpetua-labs/state"
LEDGER_PATH = ".credo/process/state.json"  # "lock": null when free (state README)
LEDGER_LEASE_TOLERANCE = datetime.timedelta(minutes=2)  # LEASE_TOLERANCE in state tools/ledger.py
ISO = "%Y-%m-%dT%H:%M:%SZ"


def _utc(text):
    return datetime.datetime.strptime(text, ISO).replace(tzinfo=datetime.timezone.utc)


def edited_go(issues):
    """[(updated_at, number)] of the open go issues, newest first (updated_at changes on
    a body edit, a label change and a comment)."""
    found = [(i["updated_at"], i["number"]) for i in issues
             if "pull_request" not in i and i.get("updated_at")
             and any(lbl.get("name") == "go" for lbl in i.get("labels", []))]
    return sorted(found, reverse=True)


def read_ledger(api):
    """state.json of perpetua-labs/state, the run ledger. Read with the library token
    (Contents read on state, the same right as the STOP check)."""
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


def wake_step(api, wake_api, issues, dry_run, out, now=None):
    """At most one wake comment on PR #1 per run (STOP was checked before). Returns True
    when a wake is posted (or planned in a dry run). api reads the library and state,
    wake_api reads and writes dot-wake."""
    now = now or datetime.datetime.now(datetime.timezone.utc).strftime(ISO)
    go_edits = edited_go(issues)
    if not go_edits:
        out("wake: no open go issue")
        return False
    newest_pr = wake_api.newest_comment_time(WAKE_PR)  # None: no comment on PR #1 yet
    if newest_pr is not None and _utc(newest_pr) > _utc(now) - WAKE_DEBOUNCE:
        out("wake: PR #%d had a comment in the last 5 min, next run" % WAKE_PR)
        return False
    ledger = read_ledger(api)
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
    candidates = [(when, number) for when, number in go_edits if _utc(when) > _utc(reference)]
    if not candidates:
        out("wake: no go issue changed since the last wake")
        return False
    if lock_held(ledger["lock"], _utc(now)):
        out("wake: ledger lock held, no wake")
        return False
    dot_seen = unknown_seen = False
    for _, number in candidates:  # one GraphQL read per candidate, until one wakes
        since = [login for when, login in api.recent_changes(number)
                 if _utc(when) > _utc(reference)]  # comments, close, title: not in the list
        if not since:
            continue
        if any(login is not None and login.lower() != DOT_LOGIN for login in since):
            out("wake: go issue #%d changed by another account since the last wake" % number)
            if dry_run:
                out("wake: plan comment on PR #%d (dry-run)" % WAKE_PR)
                return True
            wake_api.comment(WAKE_PR, WAKE_BODY)
            out("wake: comment posted on PR #%d" % WAKE_PR)
            record_edit_wake(wake_api, edit_mark, now, out)
            return True
        if None in since:  # unknown actor: never wake on a guess
            out("wake: go issue #%d, actor of a change unknown, not counted" % number)
            unknown_seen = True
        if any(login is not None for login in since):
            out("wake: go issue #%d, changes by the dot's account only" % number)
            dot_seen = True
    if unknown_seen:
        out("wake: no change by another known account since the last wake, no wake")
    elif dot_seen:
        out("wake: every change since the last wake was made by the dot's account, no wake")
    else:
        out("wake: no body edit or label change since the last wake, no wake")
    return False


def run(api, dry_run=False, out=print, wake_api=None, now=None):
    """Reconcile all open issues, then the edit wake (when wake_api is given).
    Returns (violations, errors).

    An error on one issue is logged and counted; the other issues still run.
    """
    issues = [i for i in api.open_issues() if "pull_request" not in i]
    changed = violations = errors = 0
    for issue in sorted(issues, key=lambda i: i["number"]):
        try:
            c, v = reconcile_issue(api, issue, dry_run, out)
        except ERRORS as exc:
            errors += 1
            out("#%d error: %s" % (issue["number"], exc))
            continue
        changed += c
        violations += v
    if wake_api is not None:
        try:
            wake_step(api, wake_api, issues, dry_run, out, now)
        except ERRORS as exc:
            errors += 1
            out("wake: error: %s" % exc)
    out("summary: open=%d changed=%d violations=%d errors=%d%s" % (
        len(issues), changed, violations, errors, " (dry-run)" if dry_run else ""))
    return violations, errors


def main(argv=None, out=print, make_api=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", default=os.environ.get("LIBRARY_REPO", "perpetua-labs/library"))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--gh", action="store_true")
    args = parser.parse_args(argv)
    if make_api is not None:  # tests
        api, stop_api = make_api(args.repo)
        sources = [(repo, stop_api) for repo in STOP_REPOS]
        wake_api = stop_api
    elif args.gh:
        api = GhApi(args.repo)
        sources = [(repo, api) for repo in STOP_REPOS]
        wake_api = GhApi(WAKE_REPO)
    else:
        token = os.environ.get("LIBRARY_TOKEN", "")
        if not token:
            out("skip: LIBRARY_TOKEN secret not set (see docs/owner-setup.md in library)")
            return 0
        api = HttpApi(args.repo, token)
        # dot-wake is read with the workflow token, state with LIBRARY_TOKEN
        # (needs Contents read on state; without it: cannot verify, do nothing).
        own = HttpApi(STOP_REPOS[0], os.environ.get("DOT_WAKE_TOKEN") or token)
        sources = [(STOP_REPOS[0], own), (STOP_REPOS[1], api)]
        wake_api = own  # the wake comment on PR #1 needs the workflow token (write)
    state = stop_check(sources, out)
    if state != "ok":
        # STOP is wanted (green); cannot verify with a set token is a setup fault (red)
        return 1 if state == "unverified" else 0
    try:
        _, errors = run(api, dry_run=args.dry_run, out=out, wake_api=wake_api)
    except ERRORS as exc:
        out("error: %s" % exc)
        return 1
    # Violations are reported in the log, not fatal: a red run would only add noise.
    # Write errors are: the run turns red after all issues were tried.
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
