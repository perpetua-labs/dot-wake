"""Tests for reconcile.py with a fake GitHub API. Run: python3 -m unittest discover -s tools -v"""

import base64
import datetime
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
# Owner role, the dot's account and the ledger repository in the fixtures: placeholders.
# reconcile reads OWNER_LOGINS, DOT_LOGIN and LEDGER_REPO (repository secrets in
# reconcile.yml) at import time, so they are set before the import.
OWNER = "owner-login"
DOT = "dot-login"
LEDGER = "perpetua-labs/ledger-repo"
os.environ["OWNER_LOGINS"] = OWNER
os.environ["DOT_LOGIN"] = DOT
os.environ["LEDGER_REPO"] = LEDGER
import reconcile  # noqa: E402


def body(created_by="owner", type_="feature", priority="normal", **extra):
    fields = [
        ("Requirement (verbatim)", "secret owner text"),
        ("Success Criteria (= DoD)", "- [ ] x"),
        ("Created by", created_by),
        ("Parent", "none"),
        ("Type", type_),
        ("Priority", priority),
        ("Target repo", "repo-a"),
        ("Model and effort (wish)", "agent decides"),
        ("Owner gate", "none"),
        ("Implemented", "- (not started)"),
        ("Verify", "- tests: pending"),
        ("History", "- created"),
    ]
    return "\n\n".join("### %s\n\n%s" % (k, extra.get(k, v)) for k, v in fields)


def issue(number, labels=(), text=None, pr=False, author=OWNER, title=None):
    item = {"number": number, "title": title or "TITLE-%d" % number,
            "labels": [{"name": n} for n in labels],
            "user": {"login": author},
            # GitHub always returns created_at; a missing one makes the gate time unknown (F16)
            "created_at": "2026-12-20T00:00:00Z",
            "body": body() if text is None else text}
    if pr:
        item["pull_request"] = {}
    return item


HUMAN = "human-login"


def wake_file_text(value):
    """state/last-wake.json of dot-wake: the text, an exception to raise, or None (404)."""
    if value is None:
        raise reconcile.ApiError("HTTP 404 on GET contents", 404)
    if isinstance(value, Exception):
        raise value
    return value


class EditWakeStore:
    """state/edit-wake.json of dot-wake in the fakes: text (None: 404) and the writes."""

    def __init__(self, edit_file=None, fail_put=None, pass_file=None):
        self.edit_file = edit_file  # the text, an exception to raise, or None (404)
        self.pass_file = pass_file  # state/reconcile-pass.json, the same forms
        self.fail_put = fail_put  # exception raised by put_file
        self.fail_branch = None  # exception raised by ensure_branch
        self.branches = {"main", reconcile.PASS_BRANCH}  # branches of dot-wake
        self.created = []  # (branch, base) made by ensure_branch
        self.puts = []
        self.put_branches = []  # the branch of every put, in order

    def file_entry(self, repo, path, ref="main"):
        self.calls.append(("entry", repo, path, ref))
        if ref not in self.branches:
            raise reconcile.ApiError("HTTP 404 on GET contents", 404)
        if path == reconcile.PASS_PATH:
            # the record lives on the pass branch only
            text = self.pass_file if ref == reconcile.PASS_BRANCH else None
            return wake_file_text(text), ("sha-p" if text else None)
        return wake_file_text(self.edit_file), ("sha-1" if self.edit_file else None)

    def ensure_branch(self, repo, branch, base="main"):
        self.calls.append(("branch", repo, branch, base))
        if self.fail_branch is not None:
            raise self.fail_branch
        if branch in self.branches:
            return False
        self.branches.add(branch)
        self.created.append((branch, base))
        return True

    def put_file(self, repo, path, text, message, sha=None, branch="main"):
        self.calls.append(("put", repo, path, branch))
        if self.fail_put is not None:
            raise self.fail_put
        if branch not in self.branches:
            raise reconcile.ApiError("HTTP 404 on PUT contents", 404)
        self.puts.append((repo, path, json.loads(text), message, sha))
        self.put_branches.append(branch)
        if path == reconcile.PASS_PATH:
            self.pass_file = text
        else:
            self.edit_file = text


class FakeApi(EditWakeStore):
    def __init__(self, issues=(), events=None, roots=None, fail_remove=(), edits=None,
                 ledger=None, last=None, last_when=None, wake_file=None, edit_file=None):
        super().__init__(edit_file)
        self.issues = list(issues)
        self.ev = events or {}
        self.roots = roots or {}  # repo -> list of names, or an exception to raise
        self.fail_remove = set(fail_remove)
        self.ed = edits or {}  # number -> body edits (editedAt, diff)
        self.ledger = {"lock": None, "runs": []} if ledger is None else ledger  # state.json
        # number -> login of one body edit or label change, or a list of (time, login)
        self.last = last or {}
        self.last_when = last_when or {}  # number -> time of that one change (default updated_at)
        self.wake_file = wake_file  # state/last-wake.json of dot-wake, None: 404
        self.calls = []

    def file_text(self, repo, path):
        self.calls.append(("file", repo, path))
        if path == reconcile.WAKE_STATE_PATH:
            return wake_file_text(self.wake_file)
        if isinstance(self.ledger, Exception):
            raise self.ledger
        return json.dumps(self.ledger)

    def recent_changes(self, number):
        self.calls.append(("last", number))
        value = self.last.get(number, HUMAN)
        if isinstance(value, Exception):
            raise value
        if isinstance(value, list):
            return value
        return [(self.last_when.get(number, self._updated_at(number)), value)]

    def _updated_at(self, number):
        for item in self.issues:
            if item["number"] == number:
                return item.get("updated_at")
        return None

    def open_issues(self):
        return self.issues

    def root_names(self, repo):
        value = self.roots.get(repo, ["README.md"])
        if isinstance(value, Exception):
            raise value
        return value

    def events(self, number):
        self.calls.append(("events", number))
        return self.ev.get(number, [])

    def comments(self, number):
        self.calls.append(("comments", number))
        return []

    def edits(self, number):
        self.calls.append(("edits", number))
        return self.ed.get(number, [])

    def add_labels(self, number, names):
        self.calls.append(("add", number, tuple(names)))

    def remove_label(self, number, name):
        if number in self.fail_remove:
            raise reconcile.ApiError("HTTP 500 on DELETE x", 500)
        self.calls.append(("remove", number, name))

    def comment(self, number, text):
        self.calls.append(("comment", number, text))

    def org_repos(self, org):
        self.calls.append(("org", org))
        return [repo_entry("repo-a")]


def repo_entry(name, rid=1, private=False, has_issues=True, archived=False, visibility=None):
    """One entry of the org repository list (GET orgs/<org>/repos)."""
    return {"name": name, "id": rid, "private": private, "has_issues": has_issues,
            "archived": archived,
            "visibility": visibility or ("private" if private else "public")}


def one_repo(api):
    """make_api hook of main() for one issue repository served by api (also reader and
    dot-wake api)."""
    return lambda: (api, api, lambda full, log_name: api)


def labeled(name, ts, actor=DOT):
    return {"event": "labeled", "label": {"name": name}, "created_at": ts,
            "actor": {"login": actor}}


def comment(login, ts, cid=1, text="secret comment"):
    return {"id": cid, "user": {"login": login}, "created_at": ts, "body": text}


HERE = os.path.dirname(os.path.abspath(__file__))
FIXTURES = os.path.join(HERE, "fixtures")
# Checkout of the work system spec for the fixture drift check: PERPETUA_SPEC (no default
# path: this public repository names no private repository).
SPEC_DIR = os.environ.get("PERPETUA_SPEC") or ""


def fixture(name):
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as fh:
        return fh.read()


class WorkflowBodyTests(unittest.TestCase):
    """Exact bodies of the spec's docs-watch.yml and .github/scripts/merge_audit.py
    (fixtures generated from those sources): formatted, so their `go` stays."""

    def test_workflow_bodies_are_formatted_and_keep_go(self):
        cases = [("docs_watch_issue.md", ["go", "chore"]),
                 ("merge_audit_issue.md", ["go", "bug", "critical"]),
                 ("merge_audit_direct_issue.md", ["go", "bug", "critical"])]
        for name, labels in cases:
            text = fixture(name)
            self.assertTrue(reconcile.is_formatted(reconcile.parse_sections(text)), name)
            actions, notes = reconcile.plan_issue(issue(40, labels, text=text), lambda: [])
            self.assertEqual(actions, [], name)
            self.assertFalse(any(n.startswith("VIOLATION") for n in notes), name)


class ParseTests(unittest.TestCase):
    def test_form_body_is_formatted(self):
        self.assertTrue(reconcile.is_formatted(reconcile.parse_sections(body())))

    def test_model_field_new_and_old_name(self):
        # Q49: the form field is now "Model and effort (wish)"; old issues keep "Model tier"
        old = body().replace("### Model and effort (wish)\n", "### Model tier\n")
        self.assertIn("### Model tier\n", old)
        for text in (body(), old):
            self.assertTrue(reconcile.is_formatted(reconcile.parse_sections(text)))
        for name in ("Model and effort (wish)", "Model tier"):
            twice = body() + "\n\n### %s\n\nx\n\n### %s\n\ny" % (name, name)
            self.assertIn(name, reconcile.duplicate_sections(twice))

    def test_free_text_is_raw(self):
        self.assertFalse(reconcile.is_formatted(reconcile.parse_sections("fix the thing => go")))

    def test_no_response_is_empty(self):
        s = reconcile.parse_sections("### Parent\n\n_No response_\n")
        self.assertEqual(s["Parent"], "")


def formatted(text):
    return reconcile.is_formatted(reconcile.parse_sections(text))


class FormShapeTests(unittest.TestCase):
    """13-audit-2 F8: only the form as GitHub renders it counts. The headings stand as "### <label>" at line start,
    in the form's order, each once, outside fenced code blocks; free text that merely holds every heading is raw."""

    def test_genuine_form_body_is_formatted_with_its_values(self):
        sections = reconcile.parse_sections(body(type_="bug", priority="high"))
        self.assertTrue(reconcile.is_formatted(sections))
        self.assertEqual((sections["Type"], sections["Priority"], sections["Owner gate"]), ("bug", "high", "none"))
        for name in ("merge_audit_issue.md", "merge_audit_direct_issue.md", "docs_watch_issue.md"):
            self.assertTrue(formatted(fixture(name)), name)

    def test_full_form_with_optional_fields_is_formatted(self):
        fields = [("Requirement (verbatim)", "x"), ("Success Criteria (= DoD)", "- [ ]"), ("Created by", "agent"),
                  ("Parent", "none"), ("Type", "chore"), ("Priority", "normal"), ("Target repo", "repo-a"),
                  ("Model and effort (wish)", "_No response_"), ("Owner gate", "none"), ("ui", "false"),
                  ("clarify_owner", "agent"), ("Implemented", "- (not started)"), ("Verify", "- tests: pending"),
                  ("History", "- created")]
        text = "\n\n".join("### %s\n\n%s" % pair for pair in fields)
        self.assertTrue(formatted(text))
        self.assertEqual(list(reconcile.parse_sections(text)), [name for name, _ in fields])
        self.assertEqual(reconcile.parse_sections(text)["Model and effort (wish)"], "")

    def test_headings_out_of_order_are_raw(self):
        swapped = body().replace("### Type\n", "### TMP\n").replace("### Priority\n", "### Type\n") \
            .replace("### TMP\n", "### Priority\n")
        self.assertFalse(formatted(swapped))
        self.assertEqual(reconcile.parse_sections(swapped), {})
        # free text that lists every heading, History first
        names = list(reconcile.REQUIRED_SECTIONS)
        text = "notes\n\n" + "\n\n".join("### %s\n\nwhatever" % n for n in names[-1:] + names[:-1])
        self.assertFalse(formatted(text))

    def test_duplicated_headings_are_raw(self):
        for name in reconcile.FORM_SECTIONS:
            with self.subTest(name=name):
                twice = body() + "\n\n### %s\n\nx" % name
                self.assertFalse(formatted(twice))
        both_model_names = body().replace("### Owner gate\n", "### Model tier\n\nold\n\n### Owner gate\n")
        self.assertFalse(formatted(both_model_names))
        free = "\n\n".join("### %s\n\nx" % n for n in reconcile.REQUIRED_SECTIONS * 2)
        self.assertFalse(formatted(free))

    def test_headings_inside_a_fence_do_not_count(self):
        for fence in ("```", "~~~", "````"):
            with self.subTest(fence=fence):
                self.assertFalse(formatted("%s\n%s\n%s\n" % (fence, body(), fence)))
                self.assertFalse(formatted("%smd\n%s\n" % (fence, body())))  # unclosed: runs to the end
        # a genuine body that quotes form headings in a code block of an answer: the quoted ones are text
        quoted = "see this:\n\n```\n### Type\n\nchore\n### Priority\n```\n\nend"
        sections = reconcile.parse_sections(body(type_="bug", **{"Requirement (verbatim)": quoted}))
        self.assertTrue(reconcile.is_formatted(sections))
        self.assertEqual((sections["Type"], sections["Requirement (verbatim)"]), ("bug", quoted))
        # outside the fence again, the headings count; a fence closes only with its own character
        self.assertTrue(formatted("```\n### Type\n```\n" + body()))
        self.assertFalse(formatted("```\n~~~\n" + body()))

    def test_only_headings_as_the_form_renders_them_count(self):
        for old, new in (("### ", "## "), ("### ", "#### "), ("### ", " ### "), ("### ", "###  "),
                         ("### ", "###\t"), ("### ", "> ### ")):
            with self.subTest(heading=new):
                self.assertFalse(formatted(body().replace(old, new)))
        self.assertFalse(formatted(body().replace("### Type\n", "### Type of change\n")))
        self.assertFalse(formatted(body().replace("### Type\n", "### type\n")))

    def test_other_heading_lines_are_text_of_their_section(self):
        answer = "intro\n## Details\n### Steps\n# Top\n### Type extra\nend"
        sections = reconcile.parse_sections(body(**{"Requirement (verbatim)": answer}))
        self.assertTrue(reconcile.is_formatted(sections))
        self.assertEqual(sections["Requirement (verbatim)"], answer)
        self.assertEqual(sorted(sections), sorted(reconcile.REQUIRED_SECTIONS + ["Parent",
                                                                                 "Model and effort (wish)"]))

    def test_crlf_trailing_blanks_and_empty_sections(self):
        text = body().replace("### Owner gate\n", "### Owner gate \t\n").replace("\n", "\r\n")
        sections = reconcile.parse_sections(text)
        self.assertTrue(reconcile.is_formatted(sections))
        self.assertEqual(sections["Owner gate"], "none")
        empty = body().replace("### Implemented\n\n- (not started)", "### Implemented\n")
        sections = reconcile.parse_sections(empty)
        self.assertTrue(reconcile.is_formatted(sections))
        self.assertEqual(sections["Implemented"], "")

    def test_text_before_the_first_section_is_ignored(self):
        sections = reconcile.parse_sections("note from the owner\n\n" + body())
        self.assertTrue(reconcile.is_formatted(sections))
        self.assertEqual(sections["Requirement (verbatim)"], "secret owner text")

    def test_form_order_covers_every_form_section(self):
        self.assertEqual(sorted(reconcile.FORM_RANK), sorted(reconcile.FORM_SECTIONS))
        self.assertEqual(reconcile.FORM_RANK["Model tier"], reconcile.FORM_RANK["Model and effort (wish)"])
        ordered = sorted(reconcile.REQUIRED_SECTIONS, key=reconcile.FORM_RANK.get)
        self.assertEqual(ordered, reconcile.REQUIRED_SECTIONS)

    def test_a_raw_issue_with_shuffled_headings_loses_its_status(self):
        names = list(reconcile.REQUIRED_SECTIONS)
        text = "\n\n".join("### %s\n\n%s" % (n, "agent" if n == "Created by" else "none")
                           for n in names[1:] + names[:1])
        actions, notes = reconcile.plan_issue(issue(57, ["go", "feature"], text=text), lambda: [])
        self.assertEqual(actions, [("remove", "go"),
                                   ("comment", reconcile.RAW_COMMENT.format(labels="go"))])
        self.assertIn("raw", notes)


