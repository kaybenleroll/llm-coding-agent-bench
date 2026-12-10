"""Code extraction from a model answer. The rule is defined in harness/README.md ("Code-extraction rule"); keep both in step.

Only the answer text (message content) is searched, never the reasoning text. The code is returned byte for byte as
written between the fences. Nothing is ever fixed up.
"""
import re

EXTRACT_VERSION = "2"

ALIASES = {
    "python": {"python", "py", "python3", "py3"},
    "go": {"go", "golang"},
    "rust": {"rust", "rs"},
    "typescript": {"typescript", "ts"},
    "cpp": {"cpp", "c++", "cxx", "cc", "cplusplus"},
    "java": {"java"},
}
# Info strings that are certainly not the program: skipped by the largest-block fallback.
NON_CODE_INFO = {"text", "txt", "plaintext", "output", "console", "shell", "bash", "sh", "zsh", "json", "diff", "input",
                 "stdout", "stdin", "markdown", "md", "csv", "log", "terminal"}
# File names that label a block (info string or the line before the fence). Bare data files such as input.txt are not counted.
LABEL_RE = re.compile(
    r"(?<![\w./-])((?:[\w.-]+/)*(?:[\w-]+\.(?:py|go|rs|ts|tsx|js|mjs|cpp|cc|cxx|c|h|hpp|hh|java|toml|mod|sum|lock)"
    r"|go\.mod|go\.sum|Cargo\.toml|Cargo\.lock|package\.json|tsconfig\.json|Makefile|CMakeLists\.txt))(?![\w-])")
OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


def normalise_info(info):
    """First word of an info string, lower case: `{.python}`, `Go:main.go`, `c++ title=x` -> python, go, c++."""
    s = info.strip().lower().lstrip("{").lstrip(".")
    m = re.match(r"[^\s,:{}=]+", s)
    return m.group(0) if m else ""


def canonical_language(tag):
    t = normalise_info(tag)
    for lang, names in ALIASES.items():
        if t in names:
            return lang
    return None


def parse_blocks(text):
    """Fenced blocks in order: dicts with info, body (verbatim), terminated, start_line, label_line_text."""
    lines = text.splitlines(keepends=True)
    blocks = []
    i = 0
    prev_text_line = ""          # last non-empty line outside any block, for labels
    while i < len(lines):
        raw = lines[i]
        m = OPEN_RE.match(raw.rstrip("\r\n"))
        if m and not (m.group(1)[0] == "`" and "`" in m.group(2)):   # a backtick fence's info string has no backticks
            fence, info = m.group(1), m.group(2).strip()
            close_re = re.compile(r"^ {0,3}" + re.escape(fence[0]) + "{%d,}[ \t]*$" % len(fence))
            j = i + 1
            body = []
            terminated = False
            while j < len(lines):
                if close_re.match(lines[j].rstrip("\r\n")):
                    terminated = True
                    break
                body.append(lines[j])
                j += 1
            blocks.append({"info": info, "tag": normalise_info(info), "body": "".join(body), "terminated": terminated,
                           "start_line": i + 1, "preceding_line": prev_text_line})
            prev_text_line = ""
            i = j + 1
            continue
        if raw.strip():
            prev_text_line = raw.strip()
        i += 1
    return blocks


def _labels(blocks):
    """Distinct file names labelling the terminated blocks (info string or the non-empty line right before the fence)."""
    names = []
    for b in blocks:
        if not b["terminated"]:
            continue
        found = LABEL_RE.findall(b["info"]) or LABEL_RE.findall(b["preceding_line"])
        for f in found[:1]:
            f = f[2:] if f.startswith("./") else f
            if f not in names:
                names.append(f)
    return names


def extract(answer, language):
    """Apply the rule. Returns a dict: status (ok|no-code|multi-file), branch, code, and diagnostics."""
    base = {"rule_version": EXTRACT_VERSION, "language": language, "n_blocks": 0, "n_matching": 0,
            "terminated": None, "info": None, "labels": [], "code": None}
    if not answer or not answer.strip():
        return dict(base, status="no-code", branch="empty-answer")
    blocks = parse_blocks(answer)
    base["n_blocks"] = len(blocks)
    if not blocks:
        return dict(base, status="no-code", branch="no-fence")
    labels = _labels(blocks)
    base["labels"] = labels
    if len(labels) >= 2:
        return dict(base, status="multi-file", branch="multi-file")
    matching = [b for b in blocks if canonical_language(b["tag"]) == language]
    base["n_matching"] = len(matching)
    term = [b for b in matching if b["terminated"]]
    if term:
        pick, branch = term[-1], "last-lang-match"
    elif matching:
        pick, branch = matching[-1], "unterminated-lang-match"
    else:
        cands = [b for b in blocks if b["tag"] not in NON_CODE_INFO]
        tcands = [b for b in cands if b["terminated"]]
        pool, branch = (tcands, "largest-block") if tcands else (cands, "unterminated-largest")
        if not pool:
            return dict(base, status="no-code", branch="only-non-code-blocks")
        best = max(len(b["body"]) for b in pool)
        pick = [b for b in pool if len(b["body"]) == best][-1]     # ties: the last one
    if not pick["body"].strip():
        return dict(base, status="no-code", branch="empty-block", info=pick["info"], terminated=pick["terminated"])
    return dict(base, status="ok", branch=branch, code=pick["body"], info=pick["info"], terminated=pick["terminated"])
