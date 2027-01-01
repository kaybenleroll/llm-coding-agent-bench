# llm-coding-agent-bench

Benchmark language models on coding tasks and as coding agents, against any endpoint that speaks the OpenAI chat-completions protocol, such as a llama.cpp server (local or remote) or OpenRouter.

## Roles

| Role | Profile | Judged on |
|---|---|---|
| Planner | Strong, slow | Whether its plan lets a fixed worker pass |
| Worker | Bounded implementation | Pass rate, then time to pass |
| Scout | Fast clerk | Tool calls, instruction following, speed |

## What is here now

Four tasks are published here, T1 to T4, each with three levels (0, 1, 2) and six languages (Python, Go, Rust, TypeScript, C++, Java). The harness asks a model for one complete program per attempt (single shot, no tools), compiles and runs it in a container against hidden test files, and saves a record of each attempt.

| Task | Name in the harness | What the program does |
|---|---|---|
| T1 | `recurrence` | Linear recurrence modulo m |
| T2 | `aggregation` | Record aggregation with range queries |
| T3 | `orderbook` | Limit order book |
| T4 | `graph` | Shortest distances and shortest-path counts |

Four further kinds of exercise, T5 to T8, also exist, each in the same six languages with one level:

| Kind | The model gets | The model must |
|---|---|---|
| T5 bug fix | A program with faults and an error report | Fix it |
| T6 new feature | A working program and a request | Add the feature |
| T7 speed fix | A correct but slow program | Make it fast enough |
| T8 code questions | Some code and questions | Give exact answers |

