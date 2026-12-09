"""The test files: download one archive per test version and check every file against the file list in git.

The file list (tasks/tests.json) holds the test version, where the archive is and the sha256 of every file:

    {"tests_version": "1", "archive_url": "https://...", "archive_sha256": "...",
     "files": {"T2/r0_a_1.in": "<sha256>", "T2/r0_a_1.out": "<sha256>"}}

The archive is a .tar.gz of the same paths. It is unpacked into a new folder next to the target, every file is
checked, and only then does the folder become the target (the git-ignored tests/ folder). A file that is missing, one
that is not in the list, or one whose sha256 differs is an error. Nothing from the archive is ever run here.
"""
import hashlib
import json
import os
import shutil
import tarfile
import tempfile
import urllib.request

CHUNK = 1 << 20
SHA256_LENGTH = 64


class TestFilesError(ValueError):
    __test__ = False


def sha256_path(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(CHUNK), b""):
            h.update(block)
    return h.hexdigest()


def _is_sha256(value):
    return isinstance(value, str) and len(value) == SHA256_LENGTH and all(c in "0123456789abcdef" for c in value)


def _clean_name(name):
    parts = name.split("/")
    return len(parts) == 2 and all(p not in ("", ".", "..") for p in parts) and "\\" not in name


def load_list(path):
    """Read and check a file list. Returns the parsed file."""
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise TestFilesError("%s: not a file list" % path)
    if not isinstance(data.get("tests_version"), str) or not data["tests_version"]:
        raise TestFilesError("%s: no tests_version" % path)
    files = data.get("files")
    if not isinstance(files, dict) or not files:
        raise TestFilesError("%s: no files" % path)
    for name, digest in files.items():
        if not _clean_name(name):
            raise TestFilesError("%s: %r is not <task folder>/<file>" % (path, name))
        if not _is_sha256(digest):
            raise TestFilesError("%s: %s: not a sha256" % (path, name))
    if "archive_sha256" in data and not _is_sha256(data["archive_sha256"]):
        raise TestFilesError("%s: archive_sha256 is not a sha256" % path)
    return data


def check_versions(listing, task_versions):
    """task_versions: {task folder: tests_version} from the task registry. Every task that has files in the list must
    agree with the version of the list."""
    folders = {name.split("/")[0] for name in listing["files"]}
    for folder in sorted(folders):
        got = task_versions.get(folder)
        if got != listing["tests_version"]:
            raise TestFilesError("task folder %s: the registry says tests_version %r, the file list says %r"
                                 % (folder, got, listing["tests_version"]))


def verify(listing, root, folders=None):
    """Check the files under root against the list. folders limits the check to those task folders.
    Raises TestFilesError naming every problem (at most 20 shown)."""
    wanted = {n: d for n, d in listing["files"].items() if folders is None or n.split("/")[0] in folders}
    if folders is not None:
        unknown = sorted(set(folders) - {n.split("/")[0] for n in listing["files"]})
        if unknown:
            raise TestFilesError("the file list has no files for %s" % ", ".join(unknown))
    present = set()
    for folder in sorted({n.split("/")[0] for n in wanted}):
        base = os.path.join(root, folder)
        if os.path.isdir(base):
            present.update("%s/%s" % (folder, f) for f in os.listdir(base))
    problems = ["missing: %s" % n for n in sorted(set(wanted) - present)]
    problems += ["not in the list: %s" % n for n in sorted(present - set(wanted))]
    for name in sorted(set(wanted) & present):
        path = os.path.join(root, *name.split("/"))
        if os.path.islink(path) or not os.path.isfile(path):
            problems.append("not a plain file: %s" % name)
        elif sha256_path(path) != wanted[name]:
            problems.append("sha256 differs: %s" % name)
    if problems:
        extra = "" if len(problems) <= 20 else " (and %d more)" % (len(problems) - 20)
        raise TestFilesError("the test files do not match the list: " + "; ".join(problems[:20]) + extra)


def _download(url, dest):
    with urllib.request.urlopen(url, timeout=120) as response, open(dest, "wb") as out:
        shutil.copyfileobj(response, out, CHUNK)


def _unpack(archive, into):
    """Unpack plain files of the form <folder>/<file>; anything else in the archive is an error."""
    with tarfile.open(archive, "r:gz") as tar:
        for member in tar:
            if member.isdir():
                continue
            if not member.isreg() or not _clean_name(member.name):
                raise TestFilesError("the archive holds %r, which is not <task folder>/<file>" % member.name)
            target = os.path.join(into, *member.name.split("/"))
            os.makedirs(os.path.dirname(target), exist_ok=True)
            if os.path.exists(target):
                raise TestFilesError("the archive holds %s twice" % member.name)
            with tar.extractfile(member) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out, CHUNK)


def fetch(listing, dest, url=None):
    """Download the archive for the list, check it and put the files in dest (replacing what is there).
    url overrides archive_url (a file:// or http(s):// URL)."""
    url = url or listing.get("archive_url")
    if not url:
        raise TestFilesError("no archive_url in the file list and none given")
    parent = os.path.dirname(os.path.abspath(dest))
    os.makedirs(parent, exist_ok=True)
    work = tempfile.mkdtemp(prefix=".tests-download-", dir=parent)
    try:
        archive = os.path.join(work, "archive.tar.gz")
        try:
            _download(url, archive)
        except OSError as exc:
            raise TestFilesError("download of %s failed: %s" % (url, exc)) from None
        if "archive_sha256" in listing and sha256_path(archive) != listing["archive_sha256"]:
            raise TestFilesError("the archive's sha256 differs from the list")
        unpacked = os.path.join(work, "files")
        os.makedirs(unpacked)
        try:
            _unpack(archive, unpacked)
        except (tarfile.TarError, OSError) as exc:
            raise TestFilesError("the archive could not be read: %s" % exc) from None
        verify(listing, unpacked)
        old = os.path.join(work, "old")
        if os.path.lexists(dest):
            os.rename(dest, old)
        os.rename(unpacked, dest)
    finally:
        shutil.rmtree(work, ignore_errors=True)
