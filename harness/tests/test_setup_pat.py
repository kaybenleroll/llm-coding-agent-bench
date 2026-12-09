"""Tests for harness/tools/setup_pat. No network: a fake `curl` answers the API.

Tokens are made up at run time.
"""

import os
import random
import shutil
import stat
import string
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
TOOL = REPO / "harness" / "tools" / "setup_pat"

FAKE_CURL = """#!/usr/bin/env bash
cat > /dev/null
for last; do :; done
case "$last" in
  */user) echo '{"login": "someone"}' ;;
  */user/repos*) echo "$FAKE_REPOS" ;;
esac
"""


def fake_token(prefix="github_pat_"):
    rng = random.SystemRandom()
    return prefix + "".join(rng.choice(string.ascii_letters + string.digits) for _ in range(40))


class SetupPatTests(unittest.TestCase):
    def setUp(self):
        # Outside the repo, or the "inside a git repo" check would fire.
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        curl = self.bin / "curl"
        curl.write_text(FAKE_CURL)
        curl.chmod(0o755)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.token = fake_token()
        self.tfile = self.tmp / "tok"
        self.tfile.write_text(self.token + "\n")

    def run_tool(self, *args, home=None, repos='{"full_name": "kaybenleroll/llm-coding-agent-bench"}'):
        env = dict(os.environ, HOME=str(home or self.home), FAKE_REPOS=repos,
                   PATH=f"{self.bin}:{os.environ['PATH']}")
        return subprocess.run([str(TOOL), *args], capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, env=env)

    def assertNoToken(self, r, token=None):
        self.assertNotIn(token or self.token, r.stdout + r.stderr)

    def test_stores_with_modes_and_prints_no_token(self):
        r = self.run_tool("--token-file", str(self.tfile))
        self.assertEqual(r.returncode, 0, r.stderr)
        d = self.home / ".config" / "llm-coding-agent-bench"
        self.assertEqual(stat.S_IMODE(d.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((d / "token").stat().st_mode), 0o600)
        self.assertEqual((d / "token").read_text().strip(), self.token)
        self.assertNoToken(r)

    def test_warns_about_other_repos(self):
        r = self.run_tool("--token-file", str(self.tfile),
                          repos='{"full_name": "a/b"}, {"full_name": "kaybenleroll/llm-coding-agent-bench"}')
        self.assertEqual(r.returncode, 0)
        self.assertIn("a/b", r.stderr)
        self.assertNoToken(r)

    def test_refuses_path_inside_git_repo(self):
        home = self.tmp / "repohome"
        home.mkdir()
        subprocess.run(["git", "init", "-q", str(home)], check=True)
        r = self.run_tool("--token-file", str(self.tfile), home=home)
        self.assertEqual(r.returncode, 1)
        self.assertIn("git repository", r.stderr)
        self.assertFalse((home / ".config").exists())
        self.assertNoToken(r)

    def test_no_tty_without_token_file_fails(self):
        r = self.run_tool()
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse((self.home / ".config").exists())

    def test_wrong_prefix_rejected(self):
        bad = fake_token("ghp_")
        self.tfile.write_text(bad + "\n")
        r = self.run_tool("--token-file", str(self.tfile))
        self.assertEqual(r.returncode, 1)
        self.assertFalse((self.home / ".config").exists())
        self.assertNoToken(r, bad)


if __name__ == "__main__":
    unittest.main()
