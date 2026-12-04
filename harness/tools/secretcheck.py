"""Matching code shared by the pre-push hook and check_text.

Two private lists drive it (neither is tracked):

  private-words.local   one term per line. A plain line is a whole-word match;
                        a line starting "re:" is a regular expression. Case is
                        ignored. Blank lines and lines starting "#" are skipped.
  leave-out.local       one entry per line:
                          sha256:<hex>        content of a left-out file
                          name:<file name>    base name of a left-out file
                          path:<dir/file>     path ending of a left-out file
                          func:<identifier>   function name from left-out code

Everything here fails closed: anything that cannot be read, parsed or looked
into raises CheckError. Matched terms are never printed.
"""

import bz2
import gzip
import hashlib
import io
import lzma
import os
import re
import subprocess
import tarfile
import zipfile
import zlib
from pathlib import Path

WORDS_FILE = "private-words.local"
LEAVE_OUT_FILE = "leave-out.local"

MAX_DEPTH = 6
MAX_UNPACKED_BYTES = 4 * 1024 ** 3
_CHUNK = 1 << 20


class CheckError(Exception):
    """The check could not be completed. Callers must treat this as a failure."""


# --- lists -----------------------------------------------------------------

def find_list(top, name):
    """Path of a list: at the top of this work tree, else in the main work tree.

    A list that exists at the top is used even if it is broken or empty.
    """
    own = Path(top) / name
    if os.path.lexists(own):
        return own
    env = {k: v for k, v in os.environ.items()
           if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR")}
    try:
        result = subprocess.run(["git", "-C", str(top), "rev-parse", "--show-toplevel",
                                 "--git-common-dir"], capture_output=True, env=env)
    except OSError:
        return own
    lines = os.fsdecode(result.stdout).split("\n")
    if result.returncode != 0 or len(lines) != 3:
        return own
    # "top" must itself be a work tree: never borrow from an enclosing repository.
    if Path(lines[0]).resolve() != Path(top).resolve():
        return own
    common = (Path(top) / lines[1]).resolve()
    main = common.parent / name
    if common.name == ".git" and os.path.lexists(main):
        return main
    return own


def _list_entries(path, label):
    """Return [(line number, entry)] for a list file; fail if missing or empty."""
    try:
        with open(path, "rb") as handle:
            text = handle.read().decode("utf-8-sig")
    except FileNotFoundError:
        raise CheckError(f"{label} is missing: {path}") from None
    except (OSError, UnicodeError) as exc:
        raise CheckError(f"{label} cannot be read ({type(exc).__name__}): {path}") from None
    entries = []
    for number, line in enumerate(text.split("\n"), 1):
        entry = line.strip()
        if entry and not entry.startswith("#"):
            entries.append((number, entry))
    if not entries:
        raise CheckError(f"{label} is empty: {path}")
    return entries


class WordList:
    def __init__(self, path):
        self.terms = []  # (line number, compiled pattern, lower-case literal or None)
        for number, entry in _list_entries(path, WORDS_FILE):
            literal = None
            if entry.startswith("re:"):
                source = entry[3:]
            else:
                # Whole word: no letter or digit on either side. "_" separates.
                source = r"(?<![^\W_])" + re.escape(entry) + r"(?![^\W_])"
                literal = entry.lower()
            try:
                pattern = re.compile(source, re.IGNORECASE | re.MULTILINE)
            except (re.error, OverflowError, RecursionError):
                raise CheckError(f"{WORDS_FILE} line {number}: bad regular expression") from None
            if not source or pattern.search(""):
                raise CheckError(f"{WORDS_FILE} line {number}: pattern matches empty text")
            self.terms.append((number, pattern, literal))

    def search(self, text):
        """Yield (list line number, match start) for the first hit of each term."""
        lowered = text.lower() if text.isascii() else None
        for number, pattern, literal in self.terms:
            # Cheap pre-filter for plain words; exact only for ASCII.
            if lowered is not None and literal is not None and literal not in lowered:
                continue
            match = pattern.search(text)
            if match:
                yield number, match.start()

    def redact(self, text):
        for _, pattern, _ in self.terms:
            text = pattern.sub("[redacted]", text)
        return printable(text)


class LeaveOutList:
    def __init__(self, path):
        self.fingerprints = {}
        self.names = {}
        self.paths = {}
        self.functions = {}
        for number, entry in _list_entries(path, LEAVE_OUT_FILE):
            kind, _, value = entry.partition(":")
            value = value.strip()
            if kind == "sha256" and re.fullmatch(r"[0-9a-fA-F]{64}", value):
                self.fingerprints[value.lower()] = number
            elif kind == "name" and value and "/" not in value:
                self.names[value.lower()] = number
            elif kind == "path" and "/" in value.strip("/"):
                self.paths[value.strip("/").lower()] = number
            elif kind == "func" and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value):
                self.functions[value] = number
            else:
                raise CheckError(f"{LEAVE_OUT_FILE} line {number}: not a valid entry")
        self._function_pattern = None
        if self.functions:
            names = sorted(self.functions, key=len, reverse=True)
            self._function_pattern = re.compile(
                r"(?<![A-Za-z0-9_])(?:" + "|".join(map(re.escape, names)) + r")(?![A-Za-z0-9_])")

    def match_path(self, path):
        """Yield (what, list line number) if a path is that of a left-out file."""
        inner = path.rsplit("!", 1)[-1]
        base = inner.rstrip("/").rsplit("/", 1)[-1].lower()
        if base in self.names:
            yield "left-out file name", self.names[base]
        for candidate in {inner.lower(), path.replace("!", "/").lower()}:
            for suffix, number in self.paths.items():
                if candidate == suffix or candidate.endswith("/" + suffix):
                    yield "left-out file path", number

    def match_fingerprint(self, data):
        for blob in (data, data.replace(b"\r\n", b"\n")):
            number = self.fingerprints.get(hashlib.sha256(blob).hexdigest())
            if number is not None:
                yield "left-out file content", number
                return

    def search_functions(self, text):
        """Yield (list line number, match start) for the first use of each name."""
        if self._function_pattern is None:
            return
        seen = set()
        for match in self._function_pattern.finditer(text):
            if match.group() not in seen:
                seen.add(match.group())
                yield self.functions[match.group()], match.start()