class PlanTests(unittest.TestCase):
    def plan(self, iss, events=()):
        return reconcile.plan_issue(iss, lambda: list(events))

    def test_clean_issue_no_actions(self):
        actions, _ = self.plan(issue(1, ["go", "feature"]))
        self.assertEqual(actions, [])

    def test_raw_without_status_untouched(self):
        actions, notes = self.plan(issue(2, [], text="please fix go"))
        self.assertEqual(actions, [])
        self.assertIn("raw", notes)

    def test_raw_with_status_removed_and_commented(self):
        actions, _ = self.plan(issue(3, ["go", "bug"], text="free text"))
        self.assertIn(("remove", "go"), actions)
        self.assertNotIn(("remove", "bug"), actions)
        self.assertEqual(sum(1 for a in actions if a[0] == "comment"), 1)

    def test_agent_issue_without_status_goes_go(self):
        actions, _ = self.plan(issue(4, ["chore"], text=body(created_by="agent", type_="chore")))
        self.assertEqual(actions, [("add", "go")])

    def test_agent_issue_in_clarify_moves_to_go(self):
        actions, _ = self.plan(issue(5, ["clarify", "bug"], text=body(created_by="agent", type_="bug")))
        self.assertEqual(actions, [("remove", "clarify"), ("add", "go")])

    def test_agent_issue_at_money_gate_stays_in_clarify(self):
        text = body(created_by="agent", type_="bug", **{"Owner gate": "money"})
        actions, _ = self.plan(issue(14, ["clarify", "bug"], text=text))
        self.assertEqual(actions, [])

    def test_agent_issue_without_status_at_waiting_gate_goes_clarify(self):
        for gate in ("money", "publication", "Money "):
            text = body(created_by="agent", type_="chore", **{"Owner gate": gate})
            actions, _ = self.plan(issue(16, ["chore"], text=text))
            self.assertEqual(actions, [("add", "clarify")], gate)

    def test_agent_issue_in_clarify_at_publication_gate_stays(self):
        text = body(created_by="agent", type_="bug", **{"Owner gate": "publication"})
        actions, _ = self.plan(issue(17, ["clarify", "bug"], text=text))
        self.assertEqual(actions, [])

    def test_agent_issue_at_pilot_gate_may_be_built(self):
        # pilot is accepted after the build (done -> verified, rule A6 b of the central agent rules)
        text = body(created_by="agent", type_="feature", **{"Owner gate": "pilot"})
        actions, _ = self.plan(issue(18, ["feature"], text=text))
        self.assertEqual(actions, [("add", "go")])
        actions, _ = self.plan(issue(19, ["clarify", "feature"], text=text))
        self.assertEqual(actions, [("remove", "clarify"), ("add", "go")])

    def test_pilot_in_done_is_never_advanced(self):
        text = body(created_by="agent", type_="feature", **{"Owner gate": "pilot"})
        actions, _ = self.plan(issue(20, ["done", "feature"], text=text))
        self.assertEqual(actions, [])

    def test_agent_issue_with_invalid_gate_is_handled_like_money(self):
        # never lifted to go (money fail-safe), but one comment asks the dot to fix it
        ask = ("comment", reconcile.GATE_COMMENT.format(problem="empty or invalid"))
        for gate in ("", "_No response_", "maybe", "noen"):
            text = body(created_by="agent", type_="chore", **{"Owner gate": gate})
            actions, notes = self.plan(issue(21, ["chore"], text=text))
            self.assertEqual(actions, [("add", "clarify"), ask], gate)
            self.assertTrue(any(n.startswith("VIOLATION") for n in notes))
            actions, _ = self.plan(issue(22, ["clarify", "chore"], text=text))
            self.assertEqual(actions, [ask], gate)
            actions, _ = self.plan(issue(22, ["go", "chore"], text=text))
            self.assertEqual(actions, [("remove", "go"), ("add", "clarify"), ask], gate)
            actions, _ = self.plan(issue(22, ["done", "chore"], text=text))
            self.assertEqual(actions, [], gate)

    def test_owner_gate_comment_is_posted_once(self):
        text = body(created_by="agent", type_="chore", **{"Owner gate": "noen"})
        earlier = [comment(OWNER, "2026-12-20T10:00:00Z", cid=3,
                           text=reconcile.GATE_COMMENT.format(problem="empty or invalid"))]
        actions, notes = reconcile.plan_issue(issue(24, ["clarify", "chore"], text=text),
                                              lambda: [], lambda: earlier)
        self.assertEqual(actions, [])
        self.assertTrue(any(n.startswith("VIOLATION") for n in notes))

    def test_owner_gate_comment_is_no_owner_approval(self):
        # posted with the owner's token: carries the reconciler marker
        self.assertIn(reconcile.RECONCILER_MARKER, reconcile.GATE_COMMENT)
        ev = [labeled("go", "2026-12-20T11:00:00Z", DOT)]
        own = reconcile.GATE_COMMENT.format(problem="empty or invalid")
        co = [comment(OWNER, "2026-12-20T10:00:00Z", cid=77, text=own)]
        actions, _ = self.plan_go_at_gate(ev, co, text=self.with_approval(77))
        self.assertEqual(actions, [("remove", "go"), ("add", "clarify")])

    def test_fixed_gate_then_follows_normal_flow(self):
        # after the dot set a valid value the issue is lifted, no further comment
        text = body(created_by="agent", type_="chore", **{"Owner gate": "none"})
        actions, _ = self.plan(issue(25, ["clarify", "chore"], text=text))
        self.assertEqual(actions, [("remove", "clarify"), ("add", "go")])

    def test_reconciler_never_sets_done_verified_or_archived(self):
        for gate in ("none", "pilot", "money", "publication", "rights"):
            for status in ([], ["clarify"], ["go"], ["blocked"], ["done"]):
                text = body(created_by="agent", type_="bug", **{"Owner gate": gate})
                actions, _ = self.plan(issue(23, status + ["bug"], text=text))
                added = {a[1] for a in actions if a[0] == "add"}
                self.assertFalse(added & {"done", "verified", "archived"}, (gate, status))

    def test_gate_by_status_matrix(self):
        """Every owner gate x every status (and none) for an agent issue."""
        moved = {
            # gate: {current status: target}; unlisted statuses stay unchanged
            "none": {None: "go", "clarify": "go"},
            "pilot": {None: "go", "clarify": "go"},
            "money": {None: "clarify", "go": "clarify"},
            "publication": {None: "clarify", "go": "clarify"},
            # rights is no gate value (owner Q45): held like an invalid value
            "rights": {None: "clarify", "go": "clarify"},
        }
        for gate, rules in moved.items():
            for status in [None] + reconcile.STATUS:
                labels = ([status] if status else []) + ["bug"]
                text = body(created_by="agent", type_="bug", **{"Owner gate": gate})
                actions, _ = self.plan(issue(30, labels, text=text))
                actions = [a for a in actions if a[0] != "comment"]
                target = rules.get(status, status)
                expected = []
                if status and target != status:
                    expected.append(("remove", status))
                if target != status:
                    expected.append(("add", target))
                self.assertEqual(actions, expected, (gate, status))

    def test_owner_issue_go_at_gate_needs_the_approval_line(self):
        # 5-audit-6 B1/m3: the money and publication gates hold on every issue, whoever
        # wrote it; the owner's approval is the line bound to the gate, never a label
        for gate in ("money", "publication"):
            text = body(created_by="owner", type_="bug", **{"Owner gate": gate})
            actions, _ = self.plan(issue(31, ["go", "bug"], text=text))
            self.assertEqual(actions, [("remove", "go"), ("add", "clarify")], gate)
            ev = [labeled("go", "2026-12-20T11:00:00Z", DOT)]
            co = [comment(OWNER, "2026-12-20T10:00:00Z", cid=77)]
            actions, _ = reconcile.plan_issue(
                issue(31, ["go", "bug"], text=self.with_approval(77, gate, "owner")),
                lambda: ev, lambda: co)
            self.assertEqual(actions, [], gate)

    APPROVAL_URL = "https://github.com/perpetua-labs/repo-a/issues/32#issuecomment-%d"

    def plan_go_at_gate(self, events, comments, gate="money", author=DOT,
                        created_by="agent", text=None):
        if text is None:
            text = body(created_by=created_by, type_="bug", **{"Owner gate": gate})
        return reconcile.plan_issue(issue(32, ["go", "bug"], text=text, author=author),
                                    lambda: events, lambda: comments)

    def with_approval(self, cid, gate="money", created_by="agent", line_gate=None):
        text = body(created_by=created_by, type_="bug", **{"Owner gate": gate})
        return text + "\n\nOwner approval: %s %s\n" % (line_gate or gate, self.APPROVAL_URL % cid)

    HINT = ("comment", reconcile.APPROVAL_COMMENT.format(gate="money"))

    def test_go_label_by_owner_login_is_no_approval(self):
        # 5-audit-6 B1: reconciler, setup tooling and the owner all label under the owner
        # login, so the label proves nothing; one hint comment explains the way
        ev = [labeled("go", "2026-12-20T10:00:00Z", OWNER)]
        actions, notes = self.plan_go_at_gate(ev, [])
        self.assertEqual(actions, [("remove", "go"), ("add", "clarify"), self.HINT])
        self.assertFalse(any("approved by owner" in n for n in notes))

    def test_approval_hint_is_posted_once(self):
        ev = [labeled("go", "2026-12-20T10:00:00Z", OWNER)]
        co = [comment(OWNER, "2026-12-20T10:05:00Z", cid=9,
                      text=reconcile.APPROVAL_COMMENT.format(gate="money"))]
        actions, _ = self.plan_go_at_gate(ev, co)
        self.assertEqual(actions, [("remove", "go"), ("add", "clarify")])

    def test_approval_hint_is_no_approval(self):
        self.assertIn(reconcile.RECONCILER_MARKER, reconcile.APPROVAL_COMMENT)
        ev = [labeled("go", "2026-12-20T11:00:00Z", DOT)]
        co = [comment(OWNER, "2026-12-20T10:00:00Z", cid=77,
                      text=reconcile.APPROVAL_COMMENT.format(gate="money"))]
        actions, _ = self.plan_go_at_gate(ev, co, text=self.with_approval(77))
        self.assertEqual(actions, [("remove", "go"), ("add", "clarify")])

    def test_probe_s1_automatic_go_then_waiting_gate_goes_back(self):
        # probe S1/S1b/S1c: the reconciler lifted the issue at gate none (label under the
        # owner PAT); the gate is then money, publication or empty -> back to clarify
        ev = [labeled("go", "2026-12-20T10:00:00Z", OWNER)]
        for gate in ("money", "publication"):
            actions, _ = self.plan_go_at_gate(ev, [], gate=gate)
            hint = ("comment", reconcile.APPROVAL_COMMENT.format(gate=gate))
            self.assertEqual(actions, [("remove", "go"), ("add", "clarify"), hint], gate)
        ask = ("comment", reconcile.GATE_COMMENT.format(problem="empty or invalid"))
        actions, _ = self.plan_go_at_gate(ev, [], gate="")
        self.assertEqual(actions, [("remove", "go"), ("add", "clarify"), ask])

    def test_probe_s2_rights_misuse_is_held_then_money_goes_back(self):
        # probe S2 (13-audit-7 A7-3): rights (no gate value, Q45) in clarify is held like
        # an invalid value (no lift to go, one comment); the dot sets the field, and a
        # go at money must not pass the money gate
        t0 = body(created_by="agent", type_="feature", **{"Owner gate": "rights"})
        actions, _ = self.plan(issue(52, ["clarify", "feature"], text=t0, author=DOT))
        self.assertEqual(actions, [("comment", reconcile.GATE_COMMENT.format(
            problem="empty or invalid"))])
        t1 = body(created_by="agent", type_="feature", **{"Owner gate": "money"})
        for actor in (OWNER, DOT):
            ev = [labeled("go", "2026-12-20T10:00:00Z", actor)]
            actions, _ = reconcile.plan_issue(
                issue(52, ["go", "feature"], text=t1, author=DOT),
                lambda: ev, lambda: [])
            self.assertEqual(actions[:2], [("remove", "go"), ("add", "clarify")], actor)

    def test_gate_change_after_owner_approval(self):
        # the approval is bound to the gate value it names
        ev = [labeled("go", "2026-12-20T11:00:00Z", DOT)]
        co = [comment(OWNER, "2026-12-20T10:00:00Z", cid=77)]
        actions, _ = self.plan_go_at_gate(ev, co, text=self.with_approval(77, "money"))
        self.assertEqual(actions, [])
        # gate changed to publication: the money approval does not cover it
        text = self.with_approval(77, "publication", line_gate="money")
        actions, _ = self.plan_go_at_gate(ev, co, text=text)
        self.assertEqual(actions, [("remove", "go"), ("add", "clarify")])
        # gate changed to empty or invalid: never approved
        ask = ("comment", reconcile.GATE_COMMENT.format(problem="empty or invalid"))
        for gate in ("", "maybe"):
            text = self.with_approval(77, gate, line_gate="money")
            actions, _ = self.plan_go_at_gate(ev, co, text=text)
            self.assertEqual(actions, [("remove", "go"), ("add", "clarify"), ask], gate)
        # gate changed to none: buildable, go stays
        text = self.with_approval(77, "none", line_gate="money")
        actions, _ = self.plan_go_at_gate(ev, co, text=text)
        self.assertEqual(actions, [])

    def test_approval_line_without_gate_is_no_approval(self):
        ev = [labeled("go", "2026-12-20T11:00:00Z", DOT)]
        co = [comment(OWNER, "2026-12-20T10:00:00Z", cid=77)]
        text = body(created_by="agent", type_="bug", **{"Owner gate": "money"})
        text += "\n\nOwner approval: " + self.APPROVAL_URL % 77 + "\n"
        actions, _ = self.plan_go_at_gate(ev, co, text=text)
        self.assertEqual(actions, [("remove", "go"), ("add", "clarify")])

    def test_approval_gate_word_is_case_insensitive(self):
        ev = [labeled("go", "2026-12-20T11:00:00Z", DOT)]
        co = [comment(OWNER, "2026-12-20T10:00:00Z", cid=77)]
        text = self.with_approval(77, "money", line_gate="Money")
        actions, _ = self.plan_go_at_gate(ev, co, text=text)
        self.assertEqual(actions, [])

    def test_unrelated_owner_comment_does_not_approve_go(self):
        # probe C: an owner comment before the agent's go, without an approval line
        ev = [labeled("go", "2026-12-20T11:00:00Z", DOT)]
        co = [comment(OWNER, "2026-12-20T10:00:00Z", cid=5)]
        actions, _ = self.plan_go_at_gate(ev, co, gate="publication")
        self.assertEqual(actions, [("remove", "go"), ("add", "clarify")])

    def test_valid_approval_line_keeps_go(self):
        ev = [labeled("go", "2026-12-20T11:00:00Z", DOT)]
        co = [comment(OWNER, "2026-12-20T10:00:00Z", cid=77)]
        actions, notes = self.plan_go_at_gate(ev, co, text=self.with_approval(77))
        self.assertEqual(actions, [])
        self.assertTrue(any("approved by owner" in n for n in notes))

    def test_approval_line_to_non_owner_comment_goes_back(self):
        ev = [labeled("go", "2026-12-20T11:00:00Z", DOT)]
        co = [comment(DOT, "2026-12-20T10:00:00Z", cid=77)]
        actions, _ = self.plan_go_at_gate(ev, co, text=self.with_approval(77))
        self.assertEqual(actions, [("remove", "go"), ("add", "clarify")])

    def test_approval_line_to_reconciler_comment_goes_back(self):
        # the reconciler posts with the owner's token: its own comment is no approval
        ev = [labeled("go", "2026-12-20T11:00:00Z", DOT)]
        own = reconcile.RAW_COMMENT.format(labels="go")
        co = [comment(OWNER, "2026-12-20T10:00:00Z", cid=77, text=own)]
        actions, _ = self.plan_go_at_gate(ev, co, text=self.with_approval(77))
        self.assertEqual(actions, [("remove", "go"), ("add", "clarify")])

    def test_approval_comment_newer_than_go_goes_back(self):
        ev = [labeled("go", "2026-12-20T11:00:00Z", DOT)]
        co = [comment(OWNER, "2026-12-20T12:00:00Z", cid=77)]
        actions, _ = self.plan_go_at_gate(ev, co, text=self.with_approval(77))
        self.assertEqual(actions, [("remove", "go"), ("add", "clarify")])

    def test_approval_line_to_missing_comment_goes_back(self):
        ev = [labeled("go", "2026-12-20T11:00:00Z", DOT)]
        co = [comment(OWNER, "2026-12-20T10:00:00Z", cid=77)]
        actions, _ = self.plan_go_at_gate(ev, co, text=self.with_approval(99))
        self.assertEqual(actions, [("remove", "go"), ("add", "clarify")])

    def test_go_at_gate_set_by_agent_without_owner_goes_back(self):
        ev = [labeled("go", "2026-12-20T11:00:00Z", DOT)]
        for co in ([], [comment(DOT, "2026-12-20T10:00:00Z")],
                   [comment(OWNER, "2026-12-20T12:00:00Z")]):  # owner comment after go
            actions, _ = self.plan_go_at_gate(ev, co)
            self.assertEqual(actions, [("remove", "go"), ("add", "clarify")], co)

    def test_go_at_gate_newest_go_by_agent_counts(self):
        ev = [labeled("go", "2026-12-20T09:00:00Z", OWNER),
              labeled("go", "2026-12-20T11:00:00Z", DOT)]
        actions, _ = self.plan_go_at_gate(ev, [])
        self.assertEqual(actions, [("remove", "go"), ("add", "clarify")])

    def test_go_at_gate_without_events_goes_back(self):
        actions, _ = self.plan_go_at_gate([], [comment(OWNER, "2026-12-20T10:00:00Z")])
        self.assertEqual(actions, [("remove", "go"), ("add", "clarify")])

    def test_agent_go_on_owner_authored_issue_with_agent_field_is_gated(self):
        # probe I: the field says owner, the author is the agent account -> agent issue
        ev = [labeled("go", "2026-12-20T11:00:00Z", DOT)]
        actions, _ = self.plan_go_at_gate(ev, [], created_by="owner")
        self.assertEqual(actions, [("remove", "go"), ("add", "clarify")])

    def test_owner_authored_issue_go_at_gate_is_gated_too(self):
        # 5-audit-6 m3: author and field do not exempt an issue from money/publication
        ev = [labeled("go", "2026-12-20T11:00:00Z", DOT)]
        actions, _ = self.plan_go_at_gate(ev, [], author=OWNER, created_by="owner")
        self.assertEqual(actions, [("remove", "go"), ("add", "clarify")])

    def test_missing_author_counts_as_agent(self):
        ev = [labeled("go", "2026-12-20T11:00:00Z", DOT)]
        actions, _ = self.plan_go_at_gate(ev, [], author=None, created_by="owner")
        self.assertEqual(actions, [("remove", "go"), ("add", "clarify")])

    def test_owner_login_is_case_insensitive(self):
        ev = [labeled("go", "2026-12-20T11:00:00Z", DOT)]
        co = [comment(OWNER.upper(), "2026-12-20T10:00:00Z", cid=77)]
        actions, _ = self.plan_go_at_gate(ev, co, text=self.with_approval(77))
        self.assertEqual(actions, [])

    def test_rights_gate_is_held_like_invalid(self):
        # owner Q45 (2026-12-21): there is no rights gate and no rights collection issue;
        # rights is an invalid value: never go, one GATE_COMMENT for an agent issue, one
        # VIOLATION note
        ask = ("comment", reconcile.GATE_COMMENT.format(problem="empty or invalid"))
        text = body(created_by="agent", type_="feature", **{"Owner gate": "rights"})
        for labels, expected in ((["go", "feature"], [("remove", "go"), ("add", "clarify"), ask]),
                                 (["clarify", "feature"], [ask]),
                                 (["feature"], [("add", "clarify"), ask])):
            actions, notes = self.plan(issue(41, labels, text=text, author=DOT))
            self.assertEqual(actions, expected, labels)
            self.assertEqual([n for n in notes if n.startswith("VIOLATION")],
                             ["VIOLATION agent issue with invalid Owner gate, handled like "
                              "money"], labels)
        # the gate comment is posted once: an earlier one on the issue suppresses it
        earlier = [comment(DOT, "2026-12-20T10:00:00Z", cid=4, text=ask[1])]
        actions, _ = reconcile.plan_issue(issue(41, ["clarify", "feature"], text=text,
                                                author=DOT),
                                          lambda: [], lambda: earlier)
        self.assertEqual(actions, [])

    def test_rights_on_owner_issue_is_held_without_comment(self):
        # The owner's own work item with rights (invalid value): held, no comment (only
        # agent issues get the GATE_COMMENT)
        text = body(created_by="owner", type_="feature", **{"Owner gate": "rights"})
        actions, _ = self.plan(issue(44, ["go", "feature"], text=text, author=OWNER))
        self.assertEqual(actions, [("remove", "go"), ("add", "clarify")])

    def test_approval_line_with_crlf_keeps_go(self):
        # body saved with Windows line endings (13-audit-4 A4-3)
        ev = [labeled("go", "2026-12-20T11:00:00Z", DOT)]
        co = [comment(OWNER, "2026-12-20T10:00:00Z", cid=78)]
        text = self.with_approval(78).replace("\n", "\r\n")
        self.assertTrue(reconcile.is_formatted(reconcile.parse_sections(text)))
        actions, notes = self.plan_go_at_gate(ev, co, text=text)
        self.assertEqual(actions, [])
        self.assertTrue(any("approved by owner" in n for n in notes))

    def test_owner_field_issue_from_agent_account_is_not_lifted(self):
        # the agent account opened it for the owner: gate none is no gate, so it needs his GO
        text = body(created_by="owner", type_="feature")
        actions, _ = self.plan(issue(42, ["clarify", "feature"], text=text, author=DOT))
        self.assertEqual(actions, [])
        # without status it goes to clarify once (5-audit-5 M1), never to go
        actions, _ = self.plan(issue(43, ["feature"], text=text, author=DOT))
        self.assertEqual(actions, [("add", "clarify")])

    def test_outsider_issue_with_agent_field_is_not_lifted(self):
        # 21-coldread-47 M2: the field alone is body text anyone can write; the lift also
        # needs an owner login as author (automation opens agent issues under it)
        text = body(created_by="agent", type_="chore")
        for author in ("some-outsider", None):
            actions, notes = self.plan(issue(45, ["chore"], text=text, author=author))
            self.assertEqual(actions, [("add", "clarify")], author)
            self.assertIn("agent field on an issue not opened by an owner login or the dot account, not lifted "
                          "-> clarify", notes)
            actions, _ = self.plan(issue(46, ["clarify", "chore"], text=text, author=author))
            self.assertEqual(actions, [], author)
        # the same body under the owner login is lifted
        actions, _ = self.plan(issue(47, ["clarify", "chore"], text=text, author=OWNER.upper()))
        self.assertEqual(actions, [("remove", "clarify"), ("add", "go")])
        # and under the dot's account, which opens chore issues (DOT_LOGIN)
        actions, _ = self.plan(issue(48, ["clarify", "chore"], text=text, author=DOT))
        self.assertEqual(actions, [("remove", "clarify"), ("add", "go")])

    def test_owner_issue_in_clarify_stays(self):
        actions, _ = self.plan(issue(6, ["clarify", "feature"]))
        self.assertEqual(actions, [])

    def test_owner_formatted_without_status_goes_clarify_once(self):
        # 5-audit-5 M1: a formatted owner issue without status (the issue form sets no
        # status label) goes to clarify, so the dot judges it for GO (step 6 b); once in
        # clarify the reconciler leaves it alone (no second action, no comment)
        actions, notes = self.plan(issue(7, ["feature"]))
        self.assertEqual(actions, [("add", "clarify")])
        self.assertTrue(any("GO judgement" in n for n in notes))
        actions, _ = self.plan(issue(7, ["clarify", "feature"]))
        self.assertEqual(actions, [])
        for gate in ("money", "publication", "pilot"):
            text = body(created_by="owner", type_="feature", **{"Owner gate": gate})
            actions, _ = self.plan(issue(8, ["feature"], text=text))
            self.assertEqual(actions, [("add", "clarify")], gate)
        # The owner's own label is never overridden
        actions, _ = self.plan(issue(9, ["go", "feature"]))
        self.assertEqual(actions, [])

    def test_two_status_keep_latest(self):
        ev = [labeled("go", "2026-12-20T10:00:00Z"), labeled("blocked", "2026-12-20T11:00:00Z")]
        actions, _ = self.plan(issue(8, ["go", "blocked", "feature"]), ev)
        self.assertEqual(actions, [("remove", "go")])

    def test_agent_go_plus_newer_clarify_no_churn(self):
        ev = [labeled("go", "2026-12-20T10:00:00Z"), labeled("clarify", "2026-12-20T11:00:00Z")]
        text = body(created_by="agent")
        actions, _ = self.plan(issue(15, ["go", "clarify", "feature"], text=text), ev)
        self.assertEqual(actions, [("remove", "clarify")])

    def test_two_status_unknown_order_kept_by_precedence(self):
        # 5-audit-6 m2: without labeled events the most cautious status wins, so an
        # issue is never built twice or without its hold; go loses to every other status
        cases = [(["go", "done"], "done"), (["clarify", "go"], "clarify"),
                 (["go", "blocked"], "blocked"), (["done", "archived"], "archived"),
                 (["parked/hold", "go", "clarify"], "parked/hold"),
                 (["future", "verified"], "verified")]
        for status, keep in cases:
            actions, notes = self.plan(issue(9, status + ["feature"]), [])
            self.assertEqual(actions, [("remove", s) for s in status if s != keep], status)
            self.assertTrue(any("precedence: " + keep in n for n in notes), status)

    def test_duplicate_owner_gate_heading_is_raw(self):
        # 5-audit-6 m1, 13-audit-2 F8: a second "Owner gate" heading (pasted text) is no form
        # body, so the issue is raw (never the later value, never a lift)
        text = body(created_by="agent", type_="feature", **{"Owner gate": "money"})
        text += "\n\n### Owner gate\n\nnone\n"
        self.assertIsNone(reconcile.owner_gate(reconcile.parse_sections(text),
                                               reconcile.duplicate_sections(text)))
        actions, notes = self.plan(issue(55, ["clarify", "feature"], text=text,
                                         author=DOT))
        self.assertEqual(actions, [("remove", "clarify"),
                                   ("comment", reconcile.RAW_COMMENT.format(labels="clarify"))])
        self.assertIn("raw", notes)

    def test_duplicate_section_is_raw_and_unknown_names_stay_out_of_logs(self):
        text = body(created_by="agent", type_="feature")
        text += ("\n\n### Created by\n\nowner\n\n### secret heading\n\nx"
                 "\n\n### secret heading\n\ny\n")
        self.assertEqual(reconcile.parse_sections(text), {})
        self.assertEqual(reconcile.duplicate_sections(text), ["Created by"])
        actions, notes = self.plan(issue(56, ["clarify", "feature"], text=text))
        self.assertEqual(actions, [("remove", "clarify"),
                                   ("comment", reconcile.RAW_COMMENT.format(labels="clarify"))])
        self.assertFalse(any("secret" in n for n in notes))
        # an unknown heading alone is text of its section: no duplicate, no name in the logs
        text = body(created_by="agent") + "\n\n### secret heading\n\nx\n\n### secret heading\n\ny\n"
        self.assertEqual(reconcile.duplicate_sections(text), [])
        actions, notes = self.plan(issue(58, ["clarify", "feature"], text=text))
        self.assertEqual(actions, [("remove", "clarify"), ("add", "go")])
        self.assertFalse(any("secret" in n for n in notes))

    def test_type_from_field(self):
        actions, _ = self.plan(issue(10, ["go"], text=body(type_="bug")))
        self.assertEqual(actions, [("add", "bug")])

    def test_two_types_keep_field(self):
        actions, _ = self.plan(issue(11, ["go", "bug", "chore"], text=body(type_="chore")))
        self.assertEqual(actions, [("remove", "bug")])

    def test_priority_from_field_and_dedupe(self):
        actions, _ = self.plan(issue(12, ["go", "bug"], text=body(type_="bug", priority="critical")))
        self.assertEqual(actions, [("add", "critical")])
        actions, _ = self.plan(issue(13, ["go", "bug", "high", "critical"], text=body(type_="bug")))
        self.assertEqual(actions, [("remove", "high")])

    def test_events_only_fetched_when_needed(self):
        api = FakeApi([issue(1, ["go", "feature"])])
        reconcile.run(api, out=lambda s: None)
        self.assertEqual([c for c in api.calls if c[0] == "events"], [])


def edit(hhmm, diff):
    """A body edit on 2026-12-20 at hhmm UTC; diff is the full body after the edit."""
    return {"editedAt": "2026-12-20T%s:00Z" % hhmm, "diff": diff}


