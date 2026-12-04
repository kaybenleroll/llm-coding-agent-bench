"""Tests for the pre-push hook and check_text.

Every word and left-out name here is invented. The tests push from throwaway
repositories under .scratch/ to local bare repositories, with real git and real
gitleaks.
"""

import bz2
import gzip
import hashlib
import io
import lzma
import os
import secrets
import shutil
import string
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
WORK = REPO / ".scratch" / "secret-check-tests"
TOOL_FILES = [".githooks/pre-push", ".githooks/install", ".githooks/check-hookspath",
              "harness/tools/secretcheck.py", "harness/tools/check_text"]

WORD = "zorblax"
LEFT_OUT = b"print('an invented left-out program')\nprint(1)\n"
WORDS_TEXT = "# invented\n\nzorblax\nre:quibble[-_ ]?fish\nre:fake\\.person@\n"
LEAVE_TEXT = ("# invented\n"
              f"sha256:{hashlib.sha256(LEFT_OUT).hexdigest()}\n"
              "name:phantom_helper.py\n"
              "path:fixtures/moon_cheese.py\n"
              "func:conjure_widgets\n")


def clean_env(**extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "GITLEAKS_"))}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
    env.update(extra)
    return env


def fake_token():
    """Something gitleaks reports, built at run time so this file stays clean."""
    alphabet = string.ascii_letters + string.digits
    return "gh" + "p_" + "".join(secrets.choice(alphabet) for _ in range(36))


def zip_bytes(members):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return out.getvalue()


def tar_bytes(members):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as archive:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return out.getvalue()


class Scratch(unittest.TestCase):
    def setUp(self):
        WORK.mkdir(parents=True, exist_ok=True)
        self.tmp = Path(tempfile.mkdtemp(dir=WORK))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.repo = self.tmp / "work"
        self.repo.mkdir()
        for name in TOOL_FILES:
            target = self.repo / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(REPO / name, target)
        self.write("private-words.local", WORDS_TEXT)
        self.write("leave-out.local", LEAVE_TEXT)

    def write(self, name, data):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data.encode() if isinstance(data, str) else data)
        return path


class HookCase(Scratch):
    def setUp(self):
        super().setUp()
        self.remote = self.tmp / "remote.git"
        self.git("init", "--quiet", "--bare", "-b", "main", str(self.remote), cwd=self.tmp)
        self.git("init", "--quiet", "-b", "main")
        self.git("config", "user.name", "Test Person")
        self.git("config", "user.email", "tester@example.invalid")
        self.assert_installs()
        self.git("config", "core.excludesFile", os.devnull)  # ignore the user's own rules
        self.git("remote", "add", "origin", str(self.remote))
        self.write(".gitignore", "*.local\n__pycache__/\n")
        self.commit({}, "start")
        self.assert_passes(self.push("main"))

    def git(self, *args, cwd=None, env=None, check=True):
        result = subprocess.run(["git", *args], cwd=cwd or self.repo, env=env or clean_env(),
                                capture_output=True)
        if check and result.returncode:
            self.fail(f"git {args[0]} failed: {result.stderr.decode(errors='replace')}")
        return result.stdout.decode(errors="replace").strip()

    def install(self, env=None, tree=None):
        script = (tree or self.repo) / ".githooks" / "install"
        result = subprocess.run([str(script)], cwd=self.tmp, env=env or clean_env(),
                                capture_output=True)
        return result.returncode, (result.stdout + result.stderr).decode(errors="replace")

    def assert_installs(self, env=None, tree=None):
        code, output = self.install(env, tree)
        self.assertEqual(code, 0, output)

    def commit(self, files, message="change", env=None):
        for name, data in files.items():
            self.write(name, data)
        self.git("add", "-A")
        if files:
            tracked = self.git("ls-files", "--", *files).splitlines()
            self.assertEqual(sorted(tracked), sorted(files), "a test file was not staged")
        self.git("commit", "--quiet", "--allow-empty", "-m", message, env=env)
        return self.git("rev-parse", "HEAD")

    def push(self, *args, env=None):
        result = subprocess.run(["git", "push", "origin", *args], cwd=self.repo,
                                env=env or clean_env(), capture_output=True)
        return result.returncode, result.stderr.decode(errors="replace")

    def remote_refs(self):
        return self.git("for-each-ref", "--format=%(refname) %(objectname)", cwd=self.remote)

    def assert_passes(self, result):
        code, output = result
        self.assertEqual(code, 0, output)
        self.assertNotIn("BLOCKED", output)

    def assert_blocked(self, refspecs, *fragments, env=None):
        before = self.remote_refs()
        code, output = self.push(*refspecs, env=env)
        self.assertNotEqual(code, 0, output)
        self.assertIn("pre-push: BLOCKED", output)
        for fragment in fragments:
            self.assertIn(fragment, output)
        self.assertEqual(self.remote_refs(), before, "the remote must not change")
        return output


