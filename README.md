# llm-coding-agent-bench

Benchmark language models on coding tasks and as coding agents, against any endpoint, such as a llama.cpp server (local or remote), OpenRouter or Amazon Bedrock.

## Roles

| Role | Profile | Judged on |
|---|---|---|
| Planner | Strong, slow | Whether its plan lets a fixed worker pass |
| Worker | Bounded implementation | Pass rate, then time to pass |
| Scout | Fast clerk | Tool calls, instruction following, speed |

## Containers

Programs are compiled and run in one container for each language, which you build yourself. Only podman is supported. See [containers/README.md](containers/README.md).

## Status

Early. The language containers and the program timing are in place; the tasks and the rest of the harness are not yet. See the issues.

## Licence

MIT. See [LICENSE](LICENSE).
