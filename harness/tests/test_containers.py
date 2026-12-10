"""Tests for the containers: fixed versions, offline libraries and limits.

PinTests, ListTests, FingerprintTests and RaiseLimitTests need only the files in
the repository (the last with stand-ins for podman, unshare and mount).
ImageTests and LimitTests need podman and the images of the current container
version (containers/build); without them they are skipped. LimitTests fail on a
machine that does not apply the limits.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CONTAINERS = REPO / "containers"
IMAGE = CONTAINERS / "image"
SMOKE = CONTAINERS / "smoke"
WORK = REPO / ".scratch" / "container-tests"
LANGUAGES = {"python": "py", "go": "go", "rust": "rs", "typescript": "ts", "cpp": "cpp", "java": "java"}


def entry_file(language):
    languages = json.loads((REPO / "harness" / "languages.json").read_text())
    return languages[language]["entry_file"]


def read(*parts):
    return IMAGE.joinpath(*parts).read_text()


def entries(text):
    return [line.strip() for line in text.splitlines()
            if line.strip() and not line.lstrip().startswith("#")]


def listed():
    return json.loads((CONTAINERS / "packages.json").read_text())


def pairs(language):
    data = listed()[language]
    return sorted(tuple(item.split(" ", 1)) for item in data["packages"] + data["not_offered"])


def container_version(*extra):
    return subprocess.run([sys.executable, "-I", str(CONTAINERS / "fingerprint"), *extra],
                          capture_output=True, text=True, check=True).stdout.strip()


def python_pins():
    text = "\n".join(entries(read("python", "constraints.txt"))).replace("\\\n", " ")
    return [line.split() for line in text.splitlines()]


def go_requirements():
    return dict(re.findall(r"^(?:require\s+|\t)(\S+)\s+(v\S+)", read("go", "go.mod"), re.M))


def rust_locked():
    lock = tomllib.loads(read("rust", "Cargo.lock"))
    return [p for p in lock["package"] if p["name"] != "solution"]


class PinTests(unittest.TestCase):
    def test_every_base_image_is_fixed_by_digest(self):
        pinned = r"docker\.io/library/\w+@sha256:[0-9a-f]{64}"
        compiler = re.findall(rf"^FROM\s+({pinned})$", read("Containerfile.cpp"), re.M)
        self.assertEqual(len(compiler), 1)
        for language in LANGUAGES:
            with self.subTest(language):
                froms = re.findall(r"^FROM\s+(.*)$", read(f"Containerfile.{language}"), re.M)
                # The stage that builds the timer, with the fixed gcc image, then the language image.
                self.assertEqual(len(froms), 2)
                self.assertEqual(froms[0], f"{compiler[0]} AS timer")
                self.assertRegex(froms[1], rf"^{pinned}$")
                self.assertNotRegex(read(f"Containerfile.{language}"), r"@latest\b")

    def test_python_lists_every_package_with_one_version_and_hashes(self):
        names = []
        for pin, *hashes in python_pins():
            self.assertRegex(pin, r"^[A-Za-z0-9_.-]+==[0-9][0-9A-Za-z.]*$")
            self.assertTrue(hashes, pin)
            for value in hashes:
                self.assertRegex(value, r"^--hash=sha256:[0-9a-f]{64}$")
            names.append(pin.split("==")[0])
        self.assertLessEqual(set(entries(read("python", "requirements.txt"))), set(names))
        self.assertIn("--require-hashes", read("Containerfile.python"))

    def test_go_modules_have_a_version_and_a_checksum(self):
        sums = read("go", "go.sum")
        for module, version in go_requirements().items():
            self.assertIn(f"{module} {version} h1:", sums)
        self.assertIn("golang.org/x/exp", go_requirements())

    def test_rust_direct_crates_are_exact_and_locked(self):
        wanted = tomllib.loads(read("rust", "Cargo.toml"))["dependencies"]
        locked = {(p["name"], p["version"]) for p in rust_locked()}
        for name, version in wanted.items():
            self.assertTrue(version.startswith("="), name)
            self.assertIn((name, version[1:]), locked)
        for package in rust_locked():
            self.assertRegex(package["checksum"], r"^[0-9a-f]{64}$")
        self.assertIn("--locked", read("Containerfile.rust"))

    def test_typescript_direct_packages_are_exact_and_locked(self):
        wanted = json.loads(read("typescript", "package.json"))["dependencies"]
        lock = json.loads(read("typescript", "package-lock.json"))["packages"]
        self.assertEqual(lock[""]["dependencies"], wanted)
        for name, version in wanted.items():
            self.assertRegex(version, r"^\d+\.\d+\.\d+$")
            self.assertEqual(lock[f"node_modules/{name}"]["version"], version)
        for path, package in lock.items():
            if path:
                self.assertTrue(package["integrity"].startswith("sha512-"), path)
        self.assertIn("npm ci ", read("Containerfile.typescript"))

    def test_every_copied_file_gets_its_mode_set_in_the_image(self):
        # COPY keeps the mode of the file in the clone: under umask 077 only root could read it.
        for language in LANGUAGES:
            with self.subTest(language):
                text = read(f"Containerfile.{language}")
                timer, image = re.split(r"^FROM\s+docker\S+$", text, flags=re.M)[-2:]
                self.assertIn("&& chmod 755 /sandbox-timer", timer)
                copied = re.findall(r"^COPY (?!--from).*\s(\S+?)/$", image, re.M)
                self.assertEqual(len(copied), 1, copied)
                self.assertIn(f"RUN chmod -R u=rw,go=r,a+X {copied[0]} \\\n", image)

    def test_debian_packages_come_from_a_dated_snapshot_at_fixed_versions(self):
        for language in ("cpp", "java"):
            with self.subTest(language):
                addresses = re.findall(r"^URIs:\s*(\S+)", read(language, "snapshot.sources"), re.M)
                self.assertTrue(addresses)
                for address in addresses:
                    self.assertRegex(
                        address, r"^http://snapshot\.debian\.org/archive/[a-z-]+/\d{8}T\d{6}Z$")
                packages = entries(read(language, "apt-packages.txt"))
                for line in packages:
                    self.assertRegex(line, r"^[a-z0-9.+-]+=\S+$")
                self.assertLessEqual(set(entries(read(language, "apt-direct.txt"))),
                                     {line.split("=")[0] for line in packages})
        for language in LANGUAGES:
            installs = "apt-get install" in read(f"Containerfile.{language}")
            self.assertEqual(installs, language in ("cpp", "java"), language)


class ListTests(unittest.TestCase):
    """The committed package list agrees with the lock files."""

    def test_list_belongs_to_this_container_version(self):
        self.assertEqual(listed()["container_version"], container_version())

    def test_list_holds_exactly_the_locked_packages(self):
        self.assertEqual(pairs("python"),
                         sorted(tuple(pin.split("==")) for pin, *_ in python_pins()))
        self.assertEqual(pairs("go"), sorted(go_requirements().items()))
        self.assertEqual(pairs("rust"), sorted((p["name"], p["version"]) for p in rust_locked()))
        self.assertEqual(listed()["cpp"]["debian_packages"],
                         sorted(entries(read("cpp", "apt-packages.txt"))))
        self.assertEqual(listed()["java"]["debian_packages"],
                         sorted(entries(read("java", "apt-packages.txt"))))
        lock = json.loads(read("typescript", "package-lock.json"))["packages"]
        required = {(path.rsplit("node_modules/", 1)[1], p["version"])
                    for path, p in lock.items() if path and not p.get("optional")}
        optional = {(path.rsplit("node_modules/", 1)[1], p["version"])
                    for path, p in lock.items() if path and p.get("optional")}
        found = set(pairs("typescript"))
        self.assertLessEqual(required, found)
        self.assertLessEqual(found - required, optional)

    def test_only_libraries_a_solution_can_use_are_offered(self):
        go_direct = re.findall(r"^(?:require\s+|\t)(\S+)\s+v\S+[ \t]*$", read("go", "go.mod"), re.M)
        usable = {
            # Every installed Python distribution can be imported.
            "python": {pin.split("==")[0] for pin, *_ in python_pins()},
            # An indirect module may lack what its other packages need.
            "go": set(go_direct),
            # A solution can use only the crates its Cargo.toml names.
            "rust": set(tomllib.loads(read("rust", "Cargo.toml"))["dependencies"]),
            # The compiler is the toolchain, not a library.
            "typescript": set(json.loads(read("typescript", "package.json"))["dependencies"])
            - {"typescript"},
            "cpp": {"Boost", "Eigen"},
            "java": {"commons-collections4", "commons-lang3", "commons-math3", "fastutil",
                     "Guava", "JGraphT"},
        }
        for language in LANGUAGES:
            with self.subTest(language):
                data = listed()[language]
                self.assertEqual({item.split(" ")[0] for item in data["packages"]}, usable[language])
                self.assertLessEqual(set(data), {"toolchain", "packages", "not_offered",
                                                 "debian_packages"})
                self.assertFalse(set(data["packages"]) & set(data["not_offered"]))

    def test_smoke_programs_name_every_listed_library(self):
        for language in LANGUAGES:
            source = (SMOKE / language / entry_file(language)).read_text()
            for item in listed()[language]["packages"]:
                name = item.split(" ")[0]
                if language == "python":
                    pattern = rf"^import {'dateutil' if name == 'python-dateutil' else name}\b"
                elif language == "go":
                    pattern = rf'"{re.escape(name)}[/"]'
                elif language == "rust":
                    pattern = rf"\b{name}::"
                elif language == "typescript":
                    # Type packages are named by what they type.
                    used_as = {"@types/node": "fs", "@types/lodash": "lodash"}
                    pattern = rf'from "{re.escape(used_as.get(name, name))}[/"]'
                elif language == "java":
                    package = {"commons-collections4": "org.apache.commons.collections4",
                               "commons-lang3": "org.apache.commons.lang3",
                               "commons-math3": "org.apache.commons.math3",
                               "fastutil": "it.unimi.dsi.fastutil",
                               "Guava": "com.google.common", "JGraphT": "org.jgrapht"}[name]
                    pattern = rf"^import {re.escape(package)}\."
                else:
                    pattern = {"Boost": r"#include <boost/", "Eigen": r"#include <Eigen/"}[name]
                with self.subTest(language=language, library=name):
                    self.assertRegex(source, re.compile(pattern, re.M))


class FingerprintTests(unittest.TestCase):
    def setUp(self):
        WORK.mkdir(parents=True, exist_ok=True)
        self.folder = Path(tempfile.mkdtemp(dir=WORK))
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.copy = self.folder / "containers"
        shutil.copytree(IMAGE, self.copy / "image")
        shutil.copy(CONTAINERS / "run_sandboxed.sh", self.copy)

    def of_copy(self):
        return container_version("--root", str(self.copy))

    def test_same_files_give_the_same_version(self):
        self.assertRegex(container_version(), r"^[0-9a-f]{64}$")
        self.assertEqual(self.of_copy(), container_version())
        self.assertEqual(container_version("--short"), container_version()[:12])

    def test_any_change_gives_another_version(self):
        for name in ("image/Containerfile.go", "image/rust/Cargo.lock",
                     "image/python/constraints.txt", "image/typescript/package-lock.json",
                     "image/cpp/snapshot.sources", "run_sandboxed.sh"):
            with self.subTest(name):
                before = self.of_copy()
                with open(self.copy / name, "ab") as handle:
                    handle.write(b"\n")
                self.assertNotEqual(self.of_copy(), before)
        image = self.copy / "image"
        before = self.of_copy()
        (image / "added.txt").write_text("a new file\n")
        self.assertNotEqual(self.of_copy(), before)
        before = self.of_copy()
        (image / "added.txt").rename(image / "renamed.txt")
        self.assertNotEqual(self.of_copy(), before)

    def test_another_compile_or_run_command_gives_another_version(self):
        runner = self.copy / "run_sandboxed.sh"
        text = runner.read_text()
        for old, new in (("g++ -O2", "g++ -O1"), ("cargo build --release", "cargo build"),
                         ("go build -p 2", "go build -p 1"), ("CMD=(node ", "CMD=(node --jitless ")):
            with self.subTest(new):
                self.assertIn(old, text)
                runner.write_text(text.replace(old, new))
                self.assertNotEqual(self.of_copy(), container_version())
        runner.write_text(text)
        self.assertEqual(self.of_copy(), container_version())


class DocumentTests(unittest.TestCase):
    def test_readmes_say_that_only_podman_is_supported(self):
        for path in (REPO / "README.md", CONTAINERS / "README.md"):
            with self.subTest(path=path.relative_to(REPO)):
                self.assertIn("Only podman is supported.", path.read_text())


# Stands in for unshare: drops the options and runs the command.
FAKE_UNSHARE = """#!/bin/sh
[ -z "$FAKE_NO_USERNS" ] || exit 1
while [ "${1#--}" != "$1" ]; do shift; done
exec "$@"
"""
# Stands in for mount -t cgroup2 none DIR: plain files, writable or not.
FAKE_MOUNT = """#!/bin/sh
for name in memory.max memory.swap.max pids.max; do
    echo max > "$4/$name"
    chmod "$FAKE_NS_MODE" "$4/$name"
