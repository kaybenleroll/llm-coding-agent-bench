# Harness

Runs one model through the tasks, one attempt at a time, and marks each program. Python 3.11 or newer, standard library only. Programs run only inside the containers (see [../containers/README.md](../containers/README.md)); the harness itself needs an `http://` or `https://` endpoint (over `https` the certificate and host name are checked). An API key goes over plain `http` only to loopback (`localhost`, `127.0.0.0/8` or `::1`). Running the tests needs the `openssl` program. The URL may not hold credentials, a query or a fragment; an `--api-key` needs at least 8 characters from `A-Z a-z 0-9 . _ ~ + / = -`; a key that the server sends back is stored as `[api-key]`.

## Parts

| File | What it does |
|---|---|
| `run.py` | The run loop: prompt, request, extract the program, mark it, save the records |
| `prompt.py`, `templates/single_shot_v2.txt`, `languages.json` | Build the prompt from a task text and a language |
| `tasks.json` | The task registry: text file, test folder, test version, levels, which test files each level is marked on |
| `client.py` | One streaming chat request. No retries. A failed request is an endpoint error |
| `extract.py` | Takes the program out of the answer |
| `grade.py` | Compiles and runs a program in the container and compares its output byte for byte |
| `timing.py`, `limits.py` | Program time as recorded by the timer in the container; published limits and the limit used on a machine |
| `testfiles.py`, `tools/fetch_tests` | Download the test archive and check every file against the list in git |
| `trusted.py` | The trusted table (task, level, language): whether the marking of that combination has been checked |
| `archive.py` | Attempt records: one sealed JSON file per attempt |
| `tools/` | `time_machine`, `measure_limits`, `check_text`, `fetch_tests` |

## Prompt

A prompt is a line naming the language, the task text (the common block and the block for the level), a short description of the environment (toolchain, how a program is built and run, the libraries on offer) and the form of the answer, filled into the template. The text of each task is in `../tasks/T<n>/SPEC.md`; only the marked blocks are read. The request asks for one source file in a single code block.

## Marking

Statuses of a test: `pass`, `wrong-answer`, `over-limit`, `timeout`, `crash`, `oom`, `no-result`, `compile-error`. Only a program that exits with status 0, prints exactly the expected bytes and finishes within the limit passes. A wrong answer whose output is right apart from formatting is flagged `format_only`, and still fails.

Levels nest or not by task (`rung_policy` in `tasks.json`): with `own`, a program for level r is marked on the files of level r; with `nested`, on the files of levels 0 to r. Each file keeps the limit of its own level. Test files are named `r<level>_<group>_<number>`, where the group is edge, small, medium or large, and the marking records the share passed in each group.

A run that stops half way is safe to start again. If an attempt has a record but no marking, only the marking is redone.

## Marking one program by hand

To mark a single program file without a model, put it in a folder as `solution.<ext>` (`py`, `go`, `rs`, `ts` or `cpp`), or as `Main.java` for Java, fetch the tests, and run `grade.py`. The folders `tests/T1` to `tests/T4` are the tasks `recurrence`, `aggregation`, `orderbook` and `graph`. This marks a Python program for `aggregation` on the small level-0 tests:

    python3 -I harness/grade.py python --src my_src --build my_build \
        --tests tests/T2 --limits-json tasks/limits.json --task aggregation --only 'r0_small_*'

`--src` holds `solution.py`; `--build` is an empty folder for the build output. Leave out `--only` to mark every test in the folder. It prints one JSON line for the compile step, one per test, and a last line with the totals. The compile line has a `phase` key and no `test` key, so a script that reads these lines must not expect `test` on every line. The exit status is 0 only if every test passed.

## Records

Each attempt record holds the prompt, the settings sent, the raw answer, the extracted program, token counts and timings, the trusted flag, and the versions it was made with: the test version, a fingerprint of the published limits, the machine factor, the container version and a fingerprint of the prompt. Each run also writes a summary. The record of an endpoint error is never marked.