# --- content ---------------------------------------------------------------

def printable(text):
    """Make a path or ref name safe to print on a terminal."""
    return "".join(ch if ch.isprintable() else "?" for ch in text)


def text_views(data):
    """Decodings of some bytes under which a term should be searched for."""
    views = [data.decode("utf-8", "surrogateescape")]
    if data[:4] in (b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff"):
        views.append(data.decode("utf-32", "replace"))
    elif data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        views.append(data.decode("utf-16", "replace"))
    if b"\x00" in data:
        # Binary data, or UTF-16 without a byte order mark.
        views.append(data.replace(b"\x00", b"").decode("utf-8", "surrogateescape"))
    return views


_UNSUPPORTED_MAGIC = (
    (b"\x28\xb5\x2f\xfd", "zstd"),
    (b"7z\xbc\xaf\x27\x1c", "7z"),
    (b"Rar!\x1a\x07", "rar"),
    (b"\x04\x22\x4d\x18", "lz4"),
    (b"\x02\x21\x4c\x18", "lz4"),
    (b"\x1f\x9d", "compress"),
    (b"\x1f\xa0", "compress"),
    (b"LZIP", "lzip"),
    (b"MSCF\x00\x00\x00\x00", "cab"),
    (b"!<arch>\n", "ar"),
    (b"%PDF-", "PDF"),
)
_UNSUPPORTED_SUFFIX = (".zst", ".zstd", ".7z", ".rar", ".lz4", ".lz", ".lzma", ".br",
                       ".z", ".cab", ".pdf")
_CLAIMED_SUFFIX = {
    "gzip": (".gz", ".tgz"),
    "bzip2": (".bz2", ".tbz", ".tbz2"),
    "xz": (".xz", ".txz"),
    "zip": (".zip", ".whl", ".jar"),
    "tar": (".tar",),
}


def _container_kind(path, data):
    """Return the archive kind of some bytes, or None for an ordinary file."""
    lower = path.lower()
    for magic, label in _UNSUPPORTED_MAGIC:
        if data.startswith(magic):
            raise CheckError(f"cannot look inside {label} data")
    if lower.endswith(_UNSUPPORTED_SUFFIX):
        raise CheckError("cannot look inside this compressed file type")
    if data[257:262] == b"ustar":
        kind = "tar"
    elif data.startswith(b"\x1f\x8b"):
        kind = "gzip"
    elif re.match(rb"BZh[1-9](1AY&SY|\x17rE8P\x90)", data):
        kind = "bzip2"
    elif data.startswith(b"\xfd7zXZ\x00"):
        kind = "xz"
    elif data.startswith((b"PK\x03\x04", b"PK\x05\x06")) or zipfile.is_zipfile(io.BytesIO(data)):
        kind = "zip"
    else:
        kind = None
    for claimed, suffixes in _CLAIMED_SUFFIX.items():
        if lower.endswith(suffixes) and kind != claimed:
            if claimed == "tar" and kind is None:
                return "tar"  # old tar format without a magic number
            raise CheckError(f"named as a {claimed} file but is not one")
    return kind


class _Budget:
    def __init__(self):
        self.left = MAX_UNPACKED_BYTES

    def take(self, count):
        self.left -= count
        if self.left < 0:
            raise CheckError("archive unpacks to more than the size cap")


def _read_all(handle, budget):
    parts = []
    while True:
        chunk = handle.read(_CHUNK)
        if not chunk:
            return b"".join(parts)
        budget.take(len(chunk))
        parts.append(chunk)


def _decompress_streams(data, factory, budget):
    """bz2 and xz, refusing truncated input and unexplained trailing bytes."""
    parts = []
    rest = data
    while rest:
        engine = factory()
        feed = rest
        while not engine.eof:
            chunk = engine.decompress(feed, _CHUNK)
            feed = b""
            budget.take(len(chunk))
            parts.append(chunk)
            if engine.needs_input and not engine.eof:
                raise CheckError("compressed data is truncated")
        rest = engine.unused_data
        if factory is lzma.LZMADecompressor:
            rest = rest.lstrip(b"\x00")
    return b"".join(parts)


def _stripped_name(path):
    base = path.rsplit("!", 1)[-1].rsplit("/", 1)[-1]
    lower = base.lower()
    for suffix, replacement in ((".tgz", ".tar"), (".tbz2", ".tar"), (".tbz", ".tar"),
                                (".txz", ".tar"), (".gz", ""), (".bz2", ""), (".xz", "")):
        if lower.endswith(suffix) and len(base) > len(suffix):
            return base[:-len(suffix)] + replacement
    return "content"


def _members(path, data, kind, budget):
    """Yield (member name, bytes, may itself be an archive)."""
    if kind == "gzip":
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as handle:
            yield _stripped_name(path), _read_all(handle, budget), True
    elif kind in ("bzip2", "xz"):
        factory = bz2.BZ2Decompressor if kind == "bzip2" else lzma.LZMADecompressor
        yield _stripped_name(path), _decompress_streams(data, factory, budget), True
    elif kind == "zip":
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            for info in archive.infolist():
                if info.flag_bits & 0x1:
                    raise CheckError("zip member is encrypted")
                if info.is_dir():
                    yield info.filename, b"", False
                    continue
                with archive.open(info) as handle:
                    yield info.filename, _read_all(handle, budget), True
    else:
        end = 0
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
            for info in archive:
                blocks = (info.size + 511) // 512 if info.isreg() else 0
                end = max(end, info.offset_data + blocks * 512)
                if info.isreg():
                    budget.take(info.size)
                    content = archive.extractfile(info).read()
                    if len(content) != info.size:
                        raise CheckError("tar member is truncated")
                    yield info.name, content, True
                elif info.issym() or info.islnk():
                    yield info.name, info.linkname.encode("utf-8", "surrogateescape"), False
                else:
                    yield info.name, b"", False
        if data[end:].strip(b"\x00"):
            raise CheckError("tar has data after its last readable member")


def layers(path, data, _depth=0, _budget=None, _unpack=True):
    """Yield (path, bytes) for a file and for everything packed inside it.

    Members are named "archive!member".
    """
    budget = _budget or _Budget()
    yield path, data
    if not _unpack:
        return
    try:
        kind = _container_kind(path, data)
        if kind is None:
            return
        if _depth >= MAX_DEPTH:
            raise CheckError("archives are nested too deeply")
        for name, content, unpack in _members(path, data, kind, budget):
            yield from layers(f"{path}!{name}", content, _depth + 1, budget, unpack)
    except CheckError as exc:
        if str(exc).startswith("in "):
            raise
        raise CheckError(f"in {printable(path)}: {exc}") from None
    except (OSError, EOFError, ValueError, KeyError, RuntimeError, NotImplementedError,
            zlib.error, lzma.LZMAError, tarfile.TarError, zipfile.BadZipFile) as exc:
        raise CheckError(f"in {printable(path)}: cannot read archive ({type(exc).__name__})") from None


# --- checks ----------------------------------------------------------------

def _line_of(text, offset):
    return text.count("\n", 0, offset) + 1


class Findings:
    """Collected hits, worded so that no private word is ever shown."""

    def __init__(self, words):
        self.words = words
        self.items = []
        self._seen = set()

    def add(self, what, list_name, list_line, where):
        try:
            where = self.words.redact(where)
        except RecursionError:
            where = "[location hidden]"
        item = f"{what} ({list_name} line {list_line}): {where}"
        if item not in self._seen:
            self._seen.add(item)
            self.items.append(item)

    def note(self, text):
        if text not in self._seen:
            self._seen.add(text)
            self.items.append(text)

    def words_in(self, data, where):
        for view in text_views(data):
            for list_line, offset in self.words.search(view):
                self.add("private word", WORDS_FILE, list_line,
                         f"{where}, line {_line_of(view, offset)}")

    def words_in_name(self, name, where):
        for list_line, _ in self.words.search(name):
            self.add("private word", WORDS_FILE, list_line, where)

    def leave_out_in(self, leave_out, path, data, where):
        for what, list_line in leave_out.match_path(path):
            self.add(what, LEAVE_OUT_FILE, list_line, where)
        for what, list_line in leave_out.match_fingerprint(data):
            self.add(what, LEAVE_OUT_FILE, list_line, where)
        for view in text_views(data):
            for list_line, offset in leave_out.search_functions(view):
                self.add("left-out function name", LEAVE_OUT_FILE, list_line,
                         f"{where}, line {_line_of(view, offset)}")