class WordTests(HookCase):
    def test_clean_push_passes(self):
        self.commit({"notes.txt": "nothing private here\n"})
        self.assert_passes(self.push("main"))

    def test_planted_word_is_blocked_and_not_echoed(self):
        self.commit({"notes.txt": "first\nabout ZorBlax today\n"})
        output = self.assert_blocked(["main"], "private word", "line 3", "notes.txt, line 2")
        self.assertNotIn(WORD, output.lower())

    def test_whole_word_and_regex_entries(self):
        self.commit({"a.txt": "zorblaxian and prezorblax\n"})
        self.assert_passes(self.push("main"))
        self.commit({"b.txt": "see zorblax_report\n"})
        self.assert_blocked(["main"], "line 3")
        self.git("reset", "--quiet", "--hard", "HEAD~1")
        self.commit({"c.txt": "a QuibbleFish\n"})
        self.assert_blocked(["main"], "line 4")

    def test_added_in_one_commit_and_removed_in_the_next(self):
        bad = self.commit({"notes.txt": "zorblax\n"})
        self.commit({"notes.txt": "clean\n"})
        self.assert_blocked(["main"], bad[:12])

    def test_word_only_in_commit_message(self):
        self.commit({"notes.txt": "clean\n"}, "tidy\n\nfor zorblax")
        output = self.assert_blocked(["main"], "message, author or committer")
        self.assertNotIn(WORD, output)

    def test_author_email_on_the_list(self):
        env = clean_env(GIT_AUTHOR_EMAIL="fake.person@example.invalid")
        self.commit({"notes.txt": "clean\n"}, env=env)
        self.assert_blocked(["main"], "author or committer", "line 5")

    def test_committer_email_on_the_list(self):
        env = clean_env(GIT_COMMITTER_EMAIL="fake.person@example.invalid")
        self.commit({"notes.txt": "clean\n"}, env=env)
        self.assert_blocked(["main"], "author or committer")

    def test_content_introduced_only_by_a_merge_resolution(self):
        self.commit({"f.txt": "base\n"})
        self.git("checkout", "--quiet", "-b", "side")
        self.commit({"f.txt": "side\n"})
        self.git("checkout", "--quiet", "main")
        self.commit({"f.txt": "main\n"})
        self.assert_passes(self.push("main", "side"))
        self.git("merge", "--quiet", "side", check=False)
        merge = self.commit({"f.txt": "resolved zorblax\n"}, "merge side")
        self.assertEqual(len(self.git("rev-list", "--parents", "-n1", merge).split()), 3)
        self.assert_blocked(["main"], merge[:12])

    def test_binary_file(self):
        self.commit({"blob.bin": b"\x00\x01\x02\xff zorblax \x00\xfe"})
        self.assert_blocked(["main"], "blob.bin")

    def test_utf16_file(self):
        self.commit({"wide.txt": "hello zorblax\r\n".encode("utf-16")})
        self.assert_blocked(["main"], "wide.txt")
        self.git("reset", "--quiet", "--hard", "HEAD~1")
        self.commit({"wide.txt": "hello zorblax\r\n".encode("utf-16-le")})
        self.assert_blocked(["main"], "wide.txt")

    def test_word_in_a_file_path(self):
        self.commit({"zorblax-dir/readme.txt": "clean\n"})
        output = self.assert_blocked(["main"], "path in commit", "[redacted]")
        self.assertNotIn(WORD, output.split("failed to push")[0])

    def test_word_in_a_symlink_target(self):
        os.symlink("/srv/zorblax/data", self.repo / "link")
        self.commit({})
        self.assert_blocked(["main"], "file link")

    def test_submodule_path(self):
        head = self.git("rev-parse", "HEAD")
        self.git("update-index", "--add", "--cacheinfo", f"160000,{head},zorblax_module")
        self.git("commit", "--quiet", "-m", "add module")
        self.assert_blocked(["main"], "path in commit")

    def test_list_file_forced_into_a_commit(self):
        self.git("add", "-f", "leave-out.local")
        self.git("commit", "--quiet", "-m", "oops")
        self.assert_blocked(["main"], "private list file")

    def test_replace_ref_does_not_hide_content(self):
        base = self.git("rev-parse", "HEAD")
        bad = self.commit({"notes.txt": "zorblax\n"})
        tree = self.git("rev-parse", base + "^{tree}")
        harmless = self.git("commit-tree", tree, "-p", base, "-m", "harmless")
        self.git("replace", bad, harmless)
        self.assert_blocked(["main"], "private word")


class RefTests(HookCase):
    def test_new_branch_checks_its_commits(self):
        self.git("checkout", "--quiet", "-b", "topic")
        self.commit({"notes.txt": "zorblax\n"})
        self.commit({"notes.txt": "clean\n"})
        self.assert_blocked(["topic"], "private word")

    def test_new_clean_branch_passes(self):
        self.git("checkout", "--quiet", "-b", "topic")
        self.commit({"notes.txt": "clean\n"})
        self.assert_passes(self.push("topic"))

    def test_word_in_branch_name(self):
        self.git("branch", "fix-zorblax")
        output = self.assert_blocked(["fix-zorblax"], "name of pushed ref")
        self.assertNotIn(WORD, output.split("failed to push")[0])

    def test_branch_delete_passes_even_for_a_listed_name(self):
        self.git("push", "--quiet", "--no-verify", "origin", "main:refs/heads/zorblax")
        self.assert_passes(self.push(":zorblax"))
        self.assertNotIn(WORD, self.remote_refs())

    def test_branch_delete_still_needs_the_lists(self):
        self.assert_passes(self.push("main:refs/heads/old"))
        (self.repo / "private-words.local").unlink()
        self.assert_blocked([":old"], "private-words.local is missing")

    def test_clean_tags_pass(self):
        self.git("tag", "v1")
        self.git("tag", "-a", "v2", "-m", "second release")
        self.assert_passes(self.push("v1", "v2"))

    def test_lightweight_tag_name(self):
        self.git("tag", "zorblax-v1")
        self.assert_blocked(["zorblax-v1"], "name of pushed ref")

    def test_annotated_tag_message(self):
        self.git("tag", "-a", "v1", "-m", "release for zorblax")
        self.assert_blocked(["v1"], "annotated tag")

    def test_tagger_identity(self):
        env = clean_env(GIT_COMMITTER_EMAIL="fake.person@example.invalid")
        self.git("tag", "-a", "v1", "-m", "release", env=env)
        self.assert_blocked(["v1"], "annotated tag")

    def test_tag_of_a_tag(self):
        self.git("tag", "-a", "inner", "-m", "zorblax")
        self.git("tag", "-a", "outer", "-m", "clean", "inner")
        self.git("tag", "-d", "inner")
        self.assert_blocked(["outer"], "annotated tag")

    def test_tag_of_a_blob_and_of_a_tree(self):
        self.write("loose.txt", "zorblax\n")
        blob = self.git("hash-object", "-w", "loose.txt")
        self.git("tag", "blobtag", blob)
        self.assert_blocked(["blobtag"], "tagged blob")
        self.git("add", "loose.txt")
        tree = self.git("write-tree")
        self.git("tag", "treetag", tree)
        self.assert_blocked(["treetag"], "tagged tree")

    def test_one_bad_ref_blocks_the_whole_push(self):
        self.git("branch", "fine")
        self.git("tag", "-a", "v1", "-m", "zorblax")
        self.assert_blocked(["fine", "v1"], "annotated tag")

    def _remote_moves_elsewhere(self):
        other = self.tmp / "other"
        self.git("clone", "--quiet", str(self.remote), str(other), cwd=self.tmp)
        self.git("-c", "user.name=Other", "-c", "user.email=other@example.invalid",
                 "commit", "--quiet", "--allow-empty", "-m", "elsewhere", cwd=other)
        self.git("push", "--quiet", "origin", "main", cwd=other)
        return self.git("rev-parse", "HEAD", cwd=other)

    def test_forced_push_over_an_unknown_remote_commit(self):
        unknown = self._remote_moves_elsewhere()
        self.assertNotEqual(self.git("cat-file", "-t", unknown, check=False), "commit")
        self.commit({"notes.txt": "zorblax\n"})
        self.commit({"notes.txt": "clean\n"})
        self.assert_blocked(["--force", "main"], "private word")

    def test_clean_forced_push_over_an_unknown_remote_commit(self):
        self._remote_moves_elsewhere()
        self.commit({"notes.txt": "clean\n"})
        self.assert_passes(self.push("--force", "main"))


