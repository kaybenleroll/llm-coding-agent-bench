# Harness

Runs one model through the tasks, one attempt at a time, and marks each program. Python 3.11 or newer, standard library only. Programs run only inside the containers (see [../containers/README.md](../containers/README.md)); the harness itself needs an `http://` or `https://` endpoint (over `https` the certificate and host name are checked). An API key goes over plain `http` only to loopback (`localhost`, `127.0.0.0/8` or `::1`). Running the tests needs the `openssl` program. The URL may not hold credentials, a query or a fragment; a key (read from a [key file](#key-files), never typed on the command line) needs at least 8 characters from `A-Z a-z 0-9 . _ ~ + / = -`; a key that the server sends back is stored as `[api-key]`.

## Parts

| File | What it does |
|---|---|
| `run.py` | The run loop: prompt, request, extract the program, mark it, save the records |
| `config.py`, `endpoints.json`, `run.example.json` | The endpoint catalogue, the run file, key files and how they combine with the command line |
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

## Endpoints, run files and keys

`endpoints.json` is the committed catalogue. It holds no key, only the name of a key file:

    {"endpoints": {"local": {"base_url": "http://127.0.0.1:8080/v1", "kind": "openai", "billing": "free"}}}

`kind` is `openai` or `openrouter`. `key` (optional) is the name of a key file.

A run file says what to run. Pass it with `--run-file`; its name must end `.local.json`, which git ignores. Copy `run.example.json` to start:

    cp harness/run.example.json run.local.json
    python3 -I harness/run.py --run-file run.local.json --dry-run

Its fields, all optional except as said below: `endpoint`, `models` (a list), `tasks`, `languages`, `rungs` (lists), `repeats`, `max_tokens`, `temperature`, `seed_base`, `cap_s`. Both files are strict JSON: unknown, repeated or wrongly typed fields, `NaN` and `Infinity` are refused. `max_tokens` and `repeats` are at least 1, rungs and `seed_base` at least 0, `cap_s` above 0 and at most 86400, `temperature` from 0 to 2. The command line options get the same checks.

`endpoint` is a catalogue name, or an object for a server of your own that needs a key:

    "endpoint": {"base_url": "https://HOST/v1", "key": "rented", "billing": "time"}

Such an object is always `kind` `openai`, and may not use a key name that a catalogue entry uses.

### Billing

Every endpoint declares `billing`: `per-request`, `time` or `free`. There is no default.

- `--base-url` needs `--billing`, also for loopback. `--billing` is allowed only with `--base-url`: a run file cannot change the billing of a catalogue entry.
- A server of your own on the same host as a `per-request` catalogue entry must be declared `per-request`.
- A `per-request` endpoint allows `--dry-run` only for now: a real run needs the money cap, which is not built yet (issue #46).

### Precedence

The command line wins over the run file, which wins over the default. The catalogue holds only the endpoint. `--base-url` replaces the whole endpoint, including the run file's: no key is sent. `--model` replaces the run file's model list. `--tasks`, `--languages`, `--rungs`, `--repeats`, `--max-tokens`, `--temperature`, `--seed-base` and `--cap-s` replace the field of the same name; all other options exist only on the command line. Options may not be abbreviated.

Several models run one after another, each with its own records, warm-up, error count and summary. Two models that would share a record folder are refused. `--dry-run` ends with a line giving the number of models, attempts (recorded and to request), warm-ups and the budget.

### Key files

A key is in `~/.config/llm-coding-agent-bench/keys/NAME`, where `NAME` is 1 to 64 characters from `A-Z a-z 0-9 _ -`. The folder must be a real directory, yours and mode 700; the file a regular file (not a link), yours and mode 600. It holds the key alone; one trailing newline is accepted.

    mkdir -p -m 700 ~/.config/llm-coding-agent-bench/keys
    (umask 077; read -rs KEY && printf '%s\n' "$KEY" > ~/.config/llm-coding-agent-bench/keys/NAME)

The key is read before any request or write, also for `--dry-run`. `--api-key` no longer exists.

## Prompt

A prompt is a line naming the language, the task text (the common block and the block for the level), a short description of the environment (toolchain, how a program is built and run, the libraries on offer) and the form of the answer, filled into the template. The text of each task is in `../tasks/T<n>/SPEC.md`; only the marked blocks are read. The request asks for one source file in a single code block.

## Marking

Statuses of a test: `pass`, `wrong-answer`, `over-limit`, `timeout`, `crash`, `oom`, `no-result`, `compile-error`. Only a program that exits with status 0, prints exactly the expected bytes and finishes within the limit passes. A wrong answer whose output is right apart from formatting is flagged `format_only`, and still fails.

Levels nest or not by task (`rung_policy` in `tasks.json`): with `own`, a program for level r is marked on the files of level r; with `nested`, on the files of levels 0 to r. Each file keeps the limit of its own level. Test files are named `r<level>_<group>_<number>`, where the group is edge, small, medium or large, and the marking records the share passed in each group.

A run that stops half way is safe to start again with the same settings (see [Records](#records)). If an attempt has a record but no marking, only the marking is redone.

## Marking one program by hand

To mark a single program file without a model, put it in a folder as `solution.<ext>` (`py`, `go`, `rs`, `ts` or `cpp`), or as `Main.java` for Java, fetch the tests, and run `grade.py`. The folders `tests/T1` to `tests/T4` are the tasks `recurrence`, `aggregation`, `orderbook` and `graph`. This marks a Python program for `aggregation` on the small level-0 tests:

    python3 -I harness/grade.py python --src my_src --build my_build \
        --tests tests/T2 --limits-json tasks/limits.json --task aggregation --only 'r0_small_*'

`--src` holds `solution.py`; `--build` is an empty folder for the build output. Leave out `--only` to mark every test in the folder. It prints one JSON line for the compile step, one per test, and a last line with the totals. The compile line has a `phase` key and no `test` key, so a script that reads these lines must not expect `test` on every line. The exit status is 0 only if every test passed.

## Records

Each attempt record holds the prompt, the settings sent, the raw answer, the extracted program, token counts and timings, the trusted flag, and the versions it was made with: the test version, a fingerprint of the published limits, the machine factor, the container version and a fingerprint of the prompt. Each run also writes a summary. The record of an endpoint error is never marked.

Each record also holds a fingerprint: the base URL, the provider pin, the model ID, `max_tokens`, the temperature, the seed, the other fields of the request body, the wall-clock cap, the hash of the prompt, the test version, the hash of the limits file, the container version and the machine factor. Before it sends or writes anything, a run compares it with the current settings for every record in the folder of each model, including tasks and languages that this run does not ask for. Any difference stops the run (exit 2) and names the differing fields; so does a record without a fingerprint. There is no override: to change a setting, use another `--archive` or move the records aside. A dry run does not make this check.

An existing record counts as done, an endpoint error included. There is no retry option: to try an attempt again, remove its record **and** its `.grade.json`.

Exit codes of `run.py`: 0 done, 2 usage or configuration error, a refusal, a corrupt archive, records made with other settings or test files that do not match the list, 3 the gate command failed, 4 the warm-up request failed, 5 too many endpoint errors in a row. With several models, 2 and 3 stop the run; 4 and 5 end that model only, and the exit status is the first of them.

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