class GateHistoryTests(unittest.TestCase):
    """13-audit-7 A7-2: an approval counts only after the last change of the gate into
    its current value, taken from the body edit history (gate_since)."""

    URL = "https://github.com/perpetua-labs/repo-a/issues/32#issuecomment-%d"
    CREATED = "2026-12-20T09:00:00Z"

    def text(self, gate, cid):
        """Body with the Owner gate value and an approval line citing comment cid."""
        t = body(created_by="agent", type_="bug", **{"Owner gate": gate})
        return t + "\n\nOwner approval: %s %s\n" % (gate, self.URL % cid)

    def plan(self, text, edits, events, comments):
        iss = issue(32, ["go", "bug"], text=text, author=DOT)
        iss["created_at"] = self.CREATED
        actions, _ = reconcile.plan_issue(iss, lambda: events, lambda: comments,
                                          edits_fn=lambda: edits)
        return actions

    BACK = [("remove", "go"), ("add", "clarify")]

    def test_money_none_money_old_approval_does_not_count(self):
        # approved money at 10:00 (line and go 10:06); gate none at 10:30, money again at
        # 11:30; the go label is still there and the old comment is cited: no money
        edits = [edit("10:05", self.text("money", 77)),
                 edit("10:30", self.text("none", 77)),
                 edit("11:30", self.text("money", 77))]
        events = [labeled("go", "2026-12-20T10:06:00Z", DOT)]
        comments = [comment(OWNER, "2026-12-20T10:00:00Z", cid=77)]
        self.assertEqual(self.plan(self.text("money", 77), edits, events, comments), self.BACK)

    def test_money_none_money_new_approval_counts(self):
        # the owner comments again at 11:45, the dot cites it at 11:50, the go is set at 12:00
        edits = [edit("10:05", self.text("money", 77)),
                 edit("10:30", self.text("none", 77)),
                 edit("11:30", self.text("money", 77)),
                 edit("11:50", self.text("money", 78))]
        events = [labeled("go", "2026-12-20T10:06:00Z", DOT),
                  labeled("go", "2026-12-20T12:00:00Z", DOT)]
        comments = [comment(OWNER, "2026-12-20T10:00:00Z", cid=77),
                    comment(OWNER, "2026-12-20T11:45:00Z", cid=78)]
        self.assertEqual(self.plan(self.text("money", 78), edits, events, comments), [])
        # the old comment cited again after the new gate change is still no approval
        again = edits + [edit("12:10", self.text("money", 77))]
        self.assertEqual(self.plan(self.text("money", 77), again, events, comments), self.BACK)

    def test_approval_line_written_as_first_recorded_edit_keeps_the_approval(self):
        # V31 (#6 cold read 12 B1): an edit that only adds the dot's own line
        # `Owner approval` is no gate change. Gate set at creation, owner GO at 10:00, the
        # line as the first recorded edit at 10:05, go at 10:06: approved in the same run.
        edits = [edit("10:05", self.text("money", 77))]
        events = [labeled("go", "2026-12-20T10:06:00Z", DOT)]
        comments = [comment(OWNER, "2026-12-20T10:00:00Z", cid=77)]
        self.assertEqual(self.plan(self.text("money", 77), edits, events, comments), [])

    def test_history_not_ending_at_current_body_fails_closed(self):
        edits = [edit("10:05", self.text("money", 77))]
        events = [labeled("go", "2026-12-20T10:06:00Z", DOT)]
        comments = [comment(OWNER, "2026-12-20T10:00:00Z", cid=77)]
        current = self.text("money", 77) + "\nedited after the read\n"
        self.assertEqual(self.plan(current, edits, events, comments), self.BACK)

    def test_edit_without_time_or_text_fails_closed(self):
        events = [labeled("go", "2026-12-20T10:06:00Z", DOT)]
        comments = [comment(OWNER, "2026-12-20T10:00:00Z", cid=77)]
        for bad in ({"editedAt": None, "diff": self.text("money", 77)},
                    {"editedAt": "2026-12-20T10:05:00Z", "diff": None}):
            self.assertEqual(self.plan(self.text("money", 77), [bad], events, comments),
                             self.BACK, bad)

    def test_gate_since(self):
        text = self.text("money", 77)
        self.assertEqual(reconcile.gate_since([], text, self.CREATED, "money"), self.CREATED)
        cycle = [edit("10:30", self.text("none", 77)), edit("11:30", text)]
        self.assertEqual(reconcile.gate_since(cycle, text, self.CREATED, "money"),
                         "2026-12-20T11:30:00Z")
        # an edit that keeps the gate does not move the time; the first recorded edit is the
        # gate time when nothing changed later (V26), not the creation
        plain = body(created_by="agent", type_="bug", **{"Owner gate": "money"})
        kept = [edit("10:30", plain), edit("11:00", text)]
        self.assertEqual(reconcile.gate_since(kept, text, self.CREATED, "money"),
                         "2026-12-20T10:30:00Z")
        # V31: a first recorded edit that holds the approval line is line-only, so
        # without a later change the creation stays the gate time
        lined = [edit("10:30", self.text("money", 77)), edit("11:00", text)]
        self.assertEqual(reconcile.gate_since(lined, text, self.CREATED, "money"),
                         self.CREATED)
        # CRLF in the stored text does not matter
        crlf = [edit("10:30", self.text("none", 77).replace("\n", "\r\n")), edit("11:30", text)]
        self.assertEqual(reconcile.gate_since(crlf, text, self.CREATED, "money"),
                         "2026-12-20T11:30:00Z")
        self.assertIsNone(reconcile.gate_since([edit("11:30", "other")], text, "", "money"))

    def test_missing_created_at_is_unknown(self):
        # #6 cold read 13 F16: without a creation time the gate time is unknown (None,
        # fail closed), never an empty string that every comment time would pass
        text = self.text("money", 77)
        for missing in (None, ""):
            self.assertIsNone(reconcile.gate_since([], text, missing, "money"), missing)
            lined = [edit("10:30", text)]
            self.assertIsNone(reconcile.gate_since(lined, text, missing, "money"), missing)
        plain = body(created_by="agent", type_="bug", **{"Owner gate": "money"})
        kept = [edit("10:30", plain), edit("11:00", text)]
        self.assertEqual(reconcile.gate_since(kept, text, None, "money"),
                         "2026-12-20T10:30:00Z")
        events = [labeled("go", "2026-12-20T10:06:00Z", DOT)]
        comments = [comment(OWNER, "2026-12-20T10:00:00Z", cid=77)]
        self.assertFalse(reconcile.owner_approved_go(
            text, "money", events, lambda: comments,
            lambda: reconcile.gate_since([], text, None, "money")))

    def test_body_edits_are_read_only_for_an_approval_line(self):
        plain = body(created_by="agent", type_="bug", **{"Owner gate": "money"})
        ev = {50: [labeled("go", "2026-12-20T10:06:00Z", DOT)]}
        api = FakeApi([issue(50, ["go", "bug"], text=plain, author=DOT)], events=ev)
        reconcile.run(api, out=lambda s: None)
        self.assertNotIn(("edits", 50), api.calls)
        api = FakeApi([issue(50, ["go", "bug"], text=self.text("money", 77),
                             author=DOT)], events=ev,
                      edits={50: [edit("10:05", self.text("money", 77))]})
        reconcile.run(api, out=lambda s: None)
        self.assertIn(("edits", 50), api.calls)
        # no owner comment on the issue in this fake: the go is not approved
        self.assertIn(("remove", 50, "go"), api.calls)


class GateTimeTests(unittest.TestCase):
    """V26 (5-audit-8 A8-2): the gate time is the last recorded change of the Owner gate
    into its current value; without one, the first recorded body edit (the body before it
    is not recorded, so it may have set the gate); without edits, the issue creation.
    An approval must be newer than that time."""

    URL = "https://github.com/perpetua-labs/repo-a/issues/32#issuecomment-%d"
    CREATED = "2026-12-20T09:00:00Z"
    BACK = [("remove", "go"), ("add", "clarify")]

    def gate_text(self, gate):
        return body(created_by="agent", type_="bug", **{"Owner gate": gate})

    def line_text(self, gate, cid):
        return self.gate_text(gate) + "\n\nOwner approval: %s %s\n" % (gate, self.URL % cid)

    def plan(self, text, edits, events, comments):
        iss = issue(32, ["go", "bug"], text=text, author=DOT)
        iss["created_at"] = self.CREATED
        actions, _ = reconcile.plan_issue(iss, lambda: events, lambda: comments,
                                          edits_fn=lambda: edits)
        return actions

    def test_last_recorded_change_is_the_gate_time(self):
        edits = [edit("10:05", self.gate_text("money")), edit("10:30", self.gate_text("none")),
                 edit("11:30", self.gate_text("money"))]
        self.assertEqual(reconcile.gate_since(edits, self.gate_text("money"), self.CREATED,
                                              "money"), "2026-12-20T11:30:00Z")

    def test_without_recorded_change_the_first_edit_is_the_gate_time(self):
        edits = [edit("10:05", self.gate_text("money")), edit("10:40", self.gate_text("money")),
                 edit("11:00", self.gate_text("money"))]
        self.assertEqual(reconcile.gate_since(edits, self.gate_text("money"), self.CREATED,
                                              "money"), "2026-12-20T10:05:00Z")

    def test_without_body_edits_the_creation_is_the_gate_time(self):
        self.assertEqual(reconcile.gate_since([], self.gate_text("money"), self.CREATED,
                                              "money"), self.CREATED)

    def test_approval_before_the_first_edit_that_set_the_gate_is_discarded(self):
        # raw issue, owner comments, the agent formats it (money) and then writes the line
        edits = [edit("10:05", self.gate_text("money")), edit("10:20", self.line_text("money", 77))]
        events = [labeled("go", "2026-12-20T10:30:00Z", DOT)]
        comments = [comment(OWNER, "2026-12-20T10:00:00Z", cid=77)]
        self.assertEqual(self.plan(self.line_text("money", 77), edits, events, comments),
                         self.BACK)

    def test_approval_after_the_first_edit_counts(self):
        edits = [edit("10:05", self.gate_text("money")), edit("10:20", self.line_text("money", 77))]
        events = [labeled("go", "2026-12-20T10:30:00Z", DOT)]
        comments = [comment(OWNER, "2026-12-20T10:10:00Z", cid=77)]
        self.assertEqual(self.plan(self.line_text("money", 77), edits, events, comments), [])

    def test_approval_without_body_edits_counts_after_creation(self):
        events = [labeled("go", "2026-12-20T10:30:00Z", DOT)]
        comments = [comment(OWNER, "2026-12-20T09:30:00Z", cid=77)]
        self.assertEqual(self.plan(self.line_text("money", 77), [], events, comments), [])

    def test_approval_before_creation_is_not_counted(self):
        # an approval can only exist after the issue; an older one is never a stale win
        events = [labeled("go", "2026-12-20T10:30:00Z", DOT)]
        comments = [comment(OWNER, "2026-12-20T08:59:00Z", cid=77)]
        self.assertEqual(self.plan(self.line_text("money", 77), [], events, comments), self.BACK)


class ApprovalLineEditTests(unittest.TestCase):
    """V31 (#6 cold read 12 B1, #5 re-audit 9 Q-D): a body edit whose only change is the
    dot's own line `Owner approval` (added, replaced or removed) does not move gate_since,
    so the approval written in ledger README step 6 b still holds in step 7 of the same run.
    Any other body edit keeps the V26 rules."""

    URL = "https://github.com/perpetua-labs/repo-a/issues/32#issuecomment-%d"
    CREATED = "2026-12-20T09:00:00Z"
    BACK = [("remove", "go"), ("add", "clarify")]

    def gate_text(self, gate, type_="bug"):
        return body(created_by="agent", type_=type_, **{"Owner gate": gate})

    def line_text(self, gate, cid, type_="bug"):
        return self.gate_text(gate, type_) + "\n\nOwner approval: %s %s\n" % (gate, self.URL % cid)

    def plan(self, text, edits, events, comments):
        iss = issue(32, ["go", "bug"], text=text, author=DOT)
        iss["created_at"] = self.CREATED
        actions, _ = reconcile.plan_issue(iss, lambda: events, lambda: comments,
                                          edits_fn=lambda: edits)
        return actions

    def since(self, edits, gate="money"):
        return reconcile.gate_since(edits, edits[-1]["diff"], self.CREATED, gate)

    def test_gate_set_at_creation_go_comment_then_line_is_approved(self):
        # the B1 case: form issue with gate money, no earlier body edit
        edits = [edit("10:05", self.line_text("money", 77))]
        self.assertEqual(self.since(edits), self.CREATED)
        events = [labeled("go", "2026-12-20T10:06:00Z")]
        comments = [comment(OWNER, "2026-12-20T10:00:00Z", cid=77)]
        self.assertEqual(self.plan(self.line_text("money", 77), edits, events, comments), [])

    def test_creation_snapshot_then_line_is_approved(self):
        # if the oldest recorded entry is the body at creation, the line edit is compared
        # with it and does not move the time either
        edits = [edit("09:00", self.gate_text("money")), edit("10:05", self.line_text("money", 77))]
        self.assertEqual(self.since(edits), "2026-12-20T09:00:00Z")
        events = [labeled("go", "2026-12-20T10:06:00Z")]
        comments = [comment(OWNER, "2026-12-20T10:00:00Z", cid=77)]
        self.assertEqual(self.plan(self.line_text("money", 77), edits, events, comments), [])

    def test_replacing_the_line_is_no_gate_change(self):
        edits = [edit("10:05", self.gate_text("money")), edit("10:20", self.line_text("money", 77)),
                 edit("10:40", self.line_text("money", 78))]
        self.assertEqual(self.since(edits), "2026-12-20T10:05:00Z")

    def test_other_first_edit_after_the_comment_still_moves_the_time(self):
        # the first recorded edit changes more than the line (formatting): V26 fail-safe
        edits = [edit("10:05", self.gate_text("money", type_="feature")),
                 edit("10:20", self.line_text("money", 77))]
        self.assertEqual(self.since(edits), "2026-12-20T10:05:00Z")
        events = [labeled("go", "2026-12-20T10:30:00Z")]
        comments = [comment(OWNER, "2026-12-20T10:00:00Z", cid=77)]
        self.assertEqual(self.plan(self.line_text("money", 77), edits, events, comments),
                         self.BACK)

    def test_real_body_edit_after_the_line_and_the_comment_moves_the_time(self):
        # line written as the first edit (line-only), owner GO before it; then a real edit
        # that is not line-only changes the gate away and back after the comment
        edits = [edit("10:05", self.line_text("money", 77)),
                 edit("10:20", self.line_text("none", 77)),
                 edit("10:30", self.line_text("money", 77))]
        self.assertEqual(self.since(edits), "2026-12-20T10:30:00Z")
        events = [labeled("go", "2026-12-20T10:40:00Z")]
        comments = [comment(OWNER, "2026-12-20T10:00:00Z", cid=77)]
        self.assertEqual(self.plan(self.line_text("money", 77), edits, events, comments),
                         self.BACK)

    def test_line_written_together_with_a_gate_change_moves_the_time(self):
        # one edit sets the gate and adds the line: that is a gate change, not line-only
        edits = [edit("10:05", self.gate_text("none")), edit("10:20", self.line_text("money", 77))]
        self.assertEqual(self.since(edits), "2026-12-20T10:20:00Z")
        events = [labeled("go", "2026-12-20T10:30:00Z")]
        comments = [comment(OWNER, "2026-12-20T10:10:00Z", cid=77)]
        self.assertEqual(self.plan(self.line_text("money", 77), edits, events, comments),
                         self.BACK)


class EditsReadTests(unittest.TestCase):
    """The body edit read: pages, cursor, errors without content."""

    def test_pages_are_followed_with_the_cursor(self):
        api = reconcile.HttpApi("perpetua-labs/repo-a", "t")
        pages = [{"data": {"repository": {"issue": {"userContentEdits": {
                      "pageInfo": {"hasNextPage": True, "endCursor": "c1"},
                      "nodes": [{"editedAt": "t1", "diff": "a"}]}}}}},
                 {"data": {"repository": {"issue": {"userContentEdits": {
                      "pageInfo": {"hasNextPage": False, "endCursor": None},
                      "nodes": [{"editedAt": "t2", "diff": "b"}]}}}}}]
        sent = []

        def fake_graphql(payload):
            sent.append(payload["variables"])
            return pages.pop(0)
        api.graphql = fake_graphql
        nodes = api.edits(19)
        self.assertEqual([n["editedAt"] for n in nodes], ["t1", "t2"])
        self.assertEqual([v["after"] for v in sent], [None, "c1"])
        self.assertEqual((sent[0]["owner"], sent[0]["name"], sent[0]["number"]),
                         ("perpetua-labs", "repo-a", 19))

    def test_graphql_post_goes_to_the_graphql_endpoint(self):
        api = reconcile.HttpApi("perpetua-labs/repo-a", "t")
        seen = []
        answer = {"data": {"repository": {"issue": {"userContentEdits": {
            "pageInfo": {"hasNextPage": False}, "nodes": []}}}}}

        def fake_call(method, path, payload=None):
            seen.append((method, path))
            return answer, ""
        api._call = fake_call
        self.assertEqual(api.edits(19), [])
        self.assertEqual(seen, [("POST", reconcile.GRAPHQL_URL)])

    def test_graphql_errors_become_api_error_without_content(self):
        api = reconcile.HttpApi("perpetua-labs/repo-a", "t")
        api.graphql = lambda payload: {"errors": [{"message": "secret detail"}]}
        with self.assertRaises(reconcile.ApiError) as ctx:
            api.edits(19)
        self.assertNotIn("secret", str(ctx.exception))

    def test_missing_issue_in_answer_is_api_error(self):
        api = reconcile.HttpApi("perpetua-labs/repo-a", "t")
        api.graphql = lambda payload: {"data": {"repository": {"issue": None}}}
        with self.assertRaises(reconcile.ApiError):
            api.edits(19)

    def test_gh_transport_posts_the_same_query(self):
        gh = reconcile.GhApi("perpetua-labs/repo-a")
        seen = []

        def fake_gh(args, payload=None, lines=False):
            seen.append((args, payload))
            return {"data": {"repository": {"issue": {"userContentEdits": {
                "pageInfo": {"hasNextPage": False}, "nodes": [{"editedAt": "t", "diff": "x"}]}}}}}
        gh._gh = fake_gh
        self.assertEqual(gh.edits(19), [{"editedAt": "t", "diff": "x"}])
        self.assertEqual(seen[0][0], ["-X", "POST", "--input", "-", "graphql"])
        self.assertEqual(seen[0][1]["variables"]["number"], 19)


class RunTests(unittest.TestCase):
    def test_invalid_gate_run_posts_one_comment_and_no_go(self):
        text = body(created_by="agent", type_="chore", **{"Owner gate": ""})
        api = FakeApi([issue(26, ["clarify", "chore"], text=text)])
        reconcile.run(api, out=lambda s: None)
        posted = [c for c in api.calls if c[0] == "comment"]
        self.assertEqual(len(posted), 1)
        self.assertIn(reconcile.GATE_MARKER, posted[0][2])
        self.assertFalse([c for c in api.calls if c[0] == "add"])

    def test_dry_run_writes_nothing(self):
        api = FakeApi([issue(4, ["chore"], text=body(created_by="agent", type_="chore"))])
        reconcile.run(api, dry_run=True, out=lambda s: None)
        self.assertEqual(api.calls, [])

    def test_fix_applies_removes_then_adds(self):
        api = FakeApi([issue(5, ["clarify", "bug"], text=body(created_by="agent", type_="bug"))])
        reconcile.run(api, out=lambda s: None)
        self.assertEqual(api.calls, [("remove", 5, "clarify"), ("add", 5, ("go",))])

    def test_pull_requests_skipped(self):
        api = FakeApi([issue(6, ["clarify"], text="x", pr=True)])
        lines = []
        reconcile.run(api, out=lines.append)
        self.assertEqual(api.calls, [])
        self.assertIn("open=0", lines[-1])

    def test_logs_never_contain_titles_or_bodies(self):
        api = FakeApi([
            issue(3, ["go"], text="free text secret"),
            issue(4, ["chore"], text=body(created_by="agent", type_="chore")),
            issue(8, ["go", "blocked", "feature"]),
        ], events={8: [labeled("go", "a"), labeled("blocked", "b")]})
        lines = []
        reconcile.run(api, out=lines.append)
        log = "\n".join(lines)
        self.assertNotIn("TITLE", log)
        self.assertNotIn("secret", log)
        for line in lines:
            self.assertRegex(line, r"^(#\d+ |summary: )")

    def test_missing_token_skips(self):
        old = os.environ.pop("LIBRARY_TOKEN", None)
        try:
            self.assertEqual(reconcile.main([], out=lambda s: None), 0)
        finally:
            if old is not None:
                os.environ["LIBRARY_TOKEN"] = old

    def test_error_on_one_issue_does_not_stop_the_others(self):
        agent = body(created_by="agent", type_="bug")
        api = FakeApi([issue(1, ["clarify", "bug"], text=agent),
                       issue(2, ["clarify", "bug"], text=agent)], fail_remove={1})
        lines = []
        violations, errors = reconcile.run(api, out=lines.append)
        self.assertEqual(errors, 1)
        self.assertIn(("remove", 2, "clarify"), api.calls)
        self.assertIn(("add", 2, ("go",)), api.calls)
        self.assertTrue(any(line.startswith("#1 error: HTTP 500") for line in lines))
        self.assertIn("errors=1", lines[-1])

    def test_main_red_after_errors_but_all_issues_tried(self):
        agent = body(created_by="agent", type_="bug")
        api = FakeApi([issue(1, ["clarify", "bug"], text=agent),
                       issue(2, ["clarify", "bug"], text=agent)], fail_remove={1})
        code = reconcile.main([], out=lambda s: None, make_api=one_repo(api))
        self.assertEqual(code, 1)
        self.assertIn(("add", 2, ("go",)), api.calls)


class StopTests(unittest.TestCase):
    AGENT = staticmethod(lambda: [issue(4, ["chore"], text=body(created_by="agent", type_="chore"))])

    def main(self, roots):
        api = FakeApi(self.AGENT(), roots=roots)
        lines = []
        code = reconcile.main([], out=lines.append, make_api=one_repo(api))
        return code, lines, api

    def test_no_stop_anywhere_reconciles(self):
        code, lines, api = self.main({})
        self.assertEqual(code, 0)
        self.assertIn(("add", 4, ("go",)), api.calls)

    def test_stop_in_dot_wake_does_nothing(self):
        code, lines, api = self.main({"perpetua-labs/dot-wake": ["README.md", "STOP"]})
        self.assertEqual((code, api.calls), (0, []))
        self.assertIn("stopped: STOP file present in perpetua-labs/dot-wake", lines[0])

    def test_stop_in_state_does_nothing(self):
        code, lines, api = self.main({LEDGER: ["STOP", "README.md"]})
        self.assertEqual((code, api.calls), (0, []))
        self.assertIn("stopped: STOP file present in the ledger repository", lines[0])

    def test_state_unreadable_means_cannot_verify_and_red(self):
        # token set but without state access: nothing reconciled, run red (no silent green)
        err = reconcile.ApiError("HTTP 404 on GET repos/" + LEDGER + "/contents", 404)
        code, lines, api = self.main({LEDGER: err})
        self.assertEqual((code, api.calls), (1, []))
        self.assertIn("error: cannot verify STOP in the ledger repository (HTTP 404 on GET repos/<ledger>/contents)", lines[0])

    def test_dot_wake_network_error_means_cannot_verify_and_red(self):
        code, lines, api = self.main({"perpetua-labs/dot-wake": OSError("timed out")})
        self.assertEqual((code, api.calls), (1, []))
        self.assertIn("cannot verify STOP in perpetua-labs/dot-wake", lines[0])

    def test_http_exception_in_stop_check_means_cannot_verify(self):
        import http.client
        err = http.client.IncompleteRead(b"")
        code, lines, api = self.main({LEDGER: err})
        self.assertEqual((code, api.calls), (1, []))

    def test_http_exception_on_one_issue_does_not_stop_the_others(self):
        import http.client
        agent = body(created_by="agent", type_="bug")
        api = FakeApi([issue(1, ["clarify", "bug"], text=agent),
                       issue(2, ["clarify", "bug"], text=agent)])
        orig = api.remove_label

        def flaky(number, name):
            if number == 1:
                raise http.client.IncompleteRead(b"")
            orig(number, name)
        api.remove_label = flaky
        violations, errors = reconcile.run(api, out=lambda s: None)
        self.assertEqual(errors, 1)
        self.assertIn(("add", 2, ("go",)), api.calls)


class HttpApiTests(unittest.TestCase):
    def test_remove_label_404_is_success(self):
        api = reconcile.HttpApi("o/r", "t")

        def fake_call(method, path, payload=None):
            raise reconcile.ApiError("HTTP 404 on DELETE x", 404)
        api._call = fake_call
        api.remove_label(1, "go")  # no exception

    def test_remove_label_other_error_raises(self):
        api = reconcile.HttpApi("o/r", "t")

        def fake_call(method, path, payload=None):
            raise reconcile.ApiError("HTTP 500 on DELETE x", 500)
        api._call = fake_call
        with self.assertRaises(reconcile.ApiError):
            api.remove_label(1, "go")

    def test_status_parked_hold_replaces_hold(self):
        self.assertIn("parked/hold", reconcile.STATUS)
        self.assertNotIn("hold", reconcile.STATUS)
        self.assertIn("future", reconcile.STATUS)

    def test_remove_label_encodes_slash(self):
        # unencoded, "parked/hold" hits a wrong path whose 404 would pass as success
        paths = []
        api = reconcile.HttpApi("o/r", "t")
        api._call = lambda method, path, payload=None: paths.append(path)
        api.remove_label(7, "parked/hold")
        gh = reconcile.GhApi("o/r")
        gh._gh = lambda args, payload=None, lines=False: paths.append(args[-1])
        gh.remove_label(7, "parked/hold")
        self.assertEqual(paths, ["repos/o/r/issues/7/labels/parked%2Fhold"] * 2)

    def test_network_error_becomes_api_error_without_content(self):
        import urllib.error
        import urllib.request
        orig = urllib.request.urlopen

        def boom(*a, **k):
            raise urllib.error.URLError("secret-host")
        urllib.request.urlopen = boom
        try:
            with self.assertRaises(reconcile.ApiError) as ctx:
                reconcile.HttpApi("o/r", "t").open_issues()
        finally:
            urllib.request.urlopen = orig
        self.assertNotIn("secret-host", str(ctx.exception))

    def test_incomplete_read_becomes_api_error(self):
        import http.client
        import urllib.request
        orig = urllib.request.urlopen

        def boom(*a, **k):
            raise http.client.IncompleteRead(b"partial secret")
        urllib.request.urlopen = boom
        try:
            with self.assertRaises(reconcile.ApiError) as ctx:
                reconcile.HttpApi("o/r", "t").open_issues()
        finally:
            urllib.request.urlopen = orig
        self.assertNotIn("secret", str(ctx.exception))

    def test_root_names_rejects_file_answer(self):
        api = reconcile.HttpApi("o/r", "t")
        api._call = lambda method, path, payload=None: ({"name": "x"}, "")
        with self.assertRaises(reconcile.ApiError):
            api.root_names("o/state")


