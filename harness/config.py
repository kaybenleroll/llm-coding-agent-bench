"""Endpoint catalogue, run file and key files, and how they combine with the command line (see README.md).

Every refusal is a ConfigError. Its message never holds a value from a file, the command line or a key.
"""
import json
import math
import os
import re
import stat
import sys
import urllib.parse

import archive as A
import client as C

CATALOGUE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "endpoints.json")
KEYS_DIR = os.path.expanduser("~/.config/llm-coding-agent-bench/keys")
KEY_NAME = r"[A-Za-z0-9_-]{1,64}"
KEY_FILE_BYTES = 4096
KINDS = ("openai", "openrouter")
BILLING = ("per-request", "time", "free")
EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")    # of a model's "reasoning" in a run file
DEFAULTS = {"tasks": ["recurrence", "aggregation", "orderbook", "graph"],
            "languages": ["python", "go", "rust", "typescript", "cpp", "java"],
            "rungs": [0, 1, 2], "repeats": 3, "max_tokens": 32768, "temperature": None, "seed_base": 1000, "cap_s": 1200.0,
            "budget_usd": None, "report_style": None}

# name: (types, test of the value, what it must be). bool is not an int: the type is matched exactly.
NUMBERS = {
    "max_tokens": ((int,), lambda v: v >= 1, "a whole number, at least 1"),
    "repeats": ((int,), lambda v: v >= 1, "a whole number, at least 1"),
    "seed_base": ((int,), lambda v: v >= 0, "a whole number, at least 0"),
    "rungs": ((int,), lambda v: v >= 0, "whole numbers, at least 0"),
    "cap_s": ((int, float), lambda v: 0 < v <= 86400, "a number above 0 and at most 86400"),
    "temperature": ((int, float), lambda v: 0 <= v <= 2, "a number from 0 to 2"),
    "budget_usd": ((int, float), lambda v: 0 < v <= sys.float_info.max, "a number above 0"),
    # command line only
    "max_consecutive_errors": ((int,), lambda v: v >= 1, "a whole number, at least 1"),
    "sandbox_mem_mb": ((int,), lambda v: v >= 1, "a whole number, at least 1"),
    "sandbox_cpus": ((int, float), lambda v: 0 < v < math.inf, "a number above 0"),
    "machine_factor": ((int, float), lambda v: 0 < v < math.inf, "a number above 0"),
    "compile_timeout_s": ((int, float), lambda v: 0 < v < math.inf, "a number above 0"),
}

# The agent runs (agent_run.py) read the run file's "agent" object; run.py ignores it. The role limits are the plan's.
AGENT_DEFAULTS = {"context_window": 128000, "command_s": 120, "disk_mb": 512,
                  "roles": {"worker": {"turns": 100, "wall_s": 3600}, "planner": {"turns": 20, "wall_s": 600},
                            "scout": {"turns": 20, "wall_s": 900}}}
AGENT_NUMBERS = {
    "context_window": ((int,), lambda v: v >= 1, "a whole number, at least 1"),
    "command_s": ((int,), lambda v: 1 <= v <= 86400, "a whole number from 1 to 86400"),
    "disk_mb": ((int,), lambda v: 1 <= v <= 1000000, "a whole number from 1 to 1000000"),
    "turns": ((int,), lambda v: 1 <= v <= 10000, "a whole number from 1 to 10000"),
    "wall_s": ((int, float), lambda v: 0 < v <= 86400, "a number above 0 and at most 86400"),
}


class ConfigError(ValueError):
    pass


def check_number(name, value, table=NUMBERS):
    types, good, must = table[name]
    # the range test comes first: it is False for nan, and it keeps a huge int away from isfinite
    if type(value) not in types or not good(value) or (type(value) is float and not math.isfinite(value)):
        raise ConfigError("%s must be %s" % (name, must))


def _refuse_constant(_):
    raise ConfigError("NaN and Infinity are not allowed")


def _no_duplicates(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ConfigError("a field appears twice")
    return obj


def _load(path, what):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh, parse_constant=_refuse_constant, object_pairs_hook=_no_duplicates)
    except ConfigError as exc:
        raise ConfigError("%s: %s" % (what, exc)) from None
    except OSError:
        raise ConfigError("%s: cannot be read" % what) from None
    except (ValueError, RecursionError):
        raise ConfigError("%s: not valid JSON" % what) from None


def _fields(obj, allowed, where):
    if not isinstance(obj, dict):
        raise ConfigError("%s must be an object" % where)
    for name in obj:
        if name not in allowed:
            if re.search("key|token|secret|auth|password", name, re.IGNORECASE):
                raise ConfigError("%s: keys do not go in config files" % where)
            raise ConfigError("%s: unknown field (allowed: %s)" % (where, ", ".join(allowed)))


def _text(value, where):
    if not isinstance(value, str) or not value:
        raise ConfigError("%s must be a non-empty string" % where)


