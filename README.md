# llm-coding-agent-bench

Benchmark language models on coding tasks and as coding agents, against any endpoint, such as a llama.cpp server (local or remote), OpenRouter or Amazon Bedrock.

## Roles

| Role | Profile | Judged on |
|---|---|---|
| Planner | Strong, slow | Whether its plan lets a fixed worker pass |
| Worker | Bounded implementation | Pass rate, then time to pass |
| Scout | Fast clerk | Tool calls, instruction following, speed |

## Status

Empty. Design is in progress; see the issues.

## Licence

MIT. See [LICENSE](LICENSE).
