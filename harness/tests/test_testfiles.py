"""Tests of the download and check of the test files (harness/testfiles.py, harness/tools/fetch_tests), run on a
fixture archive built here from the files of the tiny task, through file:// URLs. Nothing is downloaded from the
network. Standard library only. Run:

    python3 -I harness/tests/test_testfiles.py

Work files go to <repo>/.scratch/testfiles-tests (git-ignored).
"""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
HARNESS = os.path.dirname(HERE)
REPO = os.path.dirname(HARNESS)
sys.path.insert(0, HARNESS)
sys.path.insert(0, HERE)
import prompt as P          # noqa: E402
import run as R             # noqa: E402
import testfiles as TF      # noqa: E402

WORK = os.path.join(REPO, ".scratch", "testfiles-tests")
TINY = os.path.join(HERE, "tiny_task")
TOOL = os.path.join(HARNESS, "tools", "fetch_tests")
VERSION = "tiny-1"


def tiny_files():
    """{"tests/<file>": bytes}: the test files of the tiny task, in the folder its registry names."""
    folder = os.path.join(TINY, "tests")
    out = {}
    for name in sorted(os.listdir(folder)):
        with open(os.path.join(folder, name), "rb") as fh:
            out["tests/" + name] = fh.read()
    return out


def make_archive(path, files, extra=()):
    with tarfile.open(path, "w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        for info in extra:
            tar.addfile(info)


def make_list(path, files, archive=None, **more):
    listing = {"tests_version": VERSION, "files": {n: TF.hashlib.sha256(d).hexdigest() for n, d in files.items()}}
    if archive:
        listing["archive_sha256"] = TF.sha256_path(archive)
    listing.update(more)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(listing, fh)
    return path


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = os.path.join(WORK, self.id().split(".")[-1])
        shutil.rmtree(self.dir, ignore_errors=True)
        os.makedirs(self.dir)
        self.files = tiny_files()
        self.archive = os.path.join(self.dir, "t.tar.gz")
        make_archive(self.archive, self.files)
        self.url = "file://" + self.archive
        self.list = make_list(os.path.join(self.dir, "tests.json"), self.files, self.archive)
        self.dest = os.path.join(self.dir, "tests")

    def tool(self, *args):
        return subprocess.run([TOOL, "--list", self.list, "--dest", self.dest, "--tasks-file", os.path.join(TINY, "tasks.json"),
                               *args], capture_output=True, text=True)


class FetchTests(Base):
    def test_fetch_checks_and_installs(self):
        done = self.tool("--url", self.url)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(os.listdir(self.dest), ["tests"])
        self.assertEqual(sorted(os.listdir(os.path.join(self.dest, "tests"))), sorted(n.split("/")[1] for n in self.files))
        self.assertEqual(self.tool("--check").returncode, 0)
        self.assertEqual([n for n in os.listdir(self.dir) if n.startswith(".tests-download")], [])

    def test_the_url_may_come_from_the_list(self):
        make_list(self.list, self.files, self.archive, archive_url=self.url)
        self.assertEqual(self.tool().returncode, 0)

    def test_no_url_at_all(self):
        done = self.tool()
        self.assertEqual(done.returncode, 2)
        self.assertIn("archive_url", done.stderr)
        self.assertFalse(os.path.exists(self.dest))

    def test_a_changed_file_is_refused_and_leaves_the_folder_alone(self):
        self.assertEqual(self.tool("--url", self.url).returncode, 0)
        bad = dict(self.files, **{"tests/r0_a.out": b"99\n"})
        make_archive(self.archive, bad)
        make_list(self.list, self.files)            # no archive_sha256: the file check must catch it
        done = self.tool("--url", self.url)
        self.assertEqual(done.returncode, 2)
        self.assertIn("sha256 differs: tests/r0_a.out", done.stderr)
        self.assertEqual(self.tool("--check").returncode, 0)     # the earlier good folder is untouched

    def test_missing_and_extra_files_are_refused(self):
        short = {n: d for n, d in self.files.items() if n != "tests/r1_a.in"}
        make_archive(self.archive, short)
        make_list(self.list, self.files)
        done = self.tool("--url", self.url)
        self.assertEqual(done.returncode, 2)
        self.assertIn("missing: tests/r1_a.in", done.stderr)
        make_archive(self.archive, dict(self.files, **{"tests/extra.in": b"1\n"}))
        done = self.tool("--url", self.url)
        self.assertEqual(done.returncode, 2)
        self.assertIn("not in the list: tests/extra.in", done.stderr)
        self.assertFalse(os.path.exists(self.dest))

    def test_the_archive_checksum_is_checked(self):
        make_archive(self.archive, dict(self.files, **{"tests/extra.in": b"1\n"}))
        done = self.tool("--url", self.url)
        self.assertEqual(done.returncode, 2)
        self.assertIn("archive's sha256", done.stderr)

    def test_odd_archive_members_are_refused(self):
        for name in ("../escape.in", "/abs.in", "tests/sub/deep.in", "plain.in"):
            make_archive(self.archive, dict(self.files, **{name: b"x"}))
            make_list(self.list, self.files)
            done = self.tool("--url", self.url)
            self.assertEqual(done.returncode, 2, name)
            self.assertIn("not <task folder>/<file>", done.stderr, name)
        link = tarfile.TarInfo("tests/link.in")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
        make_archive(self.archive, self.files, extra=[link])
        self.assertEqual(self.tool("--url", self.url).returncode, 2)
        self.assertFalse(os.path.exists(os.path.join(self.dir, "escape.in")))
        self.assertFalse(os.path.exists(self.dest))

    def test_unreadable_downloads(self):
        self.assertEqual(self.tool("--url", "file://" + os.path.join(self.dir, "none.tar.gz")).returncode, 2)
        with open(self.archive, "wb") as fh:
            fh.write(b"not an archive")
        make_list(self.list, self.files)
        self.assertEqual(self.tool("--url", self.url).returncode, 2)

    def test_check_finds_a_changed_or_added_file(self):
        self.assertEqual(self.tool("--url", self.url).returncode, 0)
        with open(os.path.join(self.dest, "tests", "r0_a.in"), "ab") as fh:
            fh.write(b"1\n")
        self.assertIn("sha256 differs", self.tool("--check").stderr)
        shutil.copy(os.path.join(TINY, "tests", "r0_a.in"), os.path.join(self.dest, "tests"))
        with open(os.path.join(self.dest, "tests", "more.in"), "w") as fh:
            fh.write("1\n")
        self.assertIn("not in the list: tests/more.in", self.tool("--check").stderr)

    def test_a_bad_list_is_refused(self):
        for bad in ({}, {"tests_version": "1"}, {"tests_version": "tiny-1", "files": {"tests/a.in": "xyz"}},
                    {"tests_version": "tiny-1", "files": {"a.in": "0" * 64}}):
            with open(self.list, "w") as fh:
                json.dump(bad, fh)
            self.assertEqual(self.tool("--url", self.url).returncode, 2, bad)


class AgreementTests(Base):
    def test_the_registry_version_must_equal_the_list_version(self):
        make_list(self.list, self.files, tests_version="tiny-2")
        done = self.tool("--url", self.url)
        self.assertEqual(done.returncode, 2)
        self.assertIn("tiny-2", done.stderr)

    def test_the_tiny_task_agrees_with_its_list(self):
        listing = TF.load_list(self.list)
        tasks = P.load_tasks(os.path.join(TINY, "tasks.json"))
        TF.check_versions(listing, {os.path.basename(t["tests_dir"]): t["tests_version"] for t in tasks.values()})

    def test_shipped_registry_versions_agree_with_the_shipped_list_when_there_is_one(self):
        shipped = os.path.join(REPO, "tasks", "tests.json")
        if not os.path.exists(shipped):
            self.skipTest("no shipped file list yet (it comes with the final tests)")
        TF.check_versions(TF.load_list(shipped), {os.path.basename(t["tests_dir"]): t["tests_version"]
                                                  for t in P.load_tasks().values()})


class RunCheckTests(Base):
    def run_main(self, *extra):
        return R.main(["--base-url", "http://127.0.0.1:1/v1", "--billing", "free", "--model", "m", "--tasks", "tiny", "--languages", "python",
                       "--rungs", "0", "--repeats", "1", "--archive", os.path.join(self.dir, "results"), "--tasks-file",
                       os.path.join(TINY, "tasks.json"), "--tests-list", self.list, "--no-warmup", *extra])

    def test_a_run_that_grades_needs_matching_files(self):
        # the tiny task's own folder is tiny_task/tests, which is the fixture: it matches the list
        self.assertEqual(self.run_main("--dry-run"), 0)
        shutil.copytree(os.path.join(TINY, "tests"), os.path.join(self.dir, "work", "tests"))
        with open(os.path.join(TINY, "tasks.json"), encoding="utf-8") as fh:
            registry = {"tiny": json.load(fh)["tiny"]}
        with open(os.path.join(self.dir, "work", "tasks.json"), "w", encoding="utf-8") as fh:
            json.dump(registry, fh)
        shutil.copy(os.path.join(TINY, "SPEC.md"), os.path.join(self.dir, "work"))
        # a changed copy of the tiny task's files no longer matches the list
        with open(os.path.join(self.dir, "work", "tests", "r0_a.out"), "a") as fh:
            fh.write("0\n")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = R.main(["--base-url", "http://127.0.0.1:1/v1", "--billing", "free", "--model", "m", "--tasks", "tiny",
                           "--languages", "python", "--rungs", "0", "--repeats", "1", "--archive",
                           os.path.join(self.dir, "results"), "--tasks-file", os.path.join(self.dir, "work", "tasks.json"),
                           "--tests-list", self.list])
        self.assertEqual(code, 2)
        self.assertTrue(err.getvalue().startswith("test files: "), err.getvalue())
        self.assertIn("do not match the list", err.getvalue())
        self.assertIn("sha256 differs: tests/r0_a.out", err.getvalue())
        self.assertFalse(os.path.exists(os.path.join(self.dir, "results")))


class IgnoreTests(unittest.TestCase):
    def test_tests_folder_is_ignored_at_the_root_only(self):
        def ignored(path):
            return subprocess.run(["git", "-C", REPO, "check-ignore", "-q", path]).returncode == 0
        self.assertTrue(ignored("tests/T2/r0_a_1.in"))
        self.assertFalse(ignored("harness/tests/test_grade.py"))
        self.assertFalse(ignored("harness/tests/tiny_task/tests/r0_a.in"))


if __name__ == "__main__":
    unittest.main()
