# Harness

Runs one model through the tasks, one attempt at a time, and marks each program. Python 3.11 or newer, standard library only. Programs run only inside the containers (see [../containers/README.md](../containers/README.md)); the harness itself needs an `http://` or `https://` endpoint (over `https` the certificate and host name are checked). An API key goes over plain `http` only to loopback (`localhost`, `127.0.0.0/8` or `::1`). Running the tests needs the `openssl` program. The URL may not hold credentials, a query or a fragment; a key (read from a [key file](#key-files), never typed on the command line) needs at least 8 characters from `A-Z a-z 0-9 . _ ~ + / = -`; a key that the server sends back is stored as `[api-key]`.

## Parts

| File | What it does |
|---|---|
| `run.py` | The run loop: prompt, request, extract the program, mark it, save the records |
| `agent_run.py`, `relay.py`, `transcript.py`, `templates/{agent,planner,scout,worker_plan}_v1.txt` | [Agent runs](#agent-runs): the Pi coding agent plans, scouts or writes the program in a container with no network, and reaches the model through the relay |
| `config.py`, `endpoints.json`, `run.example.json` | The endpoint catalogue, the run file, key files and how they combine with the command line |
| `prompt.py`, `templates/single_shot_v2.txt`, `languages.json` | Build the prompt from a task text and a language |
| `tasks.json` | The task registry: text file, test folder, test version, levels, which test files each level is marked on |
| `client.py` | One streaming chat request, and the [retry policy](#retries). A request that fails is an endpoint error |
| `extract.py` | Takes the program out of the answer |
| `answers.py`, `templates/{single_shot,scout}_questions_v1.txt` | [Code questions](#code-questions): prompts, and marking a reply as text |
| `grade.py` | Compiles and runs a program in the container and compares its output byte for byte |
| `timing.py`, `limits.py` | Program time as recorded by the timer in the container; published limits and the limit used on a machine |
| `load.py` | The load of the machine: the [threshold](#machine-factor) above which it is busy, and the wait for it to settle |
| `testfiles.py`, `tools/fetch_tests` | Download the test archive and check every file against the list in git |
| `trusted.py` | The trusted table (task, level, language): whether the marking of that combination has been checked |
| `archive.py` | Attempt records: one sealed JSON file per attempt |
| `tools/` | `time_machine`, `measure_limits`, [`check_speed`](#checking-a-speed-rule), `check_text`, `fetch_tests`, `report` |

## Endpoints, run files and keys

`endpoints.json` is the committed catalogue. It holds no key, only the name of a key file:

    {"endpoints": {"local": {"base_url": "http://127.0.0.1:8080/v1", "kind": "openai", "billing": "free"}}}

`kind` is `openai` or `openrouter`. `key` (optional) is the name of a key file.

A run file says what to run. Pass it with `--run-file`; its name must end `.local.json`, which git ignores. `run.example.json` is an example for [OpenRouter](#a-run-through-openrouter). A run file for a local server is:

    {"endpoint": "local", "models": ["NAME"], "tasks": ["recurrence"], "languages": ["python"], "rungs": [0], "repeats": 1}

Its fields, all optional except as said below: `endpoint`, `models` (a list), `tasks`, `languages`, `rungs` (lists), `repeats`, `max_tokens`, `temperature`, `seed_base`, `cap_s`, `provider`, `budget_usd`, `report_style` (for [starting code](#starting-code)), `agent` (an object, read by [agent runs](#agent-runs) only). A model is a name, or an object: `{"model": "a/b", "provider": "slug", "reasoning": {"effort": "high"}, "max_tokens": 32768}`, where `provider` overrides the top-level one, `reasoning` is the model's [reasoning setting](#reasoning) and `max_tokens` is the model's own output limit, in place of the run-wide one (all three optional). Both files are strict JSON: unknown, repeated or wrongly typed fields, `NaN` and `Infinity` are refused. `max_tokens` and `repeats` are at least 1, rungs and `seed_base` at least 0, `cap_s` above 0 and at most 86400, `temperature` from 0 to 2, `budget_usd` above 0. The command line options get the same checks.

`endpoint` is a catalogue name, or an object for a server of your own that needs a key:

    "endpoint": {"base_url": "https://HOST/v1", "key": "rented", "billing": "time"}

Such an object is always `kind` `openai`, and may not use a key name that a catalogue entry uses.

### Billing

Every endpoint declares `billing`: `per-request`, `time` or `free`. There is no default.

- `--base-url` needs `--billing`, also for loopback. `--billing` is allowed only with `--base-url`: a run file cannot change the billing of a catalogue entry.
- A server of your own on the same host as a `per-request` catalogue entry must be declared `per-request`.
- A `per-request` endpoint needs a [cost cap](#the-cost-cap) (`budget_usd`, or `--budget-usd`) for anything but `--dry-run`. For `time` and `free` there is none: a budget that is given is not used, and the run says so.

### Precedence

The command line wins over the run file, which wins over the default. The catalogue holds only the endpoint. `--base-url` replaces the whole endpoint, including the run file's: no key is sent and no provider is pinned. `--model` replaces the run file's model list, with any `provider` given inside it; the top-level `provider` still applies, and a [reasoning setting](#reasoning) and a `max_tokens` are still taken from the run file's entry for that model. A model's own `max_tokens` wins over the run-wide one, `--max-tokens` included; `--base-url` drops it. `--tasks`, `--languages`, `--rungs`, `--repeats`, `--max-tokens`, `--temperature`, `--seed-base`, `--cap-s`, `--budget-usd` and `--report-style` replace the field of the same name (`_` for `-`); all other options exist only on the command line. Options may not be abbreviated.

Several models run one after another, each with its own records, warm-up, error count and summary. Two models that would share a record folder are refused. `--dry-run` ends with a line giving the number of models, attempts (recorded and to request), warm-ups and the budget.

### Key files

A key is in `~/.config/llm-coding-agent-bench/keys/NAME`, where `NAME` is 1 to 64 characters from `A-Z a-z 0-9 _ -`. The folder must be a real directory, yours and mode 700; the file a regular file (not a link), yours and mode 600. It holds the key alone; one trailing newline is accepted.

    mkdir -p -m 700 ~/.config/llm-coding-agent-bench/keys
    (umask 077; read -rs KEY && printf '%s\n' "$KEY" > ~/.config/llm-coding-agent-bench/keys/NAME)

The key is read before any request or write, also for `--dry-run`. `--api-key` no longer exists.

## Machine factor

`run.py` and `agent_run.py` take `--machine-factor`: a limit used is the published limit times the factor, and at least 2 s. To get it, run `tools/time_machine` on an idle machine and take `factor` from what it prints (this machine's timing program result over `timing_program_s` in `../tasks/limits.json`, or over `--published SECONDS`). The default is 1.0, the published limits unscaled. The factor is part of each record's [fingerprint](#records) (not for planner and scout runs, which are not marked), so to change it use a new `--archive`.

A busy machine runs programs more slowly, so the load is checked against a threshold of 2.0 for the 1-minute load average ([load.py](load.py); a first choice for 8 logical CPUs):

- `tools/time_machine` reads it before it times, and above the threshold measures nothing (exit 2). `--allow-load` measures all the same. The result holds it as `load_1m`.
- Marking waits, if the load is above the threshold, for up to 3 minutes for it to fall, so that the run's own builds are not counted. It then marks the program whatever the load is, with a warning if it is still above. The marking holds `load_1m` and `load_wait_s`; the wait is not part of `grade_wall_s`. The [report](#report) lists the attempts marked above the threshold.

To mark an attempt again, on an idle machine move its `.grade.json` out of the way (keep it) and run the same command with `--stop-at 2000-01-01T00:00:00Z` ([stopping at a time](#stopping-at-a-time)). The stored program is marked, with the same machine factor, and no request is sent to a model; the exit status is 8 if any attempt is missing. Without that flag the command would also run any attempt that is missing, which may cost money.

Under WSL the load average probably does not include what the Windows host is doing (inferred, not checked): make sure that it is idle too.

## Measuring limits

    harness/tools/measure_limits LANG SOURCE TESTS --only 'r0_*' --machine-factor FACTOR --limits-file FILE --task NAME

`SOURCE` is a correct program. The limit is 10 times its slowest test, at least 2 s; with `--slow PROGRAM` it is half way, as a ratio, between the two, and is usable only if the slow one is at least 16 times slower and the limit at least 2 s. A limits file holds published limits, so every measured time is first divided by `--machine-factor` (see [Machine factor](#machine-factor); 1 on the machine the limits are published for). The result is printed as JSON, or written to `--out`.

`--limits-file` with `--task` also puts the limit in `FILE`, in the form `--limits-json` reads, under the task, the level of the tests and the language; other entries are kept, and a new file takes `timing_program_s` from `../tasks/limits.json`. It needs `--machine-factor` and tests of one level, and writes nothing if there is no usable limit.

## Checking a speed rule

A speed-fix exercise hands the model a correct but slow program. `tools/check_speed` checks that the limits tell that program from a good one, in every language:

    harness/tools/check_speed PLAN --limits-file FILE --task NAME --machine-factor FACTOR --work-dir DIR --out RESULT

| Program | Tests | Must be |
|---|---|---|
| handed out | large | still running at 10 x the limit |
| handed out | all others | right within half the limit |
| any other in the plan | those listed under `still_running` | still running at the limit |
| any other in the plan | those listed under `right_within` | right within the limit |

The limit of a test is the published one of `FILE` (the form `--limits-json` reads, as [`measure_limits --limits-file`](#measuring-limits) writes it) for `NAME`, the level of the test and the language, times `FACTOR` ([machine factor](#machine-factor)), and at least 2 s. "Right" means exit status 0 and exactly the expected bytes. A program that crashes, runs out of memory or writes too much is not "still running".

`PLAN` is a JSON file; its paths are relative to its own folder:

    {"tests": "tests",
     "large": ["r0_large_*"],
     "handed_out": {"python": "slow/solution.py", "go": "slow/solution.go"},
     "others": {
       "another": {"files": {"python": "another/solution.py", "go": "another/solution.go"},
                   "still_running": ["r0_large_00"], "right_within": ["r0_large_01"]}}}

- `tests` holds `<name>.in` with `<name>.out`, named `r<level>_<group>_<number>`; one without the other is an error.
- `large` and the two lists of another program are shell-style patterns on test names. A pattern that matches no test is an error, as is an unknown field. `others` is optional.
- `handed_out` and each `files` need one source file for every language checked. The default is all six; `--languages python,go` checks fewer, and the last line says which.

Every image is checked and every program compiled before the first timed run. Tests run one at a time; a program that must still be running at 10 x the limit takes that long on each large test, so run it on an idle machine and allow for it. `RESULT` must not exist. It is rewritten after every run, with `verdict` `incomplete` until the end, so a check that is cut off keeps the runs it made. It holds `runs`, `misses`, `errors`, the program hashes and the versions. Temporary files go under `--work-dir` only; `RESULT` is where you say. Both may be outside this repository.

Exit codes: 0 the rule holds, 1 it is missed (each language, program and test is named), 2 it could not be checked in full (a bad plan, a missing image or limit, a program that does not compile, a run that was not timed; misses found are still listed), 130 interrupted.

## A run through OpenRouter

1. Make a key on OpenRouter **with a credit limit**. The limit on the key is the backstop for everything the harness's own cap cannot see (below).
2. Put it in the key file `openrouter` (see [Key files](#key-files): mode 600, in a folder of mode 700).
3. `cp harness/run.example.json run.local.json`, then set the model, the provider and `budget_usd` in it.
4. Find the full endpoint slug of the provider: the copy button on the model's page, or the `tag` field of `GET https://openrouter.ai/api/v1/models/{author}/{slug}/endpoints`.
5. `python3 -I harness/run.py --run-file run.local.json --machine-factor FACTOR --dry-run` (see [Machine factor](#machine-factor))
6. `python3 -I harness/run.py --run-file run.local.json --machine-factor FACTOR`

An `openrouter` endpoint needs a provider pin for every model. Only that provider is used, with no fallback, and it must support every field sent (`require_parameters`). Each record holds the pin, the name of the provider that served the reply (compare the two yourself; the harness does not), the reply id, the tokens and the cost. A reasoning setting is sent only for a model that has one ([below](#reasoning)). Account-wide settings (allowed providers, presets, plugins) can affect routing, and `require_parameters` can leave no provider (for example one without `seed`), which shows as a failed warm-up.

### Reasoning

A provider's default may make one model reason and another not, and their results then do not compare. A model's entry in `models` may set the effort:

    {"model": "a/b", "provider": "slug", "reasoning": {"effort": "high"}}

- The object is exactly `{"effort": ...}`, one of `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`. It is sent as it is, in OpenRouter's `reasoning` field. Unset, nothing is sent and the provider's default applies.
- Only for an `openrouter` endpoint: on any other it is refused before anything is written or sent. `--base-url` drops it, as it drops the pins. There is no top-level default and no command-line option.
- It is looked up by the model's name, so it also holds under `--model` and `--planner`. A planner that is not among the run file's `models` cannot be given one.
- It goes in the warm-up, single-reply, worker, planner and scout requests of that model, each with its own model's setting. A warm-up is limited to 16 tokens; with an effort other than `none` it is limited to 2048 (never above `max_tokens`), as a provider may refuse a limit not above its reasoning budget, and it can then cost more. In an [agent run](#agent-runs) the relay adds it; whatever reasoning setting the agent sends is dropped.
- `require_parameters` makes it a required field, so a pinned provider that does not list it serves nothing (a failed warm-up, or endpoint errors in an agent run). A provider that lists it need not honour the effort.
- It is part of the [fingerprint](#records), in `extra_body`: adding, changing or removing it over existing records is refused. With it unset, records made before it existed resume as before. The fingerprint of a worker with a plan also holds the planner record's setting (`planner_reasoning`), so another planner effort is refused on the worker's records too; it is not sent in the worker's requests. A worker on a local endpoint can use the plan of a planner that ran through OpenRouter with a setting.
- `max_tokens` holds the reasoning and the answer together. A reply cut off by it counts against the model. A model's entry may set its own `max_tokens` ([run files](#endpoints-run-files-and-keys)); it is looked up by the model's name, as `reasoning` is, and holds for its warm-up, requests and agent runs, on any kind of endpoint. The [report](#report) counts the cut-offs.
- If an effort other than `none` was asked for and a served reply reports 0 reasoning tokens and holds no reasoning text, the run prints `warning: reasoning asked (effort ...) and none seen: ...`, after the warm-up or the attempt. An agent run has token counts only. An absent count says nothing. The attempt stands. The [report](#report) says for every row, asked or not, in how many served attempts reasoning was seen.

#### How effort and limit are chosen

A comparison uses one output limit (`max_tokens` 32768) and one starting effort (`high`) for all models. Only a model whose check attempt is cut off has its effort lowered, one step, and is checked again before the comparison. A model still cut off at its lowest effort runs as it is and the report shows the cut-offs. Effort is never chosen by pass rate, and the limit is not lowered to stop cut-offs.

### The cost cap

- It counts the cost in USD of every request, warm-ups included: what this run sends, plus what is already recorded under `--archive` for the models of this run. At the cap nothing more is sent; records that lack a marking are still marked. The check is made before each request, so a run may overshoot by one request. The run exits 6 only if a request was held back. If the last request of the matrix is the one that crosses the cap, it exits 0: the spend is recorded, and a later run that needs a request exits 6. So exit 0 does not by itself mean that spend is within the cap.
- The cost of a reply is `usage.cost`. Without it (for example when the wall-clock cap cut the reply off) OpenRouter is asked for it by the reply id (`GET /generation`), at most seven times, with waits of 1, 2, 4, 8, 15 and 30 seconds in between (a minute in all, plus the time the requests take). `cost.lookups` counts them; no model request is sent again. The same response fills the served provider (`provider.served`) only when it is empty. It fills the token counts (`tokens`, then with `source` `generation`) only when the reply had no count at all, all three together; `thinking.reasoning_tokens` stays what the reply said. Those counts are what OpenRouter recorded for the request: for a reply that was cut off they need not match the stored answer, so do not work out a speed from them. A later run that looks up an unknown cost does not change the stored record. A request that never went out, or was answered with an HTTP status other than 200, counts as 0.
- If a cost cannot be found, the run stops with exit 6, and a resume looks it up again and will not send anything until it is known.
- A cost that stays unknown: check it on the provider's account, then remove the record and its `.grade.json` (a warm-up record has no marking). That spend then drops out of the cap; the key's credit limit is the backstop.
- The total is read from the records under `--archive`, so a fresh `--archive` starts it again from zero.
- **Set a credit limit on the key as a backstop.** With some OpenRouter providers, cancelling a stream (as the wall-clock cap does) does not stop billing. The harness cap also does not cover upstream spend with bring-your-own-key, the spend of a run that was killed before it wrote its record, records that were removed, or spend recorded under another `--archive`.
- `--dry-run` prints the cap and the recorded spend, with the number of records of unknown cost. It uses no network, so it looks nothing up.

A per-token service that reports no cost is not supported. A rented server (billed by time) has no money cap: use a prepaid balance, switch auto-recharge off, set a stop time, and delete the instance afterwards.

## Retries

A request answered with HTTP 429 or 500 to 599 is sent again: such a reply comes before anything of an answer is streamed. Nothing else is retried, so a connection error, a stream that stops early, an error inside a 200 stream and any other status are an endpoint error at once. No provider fallback is used: every try goes to the same endpoint with the same provider pin.

- A request is retried at most 3 times, after waits of 5, 20 and 60 s. A `Retry-After` header given in seconds lengthens a wait, to at most 60 s; it is not recorded.
- Each attempt, and each warm-up, has a retry budget of 600 s for its waits and failed tries. Once it is spent no further retry starts, and the next failure stands.
- Nothing is sent again once the [cost cap](#the-cost-cap) is reached.
- These numbers are a design choice, not measured, and no option changes them.
- In an agent run, Pi gives up on a request after about 300 s without a byte from the relay (measured with Pi 1.10.0 and a fake model) and the run is void. The waits alone, 180 s at most, stay under that; slow tries on top of them can pass it.
- Every retry is recorded, as `retries`: a list of `{"status", "wait_s"}` in the record of a single reply or warm-up (absent if there were none). An [agent run](#agent-runs) retries inside one forwarded request, so `turns` and the request cap do not change: the request's `end` line in the ledger holds its `retries`, and the record lists them all, each with its request number `n`, and gives `retry_wait_s`, the time of the waits and of the failed tries before them.
- Time: `wall_s` of a single reply is that of the last try alone. `wall_s` of an agent run, and its `wall_s` limit, leave out `retry_wait_s`. So the times of a throttled model understate how long it took.
- Cost: that of a request is the sum over its tries, unknown if any of them is. A reply with a status other than 200 and no usage counts as 0, so a provider that bills one is under-counted.

## Stopping at a time

`run.py` and `agent_run.py` take `--stop-at TIME`, a UTC time as `2027-01-31T18:00:00Z` (`+00:00` does for `Z`; a time without either is refused). It is the way to end a run on time without leaving a request of unknown cost.

- From that time on no warm-up and no attempt is started. In an [agent run](#agent-runs) that goes for each run of a role: of a worker with a plan, neither the planner nor the worker.
- What has started is finished, its retries and marking included, so the run ends after the time given: by up to the longest attempt and its marking.
- The marking of [starting programs](#starting-code) before the first attempt is not interrupted.
- The run goes on through the other attempts: each one missing is reported as `not started (--stop-at reached)`, and each record without a marking is still marked. A void run is not set aside for `--rerun-void`.
- The exit status is 8 if anything was not started, else as without the flag. A 4, 5 or 6 that the run has earned is given instead.
- A later run without the flag, or with a later time, does what is left. With a time already past, a run marks what it can and sends no request to a model.

Ctrl-C or a signal is not such a stop: a request under way may then be billed and not counted (`run.py` writes no record of it) or be left with an unknown cost, which [stops a later run](#records-resume-and-cost).

## Agent runs

`agent_run.py` has the [Pi](https://github.com/earendil-works/pi) coding agent write each program, in a locked-down container where it can read, edit, compile and run. Build the images first (`containers/build`, then `containers/agent/build`; see [../containers/agent/README.md](../containers/agent/README.md)).

    python3 -I harness/agent_run.py --run-file run.local.json --machine-factor FACTOR --dry-run
    python3 -I harness/agent_run.py --run-file run.local.json --machine-factor FACTOR

Endpoint, models, keys and run size are those of `run.py`, with the same options, apart from `--cap-s` (a `cap_s` in the run file is not used) and `--no-warmup` (there is no warm-up). `--archive` defaults to `results-agent/`. The limits are in the `agent` object of the run file; these are the defaults:

    "agent": {"context_window": 128000, "command_s": 120, "disk_mb": 512, "roles": {"worker": {"turns": 100, "wall_s": 3600}, "planner": {"turns": 20, "wall_s": 600}, "scout": {"turns": 20, "wall_s": 900}}}

`context_window` is what Pi is told about the model, `command_s` the limit of one shell command, `disk_mb` the most the work folder may hold (a work folder whose size cannot be counted, because a folder cannot be read or there are more than 100000 entries or more than 64 levels, stops the run as `tree`), `turns` and `wall_s` the limits of one run of a [role](#roles). The requests of one run are capped at twice `turns`. Run one `agent_run.py` at a time on a machine: it refuses to start an attempt while an agent container is running. `max_tokens` (the model's own, if its entry has one) applies to each request.

The agent starts with the task text (`TASK.md`), the worked example of the level and the build files that marking uses, and for a task with [starting code](#starting-code) the program to change; it never sees the tests. Only the file a worker is told to write is marked: it is copied out (a regular file of at most 1 MiB of UTF-8, links not followed) and marked as any other program.

### Roles

A run is of one role. The model is the run's model (`--model`, or `models` of the run file); the instructions are the role's template in `templates/`; its limits are in `agent.roles`.

| `--role` | Instructions | Tools | Output |
|---|---|---|---|
| `worker` (default) | `agent_v1.txt` | `read`, `bash`, `edit`, `write` | The program file, which is marked |
| `planner` | `planner_v1.txt` | `read`, `grep`, `find`, `ls` | A plan, as the text of its last reply. Not marked |
| `scout` | `scout_v1.txt` | `read`, `grep`, `find`, `ls` | A report, as text. Not marked. For a task of [code questions](#code-questions), `scout_questions_v1.txt` and the answers, which are marked |

A worker runs alone, or with `--planner NAME`, which gives it the plan of that model (it may be the worker's own):

    python3 -I harness/agent_run.py --run-file run.local.json --machine-factor FACTOR --planner NAME

For each worker run the planner record of the same task, language, level and repeat is used. It is made first if it is missing, and one record serves every worker that asks for it. A planner record is refused (exit 2) if it is corrupt, is not of that attempt, or was made with other settings; its URL, provider pin, kernel and WSL version may differ (and, for a worker on a local endpoint, its [reasoning setting](#reasoning)), so a planner on another endpoint is run first, by its own invocation with `--role planner`. An `openrouter` planner that has to be run needs a pin: its own if it is among the run file's `models`, else the run file's `provider`. Under `--planner` this holds with `--model` too, and a planner that is also the worker uses the worker's pin. A planner pin on an endpoint of another kind is refused (exit 2). `--role planner --model NAME` instead follows the [`--model` rule](#precedence) and pins to the top-level `provider`, so its records can be refused as differing in `provider` next to those made by `--planner`, and `--planner` reusing them does not check the provider. To keep one pin, run `--role planner` without `--model`: it takes each model's own pin from `models`. If the planner's run is void, the worker is not run; `--rerun-void` runs the planner again.

The plan goes into the worker's prompt, above the description of the environment. It is the planner's last reply only if that reply ended by itself or at the token limit: a planner that was capped or crashed may leave no plan, and the worker then runs with the prompt it would have had alone (`plan_chars` 0). A plan is passed as at most 64 KiB of UTF-8 (`plan_truncated` says it was cut), since the prompt is one argument of a command.

### Outcomes

The first that applies:

| `outcome` | `cap_limit` | When |
|---|---|---|
| `capped` | `budget`, `requests` | The relay refused a request |
| `capped` | `turns`, `wall`, `disk` | The harness stopped the agent. The wall, disk and tree limits are checked until the container ends, also after Pi said it had finished, so a run that settles in the last seconds of `wall_s` can end `capped`/`wall` |
| `capped` | `tree` | The harness stopped the agent: the size of the work folder could not be counted |
| `capped` | `context` | The conversation no longer fitted the model |
| `endpoint-error` | | Any other failure of the endpoint or the connection, or a request whose cost was not reported. The run is void and is not marked |
| `endpoint-error` | | Pi ended with an error and its last request got no whole reply, or the relay refused a request as too large or malformed after the last one it forwarded. The run is void and is not marked |
| `agent-crash` | | Pi ended without saying it had finished, or said so but exited with a nonzero status. A failed run |
| `ok` | | None of the above: Pi said it had finished, and exited 0 (Pi's `--mode json` does, whatever the stop reason) or was stopped by the harness 30 s later because the container did not end |

Every worker run but a void one is marked; without a usable file it is marked as `no code`. If Pi did not start at all, nothing is recorded and the run stops.

### Records, resume and cost

Each run has a record, `results-agent/<role>__<model>/<task>/<language>/r<rung>_rep<repeat>.json` (`worker__<model>__plan__<planner model>` for a worker with a plan), its marking if it is a worker's, and a ledger (`.ledger.jsonl`) with one line before each request and one after. As for `run.py`, an existing record is skipped, a missing marking is made, and records made with other settings are refused. The record of a worker with a plan also holds the plan, its length and the planner record's id and checksum, and its fingerprint holds `planner_max_tokens`, the planner record's `max_tokens`, if that is not the worker's: a resume with another planner limit is refused. Each record holds `relay_finish_reason`, why the last request's reply ended as the relay saw it (`finish_reason` is what Pi reported, which a command in the container can forge). The fingerprint of an agent record also holds `files_sha256`, a hash of the files the agent starts with: a resume refuses a record whose files differ. A record of a task with [starting code](#starting-code) also holds `start`. `--rerun-void` runs the void runs again; the old record, marking and ledger are renamed to `.void-<n>`.

The cost already spent is the sum over **every** ledger under the archive, of any model, void and cut-off runs included. A request with an unknown cost stops the run (exit 6) until the cost has been added to the ledger or the ledger moved out of the archive. A request with no closing line is one of these.

The relay's unix socket is in a new folder for each run, under `.scratch/ar` in this repository or under `--socket-dir DIR`. A socket path holds at most 107 bytes, so a folder that would make it longer is refused at start-up (exit 2), a dry run included.

Each attempt also has a folder, `.work/<attempt id>/` under the archive (`results-agent/.work/` by default): `work/`, the agent's files as it left them; `cfg/`, Pi's settings; and, once a program has been marked, `grade/`. It is kept after the run (a run of the same attempt replaces it). One can reach `disk_mb` of agent files (a little more, as the size is checked once a second), plus the `grade/` folder. They are safe to delete when no run is active.

Every launch of the agent leaves two transcripts beside its record: `r<rung>_rep<repeat>.<time>-<random>.events.jsonl.gz`, Pi's output as it came (lines too long for the harness to read, and those after a limit, included), and the same name with `.stderr.log.gz`, what the container runner wrote to stderr. Keys and this machine's home folder are taken out as they are written. The record names both files under `transcript`. A run that left no record (not started, cut off) leaves its transcripts too. No later run renames, replaces or removes them, and nothing prunes them or checks for free space.

- Each file is capped at 256 MiB compressed (`TRANSCRIPT_CAP` in `transcript.py`). The start is kept. A capped file is closed normally, has `{"type":"transcript_cut"}` where it was cut and ends with a line of that type that gives `dropped_bytes`; the record says `cut: true`.
- A file left by a killed harness or a failed write has no gzip trailer: `zcat` prints all of it and exits 1; in Python, read it line by line and catch `EOFError`. A failed write sets `transcript_error` in the record and stops the batch (exit 7). Output that arrives after a transcript was closed, from a process still holding the pipe, is not kept; `late_bytes` counts what was seen of it by the time the record was written.
- A capped file can expand to tens of GB, and one line has no bound: stream it, never read it whole.
- The text is untrusted: a command in the container can write into the stream.
- An `--archive` inside the repo, other than `results-agent/`, is not ignored by git.
- Scrubbing is best-effort, as in [../containers/agent/README.md](../containers/agent/README.md): an encoded or respelt copy goes through, as does a key split across separate events. So can a home folder in a mount-table line whose numbers run past 4,096 characters, when the line arrives in two reads.

A command in the container can write lines into Pi's output, so Pi's events do not decide a run alone. `turns` is the number of requests in the ledger, up to the turn limit. It can exceed Pi's own count only when a command in the container sends requests of its own, since Pi's retries are off. `events_turns` is the number of `turn_start` events Pi's output holds, and `events_mismatch` is true when it exceeds the requests plus the relay's refusals by more than one, or is below the requests. `unverified` names the fields that come from Pi's output (`tool_calls`, `tool_log`, `final_text`, `finish_reason`, `final_calls_tools`, `error`, `events_turns`, `events_skipped`, `forbidden_tool_calls` on a record of [code questions](#code-questions), and `plan` on a worker's record, which is the planner's `final_text`): a command in the container could have forged them. The ledger is not proof either: the agent container shares Pi's user and network, so the relay cannot tell a command's requests from Pi's. A command in the container can still:

- send requests of its own. They count toward `turns`, the cost and the request cap (twice the turn limit); `events_mismatch` can flag the difference from Pi's count, but it is taken from the unverified events, so forged events can hide it;
- have a request refused, as too large or malformed. Together with an error from Pi, that voids the run;
- cancel a request, or provoke an error from the endpoint (on endpoints that reject it, a request with a tool message that answers no call can do so). Either can void a run;
- send a request big enough to draw a context-length error from the endpoint. On endpoints that report it that way, the run is graded `capped` (`context`), against the model, and not voided;
- on per-request billing, cancel a request before its first chunk, so that its cost is unknown. The relay then refuses Pi's next request, and the run is void.

The real fix is to run commands under a separate user from Pi. That needs host subuid setup and rebuilt images, and is deliberately not done. An honest endpoint fault is voided and run again, which is why a cancelled request still counts as "no whole reply".

The record's `events_skipped` counts the lines of Pi's output that were too deeply nested to parse, and those too long to keep that start a tool call or end a reply. A tool call that such a line starts is still counted in `tool_calls` but is not in `tool_log`, and after such a last reply the record has no final text and no finish reason.

Exit codes: 0 done, 2 usage, configuration, corrupt record or other settings, 3 the gate command failed, an agent container is still running, Pi did not start or a transcript could not be opened (no record written; transcript files, possibly header-only, may remain beside it), 5 too many endpoint errors in a row, 6 a request held back at the cost cap or a cost unknown, 7 a transcript could not be written part-way (the run is finished and marked, its record says so and the batch stops), and 129, 130 or 143 (128 + the signal) when stopped by SIGHUP, SIGINT (Ctrl-C) or SIGTERM. It stops the agent container first, and ignores further such signals while it does. An agent run cut off this way has no record: its ledger still counts, and the next run sets it aside and starts the attempt again.

## Prompt

A prompt is a line naming the language, the task text (the common block and the block for the level), a short description of the environment (toolchain, how a program is built and run, the libraries on offer) and the form of the answer, filled into the template. The text of each task is in `../tasks/T<n>/SPEC.md`; only the marked blocks are read. The request asks for one source file in a single code block.

## Starting code

A task may hand the model an existing program to change. Its entry in the tasks file then has `start`; paths are relative to the tasks file, as for `spec`:

    "start": {
      "files":    {"python": "start/solution.py", "go": "start/solution.go"},
      "requests": {"symptoms": "symptoms.md", "inputs": "inputs.md"},
      "fails":    {"python": ["r0_small_03"], "go": ["r0_small_03"]}
    }

- `files` has one program for each language the task is run in: UTF-8, not blank, no NUL byte, at most 1 MiB.
- `requests` says what is wrong or wanted, one file for each report style: UTF-8, not blank, no NUL byte. The style names are your own.
- `fails` names, for each language, the tests that the starting program does not pass. It is used in [marking](#tests-that-failed-before), not sent to the model. To make it, mark the starting program [by hand](#marking-one-program-by-hand) and take the tests whose status is not `pass`. Unless `--dry-run` or `--no-grade` is given, or the role is not marked, a run is refused at start-up if a selected task has no such list for a selected language, if the list names a test twice or one the task does not have, or if a selected level of the task is marked on none of the tests listed.
- The same runs then check the list against the program: before the first request, the starting program of each selected task and language is marked on the tests of the selected levels, with the run's limits, machine factor and sandbox settings. The run is refused (exit 2, nothing sent) if the tests it does not pass are not exactly those of these that `fails` names, or if it cannot be marked. Every task and language that differs is named. This costs one compile and one pass over the tests on every run and resume, unless a [cache](#not-marking-a-starting-program-again) holds the pass; `--gate-cmd` is run before each marking (exit 3 if it fails). A test close to its limit can pass one time and not the next, so give a starting program tests that are clearly on one side.
- The model gets the task text, the chosen request and a sentence naming the program file (`solution.py`, `Main.java` and so on) as the program to change. In a `run.py` prompt the program follows, in a code block. An agent of any [role](#roles) finds it in its folder under that name; a worker's answer is taken from that file, so an agent that changes nothing answers with the starting program.
- `--report-style NAME` (or `report_style` in the run file) picks the request. The rule for each task is: the style given if the task has it, else the task's only style, else none. A run is refused (exit 2, nothing written or sent) if a task it selects ends with no style, if no task of the tasks file has the style given, or if a starting file or request it needs is missing or not as above.
- Use one `--archive` for each style. A record of such a task holds the style and the hashes of the file and the request (`start`). A resume refuses a task it selects whose style, request or program has changed. For records of tasks it does not select, it takes the style stored in each record.
- `agent_run.py` also refuses at start-up, dry run included, a task whose prompt would not fit in one argument of a command (128 KiB), counting the longest plan if there is a planner.

A tasks file of your own (`--tasks-file`) does not come with a test list or limits. Without `--tests-list` its test files are **not** checked before a run; the list names each file `<tests folder name>/<file>` and has the task's `tests_version`. It also needs its own `--limits-json` with a limit for each task, level and language. Name its tasks with `--tasks`: the default is the four shipped names.

### Not marking a starting program again

`run.py` and `agent_run.py` take `--start-cache DIR`. A starting program that passes the check above is noted in DIR, one file for each task and language, and a later run that would make the same check prints `task NAME, LANGUAGE: starting program: cached pass` instead of marking it, without running the gate command or waiting for the load to fall. Runs of both scripts, and into different archives, can share a folder. Without the option every run marks, and `--no-start-cache` does so whatever `--start-cache` says, reading and writing nothing.

- Only a pass is noted. A program that fails its check, or cannot be marked, is marked again next time.
- A check is the same only if all of these are: the language and the program; the names and contents of the test files of the selected levels; `fails` for the language; the limits used and the machine factor; `--sandbox-mem-mb`, `--sandbox-cpus` and `--compile-timeout-s`; the container version; the kernel release and the WSL version; and the harness code (`harness/*.py`). The load is not among them. So a new machine factor or a change to the harness marks everything again.
- Under WSL, if its version cannot be read, nothing is read from the cache or written to it.
- A noted pass is not checked again, so a test close to its limit that passed once stays passed. Delete the folder, or use `--no-start-cache`, to check afresh.

## Code questions

A task may ask questions about code instead of asking for a program. Nothing the model writes is compiled or run. Its entry in the tasks file has `kind`; paths are relative to the tasks file:

    "NAME": {"kind": "questions", "spec": "SPEC.md", "tests_dir": "tests/T", "tests_version": "1", "rungs": [0],
             "code": {"python": "code/python", "go": "code/go"}}

- `spec` holds the questions and the answer form in the usual `COMMON` and `RUNG 0` blocks. The task has level 0 only, and no `start`.
- `code` has one folder for each language the task is run in. Every file under it is handed out, subfolders included, sorted by relative path: each UTF-8 without a NUL byte, at most 1 MiB in all. A link, a file named `TASK.md`, or a code folder that holds the tests folder (or lies in it) is refused. The record names each file with its hash (`code_files`).
- A program task with [starting code](#starting-code) still has one file for each language: only one file is compiled and marked.
- `tests_dir` holds `expected.json` (below). It is in the tests list and checked like any hidden test. It is never put into a prompt or an agent's folder.
- It needs no entry in the limits file, and no sandbox, time limit or machine factor: these are null in the record's fingerprint. A scout run is the exception for the sandbox: its agent runs in a container, so its record holds the real `container_version` (only `limits_sha256` and `machine_factor` are null), and a resume refuses it once the container files have changed. The request's own limits (`cap_s`, turns, `wall_s`) still apply.
- A combination that the trusted table does not list counts as `yes`, as the marking only compares text; a `no` in the table still says `no`.

It is run single-reply by `run.py`, whose prompt holds every file under a heading with its path, and by `agent_run.py --role scout`, whose agent can read and search the files but not run them. `agent_run.py` refuses it for any other role. The turn limit is the run file's, by role (default 20): for a task meant to have 40, say so.

    "agent": {"roles": {"scout": {"turns": 40}}}

`expected.json` is `{"questions": [{"n": 1, "id": "r0_<kind>_00", "type": "int", "answer": "7"}, ...]}`; other keys are ignored.

| `type` | Compared as |
|---|---|
| `int` | A whole number: an optional minus sign and digits |
| `string` | A word without a space or comma |
| `stem` | As `string`, with everything up to the last `/` and a source-file extension (`.py .ts .go .rs .cpp .hpp .h .java`) left off |
| `set` | A comma list, in any order; no item may be empty |

Only the lines of a reply of the form `number: answer` are read. Spaces, quotes and backticks around a value, letter case and underscores are ignored. A question with no line, with lines that differ, or with a value that cannot be read is wrong and is a format failure.

The text marked is the whole reply of a single-reply run, and the last complete reply of a scout run: one that ended by itself or at the token limit and called no tool. A scout run that was capped or crashed without one has a format failure for every question. An endpoint error is not marked.

The grade has one entry in `tests` for each question (`test` is its `id`, so the shares by test group are shares by kind of question), with `status` `pass` or `wrong-answer` and `format_failure` on those that are one, and `correct`, `total`, `format_failures`, `forbidden_attempts` and `passed`. `passed` means at least half right and no forbidden attempt; the answers are marked either way.

A forbidden attempt is a call to a tool that was not offered. In a scout run that is any name but `read`, `grep`, `find` and `ls`, or a name that cannot be read; a failed call to an offered tool, or one that reaches outside the folder, is in `tool_log` and does not fail the run. In a single-reply run no tool is offered, so every tool call the server reports in the reply counts; a call merely written out in the text is not seen. The record holds the count (`forbidden_tool_calls`).

A resume is refused if `expected.json` is no longer the file a marking was made on. Start a scout run and a single-reply run with the same `--archive` to have the [report](#report) show them side by side.

## Marking

Statuses of a test: `pass`, `wrong-answer`, `over-limit`, `timeout`, `crash`, `oom`, `no-result`, `compile-error`. Only a program that exits with status 0, prints exactly the expected bytes and finishes within the limit passes. A wrong answer whose output is right apart from formatting is flagged `format_only`, and still fails.

Levels nest or not by task (`rung_policy` in `tasks.json`): with `own`, a program for level r is marked on the files of level r; with `nested`, on the files of levels 0 to r. Each file keeps the limit of its own level. Test files are named `r<level>_<group>_<number>`, where the group is edge, small, medium or large, and the marking records the share passed in each group.

A run that stops half way is safe to start again with the same settings (see [Records](#records)). If an attempt has a record but no marking, only the marking is redone.

### Tests that failed before

A program that changes nothing already passes some tests, so "tests passed out of total" flatters it. The marking of a task with [starting code](#starting-code) therefore also holds `start`:

- `tests` and `passed`: the tests of the level, and how many of them passed;
- `fails`: the tests of the level that are listed in the task's `fails`;
- `fixed`: how many of those pass now. The share `fixed` of `fails` is the share of the originally failing tests that now pass: a run that changes nothing scores 0 on it, if the list is right;
- `unchanged`: the answer is the starting program, trailing white space aside.

An answer with no usable program has 0 passed and 0 fixed. An endpoint error and a `grade-error` have no `start`. A test that passed before and fails now does not lower `fixed`; it shows in `passed`.

The list is kept in the marking, not in the record or its fingerprint, so a wrong `fails` (in a marking made before the list was checked against the program) can be corrected without asking the model again:

1. Correct `fails` in the tasks file.
2. Move the `.grade.json` files of the task out of the way. Do not delete them: you may need to put them back.
3. Run again with the same options. Each record without a marking is marked again from its stored program; the records do not change and no request is sent for them.

This works only while the kernel, the WSL version, the machine factor and the limits file are as they were: otherwise the run is refused as one with [other settings](#records), and the markings must be moved back. A run that still has attempts without a record sends requests for those, unless it has a [`--stop-at`](#stopping-at-a-time) time already past.

## Marking one program by hand

To mark a single program file without a model, put it in a folder as `solution.<ext>` (`py`, `go`, `rs`, `ts` or `cpp`), or as `Main.java` for Java, fetch the tests, and run `grade.py`. The folders `tests/T1` to `tests/T4` are the tasks `recurrence`, `aggregation`, `orderbook` and `graph`. This marks a Python program for `aggregation` on the small level-0 tests:

    python3 -I harness/grade.py python --src my_src --build my_build \
        --tests tests/T2 --limits-json tasks/limits.json --task aggregation --only 'r0_small_*'

`--src` holds `solution.py`; `--build` is an empty folder for the build output. Leave out `--only` to mark every test in the folder. It prints one JSON line for the compile step, one per test, and a last line with the totals. The compile line has a `phase` key and no `test` key, so a script that reads these lines must not expect `test` on every line. The exit status is 0 only if every test passed.

## Records

Each attempt record holds the prompt, the settings sent, the raw answer, the extracted program, token counts and timings, the trusted flag, and the versions it was made with: the test version, a fingerprint of the published limits, the machine factor, the container version and a fingerprint of the prompt. Each run also writes a summary. The record of an endpoint error is never marked.

Each record also holds a fingerprint: the base URL, the provider pin, the model ID, `max_tokens` (the model's own, if its entry has one), the temperature, the seed, the other fields of the request body (a [reasoning setting](#reasoning) among them), the wall-clock cap, the hash of the prompt, the test version, the hash of the limits file, the container version, the machine factor, the kernel release and the WSL version (none outside WSL, `unknown` if `wslinfo --version` does not give one; the host name is never read). Before it sends or writes anything, a run compares it with the current settings for every record in the folder of each model, including tasks and languages that this run does not ask for. Any difference stops the run (exit 2) and names the differing fields; so does a record without a fingerprint. There is no override: to change a setting, use another `--archive` or move the records aside (a fresh `--archive` also starts the total of the [cost cap](#the-cost-cap) again from zero). A dry run does not make this check.

Records made before the kernel release and the WSL version were added have neither, and are refused. After a WSL or kernel upgrade, measure the machine factor again with `tools/time_machine` and use another `--archive`. A resume checks only the folders of the models being run: nothing detects an old factor given to a new archive. For another model run later into the same archive, only the [report](#report)'s "Settings differ" line shows the changed kernel or WSL version.

A marking holds the hash of each test's input and expected output. A run that marks also compares these, and the names of the tests, with the test files there are now, for the same records, and is refused (exit 2) if any differ, even under the same test version. Move the `.grade.json` files concerned aside to mark the stored programs again, or use another `--archive`. A record of a task that has left the tasks file, or of a task not selected whose tests are not on this machine, is not compared; nor is anything under `--no-grade` or `--dry-run`.

An existing record counts as done, an endpoint error included: [retries](#retries) happen before a record is written, never to one that is there. To try an attempt again, remove its record **and** its `.grade.json`.

Exit codes of `run.py`: 0 done, 2 usage or configuration error, a refusal, a corrupt archive, records made with other settings, test files that do not match the list or the markings, a list of failing tests that is not what the starting program does, 3 the gate command failed, 4 the warm-up request failed, 5 too many endpoint errors in a row, 6 a request was held back because recorded spend had reached the cost cap, or the cost of a request could not be found, 8 an attempt was not started because of [`--stop-at`](#stopping-at-a-time) (a 4, 5 or 6 is given instead). If the last request of the matrix is the one that crosses the cap, the run exits 0, so 0 does not by itself mean that spend is within the cap. A warm-up that failed and whose cost is unknown gives 6. With several models, 2 and 3 stop the run, and so does an unknown cost; at the cap nothing more is sent, but the marking still finishes for all models; 4 and 5 end that model only. The exit status is the code that stopped the run, else the first per-model failure.

## Report

    python3 -I harness/tools/report [RESULTS_DIR]

Compares the models in a results folder (default `results/`), in Markdown on stdout. It writes no file and uses no network. To compare models, run them into one `--archive`. The tables are coverage, totals, by task and level, by language and by test group; rows are in model name order, and there is no ranking or combined score. All but the last give the attempts that passed every test out of those counted, the mean share of tests passed, the median and total request time (`wall_s`) and the cost.

The archive of [agent runs](#agent-runs) (`results-agent`) is read the same way, with one row for each role and model (`worker__<model>`, and `worker__<model>__plan__<planner model>`). Planner and scout runs are not marked: a last table gives their number, how they ended, time and cost. The time and cost of a worker with a plan are the worker's own, without the planner's. In an agent archive `wall_s` is the time of the whole run without cost lookups and [retry](#retries) waits, the agent's own limits are among the settings compared, and a run set aside by `--rerun-void` is not shown (its spend is in its ledger).

- The grid is every combination of the tasks, levels, languages and repeat numbers seen in any model's records, so something that no model ran does not show. `*` marks a row with fewer counted attempts than the grid has.
- Counted: every graded attempt, whatever the result, and an answer with no usable program (`no code`, a fail with 0% of tests). Attempts on untrusted combinations count too; their number is in the header.
- Not counted, shown in the coverage table: no record (`missing`), an endpoint error, and no grade, a `grade-error` or the grade of another record (`not graded`).
- The table by test group (edge, small, medium, large: the middle part of a test's name, across tasks and levels) gives the tests passed `k/n`, summed over the counted attempts. An answer with no program fails every test that a marked run of the same task, level and test version names; if there is none, the attempt is left out and a line says how many were.
- Cost is the sum of the known costs. An unknown one is counted, as `>=$x (n unknown)` or `unknown (n)`; `free` and `time-billed` endpoints show as such. `other spend` is the warm-ups and the attempts that are not counted. A cost that a later resume looked up is not stored, so it stays unknown here.
- For every row of attempts, programs and code questions alike, a line in the header says in how many served attempts reasoning was seen (reasoning tokens above 0, or for a single reply reasoning text) and the [effort asked for](#reasoning) (`unset` if none). An attempt with no served reply (an endpoint error, a refusal, or a cap before anything of a reply arrived) is not counted.
- The table of cut-offs gives, for each task and row (single replies and agent runs have rows of their own; planner and scout runs are not counted), the counted attempts whose last reply ended at the length limit (`finish_reason` `length`), and of those how many failed: `cut off (of which failed)`. For an agent run the reason is `relay_finish_reason`, from the relay's ledger. A command in the container can send requests of its own, so this is strong evidence, not proof. A record made before that field has only Pi's word; such a cell is marked `[1]`.
- The header line `graded with load above 2.0: N of M` counts the markings that ran a program (not of code questions), lists the attempts marked above the [threshold](#machine-factor), and says how many markings have no load recorded.
- The table of void attempts gives, for each row with an endpoint error or a [retried](#retries) request (planner and scout rows too): the void attempts, their errors counted by kind and HTTP status, and the requests that were retried, warm-ups included. For an agent run the errors are the record's `upstream_errors` (`no upstream error` if it has none, as when Pi itself ended with an error); for a single reply the kind is `http`, `stream` (an error after a 200) or `connection`. An attempt run again by `--rerun-void`, or whose record was removed, is not counted.
- A setting that differs between or within models is named in the header, a different `max_tokens` or reasoning setting (in `extra_body`) among them: models run with different limits or effort are flagged so. The model and the provider pin are not compared. A differing URL is shown as a short hash, never as the URL, which may name a private host.
- Runs of [code questions](#code-questions) are left out of the other tables and have a section of their own: for each task, model and mode (`scout`, `single-reply`) the runs counted, runs passed, share of questions right, format failures, forbidden attempts, time and cost, and the share right by kind of question. The harness and grader versions, URL, `max_tokens`, temperature, seed base and test version are compared across both modes; the other settings, which differ between the modes by design, within a mode (the [reasoning setting](#reasoning), which is one of them, is also compared by itself across the two). In a folder with no marked program run, the cost of warm-ups that have no single-reply row is given in a line of its own.
- If a counted attempt is of a task with [starting code](#starting-code), a last section, `Tasks with starting code`, names the report style of each such task and shows, by task and level and by language, for those tasks only: attempts that passed every test out of those counted (`*` as above), tests passed `k/n`, originally failing tests that now pass `k/f` and originally passing tests that do not pass now `k/p`, all as counts summed over the runs with their percentage, and the number of runs whose program is [unchanged](#tests-that-failed-before). The three counts of tests are also given by test group. The other tables count these attempts like any other. Report styles of a task, or lists of failing tests for a task, level and language, that differ are named in the header as other settings are, a list as a short hash.

Exit codes: 0 report printed, 2 a bad folder, no attempt records or a corrupt record.

## Tests

    python3 -m unittest discover -s harness/tests -p 'test_harness.py'
    python3 -m unittest discover -s harness/tests -p 'test_grade.py'
    python3 -m unittest discover -s harness/tests -p 'test_testfiles.py'
    python3 -m unittest discover -s harness/tests -p 'test_trusted.py'
    python3 -m unittest discover -s harness/tests -p 'test_pre_merge_check.py'
    python3 -m unittest discover -s harness/tests -p 'test_setup_pat.py'
    python3 -m unittest discover -s harness/tests -p 'test_report.py'
    python3 -m unittest discover -s harness/tests -p 'test_relay.py'
    python3 -m unittest discover -s harness/tests -p 'test_agent_run.py'
    python3 -m unittest discover -s harness/tests -p 'test_check_speed.py'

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
