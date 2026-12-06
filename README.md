# llm-coding-agent-bench

Benchmark language models on coding tasks and as coding agents, against any endpoint that speaks the OpenAI chat-completions protocol, such as a llama.cpp server (local or remote), OpenRouter or Amazon Bedrock.

## Roles

| Role | Profile | Judged on |
|---|---|---|
| Planner | Strong, slow | Whether its plan lets a fixed worker pass |
| Worker | Bounded implementation | Pass rate, then time to pass |
| Scout | Fast clerk | Tool calls, instruction following, speed |

## What is here now

Four tasks, T1 to T4, each with three levels (0, 1, 2) and five languages (Python, Go, Rust, TypeScript, C++). The harness asks a model for one complete program per attempt (single shot, no tools), compiles and runs it in a container against hidden test files, and saves a record of each attempt.

| Task | Name in the harness | What the program does |
|---|---|---|
| T1 | `recurrence` | Linear recurrence modulo m |
| T2 | `aggregation` | Record aggregation with range queries |
| T3 | `orderbook` | Limit order book |
| T4 | `graph` | Shortest distances and shortest-path counts |

The text a model receives is in `tasks/T<n>/SPEC.md`, with a small worked example for each level in `tasks/T<n>/examples/`. More on the harness is in [harness/README.md](harness/README.md).

The published time limits (`tasks/limits.json`), the trusted flags (`tasks/trusted.json`) and the list of test files with a checksum for each (`tasks/tests.json`, 470 files) are in the repository. A combination of task, level and language is marked trusted only if its limit is above the 2 second floor and the slowest run is at most a fifth of the limit. The hidden test files themselves are not in the repository: they will be a release asset (issue #16), checked file by file against the list. Until that archive is published, a run can fetch and mark nothing; see [Status](#status).

## What you need

- Linux with rootless podman and a systemd user session. Only podman is supported. See [containers/README.md](containers/README.md) for the details and a check of your machine.
- Python 3.11 or newer. The harness uses only the standard library.
- An endpoint that serves your model over plain `http://`. HTTPS is not supported yet (issue #2).
- About 5 GB of disk space, and a network connection while building the images.

## Steps

1. Build the language images (once, or after the container files change):

       containers/build
       containers/check_limits

   `check_limits` must say that limits are applied and cannot be raised. Do not run model-written code until it does.

2. Fetch the test files. Pending: the archive is not published yet (issue #16). When it is, the file list in `tasks/tests.json` will name the archive and the sha256 of every file, and

       harness/tools/fetch_tests

   will download it into the git-ignored `tests/` folder and refuse a missing, extra or changed file. A run that marks attempts checks the same list first.

3. Time your machine. The limit used is the published limit times a machine factor, and at least 2 seconds.

       harness/tools/time_machine --published SECONDS

   Pass the factor it prints to `harness/run.py` as `--machine-factor`.

4. Look at what a run would do, with no request sent:

       python3 -I harness/run.py --base-url http://127.0.0.1:8080/v1 --model NAME --dry-run

5. Run it:

       python3 -I harness/run.py --base-url http://127.0.0.1:8080/v1 --model NAME \
           --tasks recurrence,aggregation,orderbook,graph --languages python,go,rust,typescript,cpp \
           --rungs 0,1,2 --repeats 3

   The command line says `--rungs`; a rung is a level. One model and one attempt at a time. Nothing is retried: a request that fails is saved as an endpoint error, which is not a failure of the model, and an attempt that already has a record is skipped, so a stopped run can be started again.

6. Read the results. Each attempt is saved under `results/<model>/<task>/<language>/` as `r<level>_rep<n>.json` (the request, the answer and the extracted program) and `r<level>_rep<n>.grade.json` (the marking, with the share of tests passed in each group of test files). Each record is sealed with a checksum and saved with the versions it was made with.

## Status

Early. In place: the language containers and the program timing, the harness, the task texts and examples, and the tool that fetches and checks the test files. Also in place: the published limits, the trusted flags and the list of test files. Not yet: the published test archive (issue #16), the final checks (issue #17) and HTTPS endpoints (issue #2). Until the archive is published, `--dry-run` works and marking does not.

## Maintainers

Everyone who pushes installs the secret check once per clone with `.githooks/install`. It writes a small `pre-push` stub into the clone's own hooks folder. Leave `core.hooksPath` unset (empty): the installer removes the older setting and refuses if it is set another way. Details, and the two private lists the check needs, are in [.githooks/README.md](.githooks/README.md). Run `harness/tools/check_text` on any text before posting it.

## Licence

MIT. See [LICENSE](LICENSE).