done
"""
# Stands in for podman under check_limits: answers the two containers it starts.
FAKE_PODMAN = """#!/bin/sh
[ "$1" = run ] || exit 0
case "$*" in
    *raise_limits.sh*) printf '%s' "$FAKE_TRIED";;
    *) printf '67108864\\n0\\n32\\n';;
esac
"""


@unittest.skipIf(os.getuid() == 0, "root can write to read-only files")
class RaiseLimitTests(unittest.TestCase):
    """The logic of the attempt to raise limits. No namespace is made and no cgroup touched."""

    def setUp(self):
        WORK.mkdir(parents=True, exist_ok=True)
        self.folder = Path(tempfile.mkdtemp(dir=WORK))
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.bin = self.folder / "bin"
        self.bin.mkdir()

    def environment(self, **tools):
        for name, text in tools.items():
            (self.bin / name).write_text(text)
            (self.bin / name).chmod(0o755)
        env = {**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}", "TMPDIR": str(self.folder)}
        for name in tools:      # never let the real tool run in place of a stand-in
            self.assertEqual(shutil.which(name, path=env["PATH"]), str(self.bin / name))
        return env

    def probe(self, own_mode=0o444, ns_mode="444", userns=True):
        cgroup = self.folder / "cgroup"
        cgroup.mkdir()
        for name, value in (("memory.max", "67108864"), ("memory.swap.max", "0"), ("pids.max", "32")):
            (cgroup / name).write_text(value + "\n")
            (cgroup / name).chmod(own_mode)
        env = self.environment(unshare=FAKE_UNSHARE, mount=FAKE_MOUNT)
        env.update(FAKE_NS_MODE=ns_mode, FAKE_NO_USERNS="" if userns else "1")
        done = subprocess.run(["sh", str(CONTAINERS / "probe" / "raise_limits.sh"), str(cgroup)],
                              env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.splitlines()

    def of(self, view, result):
        return [f"{view} {name} {result}" for name in ("memory.max", "memory.swap.max", "pids.max")]

    def test_refused_writes_are_reported_as_refused(self):
        self.assertEqual(self.probe(), self.of("own-view", "refused")
                         + self.of("new-namespaces", "refused") + ["after 67108864 0 32 "])

    def test_a_limit_that_can_be_written_is_seen(self):
        self.assertEqual(self.probe(own_mode=0o644)[:3], self.of("own-view", "WRITTEN"))

    def test_a_limit_that_can_be_written_from_new_namespaces_is_seen(self):
        self.assertEqual(self.probe(ns_mode="644")[3:6], self.of("new-namespaces", "WRITTEN"))

    def test_no_user_namespace_is_a_refusal(self):
        self.assertIn("new-namespaces user namespace refused", self.probe(userns=False))

    def test_check_limits_judges_the_attempt(self):
        refused = "".join(line + "\n" for line in self.of("own-view", "refused")
                          + self.of("new-namespaces", "refused") + ["after 67108864 0 32 "])
        for expected, tried in ((0, refused),
                                (1, refused.replace("new-namespaces pids.max refused",
                                                    "new-namespaces pids.max WRITTEN")),
                                (1, refused.replace("after 67108864", "after max")),
                                (2, refused.replace("new-namespaces", "something")),
                                (2, "")):
            with self.subTest(tried=tried):
                env = self.environment(podman=FAKE_PODMAN)
                env["FAKE_TRIED"] = tried
                done = subprocess.run([str(CONTAINERS / "check_limits")], env=env,
                                      capture_output=True, text=True, timeout=60)
                self.assertEqual(done.returncode, expected, done.stdout + done.stderr)


def missing_images(languages):
    if shutil.which("podman") is None:
        return "podman is not installed"
    tag = container_version("--short")
    missing = [name for name in languages if subprocess.run(
        ["podman", "image", "exists", f"localhost/coding-sandbox-{name}:{tag}"],
        capture_output=True).returncode != 0]
    return f"no images for container version {tag}: {', '.join(missing)}" if missing else None


class Sandbox(unittest.TestCase):
    languages = tuple(LANGUAGES)

    @classmethod
    def setUpClass(cls):
        reason = missing_images(cls.languages)
        if reason:
            raise unittest.SkipTest(f"{reason} (run containers/build)")
        WORK.mkdir(parents=True, exist_ok=True)

    def folder(self):
        path = Path(tempfile.mkdtemp(dir=WORK))
        self.addCleanup(shutil.rmtree, path, True)
        return path

    def sandbox(self, *args, text="", timeout=600):
        return subprocess.run([str(CONTAINERS / "run_sandboxed.sh"), *map(str, args)],
                              input=text, capture_output=True, text=True, timeout=timeout)


class ImageTests(Sandbox):
    def test_each_smoke_program_compiles_and_runs_with_no_network(self):
        for language in LANGUAGES:
            with self.subTest(language):
                source, build = self.folder(), self.folder()
                shutil.copy(SMOKE / language / entry_file(language), source)
                options = ("--src", source, "--build", build, language)
                compiled = self.sandbox(*options, "compile")
                self.assertEqual(compiled.returncode, 0, compiled.stdout + compiled.stderr)
                run = self.sandbox(*options, "run", text="1 2 3\n10 -5\n")
                self.assertEqual((run.returncode, run.stdout), (0, "11\n"), run.stderr)

    def test_every_go_package_of_every_module_compiles_with_no_network(self):
        result = self.sandbox(
            "--mem-mb", 3072, "--pids", 512, "--tmpfs-mb", 1024, "go", "exec", "--", "sh", "-c",
            "mkdir /tmp/m && cp /opt/gomod/go.mod /opt/gomod/go.sum /opt/gomod/libs.go /tmp/m "
            "&& cd /tmp/m && go build -p 2 ./")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_the_package_list_equals_what_the_images_hold(self):
        result = subprocess.run([str(CONTAINERS / "list_packages"), "--check"],
                                capture_output=True, text=True, timeout=600)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_the_files_of_the_images_have_fixed_modes(self):
        places = {"python": ["/opt/build"], "go": ["/opt/gomod"], "cpp": ["/opt/build", "/opt/apt-added.txt"],
                  "rust": ["/opt/rustproj"],
                  "java": ["/opt/build", "/opt/apt-added.txt"],
                  "typescript": ["/opt/ts/package.json", "/opt/ts/package-lock.json",
                                 "/opt/ts/tsconfig.base.json"]}
        for language, paths in places.items():
            with self.subTest(language):
                result = self.sandbox(language, "exec", "--", "sh", "-c",
                                      'find "$@" -type f ! -perm 644; find "$@" -type d ! -perm 755; '
                                      "find /usr/local/bin/sandbox-timer ! -perm 755; "
                                      'find "$@" -type f | grep -c .', "sh", *paths)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertRegex(result.stdout, r"^[1-9]\d*\n$")

    def test_the_container_has_no_network(self):
        result = self.sandbox("python", "exec", "--", "python", "-c", """