class GhApiTests(unittest.TestCase):
    def remove_with_gh(self, stderr, returncode=1):
        orig = reconcile.subprocess.run
        reconcile.subprocess.run = lambda cmd, **kw: subprocess.CompletedProcess(
            cmd, returncode, "", stderr)
        try:
            reconcile.GhApi("o/r").remove_label(1, "go")
        finally:
            reconcile.subprocess.run = orig

    def test_remove_label_404_is_success(self):
        self.remove_with_gh("gh: Label does not exist (HTTP 404)")  # no exception

    def test_remove_label_other_error_raises_with_status(self):
        with self.assertRaises(reconcile.ApiError) as ctx:
            self.remove_with_gh("gh: Server Error (HTTP 500)")
        self.assertEqual(ctx.exception.status, 500)


class CommentTests(unittest.TestCase):
    def test_reconciler_comment_carries_marker(self):
        self.assertIn(reconcile.RECONCILER_MARKER, reconcile.RAW_COMMENT)
        actions, _ = reconcile.plan_issue(issue(3, ["go", "bug"], text="free text"), lambda: [])
        texts = [text for kind, text in actions if kind == "comment"]
        self.assertEqual(len(texts), 1)
        self.assertIn(reconcile.RECONCILER_MARKER, texts[0])


class WakeApi(EditWakeStore):
    """Fake dot-wake API for the edit wake: PR #1 comments, the last-wake and edit-wake files,
    posted comments."""

    def __init__(self, comments=(), fail=False, wake_file=None, edit_file=None, fail_put=None):
        super().__init__(edit_file, fail_put)
        self.pr = list(comments)
        self.fail = fail
        self.wake_file = wake_file
        self.calls = []

    def root_names(self, repo):
        return ["README.md"]

    def file_text(self, repo, path):
        self.calls.append(("file", repo, path))
        return wake_file_text(self.wake_file)

    def newest_comment_time(self, number):
        self.calls.append(("newest", number))
        if self.fail:
            raise reconcile.ApiError("HTTP 403 on GET x", 403)
        times = [c["created_at"] for c in self.pr]
        return max(times) if times else None

    def comment(self, number, text):
        self.calls.append(("comment", number, text))


def go_issue(number, updated, labels=("go", "feature")):
    item = issue(number, labels)
    item["updated_at"] = updated
    return item


NOW = "2026-12-21T12:00:00Z"


class EditWakeTests(unittest.TestCase):
    """Owner Q50 part 2: edit or label change on a go issue -> one wake on PR #1."""

    def run_wake(self, issues, pr_comments=(comment("bot", "2026-12-21T11:00:00Z"),),
                 dry_run=False, fail=False, ledger=None, last=None, last_when=None,
                 wake_file=None, edit_file=None, fail_put=None):
        self.api = FakeApi(issues, ledger=ledger, last=last, last_when=last_when,
                           wake_file=wake_file)
        wake = WakeApi(pr_comments, fail, wake_file=wake_file, edit_file=edit_file,
                       fail_put=fail_put)
        lines = []
        violations, errors = reconcile.run(self.api, dry_run=dry_run, out=lines.append,
                                           wake_api=wake, now=NOW)
        posted = [c for c in wake.calls if c[0] == "comment"]
        return posted, lines, errors, wake

    def test_go_issue_edited_after_last_wake_posts_one_wake(self):
        posted, lines, errors, _ = self.run_wake(
            [go_issue(5, "2026-12-21T11:58:00Z"), go_issue(7, "2026-12-21T11:59:00Z")],
            [comment("bot", "2026-12-21T11:30:00Z")])
        self.assertEqual(posted, [("comment", 1, "wake")])
        self.assertEqual(errors, 0)
        self.assertIn("wake: go issue #7 changed by another account since the last wake", lines)
        self.assertTrue(lines[-1].startswith("summary: "))

    def test_human_change_reads_lock_and_newest_go_issue_only(self):
        posted, _, _, _ = self.run_wake(
            [go_issue(5, "2026-12-21T11:58:00Z"), go_issue(7, "2026-12-21T11:59:00Z")],
            [comment("bot", "2026-12-21T11:30:00Z")])
        self.assertEqual(posted, [("comment", 1, "wake")])
        self.assertIn(("file", reconcile.LEDGER_REPO, reconcile.LEDGER_PATH), self.api.calls)
        self.assertEqual([c for c in self.api.calls if c[0] == "last"], [("last", 7)])

    def test_ledger_lock_held_posts_nothing(self):
        held = {"lock": {"holder": "wake-20261221T1100Z-a1", "fence": 3,
                         "lease_until": "2026-12-21T11:59:00Z"}, "runs": []}
        posted, lines, errors, _ = self.run_wake(
            [go_issue(5, "2026-12-21T11:59:00Z")], ledger=held)
        self.assertEqual((posted, errors), ([], 0))
        self.assertIn("wake: ledger lock held, no wake", lines)
        self.assertNotIn(("last", 5), self.api.calls)

    def test_free_ledger_lock_null_allows_the_wake(self):
        posted, _, _, _ = self.run_wake([go_issue(5, "2026-12-21T11:59:00Z")],
                                        ledger={"lock": None, "runs": []})
        self.assertEqual(posted, [("comment", 1, "wake")])

    def test_dot_made_change_posts_nothing(self):
        posted, lines, errors, _ = self.run_wake(
            [go_issue(5, "2026-12-21T11:59:00Z")], last={5: reconcile.DOT_LOGIN})
        self.assertEqual((posted, errors), ([], 0))
        self.assertIn("wake: go issue #5, changes by the dot's account only", lines)
        self.assertIn("wake: every change since the last wake was made by the dot's account, "
                      "no wake", lines)

    def test_dot_account_match_ignores_case(self):
        posted, _, _, _ = self.run_wake([go_issue(5, "2026-12-21T11:59:00Z")],
                                        last={5: "Dot-LOGIN"})
        self.assertEqual(posted, [])

    def test_unknown_actor_posts_nothing(self):
        posted, lines, errors, _ = self.run_wake(
            [go_issue(5, "2026-12-21T11:59:00Z")], last={5: None})
        self.assertEqual((posted, errors), ([], 0))
        self.assertIn("wake: go issue #5, actor of a change unknown, not counted", lines)

    def test_ledger_without_lock_field_is_red_and_posts_nothing(self):
        posted, lines, errors, _ = self.run_wake(
            [go_issue(5, "2026-12-21T11:59:00Z")], ledger={"schema_version": 1})
        self.assertEqual((posted, errors), ([], 1))
        self.assertTrue(any(line == "wake: error: ledger without lock field" for line in lines))

    def test_ledger_read_error_is_red_and_posts_nothing(self):
        posted, _, errors, _ = self.run_wake(
            [go_issue(5, "2026-12-21T11:59:00Z")],
            ledger=reconcile.ApiError("HTTP 404 on GET contents", 404))
        self.assertEqual((posted, errors), ([], 1))
        self.assertNotIn(("last", 5), self.api.calls)

    def test_actor_read_error_is_red_and_posts_nothing(self):
        posted, lines, errors, _ = self.run_wake(
            [go_issue(5, "2026-12-21T11:59:00Z")],
            last={5: reconcile.ApiError("GraphQL read of the last change failed", None)})
        self.assertEqual((posted, errors), ([], 1))
        self.assertTrue(any(line.startswith("wake: error: go issue #5: GraphQL")
                            for line in lines))

    def test_debounced_run_reads_neither_lock_nor_actor(self):
        posted, _, _, _ = self.run_wake(
            [go_issue(5, "2026-12-21T11:59:30Z")], [comment("bot", "2026-12-21T11:58:00Z")])
        self.assertEqual(posted, [])
        self.assertFalse([c for c in self.api.calls if c[0] in ("file", "last")])

    def test_no_change_since_last_wake_posts_nothing(self):
        posted, lines, _, _ = self.run_wake(
            [go_issue(5, "2026-12-21T11:00:00Z")], [comment("bot", "2026-12-21T11:10:00Z")])
        self.assertEqual(posted, [])
        self.assertIn("wake: no go issue changed since the last wake", lines)

    def test_comment_in_last_5_minutes_debounces(self):
        # edit after the last comment, but that comment is only 2 minutes old: next run
        posted, lines, _, _ = self.run_wake(
            [go_issue(5, "2026-12-21T11:59:30Z")], [comment("bot", "2026-12-21T11:58:00Z")])
        self.assertEqual(posted, [])
        self.assertTrue(any("in the last 5 min" in line for line in lines))

    def test_no_reference_at_all_warns_and_posts_nothing(self):
        # no wake file (404), no comment on PR #1, no run in the ledger: never wake every run
        posted, lines, errors, _ = self.run_wake(
            [go_issue(5, "2026-12-20T08:00:00Z")], pr_comments=())
        self.assertEqual((posted, errors), ([], 0))
        self.assertTrue(any(line.startswith("wake: warning: no reference") for line in lines))
        self.assertFalse([c for c in self.api.calls if c[0] == "last"])

    def test_edit_after_last_wake_file_wakes_when_pr_has_no_comment(self):
        # PR #1 comments are gone (A8-1): the wake file is the reference
        posted, _, errors, _ = self.run_wake(
            [go_issue(5, "2026-12-21T11:55:00Z")], pr_comments=(),
            wake_file=json.dumps({"last_wake": "2026-12-21T11:50:00Z", "source": "comment",
                                  "count": 42}))
        self.assertEqual((posted, errors), ([("comment", 1, "wake")], 0))

    def test_edit_before_last_wake_file_posts_nothing(self):
        posted, lines, _, _ = self.run_wake(
            [go_issue(5, "2026-12-21T11:40:00Z")],
            [comment("bot", "2026-12-21T11:00:00Z")],
            wake_file=json.dumps({"last_wake": "2026-12-21T11:50:00Z", "source": "comment",
                                  "count": 42}))
        self.assertEqual(posted, [])
        self.assertIn("wake: no go issue changed since the last wake", lines)

    def test_newest_run_start_in_ledger_is_a_reference(self):
        ledger = {"lock": None, "runs": [{"time": "2026-12-21T11:20:00Z"},
                                         {"time": "2026-12-21T11:50:00Z"}]}
        posted, _, _, _ = self.run_wake([go_issue(5, "2026-12-21T11:40:00Z")],
                                        pr_comments=(), ledger=ledger)
        self.assertEqual(posted, [])
        posted, _, _, _ = self.run_wake([go_issue(5, "2026-12-21T11:55:00Z")],
                                        pr_comments=(), ledger=ledger)
        self.assertEqual(posted, [("comment", 1, "wake")])

    def test_newest_of_the_three_references_counts(self):
        # PR #1 at 11:00, wake file at 11:20, newest run started 11:50: the run is the reference
        ledger = {"lock": None, "runs": [{"time": "2026-12-21T11:50:00Z"}]}
        posted, _, _, _ = self.run_wake(
            [go_issue(5, "2026-12-21T11:30:00Z")], ledger=ledger,
            wake_file=json.dumps({"last_wake": "2026-12-21T11:20:00Z", "source": "comment",
                                  "count": 41}))
        self.assertEqual(posted, [])

    def test_wake_file_read_error_is_red_and_posts_nothing(self):
        posted, lines, errors, _ = self.run_wake(
            [go_issue(5, "2026-12-21T11:59:00Z")],
            wake_file=reconcile.ApiError("HTTP 403 on GET contents", 403))
        self.assertEqual((posted, errors), ([], 1))
        self.assertTrue(any(line.startswith("wake: error: HTTP 403") for line in lines))

    def test_malformed_wake_file_is_red_and_posts_nothing(self):
        posted, lines, errors, _ = self.run_wake(
            [go_issue(5, "2026-12-21T11:59:00Z")], wake_file='{"count": 41}')
        self.assertEqual((posted, errors), ([], 1))
        self.assertIn("wake: error: last-wake file without last_wake", lines)

    def test_comment_or_close_after_the_reference_does_not_wake(self):
        # updated_at moved (a comment), but the newest body edit or label change is older
        # than the reference: no wake (A8-2)
        posted, lines, errors, _ = self.run_wake(
            [go_issue(5, "2026-12-21T11:59:00Z")],
            [comment("bot", "2026-12-21T11:00:00Z")],
            last={5: HUMAN}, last_when={5: "2026-12-21T10:30:00Z"})
        self.assertEqual((posted, errors), ([], 0))
        self.assertIn("wake: no body edit or label change since the last wake, no wake", lines)

    def test_expired_lock_counts_as_free(self):
        # lease 11:50, tolerance 2 min: at 12:00 the lock is stale and a run takes it over (A8-9)
        expired = {"lock": {"holder": "wake-20261221T1100Z-a1", "fence": 3,
                            "lease_until": "2026-12-21T11:50:00Z"}, "runs": []}
        posted, lines, _, _ = self.run_wake([go_issue(5, "2026-12-21T11:59:00Z")],
                                            ledger=expired)
        self.assertEqual(posted, [("comment", 1, "wake")])
        self.assertNotIn("wake: ledger lock held, no wake", lines)

    def test_lock_boundary_matches_acquire(self):
        # ledger.py: expired when now >= lease_until + tolerance (2 min)
        at_1158_01 = {"lock": {"holder": "w", "fence": 1, "lease_until": "2026-12-21T11:58:01Z"},
                      "runs": []}
        at_1158_00 = {"lock": {"holder": "w", "fence": 1, "lease_until": "2026-12-21T11:58:00Z"},
                      "runs": []}
        held, _, _, _ = self.run_wake([go_issue(5, "2026-12-21T11:59:00Z")], ledger=at_1158_01)
        free, _, _, _ = self.run_wake([go_issue(5, "2026-12-21T11:59:00Z")], ledger=at_1158_00)
        self.assertEqual((held, free), ([], [("comment", 1, "wake")]))

    def test_lock_without_lease_is_red_and_posts_nothing(self):
        posted, lines, errors, _ = self.run_wake(
            [go_issue(5, "2026-12-21T11:59:00Z")],
            ledger={"lock": {"holder": "w", "fence": 1}, "runs": []})
        self.assertEqual((posted, errors), ([], 1))
        self.assertIn("wake: error: ledger lock without lease_until", lines)

    def test_ledger_without_runs_list_is_red_and_posts_nothing(self):
        posted, lines, errors, _ = self.run_wake(
            [go_issue(5, "2026-12-21T11:59:00Z")], ledger={"lock": None})
        self.assertEqual((posted, errors), ([], 1))
        self.assertIn("wake: error: ledger without runs list", lines)

    def test_run_without_time_is_red_and_posts_nothing(self):
        posted, _, errors, _ = self.run_wake(
            [go_issue(5, "2026-12-21T11:59:00Z")],
            ledger={"lock": None, "runs": [{"id": "wake-x"}]})
        self.assertEqual((posted, errors), ([], 1))

    def test_go_change_older_than_a_dot_change_is_still_seen(self):
        # PR #1 last woken at 11:00; go issue 5 edited by a human at 11:30, then the dot
        # changed issue 7 at 11:40. The newest change is the dot's, but 5 still needs a wake.
        posted, lines, _, _ = self.run_wake(
            [go_issue(5, "2026-12-21T11:30:00Z"), go_issue(7, "2026-12-21T11:40:00Z")],
            [comment("bot", "2026-12-21T11:00:00Z")], last={7: reconcile.DOT_LOGIN, 5: HUMAN})
        self.assertEqual(posted, [("comment", 1, "wake")])
        self.assertEqual([c for c in self.api.calls if c[0] == "last"],
                         [("last", 7), ("last", 5)])
        self.assertIn("wake: go issue #5 changed by another account since the last wake", lines)

    def test_only_dot_changes_since_the_last_wake_post_nothing(self):
        posted, lines, errors, _ = self.run_wake(
            [go_issue(5, "2026-12-21T11:30:00Z"), go_issue(7, "2026-12-21T11:40:00Z")],
            [comment("bot", "2026-12-21T11:00:00Z")],
            last={7: reconcile.DOT_LOGIN, 5: reconcile.DOT_LOGIN})
        self.assertEqual((posted, errors), ([], 0))
        self.assertIn("wake: every change since the last wake was made by the dot's account, "
                      "no wake", lines)

    def test_unknown_actor_on_an_older_candidate_posts_nothing(self):
        posted, lines, _, _ = self.run_wake(
            [go_issue(5, "2026-12-21T11:30:00Z"), go_issue(7, "2026-12-21T11:40:00Z")],
            [comment("bot", "2026-12-21T11:00:00Z")], last={7: reconcile.DOT_LOGIN, 5: None})
        self.assertEqual(posted, [])
        self.assertIn("wake: go issue #5, actor of a change unknown, not counted", lines)

    def test_only_go_issues_count(self):
        posted, lines, _, wake = self.run_wake(
            [go_issue(5, "2026-12-21T11:59:00Z", labels=("clarify", "feature")),
             go_issue(6, "2026-12-21T11:59:00Z", labels=("blocked", "feature"))])
        self.assertEqual((posted, wake.calls), ([], []))
        self.assertIn("wake: no open go issue", lines)

    def test_pull_requests_and_missing_updated_at_ignored(self):
        pr = go_issue(5, "2026-12-21T11:59:00Z")
        pr["pull_request"] = {}
        posted, _, _, wake = self.run_wake([pr, issue(6, ["go", "feature"])])
        self.assertEqual((posted, wake.calls), ([], []))

    def test_dry_run_posts_nothing(self):
        posted, lines, _, _ = self.run_wake([go_issue(5, "2026-12-21T11:59:00Z")], dry_run=True)
        self.assertEqual(posted, [])
        self.assertIn("wake: plan comment on PR #1 (dry-run)", lines)

    def test_read_error_counts_and_run_turns_red(self):
        posted, lines, errors, _ = self.run_wake([go_issue(5, "2026-12-21T11:59:00Z")],
                                                 fail=True)
        self.assertEqual((posted, errors), ([], 1))
        self.assertTrue(any(line.startswith("wake: error: HTTP 403") for line in lines))

    def test_logs_name_numbers_only(self):
        _, lines, _, _ = self.run_wake([go_issue(5, "2026-12-21T11:59:00Z")])
        log = "\n".join(lines)
        self.assertNotIn("TITLE", log)
        self.assertNotIn("secret", log)

    def test_stop_means_no_wake(self):
        api = FakeApi([go_issue(5, "2026-12-21T11:59:00Z")],
                      roots={LEDGER: ["STOP"]})
        code = reconcile.main([], out=lambda s: None, make_api=one_repo(api))
        self.assertEqual((code, api.calls), (0, []))

    def test_main_posts_wake_through_stop_api(self):
        class Both(FakeApi):
            newest_comment_time = WakeApi.newest_comment_time
            # main() uses the wall clock: a comment long before it keeps the debounce out
            pr, fail = [comment("bot", "2026-12-20T08:00:00Z")], False
        api = Both([go_issue(5, "2026-12-21T11:59:00Z")])
        code = reconcile.main([], out=lambda s: None, make_api=one_repo(api),
                              environ=dict(RUNNER))
        self.assertEqual(code, 0)
        self.assertIn(("comment", 1, "wake"), api.calls)
        # the edit wake file, then the pass record at the end of the pass (item 13 phase 3)
        self.assertEqual([p[:2] for p in api.puts], [
            (reconcile.WAKE_REPO, reconcile.EDIT_WAKE_PATH),
            (reconcile.WAKE_REPO, reconcile.PASS_PATH)])
        # the edit wake file stays on main, the pass record goes to its own branch
        self.assertEqual(api.put_branches, ["main", reconcile.PASS_BRANCH])

    # 13-audit-9 N1: the reconciler records its own edit wake as a fourth reference mark

    def test_posted_wake_is_recorded_in_the_edit_wake_file(self):
        posted, lines, errors, wake = self.run_wake([go_issue(5, "2026-12-21T11:59:00Z")])
        self.assertEqual((posted, errors), ([("comment", 1, "wake")], 0))
        self.assertEqual(wake.puts, [(reconcile.WAKE_REPO, "state/edit-wake.json",
                                      {"edit_wake": NOW, "count": 1}, "edit wake #1", None)])
        self.assertIn("wake: edit wake recorded in state/edit-wake.json", lines)
        # written after the comment; wake.yml's last-wake.json is never written
        kinds = [c[0] for c in wake.calls]
        self.assertLess(kinds.index("comment"), kinds.index("put"))
        self.assertFalse([c for c in wake.calls if c[0] == "put"
                          and c[2] == reconcile.WAKE_STATE_PATH])

    def test_existing_edit_wake_file_is_replaced_with_its_sha_and_next_count(self):
        posted, _, _, wake = self.run_wake(
            [go_issue(5, "2026-12-21T11:59:00Z")],
            edit_file=json.dumps({"edit_wake": "2026-12-21T10:00:00Z", "count": 4}))
        self.assertEqual(posted, [("comment", 1, "wake")])
        self.assertEqual(wake.puts, [(reconcile.WAKE_REPO, reconcile.EDIT_WAKE_PATH,
                                      {"edit_wake": NOW, "count": 5}, "edit wake #5", "sha-1")])

    def test_pr_empty_and_recorded_edit_wake_after_the_edit_posts_no_second_wake(self):
        # the audit 9 case: PR #1 comment gone, last-wake.json older than the edit, but the
        # reconciler's own edit wake (11:40) is newer than the edit (11:30)
        posted, lines, errors, wake = self.run_wake(
            [go_issue(5, "2026-12-21T11:30:00Z")], pr_comments=(),
            wake_file=json.dumps({"last_wake": "2026-12-21T10:00:00Z", "source": "comment",
                                  "count": 40}),
            edit_file=json.dumps({"edit_wake": "2026-12-21T11:40:00Z", "count": 1}))
        self.assertEqual((posted, errors, wake.puts), ([], 0, []))
        self.assertIn("wake: no go issue changed since the last wake", lines)

    def test_edit_wake_mark_alone_is_a_reference(self):
        edit_file = json.dumps({"edit_wake": "2026-12-21T11:40:00Z", "count": 1})
        before, _, _, _ = self.run_wake([go_issue(5, "2026-12-21T11:30:00Z")], pr_comments=(),
                                        edit_file=edit_file)
        after, _, _, _ = self.run_wake([go_issue(5, "2026-12-21T11:50:00Z")], pr_comments=(),
                                       edit_file=edit_file)
        self.assertEqual((before, after), ([], [("comment", 1, "wake")]))

    def test_vanishing_comment_without_dot_run_wakes_once_only(self):
        # audit 9 simulation: last wake 10:00, human edit 11:30, a reconciler run every
        # 10 minutes, the wake comment vanishes each time and no dot run follows
        issues = [go_issue(42, "2026-12-21T11:30:00Z")]
        wake_file = json.dumps({"last_wake": "2026-12-21T10:00:00Z", "source": "comment",
                                "count": 40})
        api = FakeApi(issues, ledger={"lock": None, "runs": [{"time": "2026-12-21T09:00:00Z"}]},
                      last={42: HUMAN}, wake_file=wake_file)
        edit_file, posted = None, []
        for k in range(4):
            wake = WakeApi((), wake_file=wake_file, edit_file=edit_file)  # PR #1 stays empty
            now = "2026-12-21T12:%02d:00Z" % (k * 10)
            if reconcile.wake_step(api, wake, issues, False, lambda s: None, now):
                posted.append(now)
            edit_file = wake.edit_file  # the recorded file survives between runs
        self.assertEqual(posted, ["2026-12-21T12:00:00Z"])

    def test_dry_run_writes_no_edit_wake(self):
        posted, _, _, wake = self.run_wake([go_issue(5, "2026-12-21T11:59:00Z")], dry_run=True)
        self.assertEqual((posted, wake.puts), ([], []))
        self.assertFalse([c for c in wake.calls if c[0] == "put"])

    def test_no_wake_writes_no_edit_wake(self):
        posted, _, _, wake = self.run_wake([go_issue(5, "2026-12-21T11:59:00Z")],
                                           last={5: reconcile.DOT_LOGIN})
        self.assertEqual((posted, wake.puts), ([], []))

    def test_edit_wake_write_failure_warns_and_posts_no_second_wake(self):
        posted, lines, errors, wake = self.run_wake(
            [go_issue(5, "2026-12-21T11:58:00Z"), go_issue(7, "2026-12-21T11:59:00Z")],
            fail_put=reconcile.ApiError("HTTP 409 on PUT x", 409))
        self.assertEqual((posted, errors), ([("comment", 1, "wake")], 0))
        self.assertEqual(len([c for c in wake.calls if c[0] == "put"]), 1)
        self.assertIn("wake: warning: edit wake not recorded (HTTP 409 on PUT x), the next run "
                      "may wake again", lines)
        self.assertTrue(lines[-1].startswith("summary: "))

    def test_edit_wake_file_read_error_is_red_and_posts_nothing(self):
        posted, lines, errors, _ = self.run_wake(
            [go_issue(5, "2026-12-21T11:59:00Z")],
            edit_file=reconcile.ApiError("HTTP 403 on GET contents", 403))
        self.assertEqual((posted, errors), ([], 1))
        self.assertTrue(any(line.startswith("wake: error: HTTP 403") for line in lines))

    def test_malformed_edit_wake_file_is_red_and_posts_nothing(self):
        for text in ('{"count": 1}', '{"edit_wake": "2026-12-21T11:00:00Z"}',
                     '{"edit_wake": "soon", "count": 1}', '[]'):
            posted, _, errors, _ = self.run_wake([go_issue(5, "2026-12-21T11:59:00Z")],
                                                 edit_file=text)
            self.assertEqual((posted, errors), ([], 1), text)

    # 13-audit-9 N2: any change after the reference by a known other account wakes

    def test_human_change_followed_by_a_dot_change_on_the_same_issue_wakes(self):
        posted, lines, _, _ = self.run_wake(
            [go_issue(5, "2026-12-21T11:40:00Z")], [comment("bot", "2026-12-21T11:00:00Z")],
            last={5: [("2026-12-21T11:30:00Z", HUMAN),
                      ("2026-12-21T11:40:00Z", reconcile.DOT_LOGIN)]})
        self.assertEqual(posted, [("comment", 1, "wake")])
        self.assertIn("wake: go issue #5 changed by another account since the last wake", lines)

    # 13-audit-10 R1: a full window of one kind after the reference may hide an older owner
    # change, so it wakes fail-safe; a full window that reaches back past the reference does not

    def dot_window(self, edge):
        return [(edge, reconcile.WINDOW_FULL), ("2026-12-21T11:40:00Z", reconcile.DOT_LOGIN)]

    def test_full_window_after_the_reference_wakes_fail_safe(self):
        posted, lines, errors, wake = self.run_wake(
            [go_issue(5, "2026-12-21T11:40:00Z")], [comment("bot", "2026-12-21T11:00:00Z")],
            last={5: self.dot_window("2026-12-21T11:10:00Z")})
        self.assertEqual((posted, errors), ([("comment", 1, "wake")], 0))
        self.assertIn("wake: go issue #5, 50 or more changes of one kind since the last wake, "
                      "older ones unread, wake (fail-safe)", lines)
        self.assertEqual(len(wake.puts), 1)  # recorded like any edit wake

    def test_full_window_reaching_past_the_reference_does_not_wake(self):
        posted, lines, _, _ = self.run_wake(
            [go_issue(5, "2026-12-21T11:40:00Z")], [comment("bot", "2026-12-21T11:00:00Z")],
            last={5: self.dot_window("2026-12-21T10:50:00Z")})
        self.assertEqual(posted, [])
        self.assertIn("wake: every change since the last wake was made by the dot's account, "
                      "no wake", lines)

    def run_graphql_window(self, edits):
        """wake_step with the candidate's changes read through _recent_changes from a GraphQL
        answer (reference: the PR #1 comment at 11:00)."""
        answer = last_change_answer(edits=edits)

        class Graphql(FakeApi):
            def recent_changes(self, number):
                return reconcile._recent_changes(lambda payload: answer, "perpetua-labs/repo-a",
                                                 number)

        issues = [go_issue(5, "2026-12-21T11:50:00Z")]
        wake = WakeApi([comment("bot", "2026-12-21T11:00:00Z")])
        lines = []
        woke = reconcile.wake_step(Graphql(issues), wake, issues, False, lines.append, NOW)
        return woke, lines, [c for c in wake.calls if c[0] == "comment"]

    def test_full_graphql_window_of_dot_edits_after_the_reference_wakes(self):
        edits = [{"editedAt": "2026-12-21T11:%02d:00Z" % (10 + k % 40),
                  "editor": {"login": reconcile.DOT_LOGIN}}
                 for k in range(reconcile.RECENT_CHANGES)]
        woke, lines, posted = self.run_graphql_window(edits)
        self.assertEqual((woke, posted), (True, [("comment", 1, "wake")]))
        self.assertIn("wake: go issue #5, 50 or more changes of one kind since the last wake, "
                      "older ones unread, wake (fail-safe)", lines)

    def test_full_graphql_window_reaching_past_the_reference_does_not_wake(self):
        edits = [{"editedAt": "2026-12-21T10:%02d:00Z" % (10 + k), "editor":
                  {"login": reconcile.DOT_LOGIN}} for k in range(reconcile.RECENT_CHANGES - 1)]
        edits.append({"editedAt": "2026-12-21T11:40:00Z", "editor": {"login": reconcile.DOT_LOGIN}})
        woke, _, posted = self.run_graphql_window(edits)
        self.assertEqual((woke, posted), (False, []))

    def test_full_graphql_window_without_times_wakes(self):
        # WINDOW_EDGE_UNKNOWN lies after any reference, so the full window wakes fail-safe
        edits = [{"editedAt": None, "editor": {"login": reconcile.DOT_LOGIN}}] * \
            reconcile.RECENT_CHANGES
        woke, _, posted = self.run_graphql_window(edits)
        self.assertEqual((woke, posted), (True, [("comment", 1, "wake")]))

    def test_full_window_in_a_dry_run_only_plans(self):
        posted, lines, _, wake = self.run_wake(
            [go_issue(5, "2026-12-21T11:40:00Z")], [comment("bot", "2026-12-21T11:00:00Z")],
            last={5: self.dot_window("2026-12-21T11:10:00Z")}, dry_run=True)
        self.assertEqual((posted, wake.puts), ([], []))
        self.assertIn("wake: plan comment on PR #1 (dry-run)", lines)

    # 13-audit-10 R2: a failed edit-wake write alone wakes no second time, because the posted
    # wake comment on PR #1 is itself a mark; only when that comment is gone too does a run
    # wake again (covered by the vanishing-comment test above)

    def test_failed_edit_wake_write_with_comment_kept_wakes_once(self):
        issues = [go_issue(42, "2026-12-21T11:30:00Z")]
        api = FakeApi(issues, ledger={"lock": None, "runs": []}, last={42: HUMAN})
        pr, posted, put_tries = [comment("bot", "2026-12-21T10:00:00Z")], [], []
        for k in range(3):
            wake = WakeApi(pr, fail_put=reconcile.ApiError("HTTP 409 on PUT x", 409))
            now = "2026-12-21T12:%02d:00Z" % (k * 10)
            woke = reconcile.wake_step(api, wake, issues, False, lambda s: None, now)
            put_tries.append(len([c for c in wake.calls if c[0] == "put"]))
            if woke:
                posted.append(now)
                pr = pr + [comment("bot", now, cid=k + 2)]  # the wake comment stays
        self.assertEqual(posted, ["2026-12-21T12:00:00Z"])
        self.assertEqual(put_tries, [1, 0, 0])  # the wake tried its write; no run tried again

    def test_human_change_before_the_reference_does_not_count(self):
        posted, lines, _, _ = self.run_wake(
            [go_issue(5, "2026-12-21T11:40:00Z")], [comment("bot", "2026-12-21T11:00:00Z")],
            last={5: [("2026-12-21T10:30:00Z", HUMAN),
                      ("2026-12-21T11:40:00Z", reconcile.DOT_LOGIN)]})
        self.assertEqual(posted, [])
        self.assertIn("wake: every change since the last wake was made by the dot's account, "
                      "no wake", lines)

    def test_unknown_actor_next_to_a_known_human_change_still_wakes(self):
        posted, _, _, _ = self.run_wake(
            [go_issue(5, "2026-12-21T11:40:00Z")], [comment("bot", "2026-12-21T11:00:00Z")],
            last={5: [("2026-12-21T11:40:00Z", None), ("2026-12-21T11:30:00Z", HUMAN)]})
        self.assertEqual(posted, [("comment", 1, "wake")])

    def test_unknown_actor_with_dot_changes_only_posts_nothing(self):
        posted, lines, errors, _ = self.run_wake(
            [go_issue(5, "2026-12-21T11:40:00Z")], [comment("bot", "2026-12-21T11:00:00Z")],
            last={5: [("2026-12-21T11:40:00Z", None),
                      ("2026-12-21T11:30:00Z", reconcile.DOT_LOGIN)]})
        self.assertEqual((posted, errors), ([], 0))
        self.assertIn("wake: go issue #5, actor of a change unknown, not counted", lines)
        self.assertIn("wake: no change by another known account since the last wake, no wake",
                      lines)

    def test_http_put_file_sends_base64_content_on_main_with_sha(self):
        api = reconcile.HttpApi("perpetua-labs/dot-wake", "t")
        seen = []
        api._call = lambda method, path, payload=None: seen.append((method, path, payload)) or (
            None, "")
        api.put_file(reconcile.WAKE_REPO, reconcile.EDIT_WAKE_PATH, '{"a": 1}\n', "edit wake #2",
                     "abc")
        method, path, payload = seen[0]
        self.assertEqual((method, path), ("PUT", "repos/perpetua-labs/dot-wake/contents/"
                                                 "state/edit-wake.json"))
        self.assertEqual(payload["sha"], "abc")
        self.assertEqual(payload["branch"], "main")
        self.assertEqual(base64.b64decode(payload["content"]).decode(), '{"a": 1}\n')
        seen.clear()
        api.put_file(reconcile.WAKE_REPO, reconcile.EDIT_WAKE_PATH, "x", "m")
        self.assertNotIn("sha", seen[0][2])

    def test_http_file_entry_returns_text_and_sha(self):
        api = reconcile.HttpApi("perpetua-labs/dot-wake", "t")
        api._call = lambda method, path, payload=None: (
            {"encoding": "base64", "content": base64.b64encode(b"{}").decode(), "sha": "s1"}, "")
        self.assertEqual(api.file_entry(reconcile.WAKE_REPO, reconcile.EDIT_WAKE_PATH),
                         ("{}", "s1"))

    def test_gh_put_file_uses_put_with_input(self):
        gh = reconcile.GhApi("perpetua-labs/dot-wake")
        seen = []
        gh._gh = lambda args, payload=None, lines=False: seen.append((args, payload))
        gh.put_file(reconcile.WAKE_REPO, reconcile.EDIT_WAKE_PATH, "x", "m", "abc")
        self.assertEqual(seen[0][0], ["-X", "PUT", "--input", "-",
                                      "repos/perpetua-labs/dot-wake/contents/state/edit-wake.json"])
        self.assertEqual(seen[0][1]["sha"], "abc")

    def test_http_newest_comment_time_without_comments(self):
        api = reconcile.HttpApi("perpetua-labs/dot-wake", "t")
        seen = []

        def fake_call(method, path, payload=None):
            seen.append(path)
            return [], ""
        api._call = fake_call
        self.assertIsNone(api.newest_comment_time(1))
        self.assertEqual(seen, ["repos/perpetua-labs/dot-wake/issues/1/comments?per_page=1"])

    def test_http_newest_comment_time_reads_the_last_page_only(self):
        api = reconcile.HttpApi("perpetua-labs/dot-wake", "t")
        last_url = ("https://api.github.com/repositories/1/issues/1/comments"
                    "?per_page=1&page=3")
        link = ('<https://api.github.com/repositories/1/issues/1/comments?per_page=1&page=2>;'
                ' rel="next", <%s>; rel="last"' % last_url)
        seen = []

        def fake_call(method, path, payload=None):
            seen.append(path)
            if path == last_url:
                return [{"created_at": "2026-12-21T11:40:00Z"}], ""
            return [{"created_at": "2026-12-20T08:00:00Z"}], link
        api._call = fake_call
        self.assertEqual(api.newest_comment_time(1), "2026-12-21T11:40:00Z")
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[1], last_url)

    def test_http_newest_comment_time_single_comment_needs_no_second_read(self):
        api = reconcile.HttpApi("perpetua-labs/dot-wake", "t")
        seen = []

        def fake_call(method, path, payload=None):
            seen.append(path)
            return [{"created_at": "2026-12-21T11:40:00Z"}], ""
        api._call = fake_call
        self.assertEqual(api.newest_comment_time(1), "2026-12-21T11:40:00Z")
        self.assertEqual(len(seen), 1)

    def test_http_newest_comment_time_rejects_non_list_answer(self):
        api = reconcile.HttpApi("perpetua-labs/dot-wake", "t")
        api._call = lambda method, path, payload=None: (None, "")
        with self.assertRaises(reconcile.ApiError):
            api.newest_comment_time(1)

    def test_gh_newest_comment_time_takes_the_last_comment(self):
        gh = reconcile.GhApi("perpetua-labs/dot-wake")
        gh._paged = lambda path: [{"created_at": "2026-12-20T08:00:00Z"},
                                  {"created_at": "2026-12-21T11:40:00Z"}]
        self.assertEqual(gh.newest_comment_time(1), "2026-12-21T11:40:00Z")
        gh._paged = lambda path: []
        self.assertIsNone(gh.newest_comment_time(1))


