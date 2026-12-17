"""Attempt records: one JSON file per attempt, a sha256 over its canonical form, atomic writes, verification."""
import hashlib
import json
import os
import re

HARNESS_VERSION = "2"
RECORD_SCHEMA = 3
AGENT_RECORD_SCHEMA = 1     # the records of agent_run.py
CHECKSUM_FIELD = "record_sha256"


def canonical(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def checksum(record):
    """sha256 over the canonical JSON of the record without its own checksum field."""
    body = {k: v for k, v in record.items() if k != CHECKSUM_FIELD}
    return hashlib.sha256(canonical(body)).hexdigest()


def seal(record):
    record = dict(record)
    record[CHECKSUM_FIELD] = checksum(record)
    return record


def verify(record):
    return record.get(CHECKSUM_FIELD) == checksum(record)


def slug(s):
    return re.sub(r"[^A-Za-z0-9._-]+", "_", s).strip("_") or "x"


def attempt_id(model, task, language, rung, repeat):
    return "%s__%s__%s__r%d__rep%d" % (slug(model), task, language, rung, repeat)


def attempt_dir(root, model, task, language):
    return os.path.join(root, slug(model), task, language)


def record_path(root, model, task, language, rung, repeat):
    return os.path.join(attempt_dir(root, model, task, language), "r%d_rep%d.json" % (rung, repeat))


def grade_path(rec_path):
    return rec_path[:-len(".json")] + ".grade.json"


def write_json_atomic(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=1, sort_keys=True, ensure_ascii=False)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def read_json(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def write_record(path, record):
    write_json_atomic(path, seal(record))


def load_verified(path):
    """Load a record and verify its checksum; raises ValueError on a mismatch (never silently overwritten)."""
    rec = read_json(path)
    if not verify(rec):
        raise ValueError("checksum mismatch in %s" % path)
    return rec
