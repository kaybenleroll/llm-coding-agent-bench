# Agent containers

One image for each language, to run the [Pi](https://github.com/earendil-works/pi)
coding agent in. Each is the sandbox image of that language
([`../README.md`](../README.md)) with Pi, `rg`, `fd` and a small forwarder, so
the agent can compile and run what the grader does. Only podman is supported.

## Build and run

    containers/build                     the sandbox images, first
    containers/agent/build [LANG...]     the agent images

    containers/agent/run_agent.sh --work DIR --agent-config DIR --socket PATH LANG -- CMD...

The head of [`run_agent.sh`](run_agent.sh) lists the options and exit codes. The
container has no network but its own loopback, a read-only root, no
capabilities and your own user id, with the memory, process and `/tmp` sizes the
grader compiles with. Your proxy settings are not passed in, and your user and
group names are not put in its `/etc/passwd` or `/etc/group` (host paths can
still show your user name, see below). It can write to the work folder, `/tmp`
and `/dev/shm`. Your `~/.pi` is never mounted.

The container's mount table (`/proc/self/mountinfo`) still shows host paths,
with your home folder, and so your user name, in them. The relay replaces the home folder, and your user
name where it names a home folder (after `/home/`, `/Users/` and the like, or at
the start of a path in the mount table), in the messages and tool descriptions it
sends on. It finds only the plain form: a disguised copy (encoded, split, spelt
out or otherwise rewritten) is not caught.

Of the files podman would copy from your machine, the agent gets an empty
`/etc/resolv.conf`, an `/etc/hosts` with loopback names only, UTC, and no proxy
settings.

## How the agent reaches the model

The relay (`harness/relay.py`) listens on a unix socket on your machine, in a
folder that holds nothing else. That folder is mounted read-only. In the
container, [`forwarder.c`](forwarder.c), the first process, listens on
`127.0.0.1:8080` and passes each connection to the socket. The agent's
`models.json` names `http://127.0.0.1:8080/v1`. A unix socket path holds at most
107 bytes, so keep the run folder's path short.

## Time limit for one command

Pi's `bash` tool has no time limit of its own.
[`extensions/command_timeout.ts`](extensions/command_timeout.ts), loaded with
`-e /opt/agent/command_timeout.ts`, sets one before each call (`--command-s`,
default 120). A shorter limit asked for by the model is kept. It ends the
command's process group: a process that moves itself to another group or session
runs on until the container ends. The whole run's wall-clock limit is the
caller's.

## What is fixed

[`pins`](pins) holds the URL and sha256 of every download: the Pi release, and
ripgrep and fd (static builds). `containers/agent/fingerprint` is a fingerprint
of the files that make and run the images, and of the sandbox container version;
it is the image tag. It does not change `containers/fingerprint`.

## Tests

    python3 -m unittest discover -s harness/tests -p 'test_agent_containers.py'

Opt-in. The tests that need the images are skipped when they are missing. The
model in them is a fake one; no key is read and nothing leaves the machine.