def last_change_answer(edits=(), timeline=(), issue_value=True):
    """GraphQL answer shaped like RECENT_CHANGES_QUERY; edits and timeline are nodes."""
    if not issue_value:
        return {"data": {"repository": {"issue": None}}}
    return {"data": {"repository": {"issue": {
        "userContentEdits": {"nodes": list(edits)},
        "timelineItems": {"nodes": list(timeline)}}}}}


def label_event(at, login):
    return {"__typename": "LabeledEvent", "createdAt": at, "actor": {"login": login}}


class LastChangeAndLedgerTests(unittest.TestCase):
    def api_with(self, answer):
        api = reconcile.HttpApi("perpetua-labs/repo-a", "t")
        self.payloads = []

        def graphql(payload):
            self.payloads.append(payload)
            return answer
        api.graphql = graphql
        return api

    def test_timeline_event_names_the_actor(self):
        api = self.api_with(last_change_answer(timeline=[label_event("2026-12-21T11:00:00Z",
                                                                    reconcile.DOT_LOGIN)]))
        self.assertEqual(api.recent_changes(5), [("2026-12-21T11:00:00Z", reconcile.DOT_LOGIN)])

    def test_all_edits_and_label_changes_are_returned(self):
        # N2: every recent change counts, not only the newest
        api = self.api_with(last_change_answer(
            edits=[{"editedAt": "2026-12-21T11:30:00Z", "editor": {"login": HUMAN}},
                   {"editedAt": "2026-12-21T11:40:00Z", "editor": {"login": reconcile.DOT_LOGIN}}],
            timeline=[label_event("2026-12-21T11:00:00Z", reconcile.DOT_LOGIN),
                      {"__typename": "UnlabeledEvent", "createdAt": "2026-12-21T11:10:00Z",
                       "actor": {"login": HUMAN}}]))
        self.assertEqual(sorted(api.recent_changes(5)), [
            ("2026-12-21T11:00:00Z", reconcile.DOT_LOGIN), ("2026-12-21T11:10:00Z", HUMAN),
            ("2026-12-21T11:30:00Z", HUMAN), ("2026-12-21T11:40:00Z", reconcile.DOT_LOGIN)])

    def test_only_body_edits_and_label_changes_are_asked_for(self):
        # A8-2: comments, close, reopen and title changes do not count as a change
        api = self.api_with(last_change_answer())
        api.recent_changes(5)
        query = self.payloads[0]["query"]
        self.assertIn("LABELED_EVENT", query)
        self.assertIn("UNLABELED_EVENT", query)
        for excluded in ("ISSUE_COMMENT", "CLOSED_EVENT", "REOPENED_EVENT",
                         "RENAMED_TITLE_EVENT", "IssueComment", "ClosedEvent",
                         "ReopenedEvent", "RenamedTitleEvent"):
            self.assertNotIn(excluded, query)
        self.assertEqual(query.count("{"), query.count("}"))

    def test_query_reads_a_bounded_number_of_recent_items_in_one_call(self):
        # N2: bounded cost, one GraphQL read per issue, the newest RECENT_CHANGES of each kind
        api = self.api_with(last_change_answer())
        api.recent_changes(5)
        query = self.payloads[0]["query"]
        self.assertEqual(len(self.payloads), 1)
        self.assertEqual(reconcile.RECENT_CHANGES, 50)
        self.assertIn("userContentEdits(last: 50)", query)
        self.assertIn("timelineItems(last: 50,", query)
        self.assertNotIn("after:", query)

    def test_query_sends_owner_name_and_number(self):
        api = self.api_with(last_change_answer(timeline=[label_event("2026-12-21T11:00:00Z",
                                                                    HUMAN)]))
        api.recent_changes(5)
        self.assertEqual(self.payloads[0]["variables"],
                         {"owner": "perpetua-labs", "name": "repo-a", "number": 5})

    def test_full_window_adds_its_oldest_time_as_edge(self):
        n = reconcile.RECENT_CHANGES
        edits = [{"editedAt": "2026-12-21T11:%02d:00Z" % (k % 60), "editor": {"login": "x"}}
                 for k in range(n)]
        changes = self.api_with(last_change_answer(edits=edits)).recent_changes(5)
        self.assertEqual(len(changes), n + 1)
        self.assertIn(("2026-12-21T11:00:00Z", reconcile.WINDOW_FULL), changes)

    def test_full_label_window_adds_an_edge_too(self):
        n = reconcile.RECENT_CHANGES
        timeline = [label_event("2026-12-21T10:%02d:00Z" % (k + 5), HUMAN) for k in range(n)]
        changes = self.api_with(last_change_answer(timeline=timeline)).recent_changes(5)
        self.assertEqual([c for c in changes if c[1] == reconcile.WINDOW_FULL],
                         [("2026-12-21T10:05:00Z", reconcile.WINDOW_FULL)])

    def test_window_below_the_bound_adds_no_edge(self):
        n = reconcile.RECENT_CHANGES - 1
        timeline = [label_event("2026-12-21T10:%02d:00Z" % k, HUMAN) for k in range(n)]
        changes = self.api_with(last_change_answer(timeline=timeline)).recent_changes(5)
        self.assertEqual(len(changes), n)
        self.assertNotIn(reconcile.WINDOW_FULL, [login for _, login in changes])

    def test_full_window_without_times_gets_an_edge_after_any_reference(self):
        edits = [{"editedAt": None, "editor": {"login": HUMAN}}] * reconcile.RECENT_CHANGES
        changes = self.api_with(last_change_answer(edits=edits)).recent_changes(5)
        self.assertEqual(changes, [(reconcile.WINDOW_EDGE_UNKNOWN, reconcile.WINDOW_FULL)])

    def test_window_full_is_no_github_login(self):
        self.assertIn("<", reconcile.WINDOW_FULL)  # GitHub logins hold only [A-Za-z0-9-]

    def test_no_change_gives_an_empty_list(self):
        self.assertEqual(self.api_with(last_change_answer()).recent_changes(5), [])

    def test_actorless_label_is_unknown(self):
        api = self.api_with(last_change_answer(timeline=[
            {"__typename": "LabeledEvent", "createdAt": "2026-12-21T11:00:00Z",
             "actor": None}]))
        self.assertEqual(api.recent_changes(5), [("2026-12-21T11:00:00Z", None)])

    def test_ghost_editor_is_unknown(self):
        api = self.api_with(last_change_answer(
            edits=[{"editedAt": "2026-12-21T11:00:00Z", "editor": None}]))
        self.assertEqual(api.recent_changes(5), [("2026-12-21T11:00:00Z", None)])

    def test_nodes_without_time_are_dropped(self):
        api = self.api_with(last_change_answer(
            edits=[{"editedAt": None, "editor": {"login": HUMAN}}]))
        self.assertEqual(api.recent_changes(5), [])

    def test_graphql_error_raises_without_content(self):
        api = self.api_with({"errors": [{"message": "secret detail"}]})
        with self.assertRaises(reconcile.ApiError) as ctx:
            api.recent_changes(5)
        self.assertNotIn("secret", str(ctx.exception))

    def test_missing_issue_raises(self):
        with self.assertRaises(reconcile.ApiError):
            self.api_with(last_change_answer(issue_value=False)).recent_changes(5)

    def test_file_text_decodes_base64_and_names_the_path(self):
        api = reconcile.HttpApi(LEDGER, "t")
        seen = []

        def fake_call(method, path, payload=None):
            seen.append((method, path))
            return {"encoding": "base64",
                    "content": base64.b64encode(b'{"lock": null}\n').decode()}, ""
        api._call = fake_call
        self.assertEqual(api.file_text(LEDGER, reconcile.LEDGER_PATH),
                         '{"lock": null}\n')
        self.assertEqual(seen, [("GET", "repos/" + LEDGER + "/contents/"
                                 ".credo/process/state.json?ref=main")])

    def test_file_text_rejects_non_file_and_non_utf8_answers(self):
        bad_answers = [{"encoding": "none", "content": ""}, ["list"],
                       {"encoding": "base64", "content": base64.b64encode(b"\xff\xfe").decode()}]
        for answer in bad_answers:
            with self.assertRaises(reconcile.ApiError):
                reconcile._file_text(answer)

    def test_gh_file_text_uses_the_contents_path(self):
        gh = reconcile.GhApi(LEDGER)
        seen = []

        def fake_gh(args, payload=None, lines=False):
            seen.append(args)
            return {"encoding": "base64", "content": base64.b64encode(b"{}").decode()}
        gh._gh = fake_gh
        self.assertEqual(gh.file_text(LEDGER, reconcile.LEDGER_PATH), "{}")
        self.assertEqual(seen, [["repos/" + LEDGER + "/contents/"
                                 ".credo/process/state.json?ref=main"]])

    def test_lock_is_held_until_lease_plus_tolerance_like_acquire(self):
        now = reconcile._utc("2026-12-21T12:00:00Z")
        self.assertFalse(reconcile.lock_held(None, now))
        held = {"holder": "wake-x", "fence": 1, "lease_until": "2026-12-21T11:58:01Z"}
        self.assertTrue(reconcile.lock_held(held, now))
        stale = dict(held, lease_until="2026-12-21T11:58:00Z")
        self.assertFalse(reconcile.lock_held(stale, now))

    def test_lock_without_usable_lease_is_malformed(self):
        now = reconcile._utc("2026-12-21T12:00:00Z")
        with self.assertRaises(ValueError):
            reconcile.lock_held({"holder": "w", "fence": 1}, now)
        with self.assertRaises(ValueError):
            reconcile.lock_held("wake-x", now)
        with self.assertRaises(ValueError):
            reconcile.lock_held({"lease_until": "yesterday"}, now)

    def test_read_ledger_returns_the_state_file(self):
        ledger = {"lock": None, "runs": []}
        self.assertEqual(reconcile.read_ledger(FakeApi(ledger=ledger)), ledger)

    def test_ledger_without_lock_field_raises(self):
        with self.assertRaises(ValueError):
            reconcile.read_ledger(FakeApi(ledger={"fence": 1}))

    def test_newest_run_start_is_the_newest_run_time(self):
        ledger = {"lock": None, "runs": [{"time": "2026-12-21T11:20:00Z"},
                                         {"time": "2026-12-21T11:50:00Z"},
                                         {"time": "2026-12-21T09:00:00Z"}]}
        self.assertEqual(reconcile.newest_run_time(ledger), "2026-12-21T11:50:00Z")
        self.assertIsNone(reconcile.newest_run_time({"lock": None, "runs": []}))

    def test_runs_without_a_valid_time_or_list_are_malformed(self):
        with self.assertRaises(ValueError):
            reconcile.newest_run_time({"lock": None, "runs": [{"id": "wake-x"}]})
        with self.assertRaises(ValueError):
            reconcile.newest_run_time({"lock": None, "runs": [{"time": "soon"}]})
        with self.assertRaises(ValueError):
            reconcile.newest_run_time({"lock": None})

    def test_last_wake_time_reads_the_wake_file_on_main(self):
        api = reconcile.HttpApi("perpetua-labs/dot-wake", "t")
        seen = []
        text = json.dumps({"last_wake": "2026-12-21T00:44:56Z", "source": "comment", "count": 41})

        def fake_call(method, path, payload=None):
            seen.append(path)
            return {"encoding": "base64", "content": base64.b64encode(text.encode()).decode()}, ""
        api._call = fake_call
        self.assertEqual(reconcile.last_wake_time(api), "2026-12-21T00:44:56Z")
        self.assertEqual(seen, ["repos/perpetua-labs/dot-wake/contents/state/last-wake.json"
                                "?ref=main"])

    def test_last_wake_time_is_none_for_404_and_raises_other_errors(self):
        self.assertIsNone(reconcile.last_wake_time(FakeApi(wake_file=None)))
        with self.assertRaises(reconcile.ApiError):
            reconcile.last_wake_time(FakeApi(wake_file=reconcile.ApiError("HTTP 500", 500)))

    def test_last_wake_path_is_the_file_wake_yml_writes(self):
        self.assertEqual(reconcile.WAKE_STATE_PATH, "state/last-wake.json")
        self.assertEqual(reconcile.WAKE_REPO, "perpetua-labs/dot-wake")

    def test_dot_login_is_the_dot_account(self):
        self.assertEqual(reconcile.DOT_LOGIN, DOT)
        self.assertEqual(reconcile.LEDGER_REPO, LEDGER)


