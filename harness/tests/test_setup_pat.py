"""Tests for harness/tools/setup_pat. No network: a fake `curl` answers the API.

Tokens are made up at run time.
"""

import json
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
TOOLS = REPO / "harness" / "tools"
TOOL = TOOLS / "setup_pat"
SLUG = "kaybenleroll/llm-coding-agent-bench"

FAKE_CURL = """#!/usr/bin/env bash
cat > /dev/null
printf '%s\\n' "$@" >> "$CURL_ARGV_LOG"
[ -z "${FAKE_CURL_FAIL:-}" ] || exit 22
for last; do :; done
case "$last" in
  */user) echo '{"login": "someone"}' ;;
  */user/repos*'&page=1') echo "$FAKE_REPOS" ;;
  */user/repos*'&page=2') [ -n "${FAKE_REPOS_2+x}" ] || exit 22; echo "$FAKE_REPOS_2" ;;
  *) exit 22 ;;
esac
"""


def fake_token(prefix="github_pat_"):
    rng = random.SystemRandom()
    return prefix + "".join(rng.choice(string.ascii_letters + string.digits) for _ in range(40))


def repo_entry(name, private=True):
    return {"full_name": name, "private": private}


OWN = repo_entry(SLUG)
CLEAN = "no other non-public repository was listed"
NOT_RUN = "could not run in full"
WARNING = "WARNING: the token can reach other non-public repositories"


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

    def run_tool(self, *args, home=None, tool=TOOL, cwd=None, fail=False,
                 repos=json.dumps([OWN]), repos2=None):
        env = dict(os.environ, HOME=str(home or self.home), FAKE_REPOS=repos,
                   CURL_ARGV_LOG=str(self.tmp / "argv.log"),
                   PATH=f"{self.bin}:{os.environ['PATH']}")
        env.pop("FAKE_REPOS_2", None)
        if repos2 is not None:
            env["FAKE_REPOS_2"] = repos2
        if fail:
            env["FAKE_CURL_FAIL"] = "1"
        return subprocess.run([str(tool), *args], capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, env=env, cwd=cwd)

    def make_store(self, mode=0o600, dirmode=0o700, content=None):
        d = self.tmp / "store"
        d.mkdir(exist_ok=True)
        f = d / "token"
        f.write_text((content if content is not None else self.token) + "\n")
        f.chmod(mode)
        d.chmod(dirmode)
        return f

    def run_helper(self, stdin, tfile, op="get"):
        env = dict(os.environ, LLMCAB_TOKEN_FILE=str(tfile))
        return subprocess.run([str(TOOLS / "pat_credential_helper"), op], input=stdin,
                              capture_output=True, text=True, env=env)

    def make_repo(self, origin):
        """A copy of the tools inside a throwaway repo with the given origin."""
        repo = self.tmp / "repo"
        (repo / "harness" / "tools").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", origin], check=True)
        for n in ("setup_pat", "pat_credential_helper"):
            shutil.copy(TOOLS / n, repo / "harness" / "tools" / n)
        return repo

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

    def check_reach(self, repos, repos2=None):
        r = self.run_tool("--token-file", str(self.tfile), repos=repos, repos2=repos2)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNoToken(r)
        return r.stdout + r.stderr

    def full_page(self):
        return json.dumps([repo_entry(f"pub/r{i}", False) for i in range(100)])

    def test_only_public_others_is_clean(self):
        err = self.check_reach(json.dumps([OWN, repo_entry("a/pub", False)]))
        self.assertIn(CLEAN, err)
        self.assertIn("public repositories is not checked", err)
        self.assertNotIn("a/pub", err)
        self.assertNotIn(WARNING, err)
        self.assertNotIn(NOT_RUN, err)

    def test_warns_about_other_repos(self):
        err = self.check_reach(json.dumps([OWN, repo_entry("a/b"), repo_entry("a/pub", False)]))
        self.assertIn(WARNING, err)
        self.assertIn("a/b", err)
        self.assertNotIn("a/pub", err)
        self.assertNotIn(CLEAN, err)

    def test_missing_private_field_warns(self):
        err = self.check_reach(json.dumps([OWN, {"full_name": "a/unknown"}]))
        self.assertIn(WARNING, err)
        self.assertIn("a/unknown", err)
        self.assertNotIn(CLEAN, err)

    def test_private_repo_on_page_2_warns(self):
        err = self.check_reach(self.full_page(), json.dumps([repo_entry("a/second")]))
        self.assertIn(WARNING, err)
        self.assertIn("a/second", err)
        self.assertNotIn(CLEAN, err)
        self.assertNotIn(NOT_RUN, err)

    def test_failing_second_page_is_not_clean(self):
        err = self.check_reach(self.full_page())
        self.assertIn(NOT_RUN, err)
        self.assertNotIn(CLEAN, err)

    def test_garbage_reply_is_not_clean(self):
        for repos, repos2 in (("not json", None), ('{"full_name": "a/b"}', None),
                              (self.full_page(), "<html>")):
            err = self.check_reach(repos, repos2)
            self.assertIn(NOT_RUN, err)
            self.assertNotIn(CLEAN, err)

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

    def test_rejected_token_leaves_no_file_and_no_token_in_argv(self):
        r = self.run_tool("--token-file", str(self.tfile), fail=True)
        self.assertEqual(r.returncode, 1)
        self.assertFalse((self.home / ".config" / "llm-coding-agent-bench" / "token").exists())
        self.assertNoToken(r)
        self.assertNotIn(self.token, (self.tmp / "argv.log").read_text())

    def test_token_not_in_curl_argv_on_success(self):
        r = self.run_tool("--token-file", str(self.tfile))
        self.assertEqual(r.returncode, 0, r.stderr)
        argv = (self.tmp / "argv.log").read_text()
        self.assertNotIn(self.token, argv)
        self.assertIn("https://api.github.com/user", argv)

    def test_odd_characters_rejected(self):
        bad = self.token + '"\nurl = "http://evil.example'
        self.tfile.write_text(bad + "\n")
        r = self.run_tool("--token-file", str(self.tfile))
        self.assertEqual(r.returncode, 1)
        self.assertFalse((self.tmp / "argv.log").exists())
        self.assertFalse((self.home / ".config").exists())
        self.assertNoToken(r)

    def test_existing_wide_file_replaced_with_600(self):
        d = self.home / ".config" / "llm-coding-agent-bench"
        d.mkdir(parents=True)
        (d / "token").write_text("old\n")
        (d / "token").chmod(0o666)
        r = self.run_tool("--token-file", str(self.tfile))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(stat.S_IMODE((d / "token").stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(d.stat().st_mode), 0o700)
        self.assertEqual((d / "token").read_text().strip(), self.token)
        self.assertEqual([p.name for p in d.iterdir()], ["token"])

    def test_switch_remote_from_other_cwd(self):
        repo = self.make_repo(f"git@github.com:{SLUG}.git")
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        for _ in range(2):  # idempotent
            r = self.run_tool("--token-file", str(self.tfile), "--switch-remote", cwd=elsewhere,
                              tool=repo / "harness" / "tools" / "setup_pat")
            self.assertEqual(r.returncode, 0, r.stderr)
        url = subprocess.run(["git", "-C", str(repo), "remote", "get-url", "origin"],
                             capture_output=True, text=True).stdout.strip()
        self.assertEqual(url, f"https://github.com/{SLUG}.git")
        helper = subprocess.run(["git", "-C", str(repo), "config", "--local",
                                 "credential.https://github.com.helper"],
                                capture_output=True, text=True).stdout
        self.assertIn("pat_credential_helper", helper)
        self.assertNoToken(r)

    def test_switch_remote_refuses_foreign_repo(self):
        repo = self.make_repo("git@github.com:someone/else.git")
        r = self.run_tool("--token-file", str(self.tfile), "--switch-remote",
                          tool=repo / "harness" / "tools" / "setup_pat")
        self.assertEqual(r.returncode, 1)
        url = subprocess.run(["git", "-C", str(repo), "remote", "get-url", "origin"],
                             capture_output=True, text=True).stdout.strip()
        self.assertEqual(url, "git@github.com:someone/else.git")
        self.assertFalse((self.home / ".config").exists())
        self.assertNoToken(r)

    def test_helper_serves_only_https_github_get(self):
        f = self.make_store()
        ok = self.run_helper("protocol=https\nhost=github.com\n\n", f)
        self.assertIn(f"password={self.token}", ok.stdout)
        self.assertIn("username=x-access-token", ok.stdout)
        for stdin in ("protocol=http\nhost=github.com\n\n",
                      "host=github.com\n\n",
                      "protocol=https\nhost=evil.example\n\n",
                      "protocol=https\nhost=github.com.evil.example\n\n"):
            r = self.run_helper(stdin, f)
            self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""), stdin)
        for op in ("store", "erase"):
            r = self.run_helper("protocol=https\nhost=github.com\n\n", f, op=op)
            self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))

    def test_helper_silent_on_bad_store(self):
        stdin = "protocol=https\nhost=github.com\n\n"
        cases = [dict(mode=0o644), dict(mode=0o660), dict(dirmode=0o755), dict(content="")]
        for kw in cases + [None]:
            f = self.make_store(**kw) if kw else self.tmp / "nothing" / "token"
            r = self.run_helper(stdin, f)
            self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""), str(f))
        self.make_store()
        link = self.tmp / "link"
        link.symlink_to(self.tmp / "store" / "token")
        self.assertEqual(self.run_helper(stdin, link).stdout, "")
        (self.tmp / "isdir").mkdir(mode=0o700)
        self.assertEqual(self.run_helper(stdin, self.tmp / "isdir").stdout, "")

    def run_gh(self, tfile, *args):
        ghbin = self.tmp / "ghbin"
        ghbin.mkdir(exist_ok=True)
        gh = ghbin / "gh"
        gh.write_text('#!/usr/bin/env bash\nprintf \'%s\\n\' "$GH_TOKEN" "$@" > "$GH_OUT"\n')
        gh.chmod(0o755)
        env = dict(os.environ, LLMCAB_TOKEN_FILE=str(tfile), GH_OUT=str(self.tmp / "gh.out"),
                   PATH=f"{ghbin}:{os.environ['PATH']}")
        return subprocess.run([str(TOOLS / "gh_with_pat"), *args], capture_output=True,
                              text=True, env=env)

    def test_gh_with_pat_passes_token_and_args(self):
        r = self.run_gh(self.make_store(), "pr", "list")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.tmp / "gh.out").read_text().split("\n")[:3], [self.token, "pr", "list"])
        self.assertNoToken(r)

    def test_gh_with_pat_fails_closed(self):
        cases = [dict(mode=0o644), dict(dirmode=0o755), dict(content="")]
        for kw in cases + [None]:
            f = self.make_store(**kw) if kw else self.tmp / "nothing" / "token"
            r = self.run_gh(f, "pr", "list")
            self.assertNotEqual(r.returncode, 0, str(f))
            self.assertFalse((self.tmp / "gh.out").exists(), str(f))
            self.assertNoToken(r)
            self.assertTrue(r.stderr.strip())


if __name__ == "__main__":
    unittest.main()
