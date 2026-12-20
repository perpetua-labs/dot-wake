"""Tests for reconcile.py with a fake GitHub API. Run: python3 -m unittest discover -s tools -v"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import reconcile  # noqa: E402


def body(created_by="Marcel", type_="feature", priority="normal", **extra):
    fields = [
        ("Requirement (verbatim)", "secret owner text"),
        ("Success Criteria (= DoD)", "- [ ] x"),
        ("Created by", created_by),
        ("Parent", "none"),
        ("Type", type_),
        ("Priority", priority),
        ("Target repo", "core"),
        ("Model tier", "agent decides"),
        ("Owner gate", "none"),
        ("Implemented", "- (not started)"),
        ("Verify", "- tests: pending"),
        ("History", "- created"),
    ]
    return "\n\n".join("### %s\n\n%s" % (k, extra.get(k, v)) for k, v in fields)


def issue(number, labels=(), text=None, pr=False):
    item = {"number": number, "title": "TITLE-%d" % number,
            "labels": [{"name": n} for n in labels],
            "body": body() if text is None else text}
    if pr:
        item["pull_request"] = {}
    return item


class FakeApi:
    def __init__(self, issues, events=None):
        self.issues = issues
        self.ev = events or {}
        self.calls = []

    def open_issues(self):
        return self.issues

    def events(self, number):
        self.calls.append(("events", number))
        return self.ev.get(number, [])

    def add_labels(self, number, names):
        self.calls.append(("add", number, tuple(names)))

    def remove_label(self, number, name):
        self.calls.append(("remove", number, name))

    def comment(self, number, text):
        self.calls.append(("comment", number, text))


def labeled(name, ts):
    return {"event": "labeled", "label": {"name": name}, "created_at": ts}


class ParseTests(unittest.TestCase):
    def test_form_body_is_formatted(self):
        self.assertTrue(reconcile.is_formatted(reconcile.parse_sections(body())))

    def test_free_text_is_raw(self):
        self.assertFalse(reconcile.is_formatted(reconcile.parse_sections("fix the thing => go")))

    def test_no_response_is_empty(self):
        s = reconcile.parse_sections("### Parent\n\n_No response_\n")
        self.assertEqual(s["Parent"], "")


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

    def test_owner_issue_in_clarify_stays(self):
        actions, _ = self.plan(issue(6, ["clarify", "feature"]))
        self.assertEqual(actions, [])

    def test_owner_formatted_without_status_waits(self):
        actions, notes = self.plan(issue(7, ["feature"]))
        self.assertEqual(actions, [])
        self.assertTrue(any("GO judgement" in n for n in notes))

    def test_two_status_keep_latest(self):
        ev = [labeled("go", "2026-12-20T10:00:00Z"), labeled("blocked", "2026-12-20T11:00:00Z")]
        actions, _ = self.plan(issue(8, ["go", "blocked", "feature"]), ev)
        self.assertEqual(actions, [("remove", "go")])

    def test_agent_go_plus_newer_clarify_no_churn(self):
        ev = [labeled("go", "2026-12-20T10:00:00Z"), labeled("clarify", "2026-12-20T11:00:00Z")]
        text = body(created_by="agent")
        actions, _ = self.plan(issue(15, ["go", "clarify", "feature"], text=text), ev)
        self.assertEqual(actions, [("remove", "clarify")])

    def test_two_status_unknown_order_reported_not_fixed(self):
        actions, notes = self.plan(issue(9, ["go", "done", "feature"]), [])
        self.assertEqual(actions, [])
        self.assertTrue(any(n.startswith("VIOLATION") for n in notes))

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


class RunTests(unittest.TestCase):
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
            self.assertEqual(reconcile.main([]), 0)
        finally:
            if old is not None:
                os.environ["LIBRARY_TOKEN"] = old


if __name__ == "__main__":
    unittest.main()
