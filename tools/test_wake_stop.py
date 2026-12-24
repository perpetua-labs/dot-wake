"""Not-Aus probe for .github/workflows/wake.yml with a stubbed gh.

Runs the shell block of the step "Wake if due and record it" exactly as it stands in
the workflow, with a fake gh on PATH that answers the STOP lookups per case and records
every wake comment and state write. Needs bash, jq and base64 (present on the GitHub
runner). Run: python3 -m unittest discover -s tools -v
"""

import datetime
import os
import shutil
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
WAKE_YML = os.path.join(HERE, "..", ".github", "workflows", "wake.yml")
STEP_NAME = "- name: Wake if due and record it"

FAKE_GH = r"""#!/bin/bash
# Fake gh: logs calls, answers STOP lookups from FAKE_DOT / FAKE_STATE (200, 404, 500).
log="$FAKE_LOG"
path=$(printf '%s\n' "$@" | grep -m1 '^repos/')
case "$*" in
  *"-X PUT"*) echo "PUT" >> "$log"; echo '{}'; exit 0 ;;
esac
case "$path" in
  "repos/perpetua-labs/ledger-repo/contents?ref=main")
    st="${FAKE_STATE_ROOT:-200}"
    case "$st" in
      200) echo '[{"name":"README.md"}]'; exit 0 ;;
      404) echo "gh: Not Found (HTTP 404) $path" >&2; exit 1 ;;
      *) echo "gh: Server Error (HTTP 500) $path" >&2; exit 1 ;;
    esac ;;
  repos/perpetua-labs/ledger-repo/contents/STOP)
    st="$FAKE_STATE"; echo "STATE_READ token=${GH_TOKEN}" >> "$log" ;;
  */contents/STOP) st="$FAKE_DOT" ;;
  */contents/state/last-wake.json)
    if [ -n "$FAKE_LAST" ]; then
      body=$(printf '{"last_wake":"%s","source":"schedule","count":5}\n' "$FAKE_LAST" | base64 -w0)
      printf '{"sha":"abc","content":"%s"}\n' "$body"; exit 0
    fi
    echo 'gh: Not Found (HTTP 404)' >&2; exit 1 ;;
  */issues/1/comments) echo "COMMENT" >> "$log"; echo '{}'; exit 0 ;;
  *) echo 'unexpected call' >&2; exit 2 ;;
esac
case "$st" in
  200) echo '{"name":"STOP"}'; exit 0 ;;
  404) echo "gh: Not Found (HTTP 404) $path" >&2; exit 1 ;;
  *) echo "gh: Server Error (HTTP 500) $path" >&2; exit 1 ;;
esac
"""


def wake_script():
    """The run block of the wake step, dedented (stdlib only, no YAML parser)."""
    with open(WAKE_YML, encoding="utf-8") as fh:
        lines = fh.read().splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip() == STEP_NAME)
    run = next(i for i in range(start, len(lines)) if lines[i].strip() == "run: |")
    block = []
    indent = None
    for line in lines[run + 1:]:
        if line.strip() == "":
            block.append("")
            continue
        width = len(line) - len(line.lstrip())
        if indent is None:
            indent = width
        if width < indent:
            break
        block.append(line[indent:])
    return "\n".join(block) + "\n"


TOOLS = all(shutil.which(t) for t in ("bash", "jq", "base64"))


