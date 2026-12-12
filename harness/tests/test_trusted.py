"""Tests of the trusted table (harness/trusted.py, tasks/trusted.json). Standard library only. Run:

    python3 -I harness/tests/test_trusted.py

Work files go to <repo>/.scratch/trusted-tests (git-ignored).
"""
import io
import contextlib
import json
import os
import shutil
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
HARNESS = os.path.dirname(HERE)
REPO = os.path.dirname(HARNESS)
sys.path.insert(0, HARNESS)
sys.path.insert(0, HERE)
import archive as A      # noqa: E402
import prompt as P       # noqa: E402
import run as R          # noqa: E402
import trusted as TR     # noqa: E402
from mock_server import MockServer   # noqa: E402

WORK = os.path.join(REPO, ".scratch", "trusted-tests")
SHIPPED = os.path.join(REPO, "tasks", "trusted.json")
TINY = os.path.join(HERE, "tiny_task")


def write(name, data):
    os.makedirs(WORK, exist_ok=True)
    path = os.path.join(WORK, name)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    return path


class TableTests(unittest.TestCase):
    def test_shipped_table_covers_every_combination_with_a_flag(self):
        table = TR.load(SHIPPED)
        tasks = P.load_tasks()
        languages = P.load_languages()
        self.assertEqual(set(table), set(tasks))
        for task, cfg in tasks.items():
            self.assertEqual(set(table[task]), set(cfg["rungs"]), task)
            for level, row in table[task].items():
                self.assertEqual(set(row), set(languages), "%s level %d" % (task, level))
                self.assertLessEqual(set(row.values()), {"yes", "no"}, "%s level %d" % (task, level))

    def test_flag_and_the_default(self):
        table = TR.load(write("ok.json", {"trusted": {"t": {"0": {"python": "yes", "go": "no"}}}}))
        self.assertEqual(TR.flag(table, "t", 0, "python"), "yes")
        self.assertEqual(TR.flag(table, "t", 0, "go"), "no")
        self.assertEqual(TR.flag(table, "t", 0, "rust"), "no")
        self.assertEqual(TR.flag(table, "t", 1, "python"), "no")
        self.assertEqual(TR.flag(table, "other", 0, "python"), "no")

    def test_bad_tables_are_refused(self):
        for name, data in (("none", {}), ("list", {"trusted": []}), ("task", {"trusted": {"t": []}}),
                           ("level", {"trusted": {"t": {"x": {"python": "no"}}}}),
                           ("languages", {"trusted": {"t": {"0": []}}}),
                           ("value", {"trusted": {"t": {"0": {"python": True}}}}),
                           ("word", {"trusted": {"t": {"0": {"python": "maybe"}}}})):
            with self.assertRaises(TR.TrustedError, msg=name):
                TR.load(write(name + ".json", data))


class RunTests(unittest.TestCase):
    def setUp(self):
        self.dir = os.path.join(WORK, "run")
        shutil.rmtree(self.dir, ignore_errors=True)
        os.makedirs(self.dir)

    def run_one(self, trusted_json, rung="0"):
        with MockServer() as s:
            s.default = {"content": "```python\nprint(0)\n```\n"}
            code = R.main(["--base-url", s.base_url, "--billing", "free", "--model", "mock/model:1", "--tasks", "tiny", "--languages", "python",
                           "--rungs", rung, "--repeats", "1", "--archive", self.dir, "--tasks-file", os.path.join(TINY, "tasks.json"),
                           "--cap-s", "30", "--no-grade", "--no-warmup", "--trusted-json", trusted_json])
        return code

    def rec(self, rung=0):
        return A.load_verified(A.record_path(self.dir, "mock/model:1", "tiny", "python", rung, 1))

    def test_the_flag_is_saved_in_the_record(self):
        path = write("run.json", {"trusted": {"tiny": {"0": {"python": "yes"}}}})
        self.assertEqual(self.run_one(path, "0,1"), 0)
        self.assertEqual(self.rec(0)["trusted"], "yes")
        self.assertEqual(self.rec(1)["trusted"], "no")

    def test_shipped_table_marks_a_real_task_no(self):
        self.assertEqual(TR.flag(TR.load(SHIPPED), "graph", 2, "cpp"), "no")

    def test_a_bad_or_missing_table_stops_the_run(self):
        for path in (write("bad.json", {"trusted": {"t": {"0": {"python": "maybe"}}}}), os.path.join(WORK, "missing.json")):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(self.run_one(path), 2)
            self.assertTrue(err.getvalue().startswith("trusted table: "), err.getvalue())
        self.assertEqual(os.listdir(self.dir), [])


if __name__ == "__main__":
    unittest.main()