There are three exercises each of T5, T6 and T7. Only the support for them is in this repository: the harness can hand a program to the model as [starting code](harness/README.md#starting-code) and mark [code questions](harness/README.md#code-questions). Their task texts, starting programs, test files and time limits are not, so they cannot be run from this repository.

Agent runs are also in place: `harness/agent_run.py` has the Pi coding agent plan, scout or write the program in a container with no network (see [harness/README.md](harness/README.md#agent-runs)).

The text a model receives is in `tasks/T<n>/SPEC.md`, with a small worked example for each level in `tasks/T<n>/examples/`. More on the harness is in [harness/README.md](harness/README.md).

The published time limits (`tasks/limits.json`), the trusted flags (`tasks/trusted.json`) and the list of test files with a checksum for each (`tasks/tests.json`, 470 files) are in the repository. A combination of task, level and language is marked trusted only if its limit is above the 2 second floor and the slowest run is at most a fifth of the limit. The hidden test files themselves are not in the repository: test version 1 is published as the release `tests-v1`, and each file is checked against the list.

The folders `tests/T1` to `tests/T4` hold the test files for `recurrence`, `aggregation`, `orderbook` and `graph`, in that order.

## What you need

- Linux with rootless podman and a systemd user session. Only podman is supported. See [containers/README.md](containers/README.md) for the details and a check of your machine.
- Python 3.11 or newer. The harness uses only the standard library.
- An endpoint that serves your model over `http://` or `https://`. An API key goes over plain `http` only to loopback (`localhost`, `127.0.0.0/8` or `::1`).
- About 5 GB of disk space, and a network connection while building the images.

## Steps

1. Build the language images (once, or after the container files change):

       containers/build
       containers/check_limits

   `check_limits` must say that limits are applied and cannot be raised. Do not run model-written code until it does.

2. Fetch the test files. The file list in `tasks/tests.json` names the archive (release `tests-v1`) and the sha256 of every file. Then

       harness/tools/fetch_tests

   downloads it into the git-ignored `tests/` folder and refuses a missing, extra or changed file. A run that marks attempts checks the same list first.

3. Time your machine. Stop other work first, and keep the machine idle during the run too. The limit used is the published limit times a machine factor, and at least 2 seconds.

       harness/tools/time_machine

   It times a small program and divides by the published result (`timing_program_s` in `tasks/limits.json`; `--published SECONDS` overrides it). On a machine whose 1-minute load average is above 2.0 it times nothing, unless `--allow-load` is given, and marking on such a machine waits for a while for it to be idle ([machine factor](harness/README.md#machine-factor)). Pass the `factor` it prints to `harness/run.py` and `harness/agent_run.py` as `--machine-factor`, shown as `FACTOR` below. Without the flag the factor is 1.0, so the published limits apply unscaled. To change it after a run, use a new `--archive`: records made with another factor are refused.

   If two timings differ by more than about 3%, find what is using the machine and time it again. Use one factor for all the runs you intend to compare.

4. Look at what a run would do, with no request sent:

       python3 -I harness/run.py --base-url http://127.0.0.1:8080/v1 --billing free --model NAME --machine-factor FACTOR --dry-run

   Or put the endpoint, the models and the run size in a run file (see [harness/README.md](harness/README.md#endpoints-run-files-and-keys)). For a local server, `run.local.json` can be

       {"endpoint": "local", "models": ["NAME"], "tasks": ["recurrence"], "languages": ["python"], "rungs": [0], "repeats": 1}

   and then

       python3 -I harness/run.py --run-file run.local.json --machine-factor FACTOR --dry-run

5. Run it:

       python3 -I harness/run.py --base-url http://127.0.0.1:8080/v1 --billing free --model NAME \
           --tasks recurrence,aggregation,orderbook,graph --languages python,go,rust,typescript,cpp,java \
           --rungs 0,1,2 --repeats 3 --machine-factor FACTOR

   With a run file: `python3 -I harness/run.py --run-file run.local.json --machine-factor FACTOR`. An endpoint with a key needs a key file, never a command line option.

   The command line says `--rungs`; a rung is a level. One model and one attempt at a time. A request answered with HTTP 429 or 500 to 599 is sent again, up to 3 times, and each retry is recorded ([retries](harness/README.md#retries)); a request that still fails, or fails in any other way, is saved as an endpoint error, which is not a failure of the model. An attempt that already has a record is skipped, so a stopped run can be started again.

   **To stop at a time**, give `--stop-at` with a UTC time, as `--stop-at 2027-01-31T18:00:00Z`: from then on nothing new is started, what has started is finished and marked, and the run exits 8 if attempts are left ([stopping at a time](harness/README.md#stopping-at-a-time)). Ctrl-C during a request can lose track of what it cost.

   **A run through OpenRouter** costs money. Make a key with a credit limit (the backstop for what the harness cannot count), put it in the key file `~/.config/llm-coding-agent-bench/keys/openrouter` (mode 600, folder mode 700), copy `harness/run.example.json` to `run.local.json` and set the model, the full provider slug (the copy button on the model's page, or the `tag` field of `GET https://openrouter.ai/api/v1/models/{author}/{slug}/endpoints`) and `budget_usd`. Then look, and run:

       python3 -I harness/run.py --run-file run.local.json --machine-factor FACTOR --dry-run
       python3 -I harness/run.py --run-file run.local.json --machine-factor FACTOR

   The example file runs only T1, Python, level 0, once. To run every task, level and language, set these fields in `run.local.json` (`repeats` is the number of attempts at each combination; 1 here gives 72 attempts):

       "tasks": ["recurrence", "aggregation", "orderbook", "graph"],
       "languages": ["python", "go", "rust", "typescript", "cpp", "java"],
       "rungs": [0, 1, 2], "repeats": 1,

   As one observed example, those 72 attempts with `deepseek/deepseek-v4.1-flash-1214` took about 1 h 50 min and cost about 0.18 USD on OpenRouter. Other models differ widely in both time and cost.

   An endpoint that bills per request cannot be run without a budget cap; the cap may overshoot by one request. The run ends with exit 6 if a request is held back because recorded spend has reached the cap, or if a cost cannot be found. If the last request of the matrix crosses the cap, the run exits 0, so exit 0 does not by itself mean that spend is within the cap; a later run that needs a request exits 6. A fresh `--archive` starts the cap's total again from zero. Details, and what the cap does not cover, are in [harness/README.md](harness/README.md#a-run-through-openrouter).

   **To check progress**, count the saved records and grades from the repository root (with `--archive DIR`, use `DIR` in place of `results`):

       find results -name 'r*_rep*.json' ! -name '*.grade.json' | wc -l
       find results -name 'r*_rep*.grade.json' | wc -l

   This counts every model in the folder. The dry run prints the number of attempts in the run. If you send the output to a file, it arrives there in blocks and lags behind; `python3 -I -u` writes each line at once.

6. Read the results. Each attempt is saved under `results/<model>/<task>/<language>/` as `r<level>_rep<n>.json` (the request, the answer and the extracted program) and `r<level>_rep<n>.grade.json` (the marking, with the share of tests passed in each group of test files). Each record is sealed with a checksum and saved with the versions it was made with. `python3 -I harness/tools/report` prints a comparison of the models in `results/` (see [harness/README.md](harness/README.md#report)).

## Status

Early. In place: the language containers and the program timing, the harness, the task texts and examples, and the tool that fetches and checks the test files. Also in place: the published limits, the trusted flags and the list of test files. Also in place: the published test archive (test version 1). The final checks of T1 to T4, a run from a fresh copy and a rebuild of test version 1, are done (issue #17). Not yet: publishing the task texts and starting programs of T5 to T8 (issue #112) and their tests as test version 2 (issue #88), a command here that runs all exercises as one suite, and a check that the whole benchmark runs from the published material alone (issue #113).

## Maintainers

Everyone who pushes installs the secret check once per clone with `.githooks/install`. It writes a small `pre-push` stub into the clone's own hooks folder. Leave `core.hooksPath` unset (empty): the installer removes the older setting and refuses if it is set another way. Details, and the two private lists the check needs, are in [.githooks/README.md](.githooks/README.md). Run `harness/tools/check_text` on any text before posting it.

### Checking new tests with other providers' models

Before new tests are published, three models from three different providers each write a program from the task description alone, and all three must print the expected output on every test. A task with starting code gives them neither the starting program nor the request.

Write a run file such as `cross.local.json` (git ignores it), with the endpoint, key and budget as for [a run through OpenRouter](harness/README.md#a-run-through-openrouter) and three models whose names start with different authors (`author/model`):

    {"endpoint": "openrouter", "budget_usd": 1.0, "temperature": 0.0,
     "models": [{"model": "AUTHOR-A/MODEL", "provider": "SLUG"}, {"model": "AUTHOR-B/MODEL", "provider": "SLUG"},
                {"model": "AUTHOR-C/MODEL", "provider": "SLUG"}]}

Use authors other than that of the models that checked the tests while they were being built. Check the machine first (`containers/check_limits`, see [Steps](#steps)), then look, and run:

    python3 -I tools/cross_check --run-file cross.local.json --out ~/cross-check --dry-run
    python3 -I tools/cross_check --run-file cross.local.json --out ~/cross-check

As written, every level of T1 to T4 is checked. `tasks` and `rungs` in the run file, or `--tasks` and `--rungs`, select less, and a pass then covers only what was selected. For tasks of your own add `--tasks-file FILE --tasks NAME[,NAME]`, and `--tests-list FILE` to have the test files checked first. Programs are Python unless `--languages` (or the run file) says otherwise.

It reports every test on which the three do not all print the expected output, naming who printed what; where the three agree with each other and not with the expected output, look at the test. Exit status: 0 passed, 1 a disagreement or a program that does not compile, 2 usage, configuration or refusal, 5 a model gave no program, 6 cost cap reached or a cost not found.

`--out` must be outside this repository. It holds the answers, programs and reports. Running again asks only for missing programs, so give changed settings (or `--seed-base N`) to ask again. The cap counts every request recorded under `--out` and may be overshot by one request; a new `--out` starts it from zero, so set a credit limit on the key too.

A request is recorded before it is sent. After Ctrl-C or a closed terminal during a request, or a reply whose cost cannot be found, the next run stops with exit 6 and names the record. Check on the provider's account what the request cost, move that record out of `--out` and run again. Its spend then drops out of the cap, so lower `budget_usd` by that much. A request still in progress looks the same, so run one at a time on an `--out`.

Its tests use a fake model only and are not part of `pre_merge_check`:

    python3 -m unittest discover -s tools/tests -p 'test_cross_check.py'

## Licence

MIT. See [LICENSE](LICENSE).
