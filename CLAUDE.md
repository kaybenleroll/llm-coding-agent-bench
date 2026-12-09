# CLAUDE.md

Rules for autonomous work in this repo. Claude Code builds the benchmark. Running it against models is out of scope. This file is project config only; never change global config.

## Scope

- Work only inside this repo. Touch nothing outside it and nothing in global config.
- `.scratch/` is a private scratch folder, never committed. Put temporary files there.
- Everything runs on one machine. The private word list and the leave-out list stay local.
- Generators live only in the private repo. Do not add generator, oracle or old-solution code here.

## Never

- Never use `git add -f`.
- Never edit `.gitignore` to publish hidden tests or old solutions.
- Never print or quote the `.local` lists.
- Never use `--no-verify`.
- Never force-push to main.
- Never add a Claude-Session trailer or session link to a commit, PR or comment.

## Tests

Run from the repo root:

    python3 -m unittest discover -s harness/tests -p 'test_harness.py'
    python3 -m unittest discover -s harness/tests -p 'test_grade.py'
    python3 -m unittest discover -s harness/tests -p 'test_testfiles.py'
    python3 -m unittest discover -s harness/tests -p 'test_trusted.py'
    python3 -m unittest discover -s harness/tests -p 'test_pre_merge_check.py'

Every commit leaves these green. CI uses public gitleaks rules only.

## Pull requests

- One logical unit per PR, one commit per issue. Each commit names its issue with `Refs #N`.
- The PR body has one `Closes #N` per line, a `Unit size:` line, and a `Merge method:` line.
- Use `--squash` for one commit and `--merge` for several.
- Run `harness/tools/check_text` on PR text before you post it.

## Merge gates

An autonomous run may merge a PR without asking, but only after ALL of these pass:

1. The harness tests pass.
2. The pre-push hook passes.
3. `harness/tools/pre_merge_check <PR>` passes.
4. `harness/tools/check_text` is clean on the PR text.
5. An independent read-only subagent review of the diff and PR text finds nothing.

Any finding stops the merge.

## Stop and report

Stop when:

- the same failure happens 3 times;
- any leak hit;
- a podman or sudo problem (the maintainer runs the podman fix script once);
- a design change the plan does not settle, for example a limit that breaks the 2 s floor or the gap-of-16 rule;
- the step that deletes the old benchmark (it needs the maintainer's own yes).

## Caps

- 6 hours per run.
- 3 attempts or 3 hours per issue.
- Java is a separate run with its own cap.

## Reporting

See `docs/status-reporting.md`.