Exit codes of `run.py`: 0 done, 2 usage error or corrupt archive or test files that do not match the list, 3 the gate command failed, 4 the warm-up request failed, 5 too many endpoint errors in a row.

## Tests

    python3 -m unittest discover -s harness/tests -p 'test_harness.py'
    python3 -m unittest discover -s harness/tests -p 'test_grade.py'
    python3 -m unittest discover -s harness/tests -p 'test_testfiles.py'
    python3 -m unittest discover -s harness/tests -p 'test_trusted.py'
    python3 -m unittest discover -s harness/tests -p 'test_pre_merge_check.py'
    python3 -m unittest discover -s harness/tests -p 'test_setup_pat.py'

The container and timing tests are described in [../containers/README.md](../containers/README.md). Tests that need an image are skipped when the image is missing. `tests/tiny_task/` is a small task with good, wrong, slow and crashing programs, used by the tests.

## Before merging

Maintainers, on a machine that holds the private lists (see [../.githooks/README.md](../.githooks/README.md)):

    harness/tools/pre_merge_check [--full] PR_NUMBER

It fetches the pull request with `gh` and checks the diff, title, body and commit messages against the private word list and the leave-out list, runs `check_text` and gitleaks, runs the fast harness tests (`--full` adds `test_timing`, about 7 minutes), and checks that the body has a `Unit size:` line that matches the diff and, for every PR, one closing keyword and one issue per line (a number or an issue URL), in the body and in every commit message. An empty diff, or one that disagrees with the PR's file and line totals, fails. Hits are shown as file and line plus the list line, never as the word. Exit status: 0 clean, 1 a problem found, 2 the check could not be completed (for example a list is missing). Merge only on 0.

It does not replace the independent read-only subagent review of the diff and text. A finding from either stops the merge.

CI (`.github/workflows/gitleaks.yml`, job `gitleaks`) runs gitleaks 8.30.1 with its public default rules only. The private word list and the leave-out list never leave the maintainer's machine, so the private-word check stays local: `harness/tools/pre_merge_check`.

## Maintainer: unattended runs

Unattended runs push, open pull requests, file issues and merge with a fine-grained token, not your SSH key.

Create the token in a browser: GitHub Settings, Developer settings, Fine-grained tokens, Generate new token.

- Resource owner: you.
- Repository access: only this repository.
- Expiry: 30 days.
- Permissions: Contents read and write, Pull requests read and write, Issues read and write, Metadata read.
- Do not grant: Administration, Workflows, Actions, Secrets.

Run, in a terminal (the token is typed hidden):

    harness/tools/setup_pat --switch-remote

Without a terminal, put the token in a file outside the repo and pass `--token-file FILE`; delete that file afterwards. The script checks the `github_pat_` prefix, asks the GitHub API to accept the token, warns if it lists other non-public repositories (write access to public repositories is not checked), and stores it in `~/.config/llm-coding-agent-bench/token` (folder mode 700, file mode 600). It refuses a path inside a git repo and any token with characters outside letters, digits and underscore, and it writes the file atomically with mode 600. The API address is fixed to `https://api.github.com`. `--switch-remote` acts on the repo that holds the script (not your current folder), only if its `origin` is this project's repo, and sets `origin` to HTTPS and a repo-local credential helper (`harness/tools/pat_credential_helper`). The helper answers only `get` for `https://github.com`, and says nothing if the token file is missing, empty, not a regular file, not yours, not mode 600 or in a folder that is not mode 700. `gh_with_pat` applies the same checks and refuses otherwise. The token file is never committed and the script never prints the token.

Agents run `gh` through `harness/tools/gh_with_pat`, for example `harness/tools/gh_with_pat pr merge 12 --squash`.

Rotate every 30 days: create a new token, run `setup_pat` again, then delete the old token in GitHub settings. To revoke at once, delete the token in GitHub settings and remove the token file. To go back to SSH: `git remote set-url origin git@github.com:kaybenleroll/llm-coding-agent-bench.git`.

Pushes that touch `.github/workflows/*` need the Workflows permission, which the token does not have. Push workflow files yourself over SSH.
