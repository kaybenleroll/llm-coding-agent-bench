#!/usr/bin/env bash
# Run the agent (or a command, for probes and tests) in a locked-down per-language agent container.
# Needs podman, and images built by containers/agent/build.
# Usage: run_agent.sh --work DIR --agent-config DIR --socket PATH [options] LANG -- CMD [ARG...]
#   LANG  python | go | rust | typescript | cpp | java
#   CMD   normally /opt/pi/pi ... (-e /opt/agent/command_timeout.ts stops each command at --command-s)
#   --work DIR          the agent's folder, writable, at /work/repo (the working directory)
#   --agent-config DIR  models.json and settings.json; copied to a fresh /tmp/agent (PI_CODING_AGENT_DIR)
#   --socket PATH       the relay's unix socket (harness/relay.py), in a folder that holds nothing else.
#                       The container reaches it at http://127.0.0.1:8080/v1
# Options:
#   --name NAME     container name, so that the caller can "podman kill" it
#   --mem-mb N      memory limit, swap disabled                        default 3072
#   --pids N        --pids-limit                                       default 512
#   --tmpfs-mb N    size of /tmp, exec allowed                         default 1024
#   --fsize-mb N    largest file a process may write                   default 256
#   --command-s N   seconds for one bash tool call (the extension)     default 120
#   --backstop-s N  podman kills the container this long after its start  default 7200
#   --tag T         image tag      default: short agent version (containers/agent/fingerprint)
# The resources are those the grader compiles with (containers/run_sandboxed.sh), so that the agent
# can build what the grader builds. Standard input is closed. The caller owns the wall-clock limit.
# The host's proxy settings are not passed in. The command runs with your user id (as "agent", or the
# image's own name for that id) in the group "users", which is your own group outside, so
# /etc/passwd and /etc/group do not get your user and group names. Host paths in
# /proc/self/mountinfo can still show your user name (README.md).
# Exit codes: the command's own. 137 = SIGKILL (a kill by the caller, or the memory limit).
# 143 = this script was signalled. 255 = the backstop. 125 = wrapper or podman error, or usage error.
set -u
export LC_ALL=C
HERE=$(cd "$(dirname "$0")" && pwd)
die() { echo "run_agent: $1" >&2; exit 125; }
PORT=8080
WORK=; CONFIG=; SOCKET=; NAME=; MEM=3072; PIDS=512; TMPMB=1024; FSIZE=256; COMMAND_S=120; BACKSTOP=7200; TAG=
while [ $# -gt 0 ]; do
  case "$1" in
    --) break;;
    -*) [ $# -ge 2 ] || die "$1 needs a value";;
    *) break;;
  esac
  case "$1" in
    --work) WORK=$2;; --agent-config) CONFIG=$2;; --socket) SOCKET=$2;; --name) NAME=$2;; --tag) TAG=$2;;
    --mem-mb) MEM=$2;; --pids) PIDS=$2;; --tmpfs-mb) TMPMB=$2;; --fsize-mb) FSIZE=$2;;
    --command-s) COMMAND_S=$2;; --backstop-s) BACKSTOP=$2;;
    *) die "unknown option $1";;
  esac
  shift 2
done
usage="usage: run_agent.sh --work DIR --agent-config DIR --socket PATH [options] LANG -- CMD [ARG...]"
LANGN=${1:-}; [ $# -ge 3 ] && [ "$2" = "--" ] || die "$usage"
shift 2
case "$LANGN" in python|go|rust|typescript|cpp|java) ;; *) die "unknown language $LANGN";; esac
[ -n "$WORK" ] && [ -n "$CONFIG" ] && [ -n "$SOCKET" ] || die "$usage"
for n in "$MEM" "$PIDS" "$TMPMB" "$FSIZE" "$COMMAND_S" "$BACKSTOP"; do
  [[ $n =~ ^[1-9][0-9]{0,6}$ ]] || die "a limit must be a whole number above 0: $n"
done

