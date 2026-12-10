# Language containers

One image for each language: Python, Go, Rust, TypeScript, C++ and Java. Model-written
programs are compiled and run inside them, with no network.

Only podman is supported.

## What you need

- Linux with rootless podman, cgroup v2 and a systemd user session (see
  [Limits](#limits)).
- Python 3.11 or newer for the scripts here.
- About 5 GB of disk space, and a network connection while building. Every image
  needs the gcc base image, which builds the timer.

Built and tested on x86_64.

## Build

    containers/build                 all six, one at a time
    containers/build python go       only these (the gcc base image is still fetched)

Images are tagged `localhost/coding-sandbox-<lang>:<short container version>`.
The images set the modes of the files copied into them, so the umask of your
clone does not matter.

At the end the script checks that your machine applies the limits, and exits
with an error if it does not. The images are built either way.

## What is installed

[`packages.json`](packages.json) is read from inside the built images by
`containers/list_packages`. The model is given the `toolchain` and `packages` of a
language: the libraries a solution can use. `not_offered` records what else is
installed (indirect dependencies and the TypeScript compiler) and is not given to
the model.

| Language | Toolchain | Libraries |
|---|---|---|
| Python | CPython 3.14.8 | numpy, scipy, networkx, pandas, sortedcontainers, python-dateutil, tzdata |
| Go | Go 1.27.4 | gonum, google/btree, emirpasic/gods, golang.org/x/exp |
| Rust | rustc 1.100.0 | csv, itertools, petgraph |
| TypeScript | tsc 7.0.2, Node 24.16.0 | lodash, csv-parse, @datastructures-js/priority-queue, sorted-btree |
| C++ | g++ 15.3.0, `-std=c++23` | Boost 1.83 (headers only), Eigen 3.4.0 |
| Java | OpenJDK 25.0.5.1 | fastutil, Guava, commons-math3, commons-lang3, commons-collections4, JGraphT |

## What is fixed

| What | Where it is fixed |
|---|---|
| Base images | by digest, in each `image/Containerfile.<lang>` |
| Python packages, direct and indirect | `image/python/constraints.txt`, with hashes; wheels only |
| Go modules | `image/go/go.mod` and `go.sum` |
| Rust crates | `image/rust/Cargo.lock` |
| npm packages | `image/typescript/package-lock.json` |
| Debian packages (C++ and Java) | a dated snapshot.debian.org address in `image/cpp/snapshot.sources` and `image/java/snapshot.sources`, and a version for each in the `apt-packages.txt` beside it |

## Container version

    containers/fingerprint

This is a fingerprint of every file under `image/` (the Containerfiles and the
lock files; `image/` is the whole build context) and of `run_sandboxed.sh`, which
holds the compile and run commands and the container settings: a change there can
change measured times. The version does not depend on the built image, so everyone
who has the same files has the same version. After any of these files changes,
run `containers/build` and `containers/list_packages` again.

## Running a program

    containers/run_sandboxed.sh --src SRC --build BUILD LANG compile
    containers/run_sandboxed.sh --src SRC --build BUILD LANG run < input

`SRC` holds `solution.py`, `.go`, `.rs`, `.ts` or `.cpp`, or `Main.java`. The container has no
network, a read-only root, no capabilities, and your own user id. A program can
write files only to `/tmp` (size set by `--tmpfs-mb`) and `/dev/shm` (16 MB).
Defaults are 1024 MB of memory and 128 processes to run, and 3072 MB and
512 processes to compile. Output is not copied into podman's log. The head of the
script lists the options and exit codes.

## Timing

The first process of every container is a small static timer
([`image/timer/timer.c`](image/timer/timer.c)). It starts the program, times it
with the monotonic clock and kills it at the stop time (`--stop-s`, normally twice
the time limit). Only the program is timed, not the start of the container. The
clock stops when the program and every process it started are gone; whatever is
still running when the program ends is killed.

With `--result FILE` the timer writes one line to FILE:

    {"v":1,"state":"exited","code":0,"signal":0,"time_ns":1001452972,"stop_ns":5000000000}

How the program is kept away from it: your shell opens FILE as descriptor 3,
`podman run --preserve-fds=1` hands that descriptor through to the timer, and the
timer marks it close-on-exec, so the program never has it. The program runs as the
same user with the same (no) rights, but the timer marks itself non-dumpable, so
the program cannot trace it, read its memory or open its descriptors through
`/proc`. As the first process, the timer is not reached by `SIGKILL` or `SIGSTOP`
from inside the container.

A program can still make its own run fail: by sending the timer `SIGTERM` (the
record says `interrupted`), or by lowering the timer's resource limits until it is
killed or cannot write (no record). Nothing but a whole record saying `exited`
with status 0, within the limit, passes. A program can also slow the timer down,
which can only make the measured time longer; for a timer that cannot act at all,
podman kills the container at the backstop (`--backstop-s`, stop time + 30 s).

This needs a local podman: a remote podman cannot hand a descriptor through.

`run_sandboxed.sh` does not cap what a program prints. `harness/timing.py`, which
runs it for every timed run, keeps at most 16 MB of stdout and 8 MB of stderr, or
for a test with a known answer the size of the answer plus 1 MB. A run that writes
more is ended and has failed. Timed runs ignore your `SANDBOX_*` variables and use
the image of the container version that is recorded.

## Time limits

`harness/timing.py` holds the rules: a published limit is 10 times the slowest
time of a good program, at least 2 s. Machines differ, so a small timing program,
which solves no task, is run on both: the limit used is the published limit times
(your result / the published result), and at least 2 s.

Java has a measured program for T1 level 2 only. Its other 11 limits are twice the
largest Go, Rust or C++ limit for that task and level.

    harness/tools/time_machine [--published SECONDS]
    harness/tools/measure_limits LANG SOURCE TESTS [--only GLOB] [--slow SOURCE]

Measure on an idle machine. Both tools need the cpp image.

## Limits

Rootless podman can ignore the memory and process limits **without any error**.
This happens when it has no systemd user session. Check your machine:

    containers/check_limits

It starts a container with small limits, reads them back, and then tries to raise
them from inside, also from a new user, mount and cgroup namespace, which a
program is able to make ([`probe/raise_limits.sh`](probe/raise_limits.sh)). What
stops that is the `nsdelegate` mount option of `/sys/fs/cgroup` on your machine.

It must say that limits are applied and cannot be raised. If not, make sure that
`podman info --format '{{.Host.CgroupManager}}'` prints `systemd` and that
`systemctl --user is-system-running` can connect. Do not run model-written code
until the check passes.

## Changing a library

Time limits are measured with one fixed set of libraries and one set of compile
and run commands, so a change gives a new container version and needs new
measurements.

1. Change the lock files under `image/` with the language's own tool, run inside
   the base image. For Go, also keep `image/go/libs.go` importing every package.
2. `containers/build`
3. `containers/list_packages`
4. Add the library to `smoke/`, then run the tests.

## Tests

    python3 -m unittest discover -s harness/tests -p 'test_containers.py'
    python3 -m unittest discover -s harness/tests -p 'test_timing.py'

The timing tests take about seven minutes, because one runs a program for over
five. Tests that need images are skipped when the images are missing. Some timing
tests build the timer with your gcc and run it in a new process namespace
(`unshare`), and are skipped where that is not possible. The programs in
`smoke/` import or compile every listed library with no network. The limit tests
run a program that allocates 1.5 GB, and one that starts processes until it is
refused (it does nothing if its container has no process limit).
