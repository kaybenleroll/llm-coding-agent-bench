"""The "trusted" table: for each task, level and language, whether the marking of that combination has been checked
(yes) or not (no).

One file, tasks/trusted.json, keyed like the limits: task, then level, then language.

    {"trusted": {"aggregation": {"0": {"python": "no", "go": "no"}}}}

A combination that is not in the file is "no", except for a task that asks questions: its marking compares text and
runs nothing, so it is "yes" unless the file says "no". The value is saved in every attempt record, so a result can be read
with or without the trusted combinations. Nothing here changes how an attempt is run or marked.
"""
import json

YES, NO = "yes", "no"


class TrustedError(ValueError):
    pass


def load(path):
    """Read and check the table. Returns {task: {level (int): {language: "yes" or "no"}}}."""
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    table = data.get("trusted") if isinstance(data, dict) else None
    if not isinstance(table, dict):
        raise TrustedError("%s: no trusted table" % path)
    out = {}
    for task, levels in table.items():
        if not isinstance(levels, dict):
            raise TrustedError("%s: task %s has no levels" % (path, task))
        out[task] = {}
        for level, languages in levels.items():
            if not level.isdigit() or not isinstance(languages, dict):
                raise TrustedError("%s: task %s level %s is not a level with languages" % (path, task, level))
            for language, flag in languages.items():
                if flag not in (YES, NO):
                    raise TrustedError("%s: %s level %s %s: must be \"yes\" or \"no\", not %r" % (path, task, level, language, flag))
            out[task][int(level)] = dict(languages)
    return out


def flag(table, task, level, language, default=NO):
    """"yes" or "no"; a combination that is not in the table is `default`."""
    return table.get(task, {}).get(level, {}).get(language, default)
