# Project settings

`.claude/settings.json` holds the allow and deny rules for autonomous work. JSON has no comments, so the reasons are here. Deny rules win over allow rules.

## Allow

- Git: read-only commands, plus switch, add, commit, push, fetch and `pull --ff-only`. These are the normal branch-and-PR flow. Force and `--no-verify` forms are denied below.
- `gh`: issue, pr, release, label and `repo view`. These cover issues, PRs and merges. `gh api`, `gh repo delete` and `gh secret` are not allowed.
- `podman`: build, run, images and ps, for the containers.
- `python3`: the harness and its tests.
- `mise x gitleaks@8.30.1 -- gitleaks`: the pinned leak scanner.
- `harness/tools/*`, `containers/*`: this repo's own tools.
- `rm` only on `.scratch/` paths: scratch cleanup, nothing else.

## Deny

- Force pushes (`--force`, `-f`, `--force-with-lease`) and `--no-verify` on any git command: CLAUDE.md "Never" list; the pre-push hook must always run.
- `git add -f` and `--force`: hidden tests and old solutions must not be published.
- `git reset --hard` and `git config`: no loss of work, no config changes.
- `sudo`: the maintainer runs privileged steps.
- `rm -rf` on `/`, `~`, `..` and `$HOME` paths: no deletes outside the repo. `rm -rf` under `.scratch/` is allowed.
- `gh repo delete`, `gh secret`, `gh api -X DELETE` and `--method DELETE`: no admin or destructive remote actions.
- `curl` or `wget` piped to a shell: no running downloaded code.
- Read of, or any Bash command naming, the `.local` word lists: they must never be printed. Only the file names appear here.

## Not covered

Writes outside the repo are not denied by a rule: path rules for edits cannot tell the repo from the rest without also blocking the repo's own absolute paths. Claude Code asks before writing outside the working directory, and CLAUDE.md forbids it.
