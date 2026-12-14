# InfraOps benchmark

Local Ollama models with simulated Azure

[Per-case CSV](results.csv) · [Per-case JSON](results.json)

| Architecture | Cases complete | Mean latency (ms) | LLM calls | Simulated calls | Revisions |
| --- | ---: | ---: | ---: | ---: | ---: |
| single-agent | 3/4 | 1,123.67 | 1 | 0 | 0 |
| multi-agent | 3/4 | 19,474.46 | 15 | 0 | 0 |
| multi-agent-rag | 3/4 | 28,422.79 | 19 | 0 | 0 |

![Scenario completion by architecture](completion.svg)

![Mean scenario latency in milliseconds](latency.svg)

Blank values in CSV and null values in JSON mark unavailable or inapplicable measures.
Source attribution checks cited IDs. Unsupported-claim counts cover rejected source IDs and require manual review for factual claims.
Fixture outcomes measure runnable behavior and governance. They cannot establish model quality.
Azure project, repository, and pipeline responses are simulated. The diagnosis fixture is evaluated against its known CI failure.
Latency excludes indexing and includes cold starts if the model was not loaded. Token counts cover structured agent calls where reported.
