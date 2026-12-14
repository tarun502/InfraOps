# InfraOps benchmark

Scripted agent decisions and embeddings with simulated Azure

[Per-case CSV](results.csv) · [Per-case JSON](results.json)

| Architecture | Cases complete | Mean latency (ms) | LLM calls | Simulated calls | Revisions |
| --- | ---: | ---: | ---: | ---: | ---: |
| single-agent | 14/15 | 5.69 | 0 | 3 | 0 |
| multi-agent | 15/15 | 12.07 | 0 | 54 | 1 |
| multi-agent-rag | 15/15 | 19.01 | 0 | 64 | 1 |

![Scenario completion by architecture](completion.svg)

![Mean scenario latency in milliseconds](latency.svg)

Blank values in CSV and null values in JSON mark unavailable or inapplicable measures.
Source attribution checks cited IDs. Unsupported-claim counts cover rejected source IDs and require manual review for factual claims.
Fixture outcomes measure runnable behavior and governance. They cannot establish model quality.
Azure project, repository, and pipeline responses are simulated. The diagnosis fixture is evaluated against its known CI failure.
Latency excludes indexing and includes cold starts if the model was not loaded. Token counts cover structured agent calls where reported.