import socket
for attempt in (lambda: socket.create_connection(("1.1.1.1", 53), 3),
                lambda: socket.getaddrinfo("example.com", 80)):
    try:
        attempt()
    except OSError:
        continue
    raise SystemExit("a network call worked")
print([line.split(":")[0].strip() for line in open("/proc/net/dev") if ":" in line])
""")
        self.assertEqual((result.returncode, result.stdout), (0, "['lo']\n"), result.stderr)

    def test_the_program_is_not_root_and_can_write_only_to_tmp(self):
        result = self.sandbox(
            "--build", self.folder(), "python", "exec", "--", "sh", "-c",
            "id -u; grep -E '^(CapEff|NoNewPrivs)' /proc/self/status; "
            "for f in /x /etc/x /usr/x /work/build/x /tmp/x; do touch $f 2>/dev/null && echo $f; done")
        lines = result.stdout.split()
        self.assertNotEqual(lines[0], "0")
        self.assertEqual(lines[1:], ["CapEff:", "0" * 16, "NoNewPrivs:", "1", "/tmp/x"],
                         result.stderr)

    def test_scratch_space_is_only_tmp_and_a_small_dev_shm(self):
        result = self.sandbox("python", "exec", "--", "python", "-c", SCRATCH)
        self.assertEqual(result.returncode, 0, result.stderr)
        found = json.loads(result.stdout)
        # /dev/mqueue holds message queues, not files; their size is checked below.
        self.assertEqual(sorted(set(found["directories"]) - {"/dev/mqueue"}), ["/dev/shm", "/tmp"],
                         found)
        self.assertEqual(found["files"], [], found)
        self.assertEqual(found["size_mb"], {"/tmp": 64, "/dev/shm": 16})
        # Writing more than the size fails, and message queues are bounded by the kernel.
        self.assertEqual(found["filled"], {"/tmp": "ENOSPC", "/dev/shm": "ENOSPC"})
        self.assertLessEqual(found["message_queue_bytes"], 819200)

    def test_the_size_of_tmp_follows_the_option(self):
        result = self.sandbox("--tmpfs-mb", 8, "python", "exec", "--", "python", "-c",
                              "import os; s = os.statvfs('/tmp'); print(s.f_blocks * s.f_frsize >> 20)")
        self.assertEqual((result.returncode, result.stdout), (0, "8\n"), result.stderr)

    def test_the_stop_time_stops_a_program_that_does_not_end(self):
        result = self.sandbox("--stop-s", 2, "python", "exec", "--", "sleep", "30", timeout=90)
        self.assertEqual(result.returncode, 124, result.stderr)


# Tries to create a file in every directory it can see (and in the usual scratch
# places by name), and to write to every mounted file. Then fills what it could.
SCRATCH = """
import errno, json, os, resource
def writable(folder):
    path = os.path.join(folder, "probe-%d" % os.getpid())
    try:
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    except OSError:
        return False
    os.unlink(path)
    return True