HIDDEN = "hidden-zeta"  # invented name of a private repository; must never reach the log


class OrgReader(FakeApi):
    """Reader of the org listing and the ledger; the org list is set per test."""

    def __init__(self, entries, **kw):
        super().__init__(**kw)
        self.entries = entries

    def org_repos(self, org):
        self.calls.append(("org", org))
        if isinstance(self.entries, Exception):
            raise self.entries
        return self.entries


class UnreadableRepo(FakeApi):
    def __init__(self, exc):
        super().__init__()
        self.exc = exc

    def open_issues(self):
        self.calls.append(("list",))
        raise self.exc


class CountingApi(FakeApi):
    def open_issues(self):
        self.calls.append(("list",))
        return self.issues


RUNNER = {"GITHUB_ACTIONS": "true"}  # a GitHub Actions runner (pass record allowed)
WAKE_WRITES = object()  # org_main: the dot-wake api writes the pass record (workflow token)


def org_main(entries, apis, argv=(), reader=None, wake=None, clock=None, environ=RUNNER,
             pass_api=WAKE_WRITES):
    """Run main() over an org listing; apis: repo name -> api. Returns (code, lines, made).
    environ: the environment main() sees (default a runner); pass_api: the api of the pass
    record write (None: no workflow token)."""
    reader = reader or OrgReader(entries)
    wake = wake or WakeApi((comment("bot", "2026-12-20T08:00:00Z"),))
    made = []

    def repo_api(full, log_name):
        made.append((full, log_name))
        return apis[full.split("/", 1)[1]]
    lines = []
    writer = wake if pass_api is WAKE_WRITES else pass_api
    code = reconcile.main(list(argv), out=lines.append,
                          make_api=lambda: (reader, wake, repo_api, writer), clock=clock,
                          environ=dict(environ))
    return code, lines, made


def AGENT_CLARIFY(n):  # noqa: N802 - reads like a constant in the tests
    return issue(n, ["clarify", "bug"], text=body(created_by="agent", type_="bug"))


class IssueRepositoryTests(unittest.TestCase):
    """Item 21 stage 2: every issue repository of the org (ledger README, Terms, repo-list)."""

    def test_discover_follows_repo_list(self):
        entries = [repo_entry("Repo-A", 11), repo_entry("noissues", 12, has_issues=False),
                   repo_entry("old", 13, archived=True),
                   repo_entry(HIDDEN, 14, private=True)]
        made = []
        targets, errors = reconcile.discover(
            OrgReader(entries), "perpetua-labs", [],
            lambda full, name: made.append((full, name)) or full, lambda s: None)
        self.assertEqual(errors, 0)
        self.assertEqual(made, [("perpetua-labs/Repo-A", "repo-a"),
                                ("perpetua-labs/%s" % HIDDEN, "repo-14")])
        self.assertEqual([t.log_name for t in targets], ["repo-a", "repo-14"])

    def test_log_name_public_only_when_the_api_says_public(self):
        name = reconcile.log_name
        self.assertEqual(name(repo_entry("Repo-B", 5)), "repo-b")
        self.assertEqual(name(repo_entry(HIDDEN, 6, private=True)), "repo-6")
        # internal, missing or contradicting visibility: hidden (fail closed)
        self.assertEqual(name(repo_entry(HIDDEN, 7, visibility="internal")), "repo-7")
        entry = repo_entry(HIDDEN, 8)
        del entry["private"]
        self.assertEqual(name(entry), "repo-8")
        entry = repo_entry(HIDDEN, 9)
        del entry["visibility"]
        self.assertEqual(name(entry), "repo-9")
        self.assertEqual(name(repo_entry(HIDDEN, "x", private=True)), "repo-private")
        self.assertEqual(name(repo_entry(HIDDEN, True, private=True)), "repo-private")

    def test_every_repo_is_reconciled_and_the_private_name_never_logged(self):
        pub, hid = FakeApi([AGENT_CLARIFY(3)]), FakeApi([AGENT_CLARIFY(3), issue(4, ["go"],
                                                                                text="x")])
        code, lines, _ = org_main([repo_entry("repo-a", 1), repo_entry(HIDDEN, 77, private=True)],
                                  {"repo-a": pub, HIDDEN: hid})
        self.assertEqual(code, 0)
        for api in (pub, hid):
            self.assertIn(("add", 3, ("go",)), api.calls)
        self.assertIn(("remove", 4, "go"), hid.calls)
        log = "\n".join(lines)
        self.assertNotIn(HIDDEN, log)
        self.assertIn("repo-a#3 fix add=[go] remove=[clarify]", lines)
        self.assertIn("repo-77#3 fix add=[go] remove=[clarify]", lines)
        self.assertIn("repo-77#4 raw", lines)
        self.assertIn("repos=2 unreadable=0", lines[-1])

    def test_unreadable_repo_is_skipped_red_and_unnamed(self):
        err = reconcile.ApiError("HTTP 403 on GET repos/perpetua-labs/%s/issues" % HIDDEN, 403)
        bad, good = UnreadableRepo(err), FakeApi([AGENT_CLARIFY(3)])
        code, lines, _ = org_main([repo_entry(HIDDEN, 77, private=True), repo_entry("repo-a", 1)],
                                  {HIDDEN: bad, "repo-a": good})
        self.assertEqual(code, 1)
        self.assertEqual(bad.calls, [("list",)])  # no write in the unreadable repo
        self.assertIn(("add", 3, ("go",)), good.calls)
        self.assertNotIn(HIDDEN, "\n".join(lines))
        # a hidden repository's error shows type and status only, never the message
        self.assertIn("repo-77 error: issue list unreadable, repository skipped "
                      "(ApiError HTTP 403)", lines)
        self.assertIn("unreadable=1", lines[-1])
        self.assertIn("errors=1", lines[-1])

    def test_org_list_error_does_nothing_and_ends_red(self):
        api = FakeApi([AGENT_CLARIFY(3)])
        reader = OrgReader(reconcile.ApiError("HTTP 502 on GET orgs/perpetua-labs/repos", 502))
        code, lines, made = org_main(None, {"repo-a": api}, reader=reader)
        self.assertEqual((code, made, api.calls), (1, [], []))
        self.assertTrue(any(line.startswith("error: ") for line in lines))

    def test_org_list_without_issue_repository_ends_red(self):
        code, lines, made = org_main([repo_entry("repo-a", 1, archived=True)], {})
        self.assertEqual((code, made), (1, []))
        self.assertIn("error: no issue repository found in the org, nothing reconciled", lines)

    def test_malformed_org_entry_is_an_error_not_a_guess(self):
        api = FakeApi([AGENT_CLARIFY(3)])
        code, lines, made = org_main([{"id": 3, "private": True}, repo_entry("repo-a", 1)],
                                     {"repo-a": api})
        self.assertEqual(code, 1)
        self.assertEqual(made, [("perpetua-labs/repo-a", "repo-a")])
        self.assertIn("error: 1 org list entry without a usable name, skipped", lines)

    def test_one_list_read_per_repository(self):
        apis = {"repo-a": CountingApi([AGENT_CLARIFY(3)]),
                HIDDEN: CountingApi([issue(5, ["go", "feature"])])}
        reader = OrgReader([repo_entry("repo-a", 1), repo_entry(HIDDEN, 2, private=True)])
        org_main(None, apis, reader=reader)
        for api in apis.values():
            self.assertEqual([c for c in api.calls if c[0] == "list"], [("list",)])
        self.assertEqual([c for c in reader.calls if c[0] == "org"], [("org", "perpetua-labs")])

    def test_repo_option_restricts_and_unknown_names_are_counted_not_named(self):
        apis = {"repo-a": FakeApi([AGENT_CLARIFY(3)]), "repo-b": FakeApi([AGENT_CLARIFY(4)])}
        code, lines, made = org_main([repo_entry("repo-a", 1), repo_entry("repo-b", 2)], apis,
                                     argv=["--repo", "perpetua-labs/Repo-B", "--repo", "nosuch"])
        self.assertEqual(made, [("perpetua-labs/repo-b", "repo-b")])
        self.assertEqual(code, 1)
        self.assertIn("error: 1 --repo name(s) are no issue repository of the org", lines)
        self.assertNotIn("nosuch", "\n".join(lines))
        self.assertEqual(apis["repo-a"].calls, [])

    def test_repo_option_of_another_owner_is_refused(self):
        apis = {"repo-a": FakeApi([AGENT_CLARIFY(3)])}
        code, lines, made = org_main([repo_entry("repo-a", 1)], apis,
                                     argv=["--repo", "other/repo-a"])
        self.assertEqual((code, made), (1, []))

    def test_edit_wake_covers_go_issues_of_every_repository(self):
        pub = FakeApi([go_issue(5, "2026-12-21T10:00:00Z")])
        hid = FakeApi([go_issue(5, "2026-12-21T11:59:00Z")], last={5: HUMAN})
        reader = OrgReader([repo_entry("repo-a", 1), repo_entry(HIDDEN, 9, private=True)],
                           ledger={"lock": None, "runs": [{"time": "2026-12-21T11:00:00Z"}]})
        wake = WakeApi(())
        lines = []
        targets, _ = reconcile.discover(reader, "perpetua-labs", [],
                                        lambda full, name: {"repo-a": pub, HIDDEN: hid}[
                                            full.split("/")[1]], lines.append)
        reconcile.run(None, out=lines.append, wake_api=wake, now=NOW, targets=targets,
                      reader=reader)
        self.assertIn(("comment", 1, "wake"), wake.calls)
        self.assertIn(("last", 5), hid.calls)
        self.assertNotIn(("last", 5), pub.calls)  # updated before the reference
        self.assertIn("wake: go issue repo-9#5 changed by another account since the last wake",
                      lines)
        self.assertNotIn(HIDDEN, "\n".join(lines))

    def test_wake_still_runs_when_one_repository_is_unreadable(self):
        # a wake adds work and removes nothing, so the readable repositories still count
        ok = FakeApi([go_issue(5, "2026-12-21T11:59:00Z")], last={5: HUMAN})
        bad = UnreadableRepo(reconcile.ApiError("HTTP 500 on GET x", 500))
        reader = OrgReader([], ledger={"lock": None, "runs": [{"time": "2026-12-21T11:00:00Z"}]})
        wake = WakeApi(())
        targets = [reconcile.Target(bad, "repo-2"), reconcile.Target(ok, "repo-a")]
        _, errors = reconcile.run(None, out=lambda s: None, wake_api=wake, now=NOW,
                                  targets=targets, reader=reader)
        self.assertEqual(errors, 1)
        self.assertIn(("comment", 1, "wake"), wake.calls)

    def test_ledger_is_read_through_the_reader(self):
        ok = FakeApi([go_issue(5, "2026-12-21T11:59:00Z")], last={5: HUMAN})
        reader = OrgReader([], ledger={"lock": None, "runs": [{"time": "2026-12-21T11:00:00Z"}]})
        reconcile.run(None, out=lambda s: None, wake_api=WakeApi(()), now=NOW,
                      targets=[reconcile.Target(ok, "repo-a")], reader=reader)
        self.assertIn(("file", reconcile.LEDGER_REPO, reconcile.LEDGER_PATH), reader.calls)
        self.assertNotIn(("file", reconcile.LEDGER_REPO, reconcile.LEDGER_PATH), ok.calls)


class ColdReadFixTests(unittest.TestCase):
    """Fix round of 21-coldread-47 (M3, M4, N1, N2, N3)."""

    def test_failing_wake_candidate_counts_and_the_next_repository_still_wakes(self):
        # P4: the newest candidate (repo A, 11:00) cannot be read; the owner edit in repo B
        # (10:30) still wakes, and the run stays red
        a = FakeApi([go_issue(7, "2026-12-21T11:00:00Z")],
                    last={7: reconcile.ApiError("HTTP 502 on POST graphql", 502)})
        b = FakeApi([go_issue(5, "2026-12-21T10:30:00Z")], last={5: HUMAN})
        reader = OrgReader([], ledger={"lock": None, "runs": [{"time": "2026-12-21T10:00:00Z"}]})
        wake = WakeApi(())
        lines = []
        targets = [reconcile.Target(a, "repo-a", "perpetua-labs/repo-a"),
                   reconcile.Target(b, "repo-b", "perpetua-labs/repo-b")]
        _, errors = reconcile.run(None, out=lines.append, wake_api=wake, now=NOW,
                                  targets=targets, reader=reader)
        self.assertEqual(errors, 1)
        self.assertIn(("last", 7), a.calls)
        self.assertIn(("last", 5), b.calls)
        self.assertIn(("comment", 1, "wake"), wake.calls)
        self.assertIn("wake: error: go issue repo-a#7: HTTP 502 on POST graphql", lines)
        self.assertIn("errors=1", lines[-1])

    def test_failing_hidden_wake_candidate_shows_type_and_status_only(self):
        a = FakeApi([go_issue(7, "2026-12-21T11:00:00Z")],
                    last={7: reconcile.ApiError("HTTP 502 on %s" % HIDDEN, 502)})
        reader = OrgReader([], ledger={"lock": None, "runs": [{"time": "2026-12-21T10:00:00Z"}]})
        lines = []
        _, errors = reconcile.run(None, out=lines.append, wake_api=WakeApi(()), now=NOW,
                                  targets=[reconcile.Target(a, "repo-9", hidden=True)],
                                  reader=reader)
        self.assertEqual(errors, 1)
        self.assertIn("wake: error: go issue repo-9#7: ApiError HTTP 502", lines)
        self.assertNotIn(HIDDEN, "\n".join(lines))

    def test_summary_counts_the_discovery_errors(self):
        api = FakeApi([AGENT_CLARIFY(3)])
        code, lines, _ = org_main([{"id": 3, "private": True}, repo_entry("repo-a", 1)],
                                  {"repo-a": api})
        self.assertEqual(code, 1)
        self.assertTrue(lines[-1].startswith("summary: "))
        self.assertIn("errors=1", lines[-1])

    def test_summary_counts_discovery_and_run_errors_together(self):
        bad = UnreadableRepo(reconcile.ApiError("HTTP 500 on GET x", 500))
        code, lines, _ = org_main([repo_entry("repo-a", 1)], {"repo-a": bad},
                                  argv=["--repo", "repo-a", "--repo", "nosuch"])
        self.assertEqual(code, 1)
        self.assertIn("errors=2", lines[-1])

    def test_malformed_ledger_time_is_not_echoed(self):
        for ledger in ({"runs": [{"time": "leak-me-2026"}]}, {"runs": [{"time": "2026-1-1"}]}):
            with self.assertRaises(ValueError) as ctx:
                reconcile.newest_run_time(ledger)
            self.assertNotIn(ledger["runs"][0]["time"], str(ctx.exception))
        with self.assertRaises(ValueError) as ctx:
            reconcile.lock_held({"lease_until": "leak-me"}, reconcile._utc(NOW))
        self.assertNotIn("leak-me", str(ctx.exception))

    def test_private_repo_named_like_its_id_is_hidden(self):
        entries = [repo_entry("repo-77", 77, private=True), repo_entry("repo-a", 1)]
        targets, _ = reconcile.discover(OrgReader(entries), "perpetua-labs", [],
                                        lambda full, name: None, lambda s: None)
        shown = {t.log_name: t for t in targets}
        self.assertTrue(shown["repo-77"].hidden)
        self.assertFalse(shown["repo-a"].hidden)
        self.assertEqual(shown["repo-77"].error_text(ValueError("detail text")), "ValueError")
        self.assertEqual(shown["repo-a"].error_text(ValueError("detail text")), "detail text")

    def test_hidden_repositories_sort_by_numeric_id(self):
        entries = [repo_entry("zeta", 10, private=True), repo_entry("beta", 9, private=True),
                   repo_entry("Repo-B", 3), repo_entry("noid", "x", private=True),
                   repo_entry("repo-a", 4)]
        targets, _ = reconcile.discover(OrgReader(entries), "perpetua-labs", [],
                                        lambda full, name: None, lambda s: None)
        self.assertEqual([t.log_name for t in targets],
                         ["repo-a", "repo-b", "repo-9", "repo-10", "repo-private"])


class ParallelLabelTests(unittest.TestCase):
    """The label `parallel` (item 20) is neither status, type nor priority: never touched."""

    def test_formatted_go_issue_keeps_parallel(self):
        actions, _ = reconcile.plan_issue(issue(1, ["go", "feature", "parallel"]), lambda: [])
        self.assertEqual(actions, [])

    def test_raw_issue_loses_status_but_keeps_parallel(self):
        actions, _ = reconcile.plan_issue(issue(2, ["go", "parallel"], text="x"), lambda: [])
        self.assertEqual([a for a in actions if a[0] != "comment"], [("remove", "go")])

    def test_status_type_and_priority_cleanup_keep_parallel(self):
        events = [labeled("go", "2026-12-21T10:00:00Z"), labeled("blocked", "2026-12-21T11:00:00Z"),
                  labeled("bug", "2026-12-21T10:00:00Z")]
        labels = ["go", "blocked", "feature", "bug", "critical", "high", "parallel"]
        actions, _ = reconcile.plan_issue(issue(3, labels), lambda: events)
        self.assertNotIn(("remove", "parallel"), actions)
        self.assertIn(("remove", "go"), actions)
        self.assertIn(("remove", "bug"), actions)
        self.assertIn(("remove", "high"), actions)

    def test_agent_clarify_to_go_keeps_parallel(self):
        text = body(created_by="agent", type_="bug")
        actions, _ = reconcile.plan_issue(issue(4, ["clarify", "bug", "parallel"], text=text),
                                          lambda: [])
        self.assertEqual(actions, [("remove", "clarify"), ("add", "go")])


class RedactionTests(unittest.TestCase):
    """Errors of a hidden repository never carry its name (Actions logs are public)."""

    def test_http_error_path_names_the_log_name(self):
        import urllib.error
        import urllib.request
        orig = urllib.request.urlopen

        def boom(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 404, "nf", {}, None)
        urllib.request.urlopen = boom
        try:
            api = reconcile.HttpApi("perpetua-labs/" + HIDDEN.upper(), "t", "repo-3")
            with self.assertRaises(reconcile.ApiError) as ctx:
                api.events(5)
        finally:
            urllib.request.urlopen = orig
        self.assertNotIn(HIDDEN, str(ctx.exception).lower())
        self.assertIn("<repo-3>", str(ctx.exception))

    def test_gh_error_path_names_the_log_name(self):
        orig = reconcile.subprocess.run
        reconcile.subprocess.run = lambda cmd, **kw: subprocess.CompletedProcess(
            cmd, 1, "", "gh: Not Found (HTTP 404)")
        try:
            with self.assertRaises(reconcile.ApiError) as ctx:
                reconcile.GhApi("perpetua-labs/" + HIDDEN, "repo-3").comments(2)
        finally:
            reconcile.subprocess.run = orig
        self.assertNotIn(HIDDEN, str(ctx.exception))

    def test_run_scrubs_any_exception_text_of_a_hidden_repo(self):
        class Leaky(FakeApi):
            def events(self, number):
                raise ValueError("bad answer from perpetua-labs/%s" % HIDDEN.upper())
        api = Leaky([issue(8, ["go", "blocked", "feature"])])
        lines = []
        reconcile.run(None, out=lines.append,
                      targets=[reconcile.Target(api, "repo-3", "perpetua-labs/" + HIDDEN)])
        self.assertNotIn(HIDDEN, "\n".join(lines).lower())
        self.assertTrue(any(line.startswith("repo-3#8 error:") for line in lines))

    def test_org_repos_reads_the_repo_list_endpoint(self):
        api = reconcile.HttpApi(reconcile.LEDGER_REPO, "t")
        paths = []
        api._paged = lambda path: paths.append(path) or []
        api.org_repos("perpetua-labs")
        gh = reconcile.GhApi(reconcile.LEDGER_REPO)
        gh._paged = lambda path: paths.append(path) or []
        gh.org_repos("perpetua-labs")
        self.assertEqual(paths, ["orgs/perpetua-labs/repos?type=all&per_page=100"] * 2)


class LedgerToleranceSyncTests(unittest.TestCase):
    """LEDGER_LEASE_TOLERANCE equals LEASE_TOLERANCE of the ledger repository's
    tools/ledger.py (A8-9). Needs a checkout of it (PERPETUA_LEDGER); without one the test is
    skipped, unless PERPETUA_LEDGER_REQUIRED is set (tests.yml on main, 13-audit-9 N4): then
    it fails."""

    def test_tolerance_equals_the_ledger_lease_tolerance(self):
        root = os.environ.get("PERPETUA_LEDGER") or ""
        path = os.path.join(root, "tools", "ledger.py")
        if not root or not os.path.isfile(path):
            if os.environ.get("PERPETUA_LEDGER_REQUIRED"):  # CI on main: no silent skip
                self.fail("no ledger checkout found (PERPETUA_LEDGER)")
            self.skipTest("no ledger checkout found (set PERPETUA_LEDGER)")
        with open(path, encoding="utf-8") as fh:
            found = re.search(r"^LEASE_TOLERANCE = dt\.timedelta\(minutes=(\d+)\)",
                              fh.read(), re.MULTILINE)
        self.assertIsNotNone(found, "LEASE_TOLERANCE not found in ledger.py")
        self.assertEqual(reconcile.LEDGER_LEASE_TOLERANCE,
                         datetime.timedelta(minutes=int(found.group(1))))