@unittest.skipUnless(TOOLS, "needs bash, jq and base64")
class WakeStopTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wake-stop-")
        self.addCleanup(shutil.rmtree, self.tmp)
        bindir = os.path.join(self.tmp, "bin")
        os.mkdir(bindir)
        gh = os.path.join(bindir, "gh")
        with open(gh, "w", encoding="utf-8") as fh:
            fh.write(FAKE_GH)
        os.chmod(gh, 0o755)
        self.script = os.path.join(self.tmp, "wake.sh")
        with open(self.script, "w", encoding="utf-8") as fh:
            fh.write(wake_script())
        self.log = os.path.join(self.tmp, "log.txt")
        self.path = bindir + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin")

    def run_case(self, event, dot, state, token="lib-token", state_root="200", last="",
                 ledger="perpetua-labs/ledger-repo"):
        open(self.log, "w").close()
        env = {
            "PATH": self.path, "FAKE_LOG": self.log, "FAKE_DOT": dot, "FAKE_STATE": state,
            "FAKE_STATE_ROOT": state_root, "FAKE_LAST": last,
            "REPO": "perpetua-labs/dot-wake", "LEDGER_REPO": ledger,
            "STATE_PATH": "state/last-wake.json", "WAKE_INTERVAL_MIN": "30",
            "WAKE_PR": "1", "EVENT": event,
            "GH_TOKEN": "workflow-token", "LIBRARY_TOKEN": token,
        }
        res = subprocess.run(["bash", self.script], env=env, capture_output=True,
                             text=True, check=False, timeout=30)
        with open(self.log, encoding="utf-8") as fh:
            calls = fh.read().splitlines()
        return res.returncode, res.stdout + res.stderr, calls

    def assert_no_wake(self, calls):
        self.assertNotIn("COMMENT", calls)
        self.assertNotIn("PUT", calls)

    def test_stop_in_ledger_stops_schedule(self):
        rc, out, calls = self.run_case("schedule", "404", "200")
        self.assertEqual(rc, 0)
        self.assertIn("stopped", out)
        self.assert_no_wake(calls)
        self.assertIn("STATE_READ token=lib-token", calls)  # ledger read with LIBRARY_TOKEN

    def test_stop_in_dot_wake_stops_schedule(self):
        rc, out, calls = self.run_case("schedule", "200", "404")
        self.assertEqual(rc, 0)
        self.assertIn("stopped", out)
        self.assert_no_wake(calls)

    def test_stop_stops_manual_dispatch(self):
        for dot, state in (("200", "404"), ("404", "200")):
            rc, out, calls = self.run_case("workflow_dispatch", dot, state)
            self.assertEqual(rc, 0, (dot, state))
            self.assertIn("stopped", out)
            self.assert_no_wake(calls)

    def test_no_stop_wakes_and_records(self):
        rc, out, calls = self.run_case("schedule", "404", "404")
        self.assertEqual(rc, 0, out)
        self.assertIn("wake comment posted", out)
        self.assertEqual(calls.count("COMMENT"), 1)
        self.assertEqual(calls.count("PUT"), 1)

    def test_unreadable_stop_fails_closed(self):
        for dot, state, token in (("404", "500", "lib-token"), ("500", "404", "lib-token"),
                                  ("404", "404", "")):
            rc, out, calls = self.run_case("schedule", dot, state, token)
            self.assertEqual(rc, 1, (dot, state, token))
            self.assertIn("cannot verify STOP", out)
            self.assert_no_wake(calls)

    def test_missing_or_bad_ledger_variable_fails_closed(self):
        # item 23 Q63: the ledger repository is the repository variable LEDGER_REPO; unset,
        # malformed or naming dot-wake itself it is an unreadable STOP (no wake, red)
        for ledger in ("", "ledger-repo", "other-org/ledger-repo", "perpetua-labs/a b",
                       "Perpetua-Labs/Dot-Wake"):
            rc, out, calls = self.run_case("schedule", "404", "404", ledger=ledger)
            self.assertEqual(rc, 1, ledger)
            self.assertIn("cannot verify STOP", out)
            self.assertIn("repository variable LEDGER_REPO not set or not perpetua-labs/NAME", out)
            self.assert_no_wake(calls)

    def test_the_log_never_names_the_ledger_repository(self):
        # the log is public: gh errors carry the path, the step writes <ledger> instead
        for state, root in (("500", "200"), ("404", "500"), ("404", "404"), ("200", "200")):
            rc, out, calls = self.run_case("schedule", "404", state, state_root=root)
            self.assertNotIn("ledger-repo", out, (state, root))
        rc, out, calls = self.run_case("schedule", "404", "500")
        self.assertIn("repos/<ledger>/contents/STOP", out)

    def test_404_without_proven_access_fails_closed(self):
        # 13-audit-5 A5-1: the private ledger repository answers 404 when the token lost access;
        # without the root listing as proof that 404 must not count as "no STOP"
        for root in ("404", "500"):
            rc, out, calls = self.run_case("schedule", "404", "404", state_root=root)
            self.assertEqual(rc, 1, root)
            self.assertIn("no read access proven", out)
            self.assert_no_wake(calls)

    # Owner rule "manual wakes ... at any time" (#16 entry 141): only the schedule waits for
    # the 30-minute interval; workflow_dispatch wakes even right after another wake.

    def recent(self, minutes):
        when = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=minutes)
        return when.strftime("%Y-%m-%dT%H:%M:%SZ")

    def test_schedule_within_interval_does_not_wake(self):
        rc, out, calls = self.run_case("schedule", "404", "404", last=self.recent(5))
        self.assertEqual(rc, 0, out)
        self.assertIn("not due (interval 30 min)", out)
        self.assert_no_wake(calls)

    def test_schedule_after_interval_wakes(self):
        rc, out, calls = self.run_case("schedule", "404", "404", last=self.recent(40))
        self.assertEqual(rc, 0, out)
        self.assertEqual((calls.count("COMMENT"), calls.count("PUT")), (1, 1))

    def test_manual_dispatch_within_interval_wakes(self):
        rc, out, calls = self.run_case("workflow_dispatch", "404", "404", last=self.recent(1))
        self.assertEqual(rc, 0, out)
        self.assertNotIn("not due", out)
        self.assertIn("wake comment posted", out)
        self.assertEqual((calls.count("COMMENT"), calls.count("PUT")), (1, 1))

    def test_manual_dispatch_still_honours_stop(self):
        rc, out, calls = self.run_case("workflow_dispatch", "200", "404", last=self.recent(1))
        self.assertEqual(rc, 0, out)
        self.assertIn("stopped", out)
        self.assert_no_wake(calls)

    def test_pr_comment_is_recorded_despite_stop_or_unreadable(self):
        for dot, state in (("404", "200"), ("500", "404")):
            rc, out, calls = self.run_case("issue_comment", dot, state)
            self.assertEqual(rc, 0, out)
            self.assertNotIn("COMMENT", calls)  # a PR comment is never answered with a wake
            self.assertEqual(calls.count("PUT"), 1)


if __name__ == "__main__":
    unittest.main()
