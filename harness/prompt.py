"""Prompt assembly for the single-shot coding benchmark (see harness/README.md).

The prompt is: header line, the task's COMMON block, the block for the rung, then the environment and answer-form
text from templates/single_shot_v2.txt filled from languages.json. Only the marked blocks of a SPEC.md are read.

A task of kind "questions" asks about code of several files and has no program (see README.md, "Code questions"): its
prompt has its own template and holds every file.

A task with "start" hands the model an existing program to change: after the blocks come the request in the chosen
report style, a sentence naming the program file and, in a single-shot prompt, the program. A task without "start"
gives the same prompt as if none of this existed.
"""
import hashlib
import json
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, ".."))
TEMPLATE_NAME = "single_shot_v2"
TEMPLATE_PATH = os.path.join(HERE, "templates", TEMPLATE_NAME + ".txt")
QUESTIONS = "questions"         # the "kind" of a task that asks questions; a task without a kind wants a program
QUESTIONS_TEMPLATE_NAME = "single_shot_questions_v1"
TASK_FILE = "TASK.md"           # the task text in an agent's folder, so no code file may have the name
LANGUAGES_PATH = os.path.join(HERE, "languages.json")
TASKS_PATH = os.path.join(HERE, "tasks.json")
MAX_START_BYTES = 1 << 20       # longest starting file
START_SENTENCE = "`%s` holds an existing program: it is the program to change."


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
    # paths in the shipped file are repo-relative; in a custom file they are relative to that file
    base = REPO if path == TASKS_PATH else os.path.dirname(os.path.abspath(path))
    for t in tasks.values():
        for key in ("spec", "tests_dir"):
            if t.get(key) and not os.path.isabs(t[key]):
                t[key] = os.path.join(base, t[key])
        if isinstance(t.get("code"), dict):
            t["code"] = {k: os.path.join(base, v) if isinstance(v, str) else v for k, v in t["code"].items()}
        start = t.get("start")          # its shape is checked by choose_start, for the selected tasks
        if isinstance(start, dict):
            for part in ("files", "requests"):
                if isinstance(start.get(part), dict):
                    start[part] = {k: os.path.join(base, v) if isinstance(v, str) else v for k, v in start[part].items()}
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


def _start_part(tcfg, part):
    """{name: path} of one part ("files" or "requests") of a task's starting code; {} if there is none."""
    start = tcfg["start"]
    paths = start.get(part) if isinstance(start, dict) else None
    return paths if isinstance(paths, dict) else {}


def _read_start(path, what, limit=None):
    """The bytes of a starting file or a request; ValueError if it is unreadable, not UTF-8, blank, over `limit` or
    holds a NUL byte, which a command argument (the agent's prompt) cannot."""
    if not isinstance(path, str):
        raise ValueError("there is no %s" % what)
    try:
        with open(path, "rb") as fh:
            data = fh.read() if limit is None else fh.read(limit + 1)
    except OSError:
        raise ValueError("the %s cannot be read" % what) from None
    if limit is not None and len(data) > limit:
        raise ValueError("the %s is over %d bytes" % (what, limit))
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("the %s is not UTF-8" % what) from None
    if not text.strip():
        raise ValueError("the %s is blank" % what)
    if "\0" in text:
        raise ValueError("the %s holds a NUL byte" % what)
    return data


def _start_style(tcfg):
    start = tcfg["start"]
    return start.get("style") if isinstance(start, dict) else None


def start_file(tcfg, language):
    """The exact bytes of the program a task with starting code hands out in this language."""
    return _read_start(_start_part(tcfg, "files").get(language), "starting file for %s" % language, MAX_START_BYTES)


def start_request(tcfg):
    """The bytes of the request in the report style that choose_start or recorded_start put in the task's config."""
    return _read_start(_start_part(tcfg, "requests").get(_start_style(tcfg)), "request of the report style")


