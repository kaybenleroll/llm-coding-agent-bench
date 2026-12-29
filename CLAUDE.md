# CLAUDE.md

Rules for autonomous work in this repo. Claude Code builds the benchmark. Running it against models is out of scope. This file is project config only; never change global config.

## Scope

- One session may work on this repo and the companion private repo checked out beside this one, and may read and write both. Touch nothing outside these two and nothing in global config.
- `.scratch/` is a private scratch folder, never committed. Put temporary files there.
- Everything runs on one machine. The private word list and the leave-out list stay local.
- Generators live only in the private repo. Do not add generator, oracle or old-solution code here.
- Generator, oracle and old-solution code or content never goes into this repo, including its commit messages, PR text, issues and any `.scratch/` file that gets published. This rule replaces the old separation of the two repos into separate sessions as the guard.
- Tell a subagent working on a public-only task not to read the private repo.

## Never

- Never use `git add -f`.
- Never edit `.gitignore` to publish hidden tests or old solutions.
- Never print or quote the `.local` lists.
- Never use `--no-verify`.
- Never force-push to main.
- Never add a Claude-Session trailer or session link to a commit, PR or comment.
- Never push with `git -C <path> push`: `.claude/settings.json` denies it, so the global `git -C` habit does not apply to pushes. Run `git push origin <branch>` from inside the checkout (use the HTTPS URL in place of `origin` if SSH fails). If the shell is elsewhere, use `cd <checkout> && git push origin <branch>` as one command.

## Tests

Run from the repo root:

    python3 -m unittest discover -s harness/tests -p 'test_harness.py'
    python3 -m unittest discover -s harness/tests -p 'test_grade.py'
    python3 -m unittest discover -s harness/tests -p 'test_testfiles.py'
    python3 -m unittest discover -s harness/tests -p 'test_trusted.py'
    python3 -m unittest discover -s harness/tests -p 'test_pre_merge_check.py'
    python3 -m unittest discover -s harness/tests -p 'test_report.py'
    python3 -m unittest discover -s harness/tests -p 'test_relay.py'
    python3 -m unittest discover -s harness/tests -p 'test_agent_run.py'

Every commit leaves these eight fast tests green. CI uses public gitleaks rules only.

Other tests in `harness/tests/`:

- `test_timing.py` takes about 7 minutes. It is opt-in: `pre_merge_check --full` runs it. Run it when a change touches timing or limits.
- `test_containers.py` needs podman and the built images for some tests (they skip without them). Run it when a change touches `containers/`.
- `test_agent_containers.py` needs podman and the built agent images for its image classes (they skip without them; `FileTests` still run); its end-to-end class also needs the T1 test files. Run it when a change touches `containers/agent/`, `harness/relay.py` or `harness/agent_run.py`.
- `test_secret_check.py` needs real git and gitleaks. Run it when a change touches the pre-push hook or `check_text`.

`test_containers.py`, `test_agent_containers.py` and `test_secret_check.py` are not part of `pre_merge_check` and do not count toward the merge gate. `pre_merge_check` itself runs `test_trusted`, `test_testfiles`, `test_grade`, `test_harness`, `test_report`, `test_relay` and `test_agent_run`; `test_pre_merge_check` is for changes to that tool.

## Pull requests

- One logical unit per PR, one commit per issue. Each commit names its issue with `Refs #N`.
- The PR body has one `Closes #N` per line, a `Unit size:` line, and a `Merge method:` line.
- Use `--squash` for one commit and `--merge` for several.
- Run `harness/tools/check_text` on PR text before you post it.

## Merge gates

An autonomous run may merge a PR without asking, but only after ALL of these pass:

1. The harness tests pass. Run the fast tests (the commands under "Tests", plus `test_check_speed.py`) in a clean checkout of the PR's head commit under `.scratch/`, because `pre_merge_check` tests only the checkout that holds it. For gate 3, run the copy of `pre_merge_check` on an up-to-date `main`, never the PR checkout's copy.
2. The pre-push hook passes.
3. `harness/tools/pre_merge_check <PR>` passes.
4. `harness/tools/check_text` is clean on the PR text.
5. An independent read-only subagent review of the diff and PR text finds nothing.

Any finding stops the merge. A gate that fails, is skipped or is unavailable also means no merge: do not merge until it passes.

This merge rule covers this repo only. Merges in the companion private repo are the maintainer's decision. Each repo gets its own branch and PR.

## Stop and report

Stop when:

- the same failure happens 3 times;
- any leak hit;
- a podman or sudo problem (the maintainer runs the podman fix script once);
- a design change the plan does not settle, for example a limit that breaks the 2 s floor or the gap-of-16 rule;
- anything that would touch something outside this repo and the companion private repo, or global config;
- the step that deletes the old benchmark (it needs the maintainer's own yes).

## Caps

- 6 hours per run.
- 3 attempts or 3 hours per issue.
- Java is a separate run with its own cap.

## Reporting

See `docs/status-reporting.md`.

When reporting model comparisons, show passes, time and cost as measured and leave the judgement to the maintainer, with no significance tests, rankings or picks of your own unless asked, but flag clearly terrible results and anything that makes a comparison invalid.
