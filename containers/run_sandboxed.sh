#!/usr/bin/env bash
# Run a compile, run or arbitrary command for model-written code inside a locked-down per-language container.
# Needs podman, and images built by containers/build.
# Usage: run_sandboxed.sh [options] LANG MODE [-- CMD...]
#   LANG  python | go | rust | typescript | cpp | java
#   MODE  compile  built-in compile step: SRC/<entry file> -> BUILD (python: syntax check only)
#         run      built-in run step: stdin/stdout pass through (python runs SRC/solution.py, java class Main from BUILD, others BUILD/solution[.js])
#         exec     run CMD (after --) in the container; SRC at /work/src, BUILD at /work/build (for probes and tests)
# Options (env var in brackets):
#   --src DIR       solution dir, mounted read-only at /work/src            [SANDBOX_SRC]  (entry: solution.py|.go|.rs|.ts|.cpp, Main.java)
#   --build DIR     writable build dir (compile: rw, exec allowed; run: read-only) at /work/build   [SANDBOX_BUILD]
#   --mem-mb N      memory limit, swap disabled (--memory-swap equal)       [SANDBOX_MEM_MB]  default run 1024, compile 3072
#   --pids N        --pids-limit                                            [SANDBOX_PIDS]    default run 128, compile 512
#   --tmpfs-mb N    size of the scratch tmpfs at /tmp                       [SANDBOX_TMPFS_MB] default run 64, compile 1024
#                   The only other writable file space is /dev/shm, fixed at 16 MB. /run, /var/tmp
#                   and the rest are read-only. All of it is memory and counts in the memory limit.
#   --cpus N        --cpus (optional)                                       [SANDBOX_CPUS]    default unset
#   --stop-s N      stop time in seconds: the timer kills the command then (decimals allowed; normally
#                   twice the time limit)           [SANDBOX_STOP_S]  default 300
#   --backstop-s N  podman kills the whole container this long after its start, from outside it, to
#                   within a second; for a timer that cannot do its job
#                                                   [SANDBOX_BACKSTOP_S] default stop time + 30 (rounded up)
#   --result FILE   write the timer's record to FILE; empty if there is none. FILE must be outside
#                   --src and --build               [SANDBOX_RESULT]  default: the record is dropped
#   --tag T         image tag                      [SANDBOX_IMAGE_TAG] default: short container version (containers/fingerprint)
# The first process of the container is the timer (containers/image/timer/timer.c). It alone holds
# descriptor 3, which leads to FILE, and only the command is timed, not the start of the container.
# Exit codes: the command's own. 137 = SIGKILL, in practice the container memory limit (OOM; "sandbox: out-of-memory" on stderr when the
# kernel log confirms it). 124 = stopped at the stop time or by the backstop. 125 = wrapper, timer or podman error, or usage error.
# The exit code does not say whether a run passed: judge a timed run by its record (harness/timing.py).
# This script does not cap output; harness/timing.py does, and it clears every SANDBOX_* variable.
set -u
export LC_ALL=C   # numbers with a decimal point, whatever the user's locale is
HERE=$(cd "$(dirname "$0")" && pwd)
SRC=${SANDBOX_SRC:-}; BUILD=${SANDBOX_BUILD:-}; MEM=${SANDBOX_MEM_MB:-}; PIDS=${SANDBOX_PIDS:-}; TMPMB=${SANDBOX_TMPFS_MB:-}
CPUS=${SANDBOX_CPUS:-}; STOP=${SANDBOX_STOP_S:-300}; BACKSTOP=${SANDBOX_BACKSTOP_S:-}; RESULT=${SANDBOX_RESULT:-}; TAG=${SANDBOX_IMAGE_TAG:-}
while [ $# -gt 0 ]; do
  case "$1" in
    --src) SRC=$2; shift 2;; --build) BUILD=$2; shift 2;; --mem-mb) MEM=$2; shift 2;; --pids) PIDS=$2; shift 2;;
    --tmpfs-mb) TMPMB=$2; shift 2;; --cpus) CPUS=$2; shift 2;; --tag) TAG=$2; shift 2;;
    --stop-s) STOP=$2; shift 2;; --backstop-s) BACKSTOP=$2; shift 2;; --result) RESULT=$2; shift 2;;
    --) break;; -*) echo "run_sandboxed: unknown option $1" >&2; exit 125;; *) break;;
  esac