def start_info(tcfg, language):
    """What the record of a task with starting code says about what was handed out."""
    return {"style": _start_style(tcfg), "file_sha256": sha256_bytes(start_file(tcfg, language)),
            "request_sha256": sha256_bytes(start_request(tcfg))}


def choose_start(tasks, names, languages, style):
    """Puts the report style of this run into the config of every task with starting code: the given style if the task
    has it, else the task's only style, else none. ValueError if the selected tasks `names` cannot be run in these
    languages, or if no task of the file has the given style (which is not echoed: it was typed on the command line).
    """
    known = set()
    for tcfg in tasks.values():
        if isinstance(tcfg.get("start"), dict):
            requests = _start_part(tcfg, "requests")
            known.update(requests)
            only = next(iter(requests)) if len(requests) == 1 else None
            tcfg["start"]["style"] = style if style in requests else only
    if style is not None and style not in known:
        raise ValueError("--report-style: no task of the tasks file has that report style")
    for name in names:
        tcfg = tasks[name]
        if tcfg.get("start") is None:
            continue
        if _start_style(tcfg) is None:
            requests = _start_part(tcfg, "requests")
            raise ValueError("task %s: %s" % (name, "choose one of its report styles with --report-style (%s)"
                                              % ", ".join(sorted(requests)) if requests else "its start has no requests"))
        try:
            for language in languages:
                start_file(tcfg, language)
            start_request(tcfg)
        except ValueError as exc:
            raise ValueError("task %s: %s" % (name, exc)) from None


def recorded_start(tcfg, name, selected, record):
    """The config with which a resume rebuilds the settings of `record`, of task `name`. For a task this run selected
    it is this run's, so that a changed report style is refused. For another task with starting code it takes the style
    the record was made with; a record without one has no prompt to rebuild and so counts as made with other settings.
    """
    if tcfg is None or name in selected or not isinstance(tcfg.get("start"), dict):
        return tcfg
    stored = record.get("start")
    style = stored.get("style") if isinstance(stored, dict) else None
    return dict(tcfg, start=dict(tcfg["start"], style=style if isinstance(style, str) else None))


def is_questions(tcfg):
    return tcfg is not None and tcfg.get("kind") == QUESTIONS


def code_files(tcfg, language):
    """{relative path, with "/": bytes} of the code a task that asks questions hands out in this language: every file
    under its folder, sorted by path. ValueError on a link, on anything that is not a file of UTF-8 text without a NUL
    byte, on more than MAX_START_BYTES in all, or if the folder and the tests folder hold one another."""
    folders = tcfg.get("code")
    folder = folders.get(language) if isinstance(folders, dict) else None
    what = "the code folder for %s" % language
    if not isinstance(folder, str) or os.path.islink(folder) or not os.path.isdir(folder):
        raise ValueError("%s is missing or is not a folder" % what)
    here, tests = os.path.realpath(folder), os.path.realpath(tcfg["tests_dir"])
    if os.path.commonpath([here, tests]) in (here, tests):
        raise ValueError("%s and the tests folder must not hold one another" % what)

    def refuse(exc):
        raise ValueError("%s cannot be read" % what)

    found, total = {}, 0
    for root, dirs, names in os.walk(folder, onerror=refuse):
        for name in dirs + names:
            path = os.path.join(root, name)
            if os.path.islink(path) or not (os.path.isdir(path) or os.path.isfile(path)) or not name.isprintable():
                raise ValueError("%s holds a link, something that is not a file, or an unprintable name" % what)
        for name in names:
            path = os.path.join(root, name)
            relative = os.path.relpath(path, folder).replace(os.sep, "/")
            if relative.split("/")[0] == TASK_FILE:
                raise ValueError("%s holds %s, the name of the task text" % (what, TASK_FILE))
            with open(path, "rb") as fh:
                data = fh.read(MAX_START_BYTES + 1 - total)
            total += len(data)
            if total > MAX_START_BYTES:
                raise ValueError("the files of %s are over %d bytes in all" % (what, MAX_START_BYTES))
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                raise ValueError("%s: %s is not UTF-8" % (what, relative)) from None
            if "\0" in text:
                raise ValueError("%s: %s holds a NUL byte" % (what, relative))
            found[relative] = data
    if not found:
        raise ValueError("%s is empty" % what)
    return dict(sorted(found.items()))


