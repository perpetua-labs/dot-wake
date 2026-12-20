#!/usr/bin/env python3
"""Label reconciler for the work queue in perpetua-labs/library.

Enforces the label invariants of the work system (library docs/work-system.md)
on open issues and fixes what it can. Standard library only.

The logs of this repository are public: output contains issue numbers, label
names and counts only, never titles, bodies or comments.

Usage:
  reconcile.py [--dry-run] [--gh] [--repo OWNER/NAME]
    --dry-run  plan only, write nothing
    --gh       use the gh CLI as transport (local runs) instead of LIBRARY_TOKEN
"""

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request

STATUS = ["clarify", "go", "blocked", "done", "verified", "archived", "hold", "future"]
TYPES = ["bug", "feature", "optimization", "chore", "question"]
PRIORITIES = ["critical", "high"]

# Section headings that make an issue "formatted" (issue form library
# .github/ISSUE_TEMPLATE/item.yml). Parent and Model tier are optional.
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

RAW_COMMENT = (
    "Reconciler: removed status label(s) {labels} - this issue is not formatted yet "
    "(docs/work-system.md, raw issues carry no status label). The formatting agent "
    "treats a status label set by Marcel as his intent and sets it again after formatting."
)

HEADING = re.compile(r"^#{2,3}\s+(.+?)\s*$")


# ---------------------------------------------------------------- parsing


def parse_sections(body):
    """Return {heading: value} for '## X' / '### X' sections of an issue body."""
    sections = {}
    current = None
    lines = []
    for line in (body or "").splitlines():
        m = HEADING.match(line)
        if m:
            if current is not None:
                sections[current] = _clean("\n".join(lines))
            current = m.group(1)
            lines = []
        elif current is not None:
            lines.append(line)
    if current is not None:
        sections[current] = _clean("\n".join(lines))
    return sections


def _clean(text):
    text = text.strip()
    return "" if text == "_No response_" else text


def is_formatted(sections):
    return all(name in sections for name in REQUIRED_SECTIONS)


def created_by_agent(sections):
    return sections.get("Created by", "").strip().lower().startswith("agent")


def owner_gated(sections):
    """Money and publication gates may legitimately wait in clarify for Marcel."""
    return sections.get("Owner gate", "").strip().lower() in ("money", "publication")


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


def plan_issue(issue, events_fn):
    """Return (actions, notes) for one issue.

    actions: list of ("add"|"remove", label) or ("comment", text)
    notes:   short strings with label names only (safe for public logs)
    events_fn: callable returning the issue events, only called when needed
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

    agent = created_by_agent(sections)

    # status: exactly one; compute the target, then diff against the labels
    current = status[0] if len(status) == 1 else None
    resolved = True
    if len(status) > 1:
        current = latest_labeled(events_fn(), status)
        if current is None:
            resolved = False
            notes.append("VIOLATION several status labels, latest unknown: " + ",".join(status))
        else:
            notes.append("several status labels, latest: " + current)
    if resolved:
        target = current
        if current is None:
            if agent:
                target = "go"
                notes.append("agent issue without status -> go")
            else:
                notes.append("formatted, waits for GO judgement (no status)")
        elif current == "clarify" and agent and not owner_gated(sections):
            target = "go"
            notes.append("agent issue in clarify -> go")
        for name in status:
            if name != target:
                actions.append(("remove", name))
        if target and target not in status:
            actions.append(("add", target))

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


class ApiError(Exception):
    pass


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
            raise ApiError("HTTP %s on %s %s" % (exc.code, method, path.split("?")[0])) from None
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

    def add_labels(self, number, names):
        self._call("POST", "repos/%s/issues/%d/labels" % (self.repo, number), {"labels": names})

    def remove_label(self, number, name):
        self._call("DELETE", "repos/%s/issues/%d/labels/%s" % (self.repo, number, name))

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
            raise ApiError("gh api failed on " + args[-1].split("?")[0])
        if lines:
            return [json.loads(line) for line in res.stdout.splitlines() if line.strip()]
        return json.loads(res.stdout) if res.stdout.strip() else None

    def _paged(self, path):
        # one compact JSON object per line; works with old gh releases (no --slurp)
        return self._gh(["--paginate", "--jq", ".[]", path], lines=True)

    def add_labels(self, number, names):
        self._gh(["-X", "POST", "--input", "-", "repos/%s/issues/%d/labels" % (self.repo, number)],
                 {"labels": names})

    def remove_label(self, number, name):
        self._gh(["-X", "DELETE", "repos/%s/issues/%d/labels/%s" % (self.repo, number, name)])

    def comment(self, number, text):
        self._gh(["-X", "POST", "--input", "-", "repos/%s/issues/%d/comments" % (self.repo, number)],
                 {"body": text})


# ---------------------------------------------------------------- run


def run(api, dry_run=False, out=print):
    """Reconcile all open issues. Returns the number of reported violations."""
    issues = [i for i in api.open_issues() if "pull_request" not in i]
    changed = violations = 0
    for issue in sorted(issues, key=lambda i: i["number"]):
        number = issue["number"]
        cache = {}

        def events_fn(n=number, c=cache):
            if "ev" not in c:
                c["ev"] = api.events(n)
            return c["ev"]

        actions, notes = plan_issue(issue, events_fn)
        for note in notes:
            out("#%d %s" % (number, note))
            if note.startswith("VIOLATION"):
                violations += 1
        if not actions:
            continue
        changed += 1
        adds = [a[1] for a in actions if a[0] == "add"]
        removes = [a[1] for a in actions if a[0] == "remove"]
        out("#%d %s add=[%s] remove=[%s]" % (
            number, "plan" if dry_run else "fix", ",".join(adds), ",".join(removes)))
        if dry_run:
            continue
        for name in removes:
            api.remove_label(number, name)
        if adds:
            api.add_labels(number, adds)
        for kind, text in actions:
            if kind == "comment":
                api.comment(number, text)
    out("summary: open=%d changed=%d violations=%d%s" % (
        len(issues), changed, violations, " (dry-run)" if dry_run else ""))
    return violations


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", default=os.environ.get("LIBRARY_REPO", "perpetua-labs/library"))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--gh", action="store_true")
    args = parser.parse_args(argv)
    if args.gh:
        api = GhApi(args.repo)
    else:
        token = os.environ.get("LIBRARY_TOKEN", "")
        if not token:
            print("skip: LIBRARY_TOKEN secret not set (see docs/work-system.md in library)")
            return 0
        api = HttpApi(args.repo, token)
    try:
        run(api, dry_run=args.dry_run)
    except ApiError as exc:
        print("error: %s" % exc)
        return 1
    # Violations are reported in the log, not fatal: a red run would only add noise.
    return 0


if __name__ == "__main__":
    sys.exit(main())