class MissingCheckTests(HookCase):
    """The installed stub blocks any checkout that does not carry the check."""

    def assert_stub_blocks(self, *refspecs):
        self.assert_blocked(list(refspecs), "lacks the secret check")

    def test_clean_push_goes_through_the_stub(self):
        self.assertNotEqual(self.git("config", "--get", "core.hooksPath", check=False),
                            ".githooks")
        self.commit({"notes.txt": "clean\n"})
        code, output = self.push("main")
        self.assertEqual(code, 0, output)
        self.assertIn("secret check passed (1 commit(s)", output)

    def test_orphan_branch_without_the_check(self):
        self.git("checkout", "--quiet", "--orphan", "bare-topic")
        self.git("rm", "-r", "--quiet", "--force", ".")
        self.write("notes.txt", "zorblax\n")
        self.git("add", "notes.txt")
        self.git("commit", "--quiet", "-m", "alone")
        self.assertFalse((self.repo / ".githooks" / "pre-push").exists())
        self.assert_stub_blocks("bare-topic")

    def test_checkout_of_a_commit_without_the_check(self):
        self.git("checkout", "--quiet", "-b", "before")
        self.git("rm", "-r", "--quiet", ".githooks")
        self.git("commit", "--quiet", "-m", "a tree from before the check")
        old = self.git("rev-parse", "HEAD")
        self.git("checkout", "--quiet", "main")
        self.git("checkout", "--quiet", "--detach", old)
        self.assert_stub_blocks(f"{old}:refs/heads/old")
        self.assert_stub_blocks("main:refs/heads/other")
        self.git("checkout", "--quiet", "main")
        self.assert_passes(self.push("main:refs/heads/other"))
        self.git("checkout", "--quiet", "--detach", old)
        self.assert_stub_blocks(":other")

    def test_check_that_is_not_executable(self):
        self.commit({"notes.txt": "clean\n"})
        (self.repo / ".githooks" / "pre-push").chmod(0o644)
        self.assert_stub_blocks("main")

    def test_check_replaced_by_a_folder(self):
        self.commit({"notes.txt": "clean\n"})
        hook = self.repo / ".githooks" / "pre-push"
        hook.unlink()
        hook.mkdir()
        self.assert_stub_blocks("main")

    def test_arguments_input_and_status_pass_through(self):
        recorder = ('#!/bin/sh\nprintf "%s\\n" "$@" > seen.args\ncat > seen.input\n'
                    'exit 7\n')
        (self.repo / ".githooks" / "pre-push").write_text(recorder)
        head = self.git("rev-parse", "HEAD")
        code, output = self.push("main:refs/heads/copy")
        self.assertNotEqual(code, 0, output)
        self.assertEqual((self.repo / "seen.args").read_text(), f"origin\n{self.remote}\n")
        self.assertEqual((self.repo / "seen.input").read_text(),
                         f"refs/heads/main {head} refs/heads/copy {'0' * len(head)}\n")
        result = subprocess.run([str(self.repo / ".git" / "hooks" / "pre-push"), "a b", "c"],
                                cwd=self.repo, env=clean_env(), input=b"", capture_output=True)
        self.assertEqual(result.returncode, 7)
        self.assertEqual((self.repo / "seen.args").read_text(), "a b\nc\n")

    def test_push_from_a_bare_repository(self):
        bare = self.tmp / "mirror.git"
        self.git("clone", "--quiet", "--bare", str(self.remote), str(bare), cwd=self.tmp)
        shutil.copy2(self.repo / ".git" / "hooks" / "pre-push", bare / "hooks" / "pre-push")
        second = self.tmp / "second.git"
        self.git("init", "--quiet", "--bare", str(second), cwd=self.tmp)
        result = subprocess.run(["git", "push", str(second), "main"], cwd=bare,
                                env=clean_env(), capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no work tree", result.stderr.decode())
        self.assertEqual(self.git("for-each-ref", cwd=second), "")


class InstallTests(HookCase):
    def setUp(self):
        super().setUp()
        self.stub = self.repo / ".git" / "hooks" / "pre-push"
        self.installed = self.stub.read_bytes()

    def local_hooks_path(self):
        result = subprocess.run(["git", "config", "--local", "--get-all", "core.hooksPath"],
                                cwd=self.repo, env=clean_env(), capture_output=True)
        return result.stdout.decode().split("\n")[:-1]

    def assert_refused(self, fragment, env=None, tree=None):
        code, output = self.install(env, tree)
        self.assertNotEqual(code, 0, output)
        self.assertIn("NOT installed", output)
        self.assertIn(fragment, output)

    def assert_no_leftovers(self):
        self.assertEqual(list(self.stub.parent.glob("pre-push.new.*")), [])

    def test_running_again_changes_nothing(self):
        self.assert_installs()
        self.assert_installs()
        self.assertEqual(self.stub.read_bytes(), self.installed)
        self.assertTrue(os.access(self.stub, os.X_OK))
        self.assert_no_leftovers()

    def test_running_again_restores_the_executable_bit(self):
        self.stub.chmod(0o644)
        self.assert_installs()
        self.assertTrue(os.access(self.stub, os.X_OK))

    def test_earlier_install_method_is_replaced(self):
        self.stub.unlink()
        self.git("config", "core.hooksPath", ".githooks")
        self.assert_installs()
        self.assertEqual(self.local_hooks_path(), [])
        self.assertEqual(self.stub.read_bytes(), self.installed)

    def test_missing_hooks_folder_is_created(self):
        shutil.rmtree(self.stub.parent)
        self.assert_installs()
        self.assertEqual(self.stub.read_bytes(), self.installed)

    def test_other_local_hooks_path_is_refused(self):
        self.stub.unlink()
        for value in ("elsewhere", "", ".githooks/"):
            with self.subTest(value=value):
                self.git("config", "core.hooksPath", value)
                self.assert_refused("core.hooksPath is set")
                self.assertEqual(self.local_hooks_path(), [value])
                self.assertFalse(self.stub.exists())

    def test_global_hooks_path_is_refused_and_left_alone(self):
        self.stub.unlink()
        settings = self.tmp / "global-config"
        for value in ("/somewhere/hooks", ".githooks"):
            for own in (None, ".githooks"):
                with self.subTest(value=value, own=own):
                    text = f"[core]\n\thooksPath = {value}\n"
                    settings.write_text(text)
                    self.git("config", "--local", "--unset-all", "core.hooksPath", check=False)
                    if own:
                        self.git("config", "core.hooksPath", own)
                    self.assert_refused("core.hooksPath is set",
                                        env=clean_env(GIT_CONFIG_GLOBAL=str(settings)))
                    self.assertEqual(settings.read_text(), text)
                    self.assertEqual(self.local_hooks_path(), [own] if own else [])
                    self.assertFalse(self.stub.exists())

    def test_hooks_path_from_an_included_file_is_refused(self):
        included = self.tmp / "extra-config"
        included.write_text("[core]\n\thooksPath = .githooks\n")
        self.git("config", "include.path", str(included))
        self.assert_refused("core.hooksPath is set")

    def test_different_hook_is_not_overwritten(self):
        for old_method in (False, True):
            with self.subTest(old_method=old_method):
                self.stub.write_text("#!/bin/sh\nexit 0\n")
                if old_method:
                    self.git("config", "core.hooksPath", ".githooks")
                self.assert_refused("a different pre-push hook")
                self.assertEqual(self.stub.read_text(), "#!/bin/sh\nexit 0\n")
                self.assertEqual(self.local_hooks_path(), [".githooks"] if old_method else [])
                self.assert_no_leftovers()

    def test_edited_stub_and_linked_hook_are_not_overwritten(self):
        self.stub.write_bytes(self.installed + b"# mine\n")
        self.assert_refused("a different pre-push hook")
        self.stub.unlink()
        target = self.tmp / "shared-hook"
        target.write_bytes(self.installed)
        os.symlink(target, self.stub)
        self.assert_refused("a different pre-push hook")
        self.assertTrue(self.stub.is_symlink())

    def test_failure_to_write_keeps_the_earlier_install(self):
        self.stub.unlink()
        self.git("config", "core.hooksPath", ".githooks")
        self.stub.parent.chmod(0o555)
        self.addCleanup(self.stub.parent.chmod, 0o755)
        self.assert_refused("cannot write")
        self.assertEqual(self.local_hooks_path(), [".githooks"])

    def test_tracked_check_must_be_there(self):
        self.stub.unlink()
        (self.repo / ".githooks" / "pre-push").chmod(0o644)
        self.assert_refused("missing or not executable")
        self.assertFalse(self.stub.exists())

    def test_bare_repository_is_refused(self):
        bare = self.tmp / "bare.git"
        self.git("init", "--quiet", "--bare", str(bare), cwd=self.tmp)
        shutil.copytree(self.repo / ".githooks", bare / ".githooks")
        self.assert_refused("bare repository", tree=bare)
        self.assert_refused("bare repository", env=clean_env(GIT_DIR=str(bare)))
        self.assertFalse((bare / "hooks" / "pre-push").exists())

    def test_copy_that_is_not_at_the_top_of_a_work_tree_is_refused(self):
        outer = self.tmp / "outer"
        self.git("init", "--quiet", str(outer), cwd=self.tmp)
        shutil.copytree(self.repo / ".githooks", outer / "unpacked" / ".githooks")
        self.assert_refused("not in .githooks at the top", tree=outer / "unpacked")
        self.assertFalse((outer / ".git" / "hooks" / "pre-push").exists())

    def test_install_from_a_linked_worktree(self):
        self.stub.unlink()
        linked = self.tmp / "linked"
        self.git("worktree", "add", "--quiet", "-b", "topic", str(linked))
        self.assert_installs(tree=linked)
        self.assertEqual(self.stub.read_bytes(), self.installed)
        self.assert_installs()


class HiddenHooksPathTests(HookCase):
    """A core.hooksPath that the installing work tree does not see right now."""

    def setUp(self):
        super().setUp()
        self.stub = self.repo / ".git" / "hooks" / "pre-push"
        self.stub.unlink()
        self.setting = "[core]\n\thooksPath = /nowhere/hooks\n"

    def assert_refused(self, *fragments, env=None, tree=None):
        code, output = self.install(env, tree)
        self.assertNotEqual(code, 0, output)
        for fragment in ("NOT installed", *fragments):
            self.assertIn(fragment, output)
        self.assertFalse(self.stub.exists())

    def linked(self, branch="topic"):
        tree = self.tmp / branch.replace("/", "-")
        self.git("worktree", "add", "--quiet", "-b", branch, str(tree))
        return tree

    def condition(self, target, condition="onbranch:exp/**"):
        self.git("config", f"includeIf.{condition}.path", str(target))

    def test_set_in_another_work_tree(self):
        tree = self.linked()
        self.git("config", "extensions.worktreeConfig", "true")
        for value in ("/nowhere/hooks", ".githooks"):
            with self.subTest(value=value):
                self.git("config", "--worktree", "core.hooksPath", value, cwd=tree)
                self.assert_refused("core.hooksPath is set for the work tree")

    def test_set_in_the_main_work_tree_and_installed_from_a_linked_one(self):
        tree = self.linked()
        self.git("config", "extensions.worktreeConfig", "true")
        self.git("config", "--worktree", "core.hooksPath", "/nowhere/hooks")
        self.assert_refused("core.hooksPath is set for the work tree", tree=tree)

    def test_work_tree_config_without_it_passes(self):
        tree = self.linked()
        self.git("config", "extensions.worktreeConfig", "true")
        self.git("config", "--worktree", "core.autocrlf", "false", cwd=tree)
        self.assert_installs()

    def test_earlier_install_method_with_linked_work_trees(self):
        tree = self.linked()
        self.git("config", "core.hooksPath", ".githooks")
        self.assert_installs(tree=tree)
        self.assertEqual(self.git("config", "--get", "core.hooksPath", check=False), "")

    def test_work_tree_whose_folder_is_missing(self):
        tree = self.linked()
        shutil.rmtree(tree)
        self.assert_refused("folder of a work tree is missing")
        self.git("worktree", "prune")
        self.assert_installs()

    def test_behind_a_branch_condition_that_does_not_hold_now(self):
        included = self.tmp / "extra-config"
        included.write_text(self.setting)
        self.condition(included)
        self.git("config", "core.hooksPath", ".githooks")
        code, output = self.install()
        self.assertNotEqual(code, 0, output)
        self.assertIn("set in an included file", output)
        self.assertFalse(self.stub.exists())
        self.assertEqual(self.git("config", "--local", "--get", "core.hooksPath"), ".githooks")

    def test_relative_to_the_file_that_names_it_and_nested(self):
        (self.repo / ".git" / "extra").mkdir()
        (self.repo / ".git" / "extra" / "first").write_text("[include]\n\tpath = second\n")
        (self.repo / ".git" / "extra" / "second").write_text(self.setting)
        self.condition("extra/first")
        self.assert_refused("set in an included file", "extra/second")

    def test_condition_inside_a_conditional_file(self):
        (self.tmp / "inner").write_text(self.setting)
        (self.tmp / "outer").write_text('[includeIf "onbranch:never"]\n\tpath = inner\n')
        self.condition(self.tmp / "outer")
        self.assert_refused("set in an included file", "inner")

    def test_home_relative_target_of_a_global_condition(self):
        home = self.tmp / "home"
        home.mkdir()
        (home / "elsewhere").write_text(self.setting)
        settings = home / "settings"
        for target in ("~/elsewhere", "elsewhere"):
            with self.subTest(target=target):
                settings.write_text(f'[includeIf "gitdir:/nowhere/"]\n\tpath = {target}\n')
                env = clean_env(HOME=str(home), GIT_CONFIG_GLOBAL=str(settings))
                self.assert_refused("set in an included file", "home/elsewhere", env=env)

    def test_conditional_files_without_it_pass(self):
        (self.tmp / "harmless").write_text("[core]\n\tautocrlf = false\n"
                                           "[include]\n\tpath = harmless\n")
        self.condition(self.tmp / "harmless")
        self.assert_installs()

    def test_missing_target_is_noted(self):
        self.condition(self.tmp / "not-there")
        code, output = self.install()
        self.assertEqual(code, 0, output)
        self.assertIn("note: named by an include but not there", output)

    def test_target_that_cannot_be_checked(self):
        folder, garbled, locked = (self.tmp / n for n in ("folder", "garbled", "locked"))
        folder.mkdir()
        garbled.write_text("[core\n")
        locked.write_text("")
        locked.chmod(0)
        for target in (folder, garbled, locked):
            with self.subTest(target=target.name):
                self.condition(target)
                self.assert_refused("cannot check", target.name)


class BareRepositoryWorktreeTests(HookCase):
    def test_no_list_is_borrowed_from_beside_a_bare_repository(self):
        holder = self.tmp / "holder"
        holder.mkdir()
        bare, tree = holder / "project.git", holder / "tree"
        self.git("clone", "--quiet", "--bare", str(self.repo), str(bare), cwd=self.tmp)
        self.git("worktree", "add", "--quiet", "-b", "topic", str(tree), cwd=bare)
        for name in ("private-words.local", "leave-out.local"):
            shutil.copy2(self.repo / name, holder / name)
        self.repo, self.remote = tree, self.tmp / "dest.git"
        self.git("init", "--quiet", "--bare", str(self.remote), cwd=self.tmp)
        self.git("remote", "set-url", "origin", str(self.remote))
        self.git("config", "core.excludesFile", os.devnull)
        self.git("config", "user.name", "Test Person")
        self.git("config", "user.email", "tester@example.invalid")
        self.assert_installs()
        self.commit({"notes.txt": "clean\n"})
        self.assert_blocked(["topic"], "private-words.local is missing")


class RecheckRecipeTests(HookCase):
    """The commands in the maintainer note, run as written."""

    def recipe(self):
        note = (REPO / ".githooks" / "README.md").read_text()
        section = note.split("## Recheck all history", 1)[1].split("\n## ", 1)[0]
        commands = [line[4:] for line in section.split("\n") if line.startswith("    ")]
        self.assertTrue(commands)
        return "set -e\n" + "\n".join(commands)

    def run_recipe(self):
        result = subprocess.run(["sh", "-c", self.recipe()], cwd=self.repo, env=clean_env(),
                                capture_output=True)
        return result.returncode, result.stderr.decode(errors="replace")

    def setUp(self):
        super().setUp()
        # Three pieces of published history: on a branch, under only a tag,
        # and on a branch this clone holds only as a remote-tracking ref.
        self.git("checkout", "--quiet", "-b", "side")
        self.tagged = self.commit({"old.txt": "vintage\n"})
        self.git("tag", "-a", "v1", "-m", "release")
        self.git("reset", "--quiet", "--hard", "main")
        self.remote_only = self.commit({"tool.py": "old_widget()\n"})
        self.assert_passes(self.push("main", "side", "v1"))
        self.git("checkout", "--quiet", "main")
        self.git("branch", "--quiet", "-D", "side")
        self.commit({"notes.txt": "clean\n"})
        self.assert_passes(self.push("main"))

    def test_clean_history_passes_and_all_of_it_is_checked(self):
        total = self.git("rev-list", "--count", "--all")
        for _ in range(2):  # a second run must not skip anything
            code, output = self.run_recipe()
            self.assertEqual(code, 0, output)
            self.assertIn(f"secret check passed ({total} commit(s)", output)

    def test_terms_added_to_either_list_are_found(self):
        self.write("private-words.local", WORDS_TEXT + "vintage\n")
        self.write("leave-out.local", LEAVE_TEXT + "func:old_widget\n")
        code, output = self.run_recipe()
        self.assertNotEqual(code, 0, output)
        self.assertIn(f"private word (private-words.local line 6): commit {self.tagged[:12]}", output)
        self.assertIn(f"commit {self.remote_only[:12]}, file tool.py", output)


class RootAndListTests(HookCase):
    def test_root_commit_of_an_unrelated_branch(self):
        self.git("checkout", "--quiet", "--orphan", "unrelated")
        root = self.commit({"notes.txt": "zorblax\n"}, "fresh start")
        self.assertEqual(len(self.git("rev-list", "--parents", "-n1", root).split()), 1)
        self.assert_blocked(["unrelated"], "file notes.txt")

    def test_word_list_saved_with_a_byte_order_mark(self):
        self.write("private-words.local", b"\xef\xbb\xbf" + WORD.encode() + b"\n")
        self.commit({"notes.txt": "zorblax\n"})
        self.assert_blocked(["main"], "private-words.local line 1")


class PublishedHistoryTests(HookCase):
    """History the destination already has is not rechecked; any doubt rechecks it."""

    def setUp(self):
        super().setUp()
        # "vintage" is published first and only later added to the list.
        self.published = self.commit({"old.txt": "vintage\n"}, "published before the term")
        self.assert_passes(self.push("main"))
        self.write("private-words.local", WORDS_TEXT + "vintage\n")
        self.git("checkout", "--quiet", "-b", "topic")

    def test_new_branch_skips_what_the_destination_has(self):
        self.commit({"notes.txt": "clean\n"})
        self.assert_passes(self.push("topic"))

    def test_new_branch_still_checks_its_own_commits(self):
        bad = self.commit({"notes.txt": "zorblax\n"})
        output = self.assert_blocked(["topic"], bad[:12])
        self.assertNotIn(self.published[:12], output)

    def test_new_tag_on_published_history(self):
        self.git("tag", "-a", "v1", "-m", "release")
        self.assert_passes(self.push("v1"))

    def test_remote_with_no_refs_checks_everything(self):
        empty = self.tmp / "empty.git"
        self.git("init", "--quiet", "--bare", str(empty), cwd=self.tmp)
        self.git("remote", "set-url", "origin", str(empty))
        # The tracking refs still say the old remote has this history.
        self.assertIn("origin/main", self.git("branch", "-r"))
        self.remote = empty
        self.assert_blocked(["topic"], self.published[:12])

    def test_second_remote_gets_no_credit_for_the_first(self):
        second = self.tmp / "second.git"
        self.git("init", "--quiet", "--bare", str(second), cwd=self.tmp)
        self.git("remote", "add", "second", str(second))
        result = subprocess.run(["git", "push", "second", "topic"], cwd=self.repo,
                                env=clean_env(), capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(self.published[:12], result.stderr.decode())
        self.assertEqual(self.git("for-each-ref", cwd=second), "")

    def run_hook(self, url, env=None):
        """Run the hook itself for a new branch, as git would."""
        head = self.git("rev-parse", "HEAD")
        line = f"refs/heads/topic {head} refs/heads/topic {'0' * len(head)}\n"
        result = subprocess.run([str(self.repo / ".githooks/pre-push"), "origin", str(url)],
                                cwd=self.repo, env=env or clean_env(), input=line.encode(),
                                capture_output=True)
        return result.returncode, result.stderr.decode(errors="replace")

    def assert_rechecked(self, result):
        code, output = result
        self.assertEqual(code, 1, output)
        self.assertIn("could not ask the destination", output)
        self.assertIn(self.published[:12], output)

    def test_destination_that_cannot_be_asked(self):
        self.assert_passes(self.run_hook(self.remote))
        self.assert_rechecked(self.run_hook(self.tmp / "no-such.git"))

    def test_url_that_git_would_rewrite(self):
        elsewhere = self.tmp / "elsewhere.git"
        self.git("config", f"url.{self.remote}.insteadOf", str(elsewhere))
        self.assert_rechecked(self.run_hook(elsewhere))

    def test_url_that_git_would_read_as_an_option(self):
        # A git that would answer such a "URL" shows that it is never asked.
        script = ('if [ "$1" = ls-remote ]; then\n'
                  '  if [ "$2" = --get-url ]; then printf \'%s\\n\' "$3"\n'
                  f"  else printf '%s\\trefs/heads/main\\n' {self.published}; fi\n"
                  "  exit 0\nfi")
        folder = Path(tempfile.mkdtemp(dir=self.tmp))
        wrapper = folder / "git"
        wrapper.write_text(f'#!/bin/sh\n{script}\nexec "{shutil.which("git")}" "$@"\n')
        wrapper.chmod(0o755)
        env = clean_env(PATH=f"{folder}{os.pathsep}{os.environ['PATH']}")
        self.assert_passes(self.run_hook(self.remote, env))
        self.assert_rechecked(self.run_hook("--upload-pack=elsewhere", env))

    def test_remote_name_in_place_of_a_url(self):
        self.assert_rechecked(self.run_hook("origin"))

    def _fake_listing(self, script):
        """A git whose ls-remote answer is scripted; all else is real git."""
        folder = Path(tempfile.mkdtemp(dir=self.tmp))
        wrapper = folder / "git"
        wrapper.write_text("#!/bin/sh\n"
                           'if [ "$1" = ls-remote ] && [ "$2" = --quiet ]; then\n'
                           f"{script}\nfi\n"
                           f'exec "{shutil.which("git")}" "$@"\n')
        wrapper.chmod(0o755)
        return clean_env(PATH=f"{folder}{os.pathsep}{os.environ['PATH']}")

    def test_unexpected_answers(self):
        good = f"printf '%s\\trefs/heads/main\\n' {self.published}"
        self.assert_passes(self.run_hook(self.remote, self._fake_listing(good + "; exit 0")))
        cases = {
            "fails after answering": good + "; exit 128",
            "extra line": good + "; echo surprise; exit 0",
            "not an object id": good + "; printf 'main\\trefs/heads/x\\n'; exit 0",
            "cut short": f"printf '%s\\trefs/heads/main' {self.published}; exit 0",
        }
        for name, script in cases.items():
            with self.subTest(name=name):
                self.assert_rechecked(self.run_hook(self.remote, self._fake_listing(script)))

    def test_ids_not_held_here_are_ignored(self):
        unknown = "1" * len(self.published)
        script = f"printf '%s\\trefs/heads/other\\n' {unknown}; exit 0"
        code, output = self.run_hook(self.remote, self._fake_listing(script))
        self.assertEqual(code, 1, output)
        self.assertIn(self.published[:12], output)


class LinkedWorktreeTests(HookCase):
    def setUp(self):
        super().setUp()
        self.main = self.repo
        self.repo = self.tmp / "linked"
        self.git("worktree", "add", "--quiet", "-b", "topic", str(self.repo), cwd=self.main)
        self.assertFalse((self.repo / "private-words.local").exists())

    def test_worktree_without_the_check_is_blocked_while_main_has_it(self):
        self.git("rm", "-r", "--quiet", ".githooks")
        self.git("commit", "--quiet", "-m", "without the check")
        self.assertTrue((self.main / ".githooks" / "pre-push").exists())
        self.assert_blocked(["topic"], "lacks the secret check", "linked/.githooks")

    def test_lists_of_the_main_work_tree_are_used(self):
        self.commit({"notes.txt": "clean\n"})
        self.assert_passes(self.push("topic"))
        self.commit({"more.txt": "zorblax conjure_widgets\n"})
        self.assert_blocked(["topic"], "private word", "left-out function name")

    def test_missing_in_both(self):
        (self.main / "leave-out.local").unlink()
        self.commit({"notes.txt": "clean\n"})
        self.assert_blocked(["topic"], "leave-out.local is missing")

    def test_empty_in_the_main_work_tree(self):
        (self.main / "private-words.local").write_text("# none\n")
        self.commit({"notes.txt": "clean\n"})
        self.assert_blocked(["topic"], "private-words.local is empty")

    def test_own_list_that_is_empty_still_fails(self):
        self.commit({"notes.txt": "clean\n"})
        self.write("private-words.local", "")
        self.assert_blocked(["topic"], "private-words.local is empty")

    def test_own_list_that_is_a_dangling_link_still_fails(self):
        self.commit({"notes.txt": "clean\n"})
        os.symlink("nowhere", self.repo / "leave-out.local")
        self.assert_blocked(["topic"], "leave-out.local is missing")

    def test_own_list_comes_first(self):
        self.write("private-words.local", "banana\n")
        self.commit({"notes.txt": "banana\n"})
        self.assert_blocked(["topic"], "private-words.local line 1")

    def test_check_text_uses_the_main_work_tree_list(self):
        self.write("notes.txt", "zorblax\n")
        result = subprocess.run([str(self.repo / "harness/tools/check_text"), "notes.txt"],
                                cwd=self.repo, env=clean_env(), capture_output=True)
        self.assertEqual(result.returncode, 1, result.stderr.decode())


class LeaveOutTests(HookCase):
    def test_renamed_left_out_file_is_caught_by_content(self):
        self.commit({"innocent.txt": LEFT_OUT})
        self.assert_blocked(["main"], "left-out file content", "line 2")

    def test_content_with_other_line_endings(self):
        self.commit({"innocent.txt": LEFT_OUT.replace(b"\n", b"\r\n")})
        self.assert_blocked(["main"], "left-out file content")

    def test_left_out_file_name(self):
        self.commit({"deep/er/Phantom_Helper.py": "print(2)\n"})
        self.assert_blocked(["main"], "left-out file name", "line 3")

    def test_path_ending_entry(self):
        self.commit({"elsewhere/moon_cheese.py": "print(2)\n"})
        self.assert_passes(self.push("main"))
        self.commit({"x/fixtures/moon_cheese.py": "print(3)\n"})
        self.assert_blocked(["main"], "left-out file path", "line 4")

    def test_left_out_function_name_in_another_file(self):
        self.commit({"tool.py": "x = 1\ny = conjure_widgets(x)\n"})
        output = self.assert_blocked(["main"], "left-out function name", "tool.py, line 2")
        self.assertNotIn("conjure_widgets", output)

    def test_longer_identifiers_do_not_match(self):
        self.commit({"tool.py": "def conjure_widgets_safely():\n    pass\n"})
        self.assert_passes(self.push("main"))

    def test_left_out_file_added_then_removed(self):
        self.commit({"phantom_helper.py": "print(2)\n"})
        (self.repo / "phantom_helper.py").unlink()
        self.commit({})
        self.assert_blocked(["main"], "left-out file name")


class ArchiveTests(HookCase):
    def test_word_inside_a_zip(self):
        self.commit({"data.zip": zip_bytes({"a/b.txt": "zorblax " * 50})})
        self.assert_blocked(["main"], "data.zip!a/b.txt")

    def test_left_out_name_and_content_inside_a_tar_gz(self):
        inner = tar_bytes({"src/phantom_helper.py": b"print(2)\n", "src/other.txt": LEFT_OUT})
        self.commit({"data.tar.gz": gzip.compress(inner)})
        self.assert_blocked(["main"], "left-out file name", "left-out file content")

    def test_format_that_cannot_be_opened(self):
        self.commit({"data.bin": b"\x28\xb5\x2f\xfd" + b"\x00" * 20})
        self.assert_blocked(["main"], "cannot look inside zstd")

    def test_damaged_archive(self):
        self.commit({"data.gz": gzip.compress(b"hello " * 100)[:-6]})
        self.assert_blocked(["main"], "cannot read archive")


class FailClosedTests(HookCase):
    def _blocked_with_list(self, name, text, fragment):
        self.commit({"notes.txt": "clean\n"})
        path = self.repo / name
        if text is None:
            path.unlink()
        else:
            path.write_text(text)
        self.assert_blocked(["main"], fragment)

    def test_missing_word_list(self):
        self._blocked_with_list("private-words.local", None, "private-words.local is missing")

    def test_missing_leave_out_list(self):
        self._blocked_with_list("leave-out.local", None, "leave-out.local is missing")

    def test_empty_word_list(self):
        self._blocked_with_list("private-words.local", "", "private-words.local is empty")

    def test_word_list_with_only_comments(self):
        self._blocked_with_list("private-words.local", "# none\n\n", "private-words.local is empty")

    def test_empty_leave_out_list(self):
        self._blocked_with_list("leave-out.local", "\n", "leave-out.local is empty")

    def test_dangling_link_as_list(self):
        self.commit({"notes.txt": "clean\n"})
        path = self.repo / "private-words.local"
        path.unlink()
        os.symlink("nowhere/list", path)
        self.assert_blocked(["main"], "private-words.local is missing")

    def test_bad_regular_expression(self):
        self._blocked_with_list("private-words.local", "fine\nre:(\n", "line 2: bad regular")

    def test_regular_expression_matching_nothing_at_all(self):
        self._blocked_with_list("private-words.local", "re:x*\n", "matches empty text")

    def test_bad_leave_out_entry(self):
        self._blocked_with_list("leave-out.local", "sha256:abc\n", "line 1: not a valid entry")

    def test_unreadable_object(self):
        self.commit({"notes.txt": "soon to vanish\n"})
        blob = self.git("rev-parse", "HEAD:notes.txt")
        (self.repo / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
        self.assert_blocked(["main"], "git cat-file failed")

    def test_missing_shared_code(self):
        self.commit({"notes.txt": "clean\n"})
        (self.repo / "harness/tools/secretcheck.py").unlink()
        before = self.remote_refs()
        code, output = self.push("main")
        self.assertNotEqual(code, 0, output)
        self.assertEqual(self.remote_refs(), before)

    def test_no_scratch_folder_is_left_behind(self):
        self.commit({"notes.txt": "zorblax\n"})
        self.assert_blocked(["main"], "private word")
        self.assertEqual(list((self.repo / ".git").glob("secretcheck-*")), [])


class GitleaksTests(HookCase):
    def test_secret_is_blocked_and_not_echoed(self):
        token = fake_token()
        self.commit({"settings.py": f'token = "{token}"\n'})
        output = self.assert_blocked(["main"], "gitleaks rule", "settings.py")
        self.assertNotIn(token, output)

    def test_secret_added_then_removed(self):
        self.commit({"settings.py": f'token = "{fake_token()}"\n'})
        self.commit({"settings.py": "token = None\n"})
        self.assert_blocked(["main"], "gitleaks rule")

    def test_secret_in_commit_message(self):
        self.commit({}, f"use token {fake_token()}")
        self.assert_blocked(["main"], "gitleaks rule", "message")

    def test_secret_in_files_gitleaks_would_normally_skip(self):
        line = f'token = "{fake_token()}"\n'.encode()
        for name, data in (("picture.png", line), ("program", b"\x7fELF\x02\x01\x01\x00" + line),
                           ("package-lock.json", line), ("data.zip", zip_bytes({"s.txt": line}))):
            with self.subTest(name=name):
                self.commit({name: data})
                self.assert_blocked(["main"], "gitleaks rule", name)
                self.git("reset", "--quiet", "--hard", "HEAD~1")

    def test_rule_that_looks_only_at_the_file_name(self):
        self.commit({"certs/server.p12": b"\x30\x82" + bytes(range(256))})
        self.assert_blocked(["main"], "gitleaks rule pkcs12-file", "certs/server.p12")

    def test_allow_comments_and_repository_settings_are_ignored(self):
        self.commit({"settings.py": f'token = "{fake_token()}"  # gitleaks:allow\n',
                     ".gitleaks.toml": "[allowlist]\npaths = ['''.*''']\n"})
        self.assert_blocked(["main"], "gitleaks rule")

    def _stub_path(self, script):
        folder = self.tmp / "stub"
        folder.mkdir()
        stub = folder / "gitleaks"
        stub.write_text("#!/bin/sh\n" + script)
        stub.chmod(0o755)
        return clean_env(PATH=f"{folder}{os.pathsep}{os.environ['PATH']}")

    def test_gitleaks_not_available(self):
        folder = self.tmp / "bin"
        folder.mkdir()
        os.symlink(shutil.which("git"), folder / "git")
        os.symlink(sys.executable, folder / "python3")
        self.commit({"notes.txt": "clean\n"})
        self.assert_blocked(["main"], "gitleaks is not available", env=clean_env(PATH=str(folder)))

    def test_gitleaks_error(self):
        env = self._stub_path('[ "$1" = version ] && exit 0\nexit 1\n')
        self.commit({"notes.txt": "clean\n"})
        self.assert_blocked(["main"], "gitleaks failed", env=env)

    def test_gitleaks_that_scans_nothing(self):
        env = self._stub_path('[ "$1" = version ] && exit 0\n'
                              'while [ $# -gt 0 ]; do\n'
                              '  [ "$1" = --report-path ] && echo "[]" > "$2"\n'
                              '  shift\ndone\nexit 0\n')
        self.commit({"notes.txt": "clean\n"})
        self.assert_blocked(["main"], "planted test token", env=env)


class CheckTextTests(Scratch):
    def run_tool(self, *args):
        result = subprocess.run([str(self.repo / "harness/tools/check_text"), *map(str, args)],
                                cwd=self.tmp, env=clean_env(), capture_output=True)
        return result.returncode, (result.stdout + result.stderr).decode(errors="replace")

    def expect(self, target, status, *fragments):
        code, output = self.run_tool(target)
        self.assertEqual(code, status, output)
        for fragment in fragments:
            self.assertIn(fragment, output)
        return output

    def put(self, name, data):
        path = self.tmp / "in" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data.encode() if isinstance(data, str) else data)
        return path

    def test_clean_file_and_folder(self):
        self.expect(self.put("a.txt", "clean\n"), 0, "no private words in 1 file")
        self.put("sub/b.txt", "also clean\n")
        self.expect(self.tmp / "in", 0, "in 2 file")

    def test_word_in_a_file_is_not_echoed(self):
        output = self.expect(self.put("a.txt", "x\nZORBLAX\n"), 1, "a.txt, line 2")
        self.assertNotIn(WORD, output.lower())

    def test_word_deep_in_a_folder_and_in_names(self):
        self.put("s/t/u.txt", "zorblax\n")
        self.expect(self.tmp / "in", 1, "in/s/t/u.txt")
        self.put("clean/zorblax.txt", "x\n")
        self.expect(self.tmp / "in" / "clean", 1, "name clean/[redacted].txt")

    def test_empty_folder_name_with_a_word(self):
        self.put("a.txt", "clean\n")
        (self.tmp / "in" / "zorblax").mkdir()
        self.expect(self.tmp / "in", 1, "[redacted]")

    def test_one_bad_target_among_several(self):
        good, bad = self.put("good.txt", "clean\n"), self.put("bad.txt", "zorblax\n")
        code, output = self.run_tool(good, bad)
        self.assertEqual(code, 1, output)

    def test_archives_are_opened(self):
        text = b"hello zorblax\n" * 20
        cases = {
            "a.zip": zip_bytes({"n.txt": text}),
            "a.tar": tar_bytes({"n.txt": text}),
            "a.tar.gz": gzip.compress(tar_bytes({"n.txt": text})),
            "a.tar.bz2": bz2.compress(tar_bytes({"n.txt": text})),
            "a.tar.xz": lzma.compress(tar_bytes({"n.txt": text})),
            "nested.tgz": gzip.compress(tar_bytes({"in.zip": zip_bytes({"n.txt": text})})),
            "no-suffix": gzip.compress(text),
            "member-name.zip": zip_bytes({"zorblax.txt": b"clean"}),
        }
        for name, data in cases.items():
            with self.subTest(name=name):
                self.expect(self.put(name, data), 1, "private word")

    def test_clean_archive_passes(self):
        self.expect(self.put("a.tar.gz", gzip.compress(tar_bytes({"n.txt": b"clean"}))), 0)

    def test_what_cannot_be_looked_into_fails(self):
        locked = bytearray(zip_bytes({"n.txt": b"clean"}))
        locked[locked.index(b"PK\x01\x02") + 8] |= 1
        hidden = bytearray(tar_bytes({"n.txt": b"clean"}))
        hidden[-100:] = b"x" * 100
        cases = {
            "a.zst": b"anything",
            "magic.dat": b"7z\xbc\xaf\x27\x1c rest",
            "doc.pdf": b"%PDF-1.7\n",
            "cut.gz": gzip.compress(b"hello" * 100)[:-4],
            "cut.xz": lzma.compress(b"hello" * 100)[:-8],
            "extra.bz2": bz2.compress(b"hello") + b"trailing",
            "extra.gz": gzip.compress(b"hello") + b"trailing",
            "not-really.zip": b"plain text",
            "locked.zip": bytes(locked),
            "hidden.tar": bytes(hidden),
        }
        for name, data in cases.items():
            with self.subTest(name=name):
                self.expect(self.put(name, data), 2, "could not be completed")

    def test_missing_target(self):
        self.expect(self.tmp / "nowhere", 2, "no such file or folder")

    def test_empty_folder(self):
        (self.tmp / "hollow").mkdir()
        self.expect(self.tmp / "hollow", 2, "no files to check")

    def test_link_to_a_folder(self):
        self.put("a.txt", "clean\n")
        os.symlink(self.tmp, self.tmp / "in" / "loop")
        self.expect(self.tmp / "in", 2, "will not follow")

    def test_missing_and_empty_word_list(self):
        target = self.put("a.txt", "clean\n")
        (self.repo / "private-words.local").write_text("# nothing\n")
        self.expect(target, 2, "private-words.local is empty")
        (self.repo / "private-words.local").unlink()
        self.expect(target, 2, "private-words.local is missing")

    def test_list_of_an_enclosing_repository_is_not_borrowed(self):
        subprocess.run(["git", "init", "--quiet", str(self.tmp)], env=clean_env(), check=True)
        (self.tmp / "private-words.local").write_text("banana\n")
        (self.repo / "private-words.local").unlink()
        self.expect(self.put("a.txt", "banana\n"), 2, "private-words.local is missing")

    def test_other_word_list(self):
        other = self.put("list", "banana\n")
        code, output = self.run_tool("--words", other, self.put("a.txt", "banana\n"))
        self.assertEqual(code, 1, output)


if __name__ == "__main__":
    unittest.main()
