"""The published time limits, and the limit used on this machine.

One file holds them, keyed task, then level, then language:

    {"timing_program_s": 0.52,
     "limits": {"aggregation": {"0": {"python": 2.0, "go": 2.0}, "1": {"python": 4.5}}}}

A test file belongs to the level in its name (r<level>_...) and always keeps the limit of its own level, also when
it is run as part of a higher level. The limit used on a machine is the published limit times the machine factor,
and at least 2 seconds (timing.limit_used). The fingerprint covers the file, so the published limits and nothing
else: the factor is a property of the machine and is saved with each run.
"""
import hashlib
import json
import os
import re

import timing

LEVEL_OF_FILE = re.compile(r"^r(\d+)_")


class LimitsError(ValueError):
    pass


def load(path):
    """Read and check a limits file. Returns the parsed file."""
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    table = data.get("limits") if isinstance(data, dict) else None
    if not isinstance(table, dict) or not table:
        raise LimitsError("%s: no limits" % path)
    for task, levels in table.items():
        if not isinstance(levels, dict) or not levels:
            raise LimitsError("%s: task %s has no levels" % (path, task))
        for level, languages in levels.items():
            if not level.isdigit() or not isinstance(languages, dict) or not languages:
                raise LimitsError("%s: task %s level %s is not a level with languages" % (path, task, level))
            for language, seconds in languages.items():
                if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not seconds > 0:
                    raise LimitsError("%s: %s level %s %s: limit must be a number above 0" % (path, task, level, language))
    return data


def fingerprint(path):
    """sha256 of the published limits (the canonical form of the file, so layout and key order do not count)."""
    data = load(path)
    canonical = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def level_of(name):
    match = LEVEL_OF_FILE.match(name)
    if not match:
        raise LimitsError("test file %s has no level in its name" % name)
    return int(match.group(1))


def published(data, task, level, language):
    try:
        return float(data["limits"][task][str(level)][language])
    except KeyError:
        raise LimitsError("no limit for %s, level %d, %s" % (task, level, language)) from None


def for_tests(data, task, language, names, factor):
    """{test name: (limit used, published limit)} for the named test files, each by its own level."""
    if not factor > 0:
        raise LimitsError("the machine factor must be above 0, not %s" % factor)
    out = {}
    for name in names:
        pub = published(data, task, level_of(name), language)
        out[name] = (timing.limit_used(pub, factor), pub)
    return out