def _endpoint(obj, allowed, where):
    """A catalogue entry or a run-file endpoint object: base_url and billing are required, key is a key *name*."""
    _fields(obj, allowed, where)
    _text(obj.get("base_url"), "%s: base_url" % where)
    if obj.get("billing") not in BILLING:
        raise ConfigError("%s: billing must be one of %s" % (where, ", ".join(BILLING)))
    if "kind" in allowed and obj.get("kind") not in KINDS:
        raise ConfigError("%s: kind must be one of %s" % (where, ", ".join(KINDS)))
    if "key" in obj and not (isinstance(obj["key"], str) and re.fullmatch(KEY_NAME, obj["key"])):
        raise ConfigError("%s: key must be the name of a key file (%s), never a key" % (where, KEY_NAME))


def load_catalogue(path=None):
    """{name: {base_url, kind, billing, key?}} from the catalogue file (default CATALOGUE_PATH)."""
    data = _load(path or CATALOGUE_PATH, "catalogue")
    _fields(data, ("endpoints",), "catalogue")
    entries = data.get("endpoints")
    if not isinstance(entries, dict):
        raise ConfigError("catalogue: endpoints must be an object")
    for entry in entries.values():
        _endpoint(entry, ("base_url", "kind", "billing", "key"), "catalogue entry")
    return entries


def load_run_file(path):
    """The run file as a dict. Every field is optional here; resolve() says what is missing."""
    data = _load(path, "run file")
    lists = ("models", "tasks", "languages", "rungs")
    _fields(data, ("endpoint", "models", "tasks", "languages", "rungs", "repeats", "max_tokens", "temperature",
                   "seed_base", "cap_s", "provider", "budget_usd", "report_style", "agent"), "run file")
    for name, value in data.items():
        if name == "agent":
            _agent(value)
        elif name == "endpoint":
            if isinstance(value, str) and value:
                continue
            _endpoint(value, ("base_url", "billing", "key"), "run file endpoint")
        elif name in ("provider", "report_style"):
            _text(value, "run file: %s" % name)
        elif name in lists:
            if not isinstance(value, list) or not value:
                raise ConfigError("run file: %s must be a non-empty list" % name)
            for item in value:
                if name == "rungs":
                    check_number(name, item)
                elif name == "models" and isinstance(item, dict):
                    _fields(item, ("model", "provider", "reasoning", "max_tokens"), "run file model")
                    _text(item.get("model"), "run file model: model")
                    if "provider" in item:
                        _text(item["provider"], "run file model: provider")
                    if "reasoning" in item:
                        check_reasoning(item["reasoning"])
                    if "max_tokens" in item:
                        check_number("max_tokens", item["max_tokens"])
                else:
                    _text(item, "run file: each of %s" % name)
        else:
            check_number(name, value)
    return data


def check_reasoning(value, where="run file model: reasoning"):
    """ConfigError unless `value` is exactly {"effort": one of EFFORTS}. It is stored and sent as it is."""
    if not (isinstance(value, dict) and list(value) == ["effort"] and value["effort"] in EFFORTS):
        raise ConfigError('%s must be {"effort": one of %s}' % (where, ", ".join(EFFORTS)))


def model_entry(run_file, name):
    """The object the run file's "models" list holds for this model, or {} for a bare name or none at all."""
    for item in (run_file or {}).get("models", []):
        if isinstance(item, dict) and item["model"] == name:
            return item
    return {}


def _agent(obj):
    _fields(obj, ("context_window", "command_s", "disk_mb", "roles"), "run file agent")
    for name, value in obj.items():
        if name != "roles":
            check_number(name, value, AGENT_NUMBERS)
    roles = obj.get("roles", {})
    _fields(roles, tuple(AGENT_DEFAULTS["roles"]), "run file agent roles")
    for role in roles.values():
        _fields(role, ("turns", "wall_s"), "run file agent role")
        for name, value in role.items():
            check_number(name, value, AGENT_NUMBERS)


def agent_settings(run_file):
    """The "agent" object of a checked run file (or None), filled in with AGENT_DEFAULTS."""
    given = (run_file or {}).get("agent", {})
    out = {name: given.get(name, default) for name, default in AGENT_DEFAULTS.items() if name != "roles"}
    out["roles"] = {name: dict(default, **given.get("roles", {}).get(name, {}))
                    for name, default in AGENT_DEFAULTS["roles"].items()}
    return out