def digest(text):
    """Short sha256 of a text: the only form in which source text may reach the test log."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def shown_sections(names):
    """Form section names (fixed constants) of names, and how many other names there are:
    a mismatch never prints a heading read from the private source."""
    known = [name for name in names if name in reconcile.FORM_SECTIONS]
    return "%s; %d other" % (", ".join(known) or "none", len(names) - len(known))


class FixtureSyncTests(unittest.TestCase):
    """Fixtures equal what the spec generators produce (drift check). They need a checkout
    of the spec repository (PERPETUA_SPEC) and are skipped
    without one, unless PERPETUA_SPEC_REQUIRED is set (tests.yml on main): then they
    fail. The test log is public and the sources are private, so a mismatch names only
    digests and form section names, never source text, paths or the repository name
    (21-coldread-47 M5); the generator inputs are neutral repository names."""

    def source(self, *parts):
        path = os.path.join(SPEC_DIR, *parts)
        if not SPEC_DIR or not os.path.isfile(path):
            if os.environ.get("PERPETUA_SPEC_REQUIRED"):  # CI on main: no silent skip
                self.fail("no spec checkout found (PERPETUA_SPEC)")
            self.skipTest("no spec checkout found (set PERPETUA_SPEC)")
        return path

    def assert_same_text(self, fixture_text, generated, what):
        if fixture_text == generated:
            return
        got = reconcile.parse_sections(generated)
        want = reconcile.parse_sections(fixture_text)
        differ = [name for name in sorted(set(got) | set(want)) if got.get(name) != want.get(name)]
        self.fail("%s differs from its generator (sha256 %s, generated %s; sections: %s)"
                  % (what, digest(fixture_text), digest(generated), shown_sections(differ)))

    def test_merge_audit_fixtures_equal_issue_body(self):
        path = self.source(".github", "scripts", "merge_audit.py")
        failed = None
        try:  # a traceback would print source lines: only the type name is kept
            spec = importlib.util.spec_from_file_location("merge_audit_src", path)
            ma = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(ma)
            made = [ma.issue_body("perpetua-labs/repo-a", "a" * 40, 19,
                                  "no audit marker for the head SHA"),
                    ma.issue_body("perpetua-labs/repo-b", "b" * 40, None,
                                  "direct push without PR by a non-owner account")]
        except Exception as exc:  # noqa: BLE001 - any failure of the foreign generator
            failed = type(exc).__name__
        if failed:
            self.fail("merge_audit.py generator failed: %s" % failed)
        self.assert_same_text(fixture("merge_audit_issue.md"), made[0], "merge_audit_issue.md")
        self.assert_same_text(fixture("merge_audit_direct_issue.md"), made[1],
                              "merge_audit_direct_issue.md")

    def test_docs_watch_fixture_equals_workflow_body(self):
        with open(self.source(".github", "workflows", "docs-watch.yml"), encoding="utf-8") as fh:
            src = fh.read()
        text = fixture("docs_watch_issue.md")
        # the fields loop of the workflow: "Name|value" pairs, $TYPE_LABEL and the run id
        # are replaced by the workflow env value and the fixture's run id 4242
        parts = src.split("for f in", 1)
        self.assertEqual(len(parts), 2, "docs-watch.yml without the fields loop")
        loop = parts[1].split("; do", 1)[0]
        pairs = re.findall(r'"([^"|]+)\|([^"]*)"', loop)
        found = re.search(r"TYPE_LABEL:\s*(\S+)", src)
        self.assertIsNotNone(found, "docs-watch.yml without TYPE_LABEL")
        type_label = found.group(1)
        for heading in ("Requirement (verbatim)", "Success Criteria (= DoD)"):
            self.assertTrue('echo "### %s"' % heading in src,
                            "docs-watch.yml without the heading " + heading)
        sections = reconcile.parse_sections(text)
        names = ["Requirement (verbatim)", "Success Criteria (= DoD)"] + [n for n, _ in pairs]
        if list(sections) != names:
            differ = sorted(set(sections) ^ set(names)) or names
            self.fail("docs_watch_issue.md sections differ from the workflow (sections: %s)"
                      % shown_sections(differ))
        for name, value in pairs:
            value = value.replace("$TYPE_LABEL", type_label).replace("$GITHUB_RUN_ID", "4242")
            if sections.get(name) != value:
                self.fail("docs_watch_issue.md section differs from the workflow (sections: %s;"
                          " sha256 %s, workflow %s)" % (shown_sections([name]),
                                                        digest(sections.get(name) or ""),
                                                        digest(value)))
        for line in re.findall(r"^\s*echo '(- \[ \] .*|> .*)'\s*$", src, re.M):
            self.assertTrue(line in text, "docs_watch_issue.md misses a workflow line "
                            "(sha256 %s)" % digest(line))


MARK = "<!-- perpetua-labs-security-backlog -->"
BACKLOG_TEXT = "Security backlog\n\n" + MARK + "\n\n- [ ] finding x <!-- finding:x-1 -->"
BACKLOG_NO_MARKER = ("see " + MARK, MARK + " and more", "`" + MARK + "`", "> " + MARK, "    " + MARK, " " + MARK,
                     "<!-- perpetua-labs-security-backlog-->", "```\n" + MARK + "\n```", "~~~md\n" + MARK + "\n~~~",
                     "````\n```\n" + MARK + "\n```\n````", "```\n~~~\n" + MARK + "\n```",
                     "~~~~\n~~~\n" + MARK + "\n~~~~", "```\n``` x\n" + MARK + "\n```",
                     "````\n```\n" + MARK, "", None)  # the last fence is unclosed: it runs to the end (CommonMark)
BACKLOG_MARKER_AFTER_FENCE = ("```\ncode\n```\n" + MARK, "````\n```\n````\n" + MARK, "~~~\n```\n~~~~  \n" + MARK,
                              "``` a`b\n" + MARK)  # a backtick in the info string: no fence (CommonMark)


class BacklogExemptTests(unittest.TestCase):
    """Item 21: an issue whose body holds the marker line and whose author is an owner login is a
    machine-maintained system backlog. No raw note, no label rule, no violation, no comment. The marker
    in an issue of any other author exempts nothing."""

    def plan(self, iss):
        return reconcile.plan_issue(iss, lambda: self.fail("events read"),
                                    lambda: self.fail("comments read"), lambda: self.fail("edits read"))

    def test_marker_line_counts(self):
        self.assertTrue(reconcile.has_backlog_marker(BACKLOG_TEXT))
        self.assertTrue(reconcile.has_backlog_marker(MARK))
        self.assertTrue(reconcile.has_backlog_marker("x\r\n" + MARK + "\r\ny"))  # CRLF read as LF
        self.assertTrue(reconcile.has_backlog_marker("x\n" + MARK + "  \ny"))  # trailing blanks

    def test_marker_not_on_its_own_line_or_fenced_does_not_count(self):
        # CommonMark fences: a ```` fence is not closed by ```, a ``` fence not by ~~~, a closing fence has no info
        for text in BACKLOG_NO_MARKER:
            self.assertFalse(reconcile.has_backlog_marker(text), repr(text))

    def test_marker_after_a_closed_fence_counts(self):
        for text in BACKLOG_MARKER_AFTER_FENCE:
            self.assertTrue(reconcile.has_backlog_marker(text), repr(text))

    def test_is_backlog_needs_an_owner_author(self):
        self.assertTrue(reconcile.is_backlog(issue(2, [], text=BACKLOG_TEXT)))
        self.assertTrue(reconcile.is_backlog(issue(2, [], text=BACKLOG_TEXT, author=OWNER.upper())))
        for author in ("someone-else", reconcile.DOT_LOGIN, None, ""):
            self.assertFalse(reconcile.is_backlog(issue(2, [], text=BACKLOG_TEXT, author=author)), author)
        no_user = issue(2, [], text=BACKLOG_TEXT)
        del no_user["user"]
        self.assertFalse(reconcile.is_backlog(no_user))
        self.assertFalse(reconcile.is_backlog(issue(2, [], text="see " + MARK)))

    def test_raw_backlog_gets_no_raw_note_and_no_action(self):
        actions, notes = self.plan(issue(2, [], text=BACKLOG_TEXT))
        self.assertEqual(actions, [])
        self.assertEqual(notes, ["system backlog, skipped"])

    def test_backlog_with_labels_keeps_them(self):
        actions, notes = self.plan(issue(2, ["go", "bug", "critical", "high"], text=BACKLOG_TEXT))
        self.assertEqual(actions, [])
        self.assertFalse(any(n.startswith("VIOLATION") or n == "raw" for n in notes))

    def test_formatted_issue_with_marker_is_backlog_too(self):
        text = body(type_="bug", **{"Owner gate": ""}) + "\n\n" + MARK
        actions, notes = self.plan(issue(5, ["go", "feature", "bug"], text=text))
        self.assertEqual(actions, [])
        self.assertEqual(notes, ["system backlog, skipped"])

    def test_quoted_marker_is_still_raw(self):
        actions, notes = reconcile.plan_issue(issue(6, ["go"], text="look at " + MARK), lambda: [])
        self.assertIn("raw", notes)
        self.assertIn(("remove", "go"), actions)

    def test_marker_in_an_issue_of_another_author_is_ignored(self):
        actions, notes = reconcile.plan_issue(issue(6, ["go"], text=BACKLOG_TEXT, author="someone-else"),
                                              lambda: [])
        self.assertNotIn("system backlog, skipped", notes)
        self.assertIn("raw", notes)
        self.assertIn(("remove", "go"), actions)

    def test_marker_inside_a_longer_fence_is_still_raw(self):
        text = "````\n```\n" + MARK + "\n```\n````"
        actions, notes = reconcile.plan_issue(issue(6, ["go"], text=text), lambda: [])
        self.assertIn("raw", notes)
        self.assertIn(("remove", "go"), actions)

    def test_run_counts_no_violation_and_writes_nothing(self):
        api = FakeApi([issue(2, ["go", "bug", "feature"], text=BACKLOG_TEXT)])
        code, lines, _ = org_main([repo_entry("repo-a", 1)], {"repo-a": api})
        self.assertEqual(code, 0)
        self.assertIn("repo-a#2 system backlog, skipped", lines)
        self.assertNotIn("repo-a#2 raw", lines)
        self.assertEqual([c for c in api.calls if c[0] in ("add", "remove", "comment")], [])
        self.assertIn("violations=0", lines[-1])

    def test_backlog_with_go_never_wakes(self):
        target = reconcile.Target(FakeApi([]), "repo-a")
        backlog = go_issue(7, "2026-12-21T11:00:00Z")
        backlog["body"] = BACKLOG_TEXT
        plain = go_issue(8, "2026-12-21T10:00:00Z")
        foreign = go_issue(9, "2026-12-21T09:00:00Z")
        foreign["body"] = BACKLOG_TEXT
        foreign["user"] = {"login": "someone-else"}
        pairs = [(target, backlog), (target, plain), (target, foreign)]
        self.assertEqual([f[3] for f in reconcile.edited_go(pairs)], [8, 9])


class PassRecordTests(unittest.TestCase):
    """Item 13 phase 3: state/reconcile-pass.json on the branch reconcile-pass of dot-wake after
    a full pass without any error (start and end time, blob of this file; no repository list)."""

    START = datetime.datetime(2026, 12, 22, 6, 0, 0, tzinfo=datetime.timezone.utc)

    def clock(self, log=None):
        times = iter([self.START, self.START + datetime.timedelta(seconds=42)])

        def now():
            if log is not None:
                log.append("clock")
            return next(times)
        return now

    @staticmethod
    def key(name):
        return hashlib.sha256(name.lower().encode("utf-8")).hexdigest()

    @staticmethod
    def own_blob():
        with open(os.path.join(HERE, "reconcile.py"), "rb") as fh:
            data = fh.read()
        return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()

    def passes(self, wake):
        return [p for p in wake.puts if p[1] == reconcile.PASS_PATH]

    def run_org(self, entries, apis, argv=(), wake=None, log=None):
        wake = wake or WakeApi((comment("bot", "2026-12-20T08:00:00Z"),))
        code, lines, _ = org_main(entries, apis, argv=argv, wake=wake, clock=self.clock(log))
        return code, lines, wake

    def assert_not_written(self, wake, lines):
        self.assertEqual(self.passes(wake), [])
        self.assertFalse([c for c in wake.calls if c[0] in ("put", "branch")
                          and reconcile.PASS_BRANCH in c])
        self.assertFalse([line for line in lines if line.startswith("pass: recorded")])

    def test_record_contents(self):
        apis = {"Repo-A": FakeApi([AGENT_CLARIFY(3)]), HIDDEN: FakeApi([issue(5, ["go"])])}
        code, lines, wake = self.run_org(
            [repo_entry("Repo-A", 1), repo_entry(HIDDEN, 77, private=True)], apis)
        self.assertEqual(code, 0)
        [(repo, path, data, message, sha)] = self.passes(wake)
        self.assertEqual((repo, path, sha), (reconcile.WAKE_REPO, "state/reconcile-pass.json", None))
        self.assertEqual(data, {
            "version": 3,
            "started_at": "2026-12-22T05:59:00Z",  # the start minus the 60 s clock margin
            "finished_at": "2026-12-22T06:00:42Z",
            "rules_blob": self.own_blob(),
            "parallel": {}})  # no open issue carries the label parallel
        self.assertEqual(data["rules_blob"], reconcile.own_blob_sha())
        self.assertEqual(message, "reconcile pass 2026-12-22T06:00:42Z")
        self.assertIn("pass: recorded in state/reconcile-pass.json on branch reconcile-pass",
                      lines)
        self.assertTrue(lines[-1].startswith("summary: "))

    def test_record_goes_to_the_pass_branch_never_main(self):
        _, _, wake = self.run_org([repo_entry("repo-a", 1)], {"repo-a": FakeApi([])})
        self.assertEqual(reconcile.PASS_BRANCH, "reconcile-pass")
        self.assertEqual(wake.put_branches, [reconcile.PASS_BRANCH])
        self.assertIn(("entry", reconcile.WAKE_REPO, reconcile.PASS_PATH, reconcile.PASS_BRANCH),
                      wake.calls)
        self.assertFalse([c for c in wake.calls if c[0] == "entry"
                          and c[2] == reconcile.PASS_PATH and c[3] != reconcile.PASS_BRANCH])

    def test_missing_branch_is_created_from_main_on_first_use(self):
        wake = WakeApi((comment("bot", "2026-12-20T08:00:00Z"),))
        wake.branches = {"main"}
        code, lines, _ = self.run_org([repo_entry("repo-a", 1)], {"repo-a": FakeApi([])},
                                      wake=wake)
        self.assertEqual(code, 0)
        self.assertEqual(wake.created, [(reconcile.PASS_BRANCH, "main")])
        self.assertEqual(wake.put_branches, [reconcile.PASS_BRANCH])
        self.assertEqual(self.passes(wake)[0][4], None)
        self.assertIn("pass: branch reconcile-pass created from main", lines)

    def test_existing_branch_is_not_created_again(self):
        _, _, wake = self.run_org([repo_entry("repo-a", 1)], {"repo-a": FakeApi([])})
        self.assertEqual(wake.created, [])

    def test_failed_branch_creation_turns_the_run_red_and_writes_nothing(self):
        wake = WakeApi((comment("bot", "2026-12-20T08:00:00Z"),))
        wake.branches = {"main"}
        wake.fail_branch = reconcile.ApiError("HTTP 422 on POST x", 422)
        code, lines, _ = self.run_org([repo_entry("repo-a", 1)], {"repo-a": FakeApi([])},
                                      wake=wake)
        self.assertEqual(code, 1)
        self.assertEqual(self.passes(wake), [])
        self.assertIn("pass: error: record not written (HTTP 422 on POST x)", lines)
        self.assertIn("errors=1", lines[-1])

    def test_rules_blob_equals_git(self):
        try:
            out = subprocess.run(["git", "hash-object", os.path.join(HERE, "reconcile.py")],
                                 capture_output=True, text=True, check=True).stdout.strip()
        except (OSError, subprocess.CalledProcessError):
            self.skipTest("git not available")
        self.assertEqual(reconcile.own_blob_sha(), out)

    def test_started_at_is_taken_before_the_org_list_read(self):
        # review #68 m1: the start comes before discover(), not only before the issue lists
        log = []

        class Logged(FakeApi):
            def open_issues(self):
                log.append("list")
                return super().open_issues()

        class LoggedOrg(OrgReader):
            def org_repos(self, org):
                log.append("org")
                return super().org_repos(org)
        wake = WakeApi((comment("bot", "2026-12-20T08:00:00Z"),))
        org_main(None, {"repo-a": Logged([])}, reader=LoggedOrg([repo_entry("repo-a", 1)]),
                 wake=wake, clock=self.clock(log))
        self.assertEqual(log[:3], ["clock", "org", "list"])
        self.assertEqual(self.passes(wake)[0][2]["started_at"], "2026-12-22T05:59:00Z")

    # review #68 M1: only a GitHub Actions runner writes the record (a local clock is untrusted)

    def test_local_run_writes_no_record(self):
        # the repro: a local clock 120 s ahead of GitHub's would date a change at 06:00:30Z
        # (after the true start 06:00:00Z) as before started_at 06:01:00Z
        ahead = self.START + datetime.timedelta(seconds=120)
        for environ in ({}, {"GITHUB_ACTIONS": ""}, {"GITHUB_ACTIONS": "false"},
                        {"GITHUB_ACTIONS": "1"}, {"GITHUB_ACTIONS": "TRUE"},
                        {"GITHUB_ACTIONS": " true"}, {"CI": "true"}):
            times = iter([ahead, ahead + datetime.timedelta(seconds=42)])
            wake = WakeApi((comment("bot", "2026-12-20T08:00:00Z"),))
            code, lines, _ = org_main([repo_entry("repo-a", 1)], {"repo-a": FakeApi([])},
                                      wake=wake, clock=lambda: next(times), environ=environ)
            self.assertEqual(code, 0, environ)
            self.assert_not_written(wake, lines)
            self.assertIn("pass: not recorded (not a GitHub Actions run, only a runner clock is "
                          "trusted), the old record stays", lines, environ)

    def test_runner_run_writes_the_record(self):
        code, lines, wake = self.run_org([repo_entry("repo-a", 1)], {"repo-a": FakeApi([])})
        self.assertEqual(code, 0)
        self.assertEqual(len(self.passes(wake)), 1)
        self.assertFalse([line for line in lines if line.startswith("pass: not recorded")])

    def test_local_dry_run_logs_no_pass_line(self):
        wake = WakeApi((comment("bot", "2026-12-20T08:00:00Z"),))
        code, lines, _ = org_main([repo_entry("repo-a", 1)], {"repo-a": FakeApi([])},
                                  argv=["--dry-run"], wake=wake, clock=self.clock(), environ={})
        self.assertEqual((code, wake.puts), (0, []))
        self.assertFalse([line for line in lines if line.startswith("pass:")])

    # review #68 m5: the record is written with the workflow token (DOT_WAKE_TOKEN) only

    def test_no_workflow_token_writes_no_record(self):
        wake = WakeApi((comment("bot", "2026-12-20T08:00:00Z"),))
        code, lines, _ = org_main([repo_entry("repo-a", 1)], {"repo-a": FakeApi([])},
                                  wake=wake, clock=self.clock(), pass_api=None)
        self.assertEqual(code, 0)
        self.assert_not_written(wake, lines)
        self.assertIn("pass: not recorded (no workflow token DOT_WAKE_TOKEN, the record is "
                      "written with it only), the old record stays", lines)

    def test_record_is_written_through_the_pass_api(self):
        writer = WakeApi(())
        wake = WakeApi((comment("bot", "2026-12-20T08:00:00Z"),))
        org_main([repo_entry("repo-a", 1)], {"repo-a": FakeApi([])}, wake=wake,
                 clock=self.clock(), pass_api=writer)
        self.assertEqual(self.passes(wake), [])
        self.assertEqual(len(self.passes(writer)), 1)

    def env_main(self, environ):
        """main() on the token transport with HttpApi, discover and run faked; returns the
        HttpApi objects made, the run() kwargs and the log."""
        made, seen, lines = [], {}, []

        class Http:
            def __init__(self, repo, token, log_name=None):
                self.repo, self.token = repo, token
                made.append(self)

            def root_names(self, repo):
                return ["README.md"]

        def fake_run(api, **kw):
            seen.update(kw)
            return 0, 0
        with mock.patch.object(reconcile, "HttpApi", Http), \
                mock.patch.object(reconcile, "discover", lambda *a: (["t"], 0)), \
                mock.patch.object(reconcile, "run", fake_run):
            code = reconcile.main([], out=lines.append, clock=self.clock(),
                                  environ=dict(environ))
        self.assertEqual(code, 0)
        return made, seen, lines

    def test_env_transport_writes_with_dot_wake_token_only(self):
        made, seen, _ = self.env_main({"GITHUB_ACTIONS": "true", "LIBRARY_TOKEN": "lib",
                                       "DOT_WAKE_TOKEN": "wf"})
        self.assertTrue(seen["write_pass"])
        self.assertEqual((seen["pass_api"].repo, seen["pass_api"].token),
                         (reconcile.WAKE_REPO, "wf"))

    def test_env_transport_without_dot_wake_token_has_no_library_fallback(self):
        made, seen, lines = self.env_main({"GITHUB_ACTIONS": "true", "LIBRARY_TOKEN": "lib"})
        self.assertFalse(seen["write_pass"])
        self.assertIsNone(seen["pass_api"])
        self.assertIn("pass: not recorded (no workflow token DOT_WAKE_TOKEN, the record is "
                      "written with it only), the old record stays", lines)
        # the reads of dot-wake still fall back to LIBRARY_TOKEN, as before
        self.assertEqual(seen["wake_api"].token, "lib")

    # review #68 m3: STOP is checked again right before the record write

    def test_stop_set_during_the_pass_writes_no_record(self):
        for stopped in reconcile.STOP_REPOS:
            class LateStop(WakeApi):
                reads = 0

                def root_names(self, repo, stopped=stopped):
                    LateStop.reads += 1
                    # the first check (one read per repo) sees no STOP, the second does
                    return ["STOP"] if LateStop.reads > 2 and repo == stopped else ["README.md"]
            wake = LateStop((comment("bot", "2026-12-20T08:00:00Z"),))
            code, lines, _ = org_main([repo_entry("repo-a", 1)],
                                      {"repo-a": FakeApi([AGENT_CLARIFY(3)])},
                                      wake=wake, clock=self.clock())
            self.assertEqual(code, 0, stopped)
            self.assert_not_written(wake, lines)
            self.assertIn("stopped: STOP file present in %s, no pass record written"
                          % reconcile.repo_label(stopped), lines)

    def test_unverifiable_stop_before_the_write_turns_the_run_red(self):
        class LateFail(WakeApi):
            reads = 0

            def root_names(self, repo):
                LateFail.reads += 1
                if LateFail.reads > 2:
                    raise reconcile.ApiError("HTTP 502 on GET x", 502)
                return ["README.md"]
        wake = LateFail((comment("bot", "2026-12-20T08:00:00Z"),))
        code, lines, _ = org_main([repo_entry("repo-a", 1)], {"repo-a": FakeApi([])},
                                  wake=wake, clock=self.clock())
        self.assertEqual(code, 1)
        self.assert_not_written(wake, lines)
        self.assertIn("error: cannot verify STOP in perpetua-labs/dot-wake (HTTP 502 on GET x), "
                      "no pass record written", lines)
        self.assertIn("errors=1", lines[-1])

    def test_existing_record_is_replaced_with_its_sha(self):
        wake = WakeApi((comment("bot", "2026-12-20T08:00:00Z"),),
                       edit_file=None)
        wake.pass_file = json.dumps({"version": 2})
        self.run_org([repo_entry("repo-a", 1)], {"repo-a": FakeApi([])}, wake=wake)
        self.assertEqual(self.passes(wake)[0][4], "sha-p")

    # all or nothing: any read or write error of the pass keeps the old record

    def test_unreadable_repo_writes_no_record(self):
        old = json.dumps({"version": 2, "started_at": "x"})
        wake = WakeApi((comment("bot", "2026-12-20T08:00:00Z"),))
        wake.pass_file = old
        unreadable = UnreadableRepo(reconcile.ApiError("HTTP 500 on GET x", 500))
        code, lines, _ = self.run_org(
            [repo_entry("repo-a", 1), repo_entry(HIDDEN, 3, private=True)],
            {"repo-a": FakeApi([AGENT_CLARIFY(3)]), HIDDEN: unreadable}, wake=wake)
        self.assertEqual(code, 1)
        self.assert_not_written(wake, lines)
        self.assertEqual(wake.pass_file, old)
        self.assertIn("pass: not recorded (1 error in this pass), the old record stays", lines)

    def test_failed_label_write_writes_no_record(self):
        failing = FakeApi([issue(4, ["go"], text="x")], fail_remove=[4])
        code, lines, wake = self.run_org(
            [repo_entry("repo-a", 1), repo_entry("repo-b", 2)],
            {"repo-a": FakeApi([AGENT_CLARIFY(3)]), "repo-b": failing})
        self.assertEqual(code, 1)
        self.assert_not_written(wake, lines)

    def test_failed_wake_read_writes_no_record(self):
        reader = OrgReader([repo_entry("repo-a", 1), repo_entry("repo-b", 2)],
                           ledger={"lock": None, "runs": [{"time": "2026-12-21T11:00:00Z"}]})
        bad = FakeApi([go_issue(5, "2026-12-22T05:58:00Z")],
                      last={5: reconcile.ApiError("HTTP 502 on POST graphql", 502)})
        good = FakeApi([go_issue(6, "2026-12-21T10:00:00Z")])
        wake = WakeApi((comment("bot", "2026-12-20T08:00:00Z"),))
        code, lines, _ = org_main(None, {"repo-a": good, "repo-b": bad}, reader=reader,
                                  wake=wake, clock=self.clock())
        self.assertEqual(code, 1)
        self.assert_not_written(wake, lines)

    def test_org_list_entry_error_writes_no_record(self):
        # an entry without a usable name may be an issue repository that was not scanned
        code, lines, wake = self.run_org([repo_entry("repo-a", 1), {"name": None}],
                                         {"repo-a": FakeApi([])})
        self.assertEqual(code, 1)
        self.assert_not_written(wake, lines)

    def test_partial_pass_writes_no_record(self):
        # --repo or another org: not every issue repository of the org was scanned
        for argv in (["--repo", "repo-a"], ["--org", "other-org"]):
            code, lines, wake = self.run_org(
                [repo_entry("repo-a", 1), repo_entry("repo-b", 2)],
                {"repo-a": FakeApi([]), "repo-b": FakeApi([])}, argv=argv)
            self.assertEqual(code, 0, argv)
            self.assert_not_written(wake, lines)

    def test_dry_run_writes_no_record(self):
        code, lines, wake = self.run_org([repo_entry("repo-a", 1)],
                                         {"repo-a": FakeApi([AGENT_CLARIFY(3)])},
                                         argv=["--dry-run"])
        self.assertEqual(code, 0)
        self.assertEqual(wake.puts, [])
        self.assertFalse([c for c in wake.calls if c[0] == "branch"
                          or (c[0] == "entry" and c[2] == reconcile.PASS_PATH)])
        self.assertFalse([line for line in lines if line.startswith("pass:")])

    def test_no_org_list_writes_no_record(self):
        wake = WakeApi((comment("bot", "2026-12-20T08:00:00Z"),))
        reader = OrgReader(reconcile.ApiError("HTTP 502 on GET orgs", 502))
        code, _, _ = org_main(None, {}, reader=reader, wake=wake, clock=self.clock())
        self.assertEqual((code, wake.puts, wake.created), (1, [], []))

    def test_stop_writes_no_record(self):
        for stopped in reconcile.STOP_REPOS:
            class Stopped(WakeApi):
                def root_names(self, repo, stopped=stopped):
                    return ["STOP"] if repo == stopped else ["README.md"]
            wake = Stopped((comment("bot", "2026-12-20T08:00:00Z"),))
            code, _, _ = org_main([repo_entry("repo-a", 1)], {"repo-a": FakeApi([])}, wake=wake,
                                  clock=self.clock())
            self.assertEqual((code, wake.puts, wake.created), (0, [], []), stopped)

    def test_failed_record_write_turns_the_run_red(self):
        wake = WakeApi((comment("bot", "2026-12-20T08:00:00Z"),),
                       fail_put=reconcile.ApiError("HTTP 409 on PUT x", 409))
        code, lines, _ = self.run_org([repo_entry("repo-a", 1)], {"repo-a": FakeApi([])}, wake=wake)
        self.assertEqual(code, 1)
        self.assertIn("pass: error: record not written (HTTP 409 on PUT x)", lines)
        self.assertIn("errors=1", lines[-1])

    def test_record_holds_no_name_hash_title_or_body(self):
        apis = {"repo-a": FakeApi([issue(3, ["go"], text=body(), title="TITLE-SECRET")]),
                HIDDEN: FakeApi([issue(5, ["clarify"])])}
        _, lines, wake = self.run_org(
            [repo_entry("repo-a", 1), repo_entry(HIDDEN, 77, private=True)], apis)
        [(_, _, data, message, _)] = self.passes(wake)
        text = json.dumps(data) + message
        for word in (HIDDEN, "repo-a", "repo-77", "TITLE", "secret", OWNER):
            self.assertNotIn(word, text)
        for name in (HIDDEN, "repo-a"):  # no hash of a name, in any length
            self.assertNotIn(self.key(name)[:8], text)
        self.assertEqual(set(data), {"version", "started_at", "finished_at", "rules_blob", "parallel"})
        self.assertEqual(data["parallel"], {})
        self.assertNotIn(HIDDEN, "\n".join(lines))

    def test_run_alone_writes_nothing(self):
        # run() without write_pass (every older test) never writes the record
        wake = WakeApi(())
        reconcile.run(FakeApi([]), out=lambda s: None, wake_api=wake, now=NOW)
        self.assertEqual(self.passes(wake), [])


AGENT = "agent-login"  # a placeholder login that is no owner login


def labeled_id(name, ts, actor, eid):
    event = labeled(name, ts, actor)
    event["id"] = eid
    return event


def parallel_issue(number, updated="2026-12-22T05:00:00Z", labels=("go", "feature", "parallel"),
                   gid=None):
    item = issue(number, list(labels))
    item["updated_at"] = updated
    item["id"] = 900000 + number if gid is None else gid  # the issue's global GitHub id
    return item


class ParallelPassTests(unittest.TestCase):
    """Item 22 A2c (owner Q80 a): the pass record keeps, per open issue that carries the label
    parallel, whether the newest labeled event of it is by an owner login and the id of the
    newest such event by an owner login, under parallel_key (global issue id and updated_at; no
    repository name, no number, no login)."""

    START = PassRecordTests.START
    clock = PassRecordTests.clock
    passes = PassRecordTests.passes

    def run_org(self, entries, apis, argv=(), environ=RUNNER):
        wake = WakeApi((comment("bot", "2026-12-20T08:00:00Z"),))
        code, lines, _ = org_main(entries, apis, argv=argv, wake=wake, clock=self.clock(),
                                  environ=environ)
        return code, lines, wake

    def test_key_hashes_the_global_id_and_updated_at(self):
        want = hashlib.sha256("900007@2026-12-22T05:00:00Z".encode("utf-8")).hexdigest()
        self.assertEqual(reconcile.parallel_key(900007, "2026-12-22T05:00:00Z"), want)
        self.assertNotEqual(reconcile.parallel_key(900007, "2026-12-22T05:00:01Z"), want)
        self.assertEqual(reconcile.parallel_key_of(parallel_issue(7)), want)

    def test_key_needs_a_positive_integer_id_and_a_time(self):
        for gid in (None, 0, -1, True, "900007", 900007.0):
            item = parallel_issue(7)
            item["id"] = gid
            with self.subTest(gid=gid):
                self.assertIsNone(reconcile.parallel_key_of(item))
        item = parallel_issue(7)
        del item["id"]
        self.assertIsNone(reconcile.parallel_key_of(item))
        item = parallel_issue(7)
        item["updated_at"] = None
        self.assertIsNone(reconcile.parallel_key_of(item))

    def test_entry_mirrors_the_issue_check_fields(self):
        cases = [
            ([], {"by_owner": False, "event": None}),
            ([labeled_id("parallel", "2026-12-21T10:00:00Z", OWNER, 11)], {"by_owner": True, "event": "11"}),
            ([labeled_id("parallel", "2026-12-21T10:00:00Z", OWNER.upper(), 12)],
             {"by_owner": True, "event": "12"}),
            ([labeled_id("parallel", "2026-12-21T10:00:00Z", OWNER, 11),
              labeled_id("parallel", "2026-12-21T11:00:00Z", AGENT, 13)],
             {"by_owner": False, "event": "11"}),
            ([labeled_id("parallel", "2026-12-21T10:00:00Z", AGENT, 13),
              labeled_id("parallel", "2026-12-21T10:00:00Z", OWNER, 14)],
             {"by_owner": True, "event": "14"}),  # equal times: the later event wins
            ([labeled("parallel", "2026-12-21T10:00:00Z", OWNER)], {"by_owner": True, "event": None}),
            ([labeled_id("go", "2026-12-21T10:00:00Z", OWNER, 15)], {"by_owner": False, "event": None}),
        ]
        for events, want in cases:
            with self.subTest(events=events):
                self.assertEqual(reconcile.parallel_entry(events), want)

    def test_record_keeps_the_owner_label_of_every_repository(self):
        owner_ev = [labeled_id("parallel", "2026-12-21T10:00:00Z", OWNER, 101)]
        agent_ev = [labeled_id("parallel", "2026-12-21T10:00:00Z", AGENT, 102)]
        apis = {"repo-a": FakeApi([parallel_issue(3), issue(4, ["go", "feature"])], events={3: owner_ev}),
                HIDDEN: FakeApi([parallel_issue(5, "2026-12-22T04:00:00Z")], events={5: agent_ev})}
        code, lines, wake = self.run_org(
            [repo_entry("repo-a", 1), repo_entry(HIDDEN, 77, private=True)], apis)
        self.assertEqual(code, 0, lines)
        [(_, _, data, message, _)] = self.passes(wake)
        self.assertEqual(data["version"], 3)
        self.assertEqual(data["parallel"], {
            reconcile.parallel_key(900003, "2026-12-22T05:00:00Z"): {"by_owner": True, "event": "101"},
            reconcile.parallel_key(900005, "2026-12-22T04:00:00Z"): {"by_owner": False, "event": None}})
        text = json.dumps(data) + message + "\n".join(lines)
        for word in (HIDDEN, "repo-77", OWNER, AGENT, "TITLE"):
            self.assertNotIn(word, text)
        # no key is a hash of a text that holds a repository name (cold read 132 M1)
        for name in ("perpetua-labs/" + HIDDEN, "perpetua-labs/repo-a"):
            for number, updated in ((3, "2026-12-22T05:00:00Z"), (5, "2026-12-22T04:00:00Z")):
                old = hashlib.sha256(("%s#%d@%s" % (name, number, updated)).encode("utf-8")).hexdigest()
                self.assertNotIn(old, data["parallel"])
        # issue 4 carries no parallel: its events are not read for the record
        self.assertNotIn(("events", 4), apis["repo-a"].calls)

    def test_unreadable_events_of_a_parallel_issue_write_no_record(self):
        class Failing(FakeApi):
            def events(self, number):
                raise reconcile.ApiError("HTTP 502 on GET events", 502)
        code, lines, wake = self.run_org([repo_entry("repo-a", 1)], {"repo-a": Failing([parallel_issue(3)])})
        self.assertEqual(code, 1)
        self.assertEqual(self.passes(wake), [])

    def test_issue_without_updated_at_or_id_gets_no_entry(self):
        events = {3: [labeled_id("parallel", "2026-12-21T10:00:00Z", OWNER, 101)]}
        for field in ("updated_at", "id"):
            item = parallel_issue(3)
            del item[field]
            with self.subTest(missing=field):
                code, lines, wake = self.run_org([repo_entry("repo-a", 1)],
                                                 {"repo-a": FakeApi([item], events=events)})
                self.assertEqual(code, 0, lines)
                self.assertEqual(self.passes(wake)[0][2]["parallel"], {})

    def test_no_record_no_extra_reads(self):
        # a local run writes no record, so it reads no events for parallel
        api = FakeApi([parallel_issue(3)])
        code, _, _ = self.run_org([repo_entry("repo-a", 1)], {"repo-a": api}, environ={})
        self.assertEqual(code, 0)
        self.assertNotIn(("events", 3), api.calls)

    def test_workflows_take_accounts_and_private_repositories_from_secrets_only(self):
        # This repository is public: the owner logins, the dot's account and the private
        # repositories come from repository secrets; a workflow sets them only as
        # `NAME: ${{ secrets.NAME }}`, never as a literal (item 23 Q63).
        flows = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".github", "workflows")
        names = sorted(n for n in os.listdir(flows) if n.endswith((".yml", ".yaml")))
        self.assertTrue(names)
        seen = {}
        for name in names:
            with open(os.path.join(flows, name), encoding="utf-8") as fh:
                text = fh.read()
            # variables print in clear in the public log; nothing writes the values out
            self.assertNotIn("vars.", text, name)
            for sink in ("GITHUB_STEP_SUMMARY", "GITHUB_OUTPUT", "::notice", "::warning", "::error",
                         "::debug", "::add-mask"):
                self.assertNotIn(sink, text, name)
            for line in text.splitlines():
                checkout = re.match(r"\s*repository:\s*(.*?)\s*$", line)
                if checkout:  # the checkout log line then shows *** for a private repository
                    self.assertRegex(checkout.group(1), r"^\$\{\{ secrets\.(SPEC_REPO|LEDGER_REPO) \}\}$",
                                     (name, line))
                self.assertIsNone(re.search(r"\becho\b.*\$\{?(OWNER_LOGINS|DOT_LOGIN|LEDGER_REPO|"
                                            r"SPEC_REPO)\b", line), (name, line))
            with open(os.path.join(flows, name), encoding="utf-8") as fh:
                for line in fh:
                    m = re.match(r"\s*(OWNER_LOGINS|DOT_LOGIN|LEDGER_REPO|SPEC_REPO):\s*(.*?)\s*$",
                                 line)
                    if m:
                        self.assertEqual(m.group(2), "${{ secrets.%s }}" % m.group(1), (name, line))
                        seen.setdefault(name, set()).add(m.group(1))
        self.assertEqual(seen.get("reconcile.yml"), {"OWNER_LOGINS", "DOT_LOGIN", "LEDGER_REPO"})
        self.assertEqual(seen.get("wake.yml"), {"LEDGER_REPO"})
        self.assertEqual(seen.get("tests.yml"), {"SPEC_REPO", "LEDGER_REPO"})


class RepositorySecretTests(unittest.TestCase):
    """Item 23 Q63: OWNER_LOGINS, DOT_LOGIN and LEDGER_REPO come from the environment only
    (repository secrets), and each one missing fails closed with one error line, never a
    silent green and never a destructive pass."""

    HERE = os.path.dirname(os.path.abspath(__file__))

    def fresh(self, env):
        """A separate copy of reconcile.py imported under env alone."""
        spec = importlib.util.spec_from_file_location(
            "reconcile_fresh", os.path.join(self.HERE, "reconcile.py"))
        module = importlib.util.module_from_spec(spec)
        with mock.patch.dict(os.environ, env, clear=True):
            spec.loader.exec_module(module)
        return module

    def test_no_default_login_or_repository_without_the_environment(self):
        module = self.fresh({})
        self.assertEqual((module.OWNER_LOGINS, module.DOT_LOGIN, module.LEDGER_REPO), ((), "", ""))
        self.assertFalse(module.is_owner("anyone"))
        self.assertFalse(module.is_dot("anyone"))
        self.assertFalse(module.is_dot(""))
        module = self.fresh({"OWNER_LOGINS": " a-one , B-Two ,", "DOT_LOGIN": " Dot-X ",
                             "LEDGER_REPO": " perpetua-labs/ledger-x "})
        self.assertEqual(module.OWNER_LOGINS, ("a-one", "B-Two"))
        self.assertEqual(module.DOT_LOGIN, "dot-x")
        self.assertTrue(module.is_dot("DOT-x"))
        self.assertTrue(module.is_owner("b-two"))
        self.assertEqual(module.STOP_REPOS, ("perpetua-labs/dot-wake", "perpetua-labs/ledger-x"))

    def test_missing_or_bad_ledger_repository_runs_nothing_and_is_red(self):
        for value in ("", "ledger-x", "other-org/ledger-x", "perpetua-labs/", "perpetua-labs/a/b",
                      "perpetua-labs/..", "Perpetua-Labs/Dot-Wake"):
            with self.subTest(value=value), mock.patch.object(reconcile, "LEDGER_REPO", value):
                api = FakeApi(StopTests.AGENT())
                lines = []
                code = reconcile.main([], out=lines.append, make_api=one_repo(api))
                self.assertEqual((code, api.calls), (1, []))
                self.assertEqual(len(lines), 1, lines)
                self.assertTrue(lines[0].startswith("error: repository secret LEDGER_REPO "), lines)
                self.assertTrue(lines[0].endswith(", cannot verify STOP, nothing reconciled"), lines)

    def test_missing_owner_logins_changes_no_label_and_writes_no_record(self):
        agent = body(created_by="agent", type_="bug")
        owner_go = body(created_by="owner", type_="bug")
        api = FakeApi([issue(1, ["clarify", "bug"], text=agent),
                       issue(2, ["go", "bug"], text=owner_go)])
        lines = []
        with mock.patch.object(reconcile, "OWNER_LOGINS", ()):
            code = reconcile.main([], out=lines.append, make_api=one_repo(api))
        self.assertEqual(code, 1)
        self.assertEqual([c for c in api.calls if c[0] in ("add", "remove", "comment")], [])
        self.assertIn("error: repository secret OWNER_LOGINS not set, no owner login known: no "
                      "label changed, no pass record written", lines)
        self.assertTrue(any(line.startswith("wake: ") for line in lines), lines)  # the wake still runs
        self.assertIn("errors=1", lines[-1])

    def test_missing_dot_login_gives_no_edit_wake_and_is_red(self):
        api = FakeApi([go_issue(5, "2026-12-21T11:59:00Z")], last={5: "someone"})
        wake = WakeApi((comment("bot", "2026-12-21T11:00:00Z"),))
        lines = []
        with mock.patch.object(reconcile, "DOT_LOGIN", ""):
            _, errors = reconcile.run(api, out=lines.append, wake_api=wake, now=NOW)
        self.assertEqual(errors, 1)
        self.assertEqual([c for c in wake.calls if c[0] == "comment"], [])
        self.assertIn("wake: error: repository secret DOT_LOGIN not set, no edit wake", lines)
        with mock.patch.object(reconcile, "DOT_LOGIN", ""):
            self.assertFalse(reconcile.lifted_by_agent(
                issue(9, [], text=body(created_by="agent"), author=""), {"Created by": "agent"}))

    def test_the_ledger_repository_never_reaches_the_log(self):
        self.assertEqual(reconcile.repo_label(LEDGER.upper()), "the ledger repository")
        self.assertEqual(reconcile.repo_label("perpetua-labs/dot-wake"), "perpetua-labs/dot-wake")
        self.assertEqual(reconcile.public_text("x repos/%s/y" % LEDGER.upper()), "x repos/<ledger>/y")
        api = reconcile.HttpApi(LEDGER, "t", reconcile.LEDGER_LOG_NAME)
        self.assertNotIn(LEDGER.rpartition("/")[2], api._where("repos/%s/contents/STOP" % LEDGER))


class PassBranchApiTests(unittest.TestCase):
    """The contents API calls of the pass record: reads at a ref, writes to a branch, and the
    branch made from main on first use (HttpApi and GhApi with their request fakes)."""

    SHA = "a" * 40

    def http(self, answers):
        api = reconcile.HttpApi("o/dot-wake", "t")
        calls = []

        def fake_call(method, path, payload=None):
            calls.append((method, path, payload))
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer, ""
        api._call = fake_call
        return api, calls

    def gh(self, answers):
        api = reconcile.GhApi("o/dot-wake")
        calls = []

        def fake_gh(args, payload=None, lines=False):
            calls.append((args, payload))
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        api._gh = fake_gh
        return api, calls

    def test_put_file_names_the_branch(self):
        api, calls = self.http([None, None])
        api.put_file("o/dot-wake", "state/x.json", "{}\n", "m", "s1", branch="reconcile-pass")
        api.put_file("o/dot-wake", "state/y.json", "{}\n", "m")
        self.assertEqual(calls[0][2]["branch"], "reconcile-pass")
        self.assertEqual(calls[0][2]["sha"], "s1")
        self.assertEqual(calls[1][2]["branch"], "main")
        gh, gcalls = self.gh([None])
        gh.put_file("o/dot-wake", "state/x.json", "{}\n", "m", branch="reconcile-pass")
        self.assertEqual(gcalls[0][1]["branch"], "reconcile-pass")

    def test_file_entry_reads_at_the_ref(self):
        content = {"encoding": "base64", "content": base64.b64encode(b"{}\n").decode(),
                   "sha": "s2"}
        api, calls = self.http([content, content])
        self.assertEqual(api.file_entry("o/dot-wake", "state/x.json", ref="reconcile-pass"),
                         ("{}\n", "s2"))
        api.file_entry("o/dot-wake", "state/x.json")
        self.assertEqual([c[1] for c in calls],
                         ["repos/o/dot-wake/contents/state/x.json?ref=reconcile-pass",
                          "repos/o/dot-wake/contents/state/x.json?ref=main"])
        gh, gcalls = self.gh([content])
        gh.file_entry("o/dot-wake", "state/x.json", ref="reconcile-pass")
        self.assertEqual(gcalls[0][0], ["repos/o/dot-wake/contents/state/x.json?ref=reconcile-pass"])

    def test_ensure_branch_existing_makes_nothing(self):
        for make in (self.http, self.gh):
            api, calls = make([{"ref": "refs/heads/reconcile-pass", "object": {"sha": self.SHA}}])
            self.assertFalse(api.ensure_branch("o/dot-wake", "reconcile-pass"))
            self.assertEqual(len(calls), 1)

    def test_ensure_branch_missing_is_made_from_main(self):
        missing = reconcile.ApiError("HTTP 404 on GET x", 404)
        main_ref = {"ref": "refs/heads/main", "object": {"sha": self.SHA}}
        api, calls = self.http([missing, main_ref, {"ref": "refs/heads/reconcile-pass"}])
        self.assertTrue(api.ensure_branch("o/dot-wake", "reconcile-pass"))
        self.assertEqual(calls, [
            ("GET", "repos/o/dot-wake/git/ref/heads/reconcile-pass", None),
            ("GET", "repos/o/dot-wake/git/ref/heads/main", None),
            ("POST", "repos/o/dot-wake/git/refs",
             {"ref": "refs/heads/reconcile-pass", "sha": self.SHA})])
        gh, gcalls = self.gh([missing, main_ref, {"ref": "refs/heads/reconcile-pass"}])
        self.assertTrue(gh.ensure_branch("o/dot-wake", "reconcile-pass"))
        self.assertEqual(gcalls[2], (["-X", "POST", "--input", "-", "repos/o/dot-wake/git/refs"],
                                     {"ref": "refs/heads/reconcile-pass", "sha": self.SHA}))

    def test_ensure_branch_other_error_or_bad_main_raises(self):
        api, calls = self.http([reconcile.ApiError("HTTP 500 on GET x", 500)])
        with self.assertRaises(reconcile.ApiError):
            api.ensure_branch("o/dot-wake", "reconcile-pass")
        self.assertEqual(len(calls), 1)
        missing = reconcile.ApiError("HTTP 404 on GET x", 404)
        for main_ref in ({"object": {"sha": "short"}}, {"object": None}, []):
            api, calls = self.http([missing, main_ref])
            with self.assertRaises(reconcile.ApiError):
                api.ensure_branch("o/dot-wake", "reconcile-pass")
            self.assertEqual(len(calls), 2)  # nothing created


if __name__ == "__main__":
    unittest.main()
