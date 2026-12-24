"""Marking of a task that asks questions (see README.md, "Code questions"). The reply is only read as text: nothing a
model wrote is compiled or run.

The expected answers are tests_dir/expected.json, checked against the tests list like any hidden test:

    {"questions": [{"n": 1, "id": "r0_<kind>_NN", "type": "int", "answer": "7"}, ...]}

`type` is int, string, stem (a file name, with or without its folder and source-file extension) or set (a comma list,
in any order). Other keys are ignored. No message of this module holds an expected answer.
"""
import hashlib
import json
import os
import re

import grade as G

GRADER_VERSION = "q1"
EXPECTED_NAME = "expected.json"
LINE = re.compile(r"^\s*(\d+)\s*:(.*)$")
QUOTES = "\"'`\u2018\u2019\u201c\u201d"
EXTENSION = re.compile(r"\.(py|ts|go|rs|cpp|hpp|h|java)$")
INTEGER = re.compile(r"-?[0-9]+")
TYPES = ("int", "string", "stem", "set")


def clean(text):
    """`text` without the spaces, quotes and backticks around it."""
    previous = None
    while text != previous:
        previous = text
        text = text.strip().strip(QUOTES)
    return text


def word(text):
    return clean(text).casefold().replace("_", "")


def normalise(kind, text):
    """The value of an answer of type `kind`, or None if it cannot be read."""
    text = clean(text)
    if kind == "int":
        return int(text) if INTEGER.fullmatch(text) and len(text) <= 100 else None
    if kind == "set":
        items = [word(item) for item in text.split(",")]
        return frozenset(items) if all(items) else None
    value = word(text)
    if kind == "stem":
        value = EXTENSION.sub("", value.rsplit("/", 1)[-1])
    return value if value and not any(c.isspace() or c == "," for c in value) else None


def load_expected(tests_dir):
    """(the questions, the sha256 of the file). ValueError if it cannot be read or is not as above."""
    try:
        with open(os.path.join(tests_dir, EXPECTED_NAME), "rb") as fh:
            data = fh.read()
        questions = json.loads(data.decode("utf-8"))["questions"]
    except (OSError, ValueError, KeyError, TypeError, RecursionError) as exc:
        raise ValueError("the expected answers cannot be read (%s)" % type(exc).__name__) from None
    if not isinstance(questions, list) or not questions:
        raise ValueError("the expected answers hold no questions")
    numbers, ids = set(), set()
    for at, entry in enumerate(questions, 1):
        ok = (isinstance(entry, dict) and type(entry.get("n")) is int and entry["n"] >= 0 and entry["n"] not in numbers
              and isinstance(entry.get("id"), str) and entry["id"] and entry["id"] not in ids
              and entry.get("type") in TYPES and isinstance(entry.get("answer"), str)
              and normalise(entry["type"], entry["answer"]) is not None)
        if not ok:
            raise ValueError("the expected answers: entry %d has a bad or repeated n or id, type or answer" % at)
        numbers.add(entry["n"])
        ids.add(entry["id"])
    return questions, hashlib.sha256(data).hexdigest()


def answer_lines(reply):
    """{question number: [the text after the colon, for each line with that number]}."""
    found = {}
    for line in reply.split("\n"):
        match = LINE.match(line.rstrip("\r"))
        if match and len(match.group(1)) <= 6:
            found.setdefault(int(match.group(1)), []).append(match.group(2))
    return found


def mark(reply, questions, forbidden=0):
    """The marks of one reply. `forbidden` is the number of attempts to use a tool that was not offered."""
    given = answer_lines(reply)
    tests = []
    for entry in questions:
        values = {normalise(entry["type"], text) for text in given.get(entry["n"], [])}
        test = {"test": entry["id"]}
        if len(values) != 1 or None in values:          # no line, lines that differ, or a value that cannot be read
            test.update(status="wrong-answer", format_failure=True)
        else:
            right = values.pop() == normalise(entry["type"], entry["answer"])
            test["status"] = "pass" if right else "wrong-answer"
        tests.append(test)
    correct = sum(t["status"] == "pass" for t in tests)
    return {"correct": correct, "total": len(tests),
            "format_failures": sum("format_failure" in t for t in tests), "forbidden_attempts": forbidden,
            "passed": 2 * correct >= len(tests) and forbidden == 0, "tests": tests}


def grade(tests_dir, reply, forbidden=0):
    """The grade of one reply, in the shape run.py's grades have where the report reads them."""
    try:
        questions, sha256 = load_expected(tests_dir)
    except ValueError as exc:
        return {"status": "grade-error", "reason": str(exc)[:500]}
    marks = mark(reply, questions, forbidden)
    return dict(marks, status="graded", kind="questions", expected_sha256=sha256,
                group_shares=G.group_shares(marks["tests"]),
                summary={"pass": marks["correct"], "total": marks["total"], "grader_version": GRADER_VERSION})
