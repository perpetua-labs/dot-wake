"""Identity guard: no personal identity in the public history of this repository.

Two checks over every commit reachable from HEAD:

1. Identities: author and committer e-mail of each commit must be one of ALLOWED_EMAILS
   (the neutral project identity and the known bots). Needs no secret.
2. Forbidden patterns: the extended regular expression in the environment variable
   IDENTITY_GUARD_PATTERNS (case-insensitive; in CI the repository secret of the same name)
   must not occur in author/committer names, commit messages, tracked paths or the contents
   of any tracked text file in any commit. The patterns are never written into this
   repository, and a hit is reported only as commit, field or path, never as the matched
   text (a secret is masked in the log only as a whole).

Without IDENTITY_GUARD_PATTERNS the pattern check is skipped, unless
IDENTITY_GUARD_REQUIRED=1 (CI on push), then it fails. A shallow clone cannot be checked:
skip locally, fail when required. Run: python3 -B -m unittest discover -s tools -p "test_*.py"
"""

import os
import re
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

ALLOWED_EMAILS = frozenset({
    "perpetua-labs@users.noreply.github.com",
    "371032095+perpetua-git@users.noreply.github.com",
    "41898282+github-actions[bot]@users.noreply.github.com",
    "370965874+perpetua-labs-admin[bot]@users.noreply.github.com",
    "noreply@github.com",  # committer of commits made through the GitHub web flow
})

REQUIRED = os.environ.get("IDENTITY_GUARD_REQUIRED", "") in ("1", "true")


def git(repo, *args):
    return subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True,
                          text=True, errors="replace").stdout


def is_shallow(repo):
    return git(repo, "rev-parse", "--is-shallow-repository").strip() == "true"


def identity_violations(repo, allowed=ALLOWED_EMAILS):
    """List of 'sha role' for commits whose author/committer e-mail is not allowed (the e-mail
    itself is not returned: a foreign one may name a person, and the CI log is public)."""
    out = []
    for line in git(repo, "log", "HEAD", "--format=%H%x09%ae%x09%ce").splitlines():
        sha, author, committer = line.split("\t")
        for role, email in (("author", author), ("committer", committer)):
            if email not in allowed:
                out.append(f"{sha[:12]} {role}")
    return out


def pattern_violations(repo, pattern):
    """List of 'sha field' or 'sha:path' hits of pattern; the matched text is never returned."""
    rx = re.compile(pattern, re.IGNORECASE)
    out = []
    log = git(repo, "log", "HEAD", "-z", "--format=%H%x1f%an%x1f%cn%x1f%B")
    for record in filter(None, log.split("\0")):
        sha, an, cn, body = record.split("\x1f", 3)
        if rx.search(an) or rx.search(cn):
            out.append(f"{sha[:12]} name")
        if rx.search(body):
            out.append(f"{sha[:12]} message")
    revs = git(repo, "rev-list", "HEAD").split()
    for i in range(0, len(revs), 200):
        batch = revs[i:i + 200]
        grep = subprocess.run(["git", "-C", repo, "grep", "-l", "-I", "-i", "-E", pattern, *batch, "--"],
                              capture_output=True, text=True, errors="replace")
        if grep.returncode not in (0, 1):
            raise RuntimeError("git grep failed: " + grep.stderr.strip()[:200])
        out.extend(f"{hit[:12]}:{hit.split(':', 1)[1]}" for hit in grep.stdout.splitlines())
        for sha in batch:
            names = git(repo, "ls-tree", "-r", "--name-only", sha).splitlines()
            out.extend(f"{sha[:12]}:{n} (path)" for n in names if rx.search(n))
    return out


class GuardLogicTests(unittest.TestCase):
    """The checks themselves, on a throwaway repository with made-up identities."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = self.tmp.name
        git(self.repo, "init", "-q")

    def tearDown(self):
        self.tmp.cleanup()

    def commit(self, name, email, message, filename, content):
        with open(os.path.join(self.repo, filename), "w", encoding="utf-8") as f:
            f.write(content)
        git(self.repo, "add", filename)
        env = dict(os.environ, GIT_AUTHOR_NAME=name, GIT_AUTHOR_EMAIL=email,
                   GIT_COMMITTER_NAME=name, GIT_COMMITTER_EMAIL=email)
        subprocess.run(["git", "-C", self.repo, "-c", "core.hooksPath=/dev/null", "commit", "-q", "-m", message], check=True, env=env,
                       capture_output=True)

    def test_neutral_history_is_clean(self):
        self.commit("perpetua-labs", "perpetua-labs@users.noreply.github.com", "init", "a.txt", "hello\n")
        self.assertEqual(identity_violations(self.repo), [])
        self.assertEqual(pattern_violations(self.repo, "zed-example"), [])

    def test_foreign_identity_and_old_content_are_found(self):
        self.commit("Zed Example", "1+zed-example@users.noreply.github.com", "init", "a.txt", "by zed-example\n")
        self.commit("perpetua-labs", "perpetua-labs@users.noreply.github.com", "Thanks Zed", "a.txt", "clean\n")
        ids = identity_violations(self.repo)
        self.assertEqual(len(ids), 2)
        self.assertTrue(all("zed" not in v.lower() for v in ids))
        hits = pattern_violations(self.repo, "zed")
        self.assertEqual(len([h for h in hits if h.endswith(" name")]), 1)
        self.assertEqual(len([h for h in hits if h.endswith(" message")]), 1)
        self.assertEqual(len([h for h in hits if h.endswith(":a.txt")]), 1)  # old tree only

    def test_hit_never_carries_the_matched_text(self):
        self.commit("perpetua-labs", "perpetua-labs@users.noreply.github.com", "init", "b.txt", "secretword\n")
        hits = pattern_violations(self.repo, "secretword")
        self.assertEqual(len(hits), 1)
        self.assertNotIn("secretword", hits[0])


class RepositoryGuardTests(unittest.TestCase):
    """This repository: must pass on the rewritten history (item 23, Q90)."""

    def setUp(self):
        if is_shallow(ROOT):
            if REQUIRED:
                self.fail("shallow clone: the guard needs the full history (checkout fetch-depth: 0)")
            self.skipTest("shallow clone")

    def test_only_allowed_identities(self):
        bad = identity_violations(ROOT)
        self.assertEqual(bad, [], f"{len(bad)} commit identities outside the allowed list, first: {bad[:10]}")

    def test_no_forbidden_pattern(self):
        pattern = os.environ.get("IDENTITY_GUARD_PATTERNS", "").strip()
        if not pattern:
            if REQUIRED:
                self.fail("IDENTITY_GUARD_PATTERNS is not set (repository secret)")
            self.skipTest("IDENTITY_GUARD_PATTERNS not set")
        bad = pattern_violations(ROOT, pattern)
        self.assertEqual(bad, [], f"{len(bad)} hits of a forbidden pattern, first: {bad[:10]}")


if __name__ == "__main__":
    unittest.main()