def code_hashes(tcfg, language):
    """What the record of a task that asks questions says about what was handed out."""
    return {name: sha256_bytes(data) for name, data in code_files(tcfg, language).items()}


def check_questions(tasks, names, languages):
    """ValueError unless each selected task has a known kind and, if it asks questions, has level 0 only, no starting
    program and code that can be handed out in every selected language."""
    for name in names:
        tcfg = tasks[name]
        if tcfg.get("kind") is None:
            continue
        try:
            if tcfg["kind"] != QUESTIONS:
                raise ValueError("its kind is not one the harness knows (%s)" % QUESTIONS)
            if tcfg.get("start") is not None or tcfg.get("rungs") != [0] or not tcfg.get("tests_dir"):
                raise ValueError("a task that asks questions has rungs [0], a tests_dir and no start")
            for language in languages:
                code_files(tcfg, language)
        except (OSError, ValueError) as exc:
            raise ValueError("task %s: %s" % (name, exc)) from None


def task_text(tcfg, rung, entry_file):
    """What the model is told about the task. With starting code: the spec blocks, the request and a sentence, the same
    for every role, that names `entry_file` as the program to change."""
    text = spec_part_a(tcfg["spec"], rung)
    if tcfg.get("start") is None:
        return text
    request = start_request(tcfg).decode("utf-8").strip("\r\n")
    return "%s\n\n%s\n\n%s" % (text, request, START_SENTENCE % entry_file)


def _fenced(code, tag):
    """`code`, unchanged, in a fence longer than any run of backticks in it."""
    fence = "`" * max([3] + [len(run) + 1 for run in re.findall("`+", code)])
    return "%s%s\n%s%s%s" % (fence, tag, code, "" if code.endswith("\n") else "\n", fence)


def build_prompt(tcfg, rung, language, languages=None):
    """Assemble one prompt. Returns a dict with the prompt text and its provenance (hashes)."""
    languages = languages or load_languages()
    if language not in languages:
        raise ValueError("unknown language %r (known: %s)" % (language, ", ".join(sorted(languages))))
    L = languages[language]
    asks = is_questions(tcfg)
    template_name = QUESTIONS_TEMPLATE_NAME if asks else TEMPLATE_NAME
    template_path = os.path.join(HERE, "templates", template_name + ".txt")
    with open(template_path, encoding="utf-8") as fh:
        template = fh.read()
    text = task_text(tcfg, rung, L["entry_file"])
    if tcfg.get("start") is not None:
        text += "\n\n" + _fenced(start_file(tcfg, language).decode("utf-8"), L["fence"])
    also = ""
    if L.get("also_installed"):
        also = "Also present as dependencies of the above: %s.\n" % ", ".join(L["also_installed"])
    code = ""
    if asks:
        code = "\n\n".join("### `%s`\n\n%s" % (name, _fenced(data.decode("utf-8"), L["fence"]))
                           for name, data in code_files(tcfg, language).items())
    prompt = template.format(
        language_name=L["name"], task_text=text, toolchain=L["toolchain"], build_run=L["build_run"],
        packages=", ".join(L["packages"]), also_installed=also, fence=L["fence"], entry_file=L["entry_file"], code=code)
    out = {
        "prompt": prompt,
        "prompt_sha256": sha256_text(prompt),
        "template": template_name,
        "template_sha256": sha256_file(template_path),
        "languages_sha256": sha256_file(LANGUAGES_PATH),
        "spec_sha256": sha256_file(tcfg["spec"]),
        "language": language,
        "rung": rung,
    }
    if tcfg.get("start") is not None:
        out["start"] = start_info(tcfg, language)
    if asks:
        out["code_files"] = code_hashes(tcfg, language)
    return out