done
if [ -n "$RESULT" ]; then
  # The program must not be able to see the record file. This comes before the file is emptied:
  # a result file inside --src would otherwise destroy a source file before being refused.
  where=$(realpath "$RESULT") || { echo "run_sandboxed: cannot write the result file $RESULT" >&2; exit 125; }
  for shared in ${SRC:+"$SRC"} ${BUILD:+"$BUILD"}; do
    case "$where" in "$(realpath "$shared")"/*) echo "run_sandboxed: the result file must not be inside $shared" >&2; exit 125;; esac
  done
  # An earlier record must never be taken for the record of this run.
  : > "$RESULT" || { echo "run_sandboxed: cannot write the result file $RESULT" >&2; exit 125; }
fi
seconds() { [[ $1 =~ ^[0-9]{1,7}([.][0-9]{1,9})?$ ]] && awk -v n="$1" 'BEGIN { exit !(n > 0) }'; }
seconds "$STOP" || { echo "run_sandboxed: the stop time must be a number of seconds above 0: $STOP" >&2; exit 125; }
[ -n "$BACKSTOP" ] || BACKSTOP=$(awk -v n="$STOP" 'BEGIN { printf "%.9f", n + 30 }')
seconds "$BACKSTOP" || { echo "run_sandboxed: the backstop must be a number of seconds above 0: $BACKSTOP" >&2; exit 125; }
BACKSTOP=$(awk -v n="$BACKSTOP" 'BEGIN { w = int(n); print (n > w) ? w + 1 : w }')   # podman takes whole seconds
LANGN=${1:-}; MODE=${2:-}; [ $# -ge 2 ] || { echo "usage: run_sandboxed.sh [options] LANG compile|run|exec [-- CMD...]" >&2; exit 125; }
shift 2; [ "${1:-}" = "--" ] && shift
case "$LANGN" in python|go|rust|typescript|cpp|java) ;; *) echo "run_sandboxed: unknown language $LANGN" >&2; exit 125;; esac
case "$MODE" in compile) : "${MEM:=3072}" "${PIDS:=512}" "${TMPMB:=1024}"; TMPOPT="rw,exec,nosuid,nodev";;
  run|exec) : "${MEM:=1024}" "${PIDS:=128}" "${TMPMB:=64}"; TMPOPT="rw,noexec,nosuid,nodev";;
  *) echo "run_sandboxed: MODE must be compile, run or exec" >&2; exit 125;; esac
[ "$MODE" = exec ] && [ $# -eq 0 ] && { echo "run_sandboxed: exec needs a command after --" >&2; exit 125; }
[ -n "$TAG" ] || TAG=$("$HERE/fingerprint" --short) || { echo "run_sandboxed: cannot work out the container version" >&2; exit 125; }

if [ "$MODE" != exec ]; then
  case "$LANGN" in python) E=solution.py;; go) E=solution.go;; rust) E=solution.rs;; typescript) E=solution.ts;; cpp) E=solution.cpp;; java) E=Main.java;; esac
  { [ "$MODE" = run ] && [ "$LANGN" != python ]; } || [ -n "$SRC" ] || { echo "run_sandboxed: --src required" >&2; exit 125; }
fi
# --log-driver=none: by default podman also copies all output to the system log, which is slow
# enough to be counted in the time of a program that writes much. --init=false: the timer is PID 1.
# --read-only-tmpfs=false: otherwise podman also mounts writable, unsized tmpfs on /run, /var/tmp
# and /dev/shm, which --tmpfs-mb would not bound.
SHM_MB=16
args=(--name "coding-sbx-$$-$RANDOM" --label coding-sandbox=1 -i --pull=never --network=none --memory "${MEM}m" --memory-swap "${MEM}m"
  --pids-limit "$PIDS" --read-only --read-only-tmpfs=false
  --tmpfs "/tmp:$TMPOPT,size=${TMPMB}m" --tmpfs "/dev/shm:rw,noexec,nosuid,nodev,size=${SHM_MB}m" --cap-drop=all --security-opt no-new-privileges
  --userns=keep-id --user "$(id -u):$(id -g)" --workdir /tmp -e HOME=/tmp
  --log-driver=none --init=false --entrypoint /usr/local/bin/sandbox-timer --preserve-fds=1 --timeout "$BACKSTOP")
[ -n "$CPUS" ] && args+=(--cpus "$CPUS")
[ -n "$SRC" ] && args+=(-v "$(realpath "$SRC"):/work/src:ro")
if [ -n "$BUILD" ]; then
  if [ "$MODE" = compile ]; then args+=(-v "$(realpath "$BUILD"):/work/build:rw"); else args+=(-v "$(realpath "$BUILD"):/work/build:ro"); fi
fi

case "$MODE:$LANGN" in
  exec:*) CMD=("$@");;
  compile:python) CMD=(python -c "import ast;ast.parse(open('/work/src/solution.py').read())");;
  run:python) CMD=(python /work/src/solution.py);;
  compile:go) CMD=(sh -c 'set -e; mkdir /tmp/m; cp /work/src/*.go /opt/gomod/go.mod /opt/gomod/go.sum /tmp/m; cd /tmp/m; go build -p 2 -o /work/build/solution .');;
  compile:rust) CMD=(sh -c 'set -e; mkdir -p /tmp/p/src; cp /opt/rustproj/Cargo.toml /opt/rustproj/Cargo.lock /tmp/p; cp /work/src/solution.rs /tmp/p/src/main.rs; cd /tmp/p; cargo build --release --offline --locked -j 2 --target-dir /tmp/t; cp /tmp/t/release/solution /work/build/solution');;
  compile:typescript) CMD=(sh -c 'set -e; printf "{\"extends\":\"/opt/ts/tsconfig.base.json\",\"compilerOptions\":{\"outDir\":\"/work/build\",\"rootDir\":\"/work/src\"},\"files\":[\"/work/src/solution.ts\"]}" > /tmp/tsconfig.json; tsc -p /tmp/tsconfig.json');;
  compile:cpp) CMD=(g++ -O2 -std=c++23 -isystem /usr/include/eigen3 -o /work/build/solution /work/src/solution.cpp);;
  compile:java) CMD=(javac -cp '/usr/share/java/*' -d /work/build /work/src/Main.java);;
  run:typescript) CMD=(node /work/build/solution.js);;
  run:java) CMD=(java -XX:+UseSerialGC -XX:MaxRAMPercentage=75 -Xss512m -XX:-UsePerfData -cp '/work/build:/usr/share/java/*' Main);;
  run:*) CMD=(/work/build/solution);;
esac

name=${args[1]}
cleanup() { podman rm -f "$name" >/dev/null 2>&1; }
trap 'podman kill "$name" >/dev/null 2>&1; cleanup; exit 143' TERM INT HUP
began=$EPOCHREALTIME
podman run "${args[@]}" "localhost/coding-sandbox-$LANGN:$TAG" --stop-s "$STOP" -- "${CMD[@]}" 3>"${RESULT:-/dev/null}"
rc=$?
# podman reports 255 when the backstop kills the container. Its clock counts whole seconds and may
# fire up to a second early.
if [ "$rc" -eq 255 ] && awk -v a="$began" -v b="$EPOCHREALTIME" -v n="$BACKSTOP" 'BEGIN { exit !(b - a >= n - 1) }'; then
  echo "sandbox: killed by the backstop (${BACKSTOP} s)" >&2
  rc=124
fi
if [ "$rc" -eq 137 ]; then
  # With rootless podman, State.OOMKilled can stay false, so confirm from the kernel log as well.
  id=$(podman inspect -f '{{.Id}}' "$name" 2>/dev/null); oom=no
  [ "$(podman inspect -f '{{.State.OOMKilled}}' "$name" 2>/dev/null)" = true ] && oom=yes
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    [ "$oom" = yes ] && break
    [ -n "$id" ] && journalctl -k --since "-2min" --no-pager 2>/dev/null | grep -q "oom-kill:.*libpod-$id" && oom=yes
    [ "$oom" = yes ] && break; sleep 0.3
  done
  if [ "$oom" = yes ]; then echo "sandbox: out-of-memory (limit ${MEM} MB)" >&2
  else echo "sandbox: killed by SIGKILL (exit 137), OOM not confirmed" >&2; fi
fi
cleanup
exit "$rc"