def read_key(name):
    """The key in KEYS_DIR/name. The folder must be yours and mode 700, the file yours and mode 600."""
    if not re.fullmatch(KEY_NAME, name):
        raise ConfigError("a key name must match %s" % KEY_NAME)

    def refuse(why):
        raise ConfigError("key %s: %s" % (name, why))

    try:
        folder = os.lstat(KEYS_DIR)
    except OSError:
        refuse("the keys folder cannot be found")
    if not stat.S_ISDIR(folder.st_mode):
        refuse("the keys folder is not a real directory")
    if folder.st_uid != os.getuid():
        refuse("the keys folder is not owned by you")
    if stat.S_IMODE(folder.st_mode) != 0o700:
        refuse("the keys folder must have mode 700")
    try:
        fd = os.open(os.path.join(KEYS_DIR, name), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        refuse("the file cannot be opened (missing, or a symbolic link)")
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            refuse("not a regular file")
        if info.st_uid != os.getuid():
            refuse("the file is not owned by you")
        if stat.S_IMODE(info.st_mode) != 0o600:
            refuse("the file must have mode 600")
        if not 0 < info.st_size <= KEY_FILE_BYTES:
            refuse("the file is empty or too long")
        data = os.read(fd, KEY_FILE_BYTES)
    finally:
        os.close(fd)
    text = data.decode("utf-8", "replace")
    if text.endswith("\n"):
        text = text[:-2] if text.endswith("\r\n") else text[:-1]
    if not re.fullmatch(C.KEY_PATTERN, text):
        refuse("the file must hold one key of at least 8 characters from A-Z a-z 0-9 . _ ~ + / = -")
    return text


def _host(url):
    try:
        return (urllib.parse.urlparse(url).hostname or "").rstrip(".")
    except ValueError:
        return ""                       # check_endpoint refuses such a URL


def resolve(args, run_file, catalogue):
    """Fill `args` in place: command line, then run file, then catalogue (endpoint fields only), then default.

    Sets base_url, kind, billing, key_name, models, pins ({model: provider slug or None}), reasoning ({model: the
    "reasoning" object of its entry in the run file, or None}), model_max_tokens ({model: the "max_tokens" of its entry,
    or else the run-wide one}) and every option that the run file may also hold.
    """
    run_file = run_file or {}
    typed = args.base_url is not None           # read now: args.base_url is filled in below
    if typed:
        # replaces the whole endpoint, including any in the run file: no key and no provider
        if args.billing is None:
            raise ConfigError("--base-url needs --billing (%s)" % ", ".join(BILLING))
        entry, ad_hoc = {"base_url": args.base_url, "billing": args.billing}, True
    else:
        if args.billing is not None:
            raise ConfigError("--billing is allowed only with --base-url")
        chosen = run_file.get("endpoint")
        if chosen is None:
            raise ConfigError("no endpoint: use --base-url, or a --run-file that names one")
        if isinstance(chosen, str):
            if chosen not in catalogue:
                raise ConfigError("the run file names an endpoint that is not in the catalogue")
            entry, ad_hoc = catalogue[chosen], False
        else:
            entry, ad_hoc = chosen, True
            if "key" in entry and entry["key"] in {e.get("key") for e in catalogue.values()}:
                raise ConfigError("a run-file endpoint object may not use the key name of a catalogue entry")
    if ad_hoc and entry["billing"] != "per-request":
        paid = {_host(e["base_url"]) for e in catalogue.values() if e["billing"] == "per-request"}
        if _host(entry["base_url"]) in paid - {""}:
            raise ConfigError("this host bills per request in the catalogue: declare billing per-request")
    args.base_url, args.billing = entry["base_url"], entry["billing"]
    args.kind, args.key_name = entry.get("kind", "openai"), entry.get("key")

    entries = [args.model] if args.model is not None else list(run_file.get("models", []))
    # --base-url replaces the whole endpoint, so it drops every pin
    top = None if typed else run_file.get("provider")
    args.models, args.pins = [], {}
    for item in entries:
        name, pin = (item["model"], item.get("provider")) if isinstance(item, dict) else (item, None)
        args.models.append(name)
        args.pins[name] = None if typed else pin or top
    # by name, so that --model keeps its entry's setting; --base-url drops it with the pins
    args.reasoning = {name: None if typed else model_entry(run_file, name).get("reasoning") for name in args.models}
    if not args.models or not all(args.models):
        raise ConfigError("no model: use --model, or a --run-file with models")
    if len({A.slug(m) for m in args.models}) != len(args.models):
        raise ConfigError("two models would share one record folder")
    if args.kind == "openrouter" and not all(args.pins.values()):
        raise ConfigError("an openrouter endpoint needs a provider pin for every model (provider in the run file)")
    if args.kind == "openai" and (top or any(args.pins.values())):
        raise ConfigError("a provider pin is only for an openrouter endpoint")
    if args.kind != "openrouter" and any(args.reasoning.values()):
        raise ConfigError("a reasoning setting is only for an openrouter endpoint")

    for name, default in DEFAULTS.items():
        if getattr(args, name) is None:
            setattr(args, name, run_file.get(name, default))
    for name in NUMBERS:
        value = getattr(args, name)
        if value is None:
            continue
        for item in value if name == "rungs" else [value]:
            check_number(name, item)
    # by name, as reasoning: a model's own limit wins over the run-wide one, --max-tokens included
    args.model_max_tokens = {name: (None if typed else model_entry(run_file, name).get("max_tokens")) or args.max_tokens
                             for name in args.models}
    if args.billing == "per-request" and args.budget_usd is None and not args.dry_run:
        raise ConfigError("an endpoint that bills per request needs a budget: budget_usd in the run file or --budget-usd")
    if args.budget_usd is not None:
        args.budget_usd = float(args.budget_usd)
    args.cap_s = float(args.cap_s)
    if args.temperature is not None:
        args.temperature = float(args.temperature)
    return args