# Nothing of the user's own Pi folder, or of a folder that holds it, is ever mounted.
own=$(realpath -m "$HOME/.pi")
mounted() {   # the full path of a folder that may be mounted
  local where; where=$(realpath -e "$1" 2>/dev/null) && [ -d "$where" ] || die "not a folder: $1"
  case "$where/" in "$own"/*) die "$1 is inside ~/.pi, which is never mounted";; esac
  case "$own/" in "${where%/}"/*) die "$1 holds ~/.pi, which is never mounted";; esac
  printf '%s\n' "$where"
}
WORK=$(mounted "$WORK") || exit 125
CONFIG=$(mounted "$CONFIG") || exit 125
# A unix socket address holds at most 108 bytes, with the closing NUL.
[ "${#SOCKET}" -le 107 ] || die "the socket path is longer than 107 bytes; use a shorter run folder: $SOCKET"
[ -S "$SOCKET" ] || die "no unix socket at $SOCKET (start the relay first)"
SOCKDIR=$(mounted "$(dirname "$SOCKET")") || exit 125
SOCKNAME=$(basename "$SOCKET")
[ "$(find "$SOCKDIR" -mindepth 1 -maxdepth 1 ! -name "$SOCKNAME" -print -quit)" = "" ] \
  || die "the folder of the socket must hold nothing else: $SOCKDIR"

[ -n "$TAG" ] || TAG=$("$HERE/fingerprint" --short) || die "cannot work out the agent version"
[ -n "$NAME" ] || NAME="coding-agent-$$-$RANDOM"
# The container is removed at the end by its name, so the name must not belong to another one.
podman container exists "$NAME" && die "a container named $NAME exists already"

args=(--name "$NAME" --label coding-agent=1 --pull=never --network=none --memory "${MEM}m" --memory-swap "${MEM}m"
  --pids-limit "$PIDS" --ulimit "fsize=$((FSIZE * 1048576)):$((FSIZE * 1048576))" --read-only --read-only-tmpfs=false
  --tmpfs "/tmp:rw,exec,nosuid,nodev,size=${TMPMB}m" --tmpfs "/dev/shm:rw,noexec,nosuid,nodev,size=16m"
  --cap-drop=all --security-opt no-new-privileges --http-proxy=false --hosts-file=none --tz=UTC
  --add-host host.containers.internal:127.0.0.1 --add-host host.docker.internal:127.0.0.1
  # Your group is mapped to "users" (100), which every image has: for any other group podman
  # writes its host name into the container's /etc/group.
  --userns="keep-id:uid=$(id -u),gid=100" --user "$(id -u):100" --passwd-entry "agent:x:$(id -u):100:agent:/tmp:/bin/sh"
  --workdir /work/repo -e HOME=/tmp -e PI_CODING_AGENT_DIR=/tmp/agent -e "AGENT_COMMAND_S=$COMMAND_S"
  --log-driver=none --init=false --entrypoint /usr/local/bin/agent-forwarder --timeout "$BACKSTOP"
  -v "$WORK:/work/repo:rw" -v "$CONFIG:/work/agentcfg:ro" -v "$SOCKDIR:/relay:ro"
  -v /dev/null:/etc/resolv.conf:ro)

cleanup() { podman rm -f "$NAME" >/dev/null 2>&1; }
# A signal may come before the container exists. So "podman run" is ended too and waited for, and
# only then is the container removed: nothing can start it after that.
stop() {
  trap '' TERM INT HUP
  local pid=${!:-} i
  if [ -n "$pid" ]; then
    kill -TERM -- "-$pid" 2>/dev/null
    for ((i = 0; i < 50; i++)); do
      kill -0 "$pid" 2>/dev/null || break
      podman kill "$NAME" >/dev/null 2>&1; sleep 0.1
    done
    kill -KILL -- "-$pid" 2>/dev/null
    wait "$pid" 2>/dev/null
  fi
  cleanup
  exit 143
}
trap stop TERM INT HUP
# In the background, so that the trap runs as soon as a signal comes, and with set -m in a process
# group of its own, so that all of "podman run" can be ended.
set -m
podman run "${args[@]}" "localhost/coding-agent-$LANGN:$TAG" "$PORT" "/relay/$SOCKNAME" -- \
  sh -c 'mkdir /tmp/agent && cp -R --no-preserve=mode /work/agentcfg/. /tmp/agent/ && exec "$@"' sh "$@" </dev/null &
wait $!
rc=$?
cleanup
exit "$rc"
