# Project settings

`.claude/settings.json` holds the allow and deny rules for autonomous work. JSON has no comments, so the reasons are here.

Every deny rule here is best-effort text matching on the command line. None of them is a sandbox, and none is a guarantee.

## What these rules are, and are not

- Bash allow and deny rules are prefix and glob matches on the command text. They are not a sandbox. A command can be reworded, wrapped, or run through another program to get past them.
- `python3:*` and `podman run:*` are arbitrary-code paths. Anything the deny rules block can be done from inside a Python script or a container, so these two allows defeat every other rule. They are allowed because the harness needs them.
- The user's global settings (`~/.claude/settings.json`) already allow `git:*` and `gh:*`, and deny `rm -rf*`, `sudo*` and a few `podman` commands. So this file mainly adds denies. Its git and `gh` allows repeat what the global file already grants. Deny rules win over allow rules.
- The real controls are the pre-push hook, `harness/tools/pre_merge_check`, the independent review, and branch protection. Branch protection is issue #24 and is not yet in place. Until it lands, `gh pr merge --admin` is only caught by the best-effort deny rules below, and `gh api` write verbs (POST, PUT, PATCH) are open.
- The word lists are protected by not printing them. Deny rules catch only the literal file names `private-words.local` and `leave-out.local`; a glob, a copy, or a script can still reach them.

## Allow

- Git and `gh`: the normal branch-and-PR flow (already covered globally, kept so the file reads standalone). `gh api`, `gh repo delete` and `gh secret` are not in this allow list.
- `podman` build, run, images, ps: for the containers. `run` stays broad (see above).
- `python3`: the harness and its tests. The global file does not allow it, so it is kept here.
- `mise x gitleaks@8.30.1 -- gitleaks`: the pinned leak scanner. This is redundant with the global `mise:*` allow.
- `harness/tools/*`, `containers/*`: this repo's own tools.
- No `rm` allow. A `*` in a rule matches across spaces and `..`, so no `rm` pattern can be limited to one path under `.scratch/`. The global `rm -rf*` deny applies anyway. Deleting under `.scratch/` needs a prompt or the user.

## Deny (best effort, text match only)

- Git push: `--force`, `-f`, `--force-with-lease`, `+` refspecs, `--delete`, `-d`, `:ref` delete refspecs, and the `-uf` and `-fu` combined forms. After other arguments, any flag starting `-f` or `-d` is covered (for example `git push origin x -fv`). Straight after `push`, `-f` is matched only on its own (or as `-fu`), so `git push -fv` is not covered; `-d...` and `-uf...` are. Combinations such as `-ud` or `-vf` are not covered. The `:ref` rules match only a space followed by a colon, so `git push origin HEAD :x` is caught but other spellings may not be.
- Pushes to `main` are denied (`git push * main`, `*:main`, `main:...`, `heads/main` and `refs/heads/main`); pushes of other branches are allowed. This is a stop-gap until branch protection (#24). The `heads/main` rule also blocks a longer name such as `heads/maintenance`. `git push --all` and `git push --branches`, which would include `main`, are also denied. Still not caught while on `main`: a bare `git push`, `git push origin` and `git push origin HEAD`, and a wildcard refspec such as `refs/heads/*`, which includes `main`. Arguments after `main` also get past the `main` rules (for example `git push origin main --tags`), except where the `heads/main` rule or another deny matches.
- `git -C * push` and `git -c *`: stop the push rules and hooks being sidestepped by a path or config override. Other global git options placed before the subcommand (for example `git --no-pager push -f` or `git --git-dir=.. push`) are not matched by the push denies and bypass them.
- `git push --mirror` and `--prune`: denied, because they delete remote refs.
- `--no-verify` on any git command, and `git commit -n`: the pre-push hook must always run. The `git commit * -n*` rule also blocks any commit whose message contains ` -n`; this false positive is accepted, so reword the message.
- `git add -f` and `--force`: hidden tests and old solutions must not be published.
- `git reset --hard`, `git clean -f`, `git checkout -- <path>`, `git branch -D`, `git config`: no loss of work, no config changes. `git clean` combined flags and `git restore` are only partly covered. `git checkout .` is not covered.
- `gh pr merge --admin`: no bypass of merge checks. `gh repo delete`, `gh secret`, and `gh api` with a DELETE method: no destructive remote actions. Other `gh api` write verbs are not denied.
- `podman run` with `--privileged`, `--cap-add`, any `--mount`, or a `-v`/`--volume` mount of a host path starting `/`, whether the flag comes first after `run` or later. The `-v` and `--volume` rules match only the forms `-v /`, `--volume /` and `--volume=/`; `-v=/`, relative host paths and named volumes are not matched. Other options remain open, so `run` is still broad.
- `sudo`, `rm -rf` on `/`, `~`, `..` and `$HOME`, `curl` or `wget` piped to a shell. The global `rm -rf*` deny is the wider rule.
- `Read` and `Edit` of the `.local` word lists, and any Bash command naming them. `Edit` rules also cover the Write tool; the two `Write` rules were removed because they never match.

## History rewrites

History rewrites and force pushes are blocked by these rules on purpose. Review fixes therefore go in as new, normally named commits, not fixups, and the unit is merged with the method stated in the PR body.

## Not covered

Writes outside the repo are not denied by a rule: path rules cannot tell the repo from the rest without also blocking the repo's own absolute paths. Claude Code asks before writing outside the working directory, and CLAUDE.md forbids it.