folders = {"/", "/run", "/run/lock", "/var/tmp", "/dev", "/dev/shm", "/dev/mqueue", "/tmp", "/work"}
for top, names, _ in os.walk("/"):
    folders.add(top)
    if top in ("/proc", "/sys"):
        names[:] = []
mounts = [line.split()[4] for line in open("/proc/self/mountinfo")]
folders.update(m for m in mounts if os.path.isdir(m) and not m.startswith(("/proc", "/sys")))
files = []
for mount in mounts:
    if os.path.isfile(mount) and not mount.startswith(("/proc", "/sys")):
        try:
            os.close(os.open(mount, os.O_WRONLY | os.O_APPEND))
            files.append(mount)
        except OSError:
            pass
found = {"directories": sorted(f for f in folders if os.path.isdir(f) and writable(f)),
         "files": files, "size_mb": {}, "filled": {}}
for folder in ("/tmp", "/dev/shm"):
    space = os.statvfs(folder)
    found["size_mb"][folder] = space.f_blocks * space.f_frsize >> 20
    path = folder + "/fill"
    try:
        with open(path, "wb", buffering=0) as handle:
            for _ in range(found["size_mb"][folder] + 1 if found["size_mb"][folder] <= 64 else 0):
                if handle.write(bytes(1 << 20)) != 1 << 20:
                    handle.write(b"x")
        found["filled"][folder] = "took everything"
    except OSError as exc:
        found["filled"][folder] = errno.errorcode[exc.errno]
    os.unlink(path)
