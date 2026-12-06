"""Prompt assembly for the single-shot coding benchmark (see harness/README.md).

The prompt is: header line, the task's COMMON block, the block for the rung, then the environment and answer-form
text from templates/single_shot_v2.txt filled from languages.json. Only the marked blocks of a SPEC.md are read.
"""
import hashlib
import json
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, ".."))
TEMPLATE_NAME = "single_shot_v2"
TEMPLATE_PATH = os.path.join(HERE, "templates", TEMPLATE_NAME + ".txt")
LANGUAGES_PATH = os.path.join(HERE, "languages.json")
TASKS_PATH = os.path.join(HERE, "tasks.json")

def sha256_bytes(b):
    return hashlib.sha256(b).hexdigest()


def sha256_text(s):
    return sha256_bytes(s.encode("utf-8"))


def sha256_file(path):
    with open(path, "rb") as fh:
        return sha256_bytes(fh.read())


def load_languages(path=LANGUAGES_PATH):
    with open(path, encoding="utf-8") as fh:
        d = json.load(fh)
    return {k: v for k, v in d.items() if not k.startswith("_")}


def load_tasks(path=TASKS_PATH):
    with open(path, encoding="utf-8") as fh:
        d = json.load(fh)
    tasks = {k: v for k, v in d.items() if not k.startswith("_")}
    base = os.path.dirname(os.path.abspath(path))
    for t in tasks.values():
        for key in ("spec", "tests_dir", "limits_json"):
            if t.get(key) and not os.path.isabs(t[key]):
                # paths in the shipped file are repo-relative; in a custom file they are relative to that file
                t[key] = os.path.join(REPO if path == TASKS_PATH else base, t[key])
    return tasks


def _block(text, begin, end):
    m = re.search(r"<!--\s*BEGIN\s+%s\s*-->\n(.*?)\n?<!--\s*END\s+%s\s*-->" % (begin, end), text, re.S)
    if not m:
        raise ValueError("marker block %r not found in spec" % begin)
    return m.group(1).strip("\n")


def spec_part_a(spec_path, rung):
    """Return the task text: COMMON block + RUNG block of the spec, verbatim."""
    with open(spec_path, encoding="utf-8") as fh:
        text = fh.read()
    common = _block(text, "COMMON", "COMMON")
    rung_text = _block(text, "RUNG %d" % rung, "RUNG %d" % rung)
    return common.rstrip() + "\n\n" + rung_text.rstrip()


def build_prompt(spec_path, rung, language, languages=None):
    """Assemble one prompt. Returns a dict with the prompt text and its provenance (hashes)."""
    languages = languages or load_languages()
    if language not in languages:
        raise ValueError("unknown language %r (known: %s)" % (language, ", ".join(sorted(languages))))
    L = languages[language]
    with open(TEMPLATE_PATH, encoding="utf-8") as fh:
        template = fh.read()
    task_text = spec_part_a(spec_path, rung)
    also = ""
    if L.get("also_installed"):
        also = "Also present as dependencies of the above: %s.\n" % ", ".join(L["also_installed"])
    prompt = template.format(
        language_name=L["name"], task_text=task_text, toolchain=L["toolchain"], build_run=L["build_run"],
        packages=", ".join(L["packages"]), also_installed=also, fence=L["fence"], entry_file=L["entry_file"])
    return {
        "prompt": prompt,
        "prompt_sha256": sha256_text(prompt),
        "template": TEMPLATE_NAME,
        "template_sha256": sha256_file(TEMPLATE_PATH),
        "languages_sha256": sha256_file(LANGUAGES_PATH),
        "spec_sha256": sha256_file(spec_path),
        "language": language,
        "rung": rung,
    }
