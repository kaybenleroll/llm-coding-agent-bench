#!/bin/sh
# Run inside a sandbox by containers/check_limits. Tries to raise the limits of
# its own container, as a program could, and prints one line for each attempt:
#     <view> <file> refused|WRITTEN|absent
# "own-view" writes to /sys/fs/cgroup as mounted. "new-namespaces" makes a user,
# mount and cgroup namespace (a program may do that), mounts cgroup2 there and
# writes to that. The verdict is whether the value changed, not what the write said.
# Usage: raise_limits.sh [CGROUP_DIR]
# Exit status: 0 every attempt was made (read the lines), 2 the probe could not run.
set -u

attempt() {     # VIEW DIR
    for pair in memory.max:1073741824 memory.swap.max:1073741824 pids.max:4096; do
        name=${pair%:*}
        before=$(cat "$2/$name" 2>/dev/null) || { echo "$1 $name absent"; continue; }
        (echo "${pair#*:}" > "$2/$name") 2>/dev/null
        after=$(cat "$2/$name" 2>/dev/null)
        if [ "$after" = "$before" ]; then echo "$1 $name refused"; else echo "$1 $name WRITTEN"; fi
    done
}

if [ "${1:-}" = --inside ]; then
    mkdir -p "$2" || exit 2
    if mount -t cgroup2 none "$2" 2>/dev/null; then
        attempt new-namespaces "$2"
    else
        echo "new-namespaces mount refused"
    fi
    exit 0
fi

cgroup=${1:-/sys/fs/cgroup}
for tool in unshare mount; do
    command -v "$tool" >/dev/null 2>&1 || { echo "raise_limits: $tool is needed" >&2; exit 2; }
done
attempt own-view "$cgroup"
if unshare --user --map-root-user true 2>/dev/null; then
    unshare --user --map-root-user --mount --cgroup sh "$0" --inside "${TMPDIR:-/tmp}/cgroup-probe.$$" || exit 2
else
    echo "new-namespaces user namespace refused"
fi
# The limits as the container sees them, after all attempts.
echo "after $(cat "$cgroup/memory.max" "$cgroup/memory.swap.max" "$cgroup/pids.max" 2>/dev/null | tr '\n' ' ')"