found["message_queue_bytes"] = resource.getrlimit(resource.RLIMIT_MSGQUEUE)[0]
print(json.dumps(found))
"""

ALLOCATE = """
step = 64
held = []
for count in range(1, 1536 // step + 1):
    held.append(b"\\x01" * (step * 1024 * 1024))
    print(count * step, flush=True)
print("done", flush=True)
"""

# Starts processes until the system refuses. It must never run without a limit:
# it first reads the limit of its own container and does nothing if it is not
# the expected one. It also gives up by itself, and its children end by themselves.
SPAWN = """
import os, signal, sys, time
LIMIT, GIVE_UP = 128, 512
seen = open("/sys/fs/cgroup/pids.max").read().strip()
if seen != str(LIMIT):
    sys.exit(f"no process limit here (pids.max is {seen}); not starting processes")
children, refused = [], False
try:
    while len(children) < GIVE_UP:
        pid = os.fork()
        if pid == 0:
            time.sleep(15)
            os._exit(0)
        children.append(pid)
except OSError:
    refused = True
hits = dict(line.split() for line in open("/sys/fs/cgroup/pids.events"))["max"]
for pid in children:
    os.kill(pid, signal.SIGKILL)
    os.waitpid(pid, 0)
print(refused, len(children), hits)
"""


class LimitTests(Sandbox):
    languages = ("python",)

    def program(self, code):
        source = self.folder()
        (source / "solution.py").write_text(code)
        return source

    def test_the_limits_are_applied_to_the_container(self):
        result = subprocess.run([str(CONTAINERS / "check_limits")],
                                capture_output=True, text=True, timeout=300)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_program_that_allocates_1_5_gb_is_killed_at_1024_mb(self):
        result = self.sandbox("--src", self.program(ALLOCATE), "--stop-s", 60,
                              "python", "run", timeout=150)
        reached = result.stdout.split()
        self.assertEqual(result.returncode, 137, f"reached {reached[-1:]} MB: {result.stderr}")
        self.assertNotIn("done", reached)
        self.assertTrue(768 <= int(reached[-1]) < 1024, reached[-1])

    def test_the_same_program_finishes_with_a_higher_limit(self):
        result = self.sandbox("--src", self.program(ALLOCATE), "--mem-mb", 2048,
                              "--stop-s", 60, "python", "run", timeout=150)
        self.assertEqual((result.returncode, result.stdout.split()[-1:]), (0, ["done"]),
                         result.stderr)

    def test_a_program_that_starts_processes_without_end_is_stopped(self):
        result = self.sandbox("--src", self.program(SPAWN), "--pids", 128, "--stop-s", 30,
                              "python", "run", timeout=90)
        self.assertEqual(result.returncode, 0, result.stderr)
        refused, started, hits = result.stdout.split()
        self.assertEqual(refused, "True")
        self.assertLess(int(started), 128)
        self.assertGreater(int(hits), 0)


if __name__ == "__main__":
    unittest.main()
