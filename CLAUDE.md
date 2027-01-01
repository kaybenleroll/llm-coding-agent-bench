# CLAUDE.md

Rules for autonomous work here. Claude Code builds the benchmark; running it against models is out of scope. This is project config only.

## Scope

- One session may read and write this repo and the companion private repo beside it. Touch nothing else, and never change global config.
- Generators live only in the private repo. Generator, oracle and old-solution code or content never goes into this repo, its commit messages, PR text, issues or any published `.scratch/` file. This rule is the guard, in place of separate sessions per repo.
- Tell a subagent on a public-only task not to read the private repo.
- Put temporary files in `.scratch/` (private, never committed).
- Everything runs on one machine. The private word list and leave-out list stay local.

## Never

- Use `git add -f` or `--no-verify`, or force-push to main.
- Edit `.gitignore` to publish hidden tests or old solutions.
- Print or quote the `.local` lists.
- Add a Claude-Session trailer or session link to a commit, PR or comment.
- Run `git -C <path> push` (`.claude/settings.json` denies it, so the global `git -C` habit does not apply). Instead run `git push origin <branch>` inside the checkout, with the HTTPS URL for `origin` if SSH fails; from elsewhere, `cd <checkout> && git push origin <branch>` as one command.

## Tests

While working, run only the tests a change touches; run all the fast tests before each commit and where the merge gates require it.

From the repo root, run `python3 -m unittest discover -s harness/tests -p 'test_<name>.py'` for each fast test: `harness`, `grade`, `testfiles`, `trusted`, `pre_merge_check`, `report`, `relay`, `agent_run`, `check_speed`, `setup_pat`. Every commit leaves them green. CI uses public gitleaks rules only.

The `pre_merge_check` tool runs all of those except `test_pre_merge_check.py` (run that one when changing the tool). `test_timing` (about 7 minutes) is opt-in through `--full`; run it when a change touches timing or limits.

Not part of `pre_merge_check` or the merge gate: `test_containers.py` (needs podman and built images, some tests skip without; run when a change touches `containers/`); `test_agent_containers.py` (needs podman and built agent images, image classes skip without but `FileTests` still run, and the end-to-end class also needs the T1 test files; run when a change touches `containers/agent/`, `harness/relay.py` or `harness/agent_run.py`); `test_secret_check.py` (needs real git and gitleaks; run when a change touches the pre-push hook or `check_text`).

## Pull requests

- One logical unit per PR, one commit per issue, each naming it with `Refs #N`.
- PR body: one `Closes #N` per line, a `Unit size:` line and a `Merge method:` line. Merge with `--squash` for one commit, `--merge` for several.
- Run `harness/tools/check_text` on PR text before posting it.
- Each repo gets its own branch and PR.
- Put review fixes in new commits that name the issue, not fixups after a push (force pushes are blocked: `docs/settings.md`). They do not count towards one commit per issue, and a single-issue PR is still squashed.

## Merge gates

An autonomous run may merge a PR in this repo without asking only after ALL of these pass. Merges in the private repo are the maintainer's decision.

1. The fast tests pass in a clean checkout of the PR's head commit under `.scratch/` (`pre_merge_check` tests only the checkout that holds it).
2. The pre-push hook passes.
3. `harness/tools/pre_merge_check <PR>` passes, run from the copy on an up-to-date `main`, never the PR checkout's (which would use the PR's own leak check).
4. `harness/tools/check_text` is clean on the PR text.
5. An independent read-only subagent review of the diff and PR text finds nothing.

A finding, or a gate that fails, is skipped or is unavailable, means no merge.

## Stop and report

Stop on:

- the same failure 3 times (upstream 429 or 5xx voids that a benchmark run records do not count; the runner drops a model after two strikes);
- any leak hit;
- a podman or sudo problem (the maintainer runs the podman fix script once);
- a design change the plan does not settle, such as a limit that breaks the 2 s floor or the gap-of-16 rule;
- anything that would touch something outside the two repos, or global config;
- the step that deletes the old benchmark (needs the maintainer's own yes).

## Caps

6 hours per run; 3 attempts or 3 hours per issue. Java is a separate run with its own cap.

Before any paid or long run, state the question it answers and the expected hours, not only the cost.

## Reporting

Status reports: `docs/status-reporting.md`.

Model comparisons: show passes, time and cost as measured and leave the judgement to the maintainer (no significance tests, rankings or picks of your own unless asked), but flag clearly terrible results and anything that makes a comparison invalid.
