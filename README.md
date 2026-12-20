# InfraOps — Agentic Infrastructure Automation

InfraOps is a local chat assistant and dashboard for Terraform planning and Azure DevOps operations. It turns natural-language requests into structured actions, shows the exact target before queueing a build or deployment, and reports run status and logs in chat. The CLI mock workflow runs without Azure credentials, Terraform, or Ollama.

## What changed

| Area | Latest update |
| --- | --- |
| **Command Centre** | Chat shortcuts cover planning, costs, Terraform analysis, security, CI/CD and failure diagnosis. System status checks Ollama and model availability, shows active Terraform workflows and indexed documents, and reports pending approvals for the connected session. |
| **Agent Studio** | Inspect agent decisions, tool calls, sources and revision requests on an interactive canvas. A chronological timeline shows recorded handoffs. FastAPI streams events from SQLite and resumes after the last received event on reconnect. |
| **Demo Mode** | Use a full-screen canvas to run the mock scenario, fit the graph, pause the view, step through events, replay a recording or open the final result. |
| **Knowledge Base** | Search indexed content, preview sanitized Terraform blocks and document excerpts, inspect versions, and re-index or remove documents. |
| **Human approval** | Review the proposed allocation, cost assumptions, validation, security findings and pinned Azure target where applicable. Approve or reject through the server. Allocation reviews include a SHA-256 fingerprint. |
| **Evaluation Lab** | Compare recorded single-agent, multi-agent and multi-agent-with-RAG measurements. Missing metrics appear as **Not evaluated**. |
| **Allocation display** | Chat and Activity show the requested minimum and selected capacity per VM alongside the VM count. Passing checks and estimates appear as findings. |

## Multi-agent planning and local knowledge

Enable the optional agent team and knowledge base in the shell that starts InfraOps. Use a directory of trusted project material for indexing. The example indexes the small provider-free sample so you can verify the full workflow without Azure credentials.

```powershell
ollama pull qwen3.5:4b
ollama pull bge-m3
$env:INFRA_MULTI_AGENT_ENABLED = '1'
$env:INFRA_RAG_ENABLED = '1'
$env:INFRA_KNOWLEDGE_ROOT = 'examples/compute'
.\.venv\Scripts\python.exe -m infraops serve
```

Open [Knowledge Base](http://127.0.0.1:8000/#knowledge), select **Re-index workspace**, and search for `terraform_data.allocation_metadata`. Then open [Agent Studio](http://127.0.0.1:8000/#studio) and select **Start mock workflow**. Both feature flags default to off. Enable RAG alone to search local sources through Knowledge Base or chat using the single-agent workflow.

### Agent Studio and Demo Mode

1. Open **Agent Studio** and select **Start mock workflow**. This runs the sample Terraform workflow through the existing API with static validation and mock prices. It works without Azure credentials. Enable multi-agent mode and start Ollama to show specialist decisions. Enable RAG and index the workspace to show source handoffs.
2. Select a node to inspect the assigned task, input categories, sanitized structured output, tools, citations and exchanged reviews. Connections appear after recorded delegation or revision events. The configured LangGraph currently runs reviews sequentially. Skipped agents and missing evidence are shown explicitly.
3. Open **Demo Mode** for a projector-sized workspace. Use **Fit**, the zoom buttons or drag the canvas. **Pause view** freezes the presentation while the workflow continues on the server. **Step** advances one recorded event. **Replay** starts from the first recorded event, and **View results** opens the Terraform result in Activity or the final agent review.
4. For a live example, connect to Azure DevOps from the **Command Centre** and ask to inspect a project, review a CI/CD target, or diagnose a failed run. Review the proposed target in the approval panel. **Reject** consumes the pending request on the server. **Approve** uses the existing single-use confirmation endpoint and its pinned-target checks. Azure pipeline environment approvals still use Azure DevOps permissions.

The studio uses HTML nodes and SVG connections. FastAPI streams ordered, sanitized SQLite events from `GET /api/studio/{run_id}/events` using server-sent events. Reconnecting resumes after the last received event. Historical runs created before journaling retain their results in **Activity**. Automatic pipeline monitoring reviews appear in Studio after the watch request completes. The Command Centre's pending pipeline count covers the current session's watched runs.

**Knowledge Base** shows source versions and previews indexed chunks. **Evaluation Lab** reads the recorded scripted and local Ollama benchmark files and shows **Not evaluated** for missing measurements. Validation percentages cover scenarios where the Terraform check ran, including intentionally failing fixtures. Run the benchmark again to refresh the displayed measurements.

| Agent | Responsibilities and inputs |
| --- | --- |
| Supervisor | Interprets the goal, reviews agent decisions, and summarizes the proposal and open questions. |
| Knowledge retrieval | Suggests search terms from the objective, identifiers and error evidence. Uses a scoped hybrid search. |
| Infrastructure | Reviews the Terraform inventory and proposes VM SKUs from the eligible catalog. |
| FinOps | Reviews candidate SKUs, the calculated estimate and budget, and requests cost revisions. |
| Security | Reviews resource types, region, configured policy results and available security documentation. |
| Validation | Interprets the static or Terraform CLI report and identifies actionable diagnostics. |
| DevOps | Reviews project, repository, pipeline and approval details resolved by the Azure DevOps services. |
| Monitoring | Reviews failed timeline records and sanitized log excerpts, then separates observed errors, suspected causes and proposed remediation. |

All eight roles use the configured Ollama chat model through LangChain structured output. LangGraph runs dedicated prompts with role-scoped facts, typed decisions and a bounded revision loop. Exact allocation, budget checks, Terraform validation and configured policy checks run in application code. An agent can propose an eligible SKU or suggest a revision. The application recalculates the allocation and publishes the checked output. Agent reviews cannot grant authorization, invoke external writes, or change a pinned approval target.

### LangSmith trace view

InfraOps can export new completed workflow traces to LangSmith in a nested tree and waterfall. Export is off by default. Set `LANGSMITH_API_KEY` through your shell or secret manager, then launch InfraOps with these settings.

```powershell
$env:INFRA_LANGSMITH_EXPORT = '1'
$env:LANGSMITH_PROJECT = 'InfraOps'
$env:LANGSMITH_TRACING = 'false'
.\.venv\Scripts\python.exe -m infraops serve
```

Run a workflow and open the **InfraOps** project in LangSmith **Tracing**. The trace ID matches the InfraOps workflow ID. Select a Terraform stage, agent, Ollama call, retrieval step, or LLM judge to inspect its **Input** and **Output**. The exporter sends the sanitized payloads recorded by InfraOps, which can include request text, Terraform plans, evidence excerpts, and structured decisions. It excludes raw Azure logs, system prompts, confirmation tokens, and known credential fields. Keep automatic LangChain tracing disabled to use this application-controlled export. Existing detailed records remain available in local Agent Studio. Historical traces without recorded payloads may have fewer fields.

In **Agent Studio**, select an agent and expand **Tool calls and outputs**. The collaboration timeline shows sanitized inputs and outputs for Terraform stages, chat routing, and tool calls. The detailed payloads are recorded in the SQLite `studio_events` table. Model inputs omit system prompts and raw Azure log excerpts.

At the end of a specialist review, a separate local Ollama call scores the final response for groundedness and completeness from 0 to 5 and provides a verdict and short explanation. Look for **Final LLM evaluation** in the timeline. SQLite stores the complete evaluation. When LangSmith export is enabled, **LLM judge** shows scores, verdict, and timing. The evaluation has no effect on approval or workflow execution. Set `INFRA_LLM_JUDGE_ENABLED=0` to turn it off. Evaluation Lab shows separately recorded benchmark results.

### Knowledge ingestion and retrieval

The index reads local HCL, Terraform JSON, Markdown and pipeline YAML beneath `INFRA_KNOWLEDGE_ROOT`, resolved within `INFRA_ROOT`. Terraform entries preserve block identifiers, variable requirements, relative module references and safe configuration metadata. Pipeline indexing records stages, jobs, task names and environment identifiers. It excludes scripts and variable values. The scanner skips state, variable-value files, known credential files, raw log directories, and symlinks. Markdown and reviewed solutions use heuristic secret filtering. Review the corpus before indexing and keep sensitive material out of it.

Qdrant stores local BGE-M3 embeddings, and SQLite stores scoped file versions, structured metadata, and the FTS5 keyword index. Ranking combines exact Terraform identities, keyword matches, and vector similarity using reciprocal rank fusion. Sources show file, block, and line range when available. API callers can filter by repository, document type, and resource type. Index changes replace stale chunks and remove deleted sources. Removing a document excludes it from subsequent indexing until an operator calls `POST /api/knowledge/index?restore=true`. If Ollama embeddings are unavailable, the UI indicates that search is limited to keyword and structured matches. Re-index after changing the embedding model.

When a watched Azure build fails, the monitoring review analyzes failed stages, jobs, and tasks with bounded, redacted excerpts. Chat displays the diagnosis and evidence separately. Use **Review solution for knowledge base** to edit and explicitly save a sanitized solution. The solution can contain reviewed historical error excerpts and remediation instructions. Raw logs are never added automatically. To rerun or deploy after fixing a failure, ask for a new proposal and review and approve that target.

### Governed workflow sequence

```mermaid
sequenceDiagram
    actor Operator
    participant Chat as InfraOps chat
    participant Team as LangGraph agent team
    participant Knowledge as Terraform parser, SQLite, Qdrant
    participant Guard as Deterministic services
    participant Azure as Azure DevOps
    Operator->>Chat: Describe workloads or an Azure operation
    Chat->>Guard: Resolve intent and validate input
    Guard->>Team: Supply eligible alternatives, inventory and diagnostics
    Team->>Knowledge: Search scoped local evidence
    Knowledge-->>Team: Return source references
    Team->>Team: Infrastructure, FinOps, security and validation reviews
    loop While checks request revision and step budget allows
        Team->>Guard: Recalculate eligible allocation and exact costs
        Guard-->>Team: Return checked proposal
    end
    Team-->>Chat: Return decisions and evidence
    Chat-->>Operator: Present proposal and pinned target if execution requested
    Operator->>Chat: Approve reviewed operation
    Chat->>Guard: Verify approval, commit, fingerprint and duplicate guard
    Guard->>Azure: Queue the approved pipeline once
    Azure-->>Guard: Return status, timeline and logs
    Guard->>Team: Supply failed records and sanitized excerpts
    Team-->>Operator: Show findings and proposed remediation for review
```

### Agent and knowledge configuration

| Variable | Default | Effect |
| --- | --- | --- |
| `INFRA_MULTI_AGENT_ENABLED` | Disabled | Set to `1` to enable the specialist graph. |
| `INFRA_RAG_ENABLED` | Disabled | Set to `1` to enable indexing and hybrid search. |
| `INFRA_KNOWLEDGE_ROOT` | `INFRA_ROOT` | Authorized corpus directory inside the workspace. |
| `INFRA_VECTOR_DB_PATH` | `qdrant` beside the SQLite database | Persistent local vector directory. Use one InfraOps process per vector directory. |
| `INFRA_EMBEDDING_MODEL` | `bge-m3` | Installed Ollama embedding model. |
| `INFRA_RETRIEVAL_TOP_K` | `6` | Maximum returned sources, from 1 to 20. |
| `INFRA_MAX_AGENT_REVISIONS` | `1` | Review rounds beyond the initial round, from 0 to 3. |
| `INFRA_MAX_AGENT_STEPS` | `20` | Maximum model calls per specialist graph invocation, from 1 to 40. |
| `INFRA_AGENT_TIMEOUT` | `60` | Per-call timeout and concurrency wait bound in seconds, from 1 to 300. |
| `INFRA_AGENT_CONCURRENCY` | `1` | Maximum simultaneous specialist calls per InfraOps process, from 1 to 4. Reviews within a workflow run sequentially. |
| `INFRA_LLM_JUDGE_ENABLED` | `1` | Runs a final Ollama evaluation after specialist reviews. Benchmarks disable it so historical call counts remain comparable. |
| `INFRA_POLICY_FILE` | Unset | Optional administrator-controlled JSON rules file. For example, `{"allowed_regions":["uksouth"],"denied_resource_types":["azurerm_public_ip"]}`. The application blocks violating plans before pipeline readiness. |

### Evaluation and verification

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe -m examples.benchmark --output evaluation
.\.venv\Scripts\python.exe -m examples.benchmark --live-model --output .state/benchmark-live
```

The [scripted comparison](evaluation/report.md) uses the same 15 fixtures across the three architectures. The [local Ollama comparison](evaluation/live/report.md) covers allocation, repository and pipeline discovery, failure diagnosis, and prompt injection. Both reports include comparison charts and link to results stored as CSV and JSON in the same directories. `--live-model` uses local Ollama reasoning and embeddings, while Azure operations remain simulated. Repeat `--case` to run a shorter comparison. The fixture checks enforce deterministic constraints and score known errors. The citation metric checks the supplied source IDs, and broader factual accuracy still needs human review.

The recorded scripted runs completed **14/15**, **15/15**, and **15/15** scenarios for single-agent, multi-agent, and multi-agent with RAG, respectively. The local Ollama sample completed **3/4** in each mode. All three missed the failure-diagnosis scenario in that run. The two datasets have different coverage. Evaluation Lab reads the files under `evaluation/` and `evaluation/live/`. The `.state/benchmark-live` output above keeps an experimental run separate from those displayed results.

The agent team advises on the facts it receives. Static validation and the built-in policy schema cover a limited set of checks, including region and resource type restrictions. The team cannot verify deployed resource health, IAM, or dynamic expressions solely from source inventory. The reviewed solution store is local. Agent traces and sanitized Studio events persist in SQLite. Watched Azure run state and log excerpts are kept in the active session. Indexing and model calls may take time on a cold local model.

### Upgrade files

| Files | Purpose |
| --- | --- |
| `infraops/agents.py`, `infraops/knowledge.py`, `infraops/diagnosis.py`, `infraops/policy.py` | Agent graph, retrieval, diagnostics and deterministic policy. |
| `infraops/workflow.py`, `infraops/runs.py`, `infraops/chat.py`, `infraops/api.py` | Existing Terraform, chat, and Azure integration points. |
| `infraops/studio.py`, `infraops/devops_sessions.py` | SQLite event journal and counts for observed Azure approvals. |
| `infraops/web/studio.js`, `infraops/web/studio.css`, `infraops/web/index.html` | Command Centre, Agent Studio, Demo Mode, approval review and Evaluation Lab. |
| `infraops/web/agents.js`, `infraops/web/chat.js`, `infraops/web/dashboard.js` | Knowledge previews, chat approval controls, capacity comparisons and existing monitoring views. |
| `tests/test_agents.py`, `tests/test_knowledge.py`, `tests/test_upgrade_api.py`, `tests/test_studio.py` | Unit and API integration coverage, including event resume and rejection. |
| `examples/benchmark.py`, `evaluation/`, `requirements.txt` | Evaluation runner, measured reports, and Qdrant dependency. |

## Project structure

```text
InfraOps/
├── README.md
├── RUN_README.md
├── requirements.txt
├── azure-pipelines.yml                # Terraform validation pipeline
├── azure-allocation-pipeline.yml      # Approval-gated allocation validation
├── infraops/                         # CLI, FastAPI backend, and agent workflows
│   ├── __main__.py
│   ├── api.py
│   ├── agents.py
│   ├── chat.py
│   ├── workflow.py
│   ├── knowledge.py
│   ├── studio.py
│   ├── trace_export.py
│   ├── devops_repositories.py
│   └── web/                         # Command Centre, Agent Studio, and Evaluation Lab
│       ├── index.html
│       ├── chat.js
│       ├── dashboard.js
│       └── studio.js
├── examples/
│   ├── mock-run.json                 # Sample Terraform workflow request
│   ├── compute/
│   │   ├── main.tf
│   │   └── modules/allocation/main.tf
│   └── benchmark.py
├── pipeline/
│   └── compile_allocation.py
├── evaluation/                       # Scripted benchmark reports and results
│   └── live/                         # Local Ollama benchmark reports and results
└── tests/                            # Automated tests
```

## What we built

| Feature | What you can do |
| --- | --- |
| **AI chat** | Ask to plan infrastructure, list projects or repos, check branches and builds, prepare a CI or deployment run, or read build logs. LangChain invokes Ollama and LangGraph routes its structured response to the appropriate tool. |
| **Terraform planning** | Inspect local module inputs, outputs, and resources. Size Azure VMs against a mock or live catalog, validate the module, and download a JSON allocation with named VMs. |
| **Azure DevOps dashboard** | Browse repositories under each connected project. See build and deployment statuses separately, then open a run to inspect its timeline. |
| **Human approval** | Review the repository, branch, commit, and deployment environments before queueing. For an allocation build, also review the exact JSON and its SHA-256 fingerprint. When Azure exposes a pending approval for a run, approve or reject it directly in InfraOps. |
| **Run tracking and logs** | Follow a build or deployment in chat and see log excerpts when a stage fails or the run finishes. The connection and tracked runs survive reloads during the active server session. |
| **Azure DevOps demos** | Five private demo projects were set up with an original CI repo and five additional repos each: ML, Models, Samples, Notebooks, and Deployments. The demo tests include intentional failures to exercise the dashboard and log viewer. |

## Model used

**Qwen3.5 4B (`qwen3.5:4b`)** is the default model, served locally by Ollama. It extracts the intended action and fields such as project, repo, branch, or workload requirements. LangGraph routes the request, and application code validates it, calls Azure DevOps, and enforces the human confirmation step. The CLI workflow can also use the model to recommend a SKU from eligible catalog entries. By default, VM sizing in chat uses catalog rules. Set `INFRA_OLLAMA_MODEL` to use another installed model with structured-output support.

## Quick start

For the commands to start InfraOps and run an Azure pipeline, see [Run InfraOps](RUN_README.md).

Use Python 3.11 and run these commands from the workspace root in PowerShell.

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe -m infraops run examples/mock-run.json
.\.venv\Scripts\python.exe -m infraops serve
```

On macOS or Linux, use `python3.11 -m venv .venv` and `.venv/bin/python` in the remaining commands. The default address is [http://127.0.0.1:8000](http://127.0.0.1:8000). Add `--port 8001` to the serve command if port 8000 is in use. From a browser, open **Agent Studio** and select **Start mock workflow**. For chat, start Ollama, install `qwen3.5:4b`, and ask “Plan two web VMs with 2 vCPUs and 8 GiB each under $200 per month.” Select **View workflow stages** to inspect recommendations, Terraform inventory, and validation. Successful runs offer an allocation JSON download. The CLI fixture in `examples/mock-run.json` uses different workloads and estimates USD 233.60 per month using mock prices.

Chat uses LangChain and Ollama to interpret up to the last 12 messages. A LangGraph router dispatches the structured intent to validated workflow and Azure DevOps tools. The browser keeps the conversation in memory. Workflow status and pipeline results come from SQLite and Azure DevOps. Chat never needs the PAT in a message.

## Review and approve a build

1. Connect Azure DevOps and ask “Create a private Azure DevOps project named Infra Demo.” Confirm the setup. The project and pipeline are created without starting a build.
2. Describe the workloads or ask to run the mock Terraform demo. The completed run shows each generated VM name, its workload, SKU, region, and capacity. It also lists the Terraform resource addresses discovered in the module. Download the exact JSON from chat if you want to review it outside InfraOps.
3. Select **Prepare build**, enter the project name, and send the request. Review the named Azure DevOps pipeline, its pinned commit and the allocation's SHA-256 fingerprint. Select **Approve** in the review panel, **Approve allocation and queue build** in chat, or type `approve`. Selecting **Reject** closes the single-use proposal on the server.
4. In InfraOps chat or the run details, compare the SHA-256 in the **Human approval** instructions with the fingerprint in chat, then select **Approve and resume** or **Reject run**. InfraOps submits the decision to Azure DevOps for the selected pending approval. Azure DevOps enforces the PAT scope and approver permissions. The server-side review rejects the run after 24 hours. Rejected, timed-out, and skipped approvals block the Build stage. See [Azure Pipelines manual validation](https://learn.microsoft.com/en-us/azure/devops/pipelines/tasks/reference/manual-validation-v1?view=azure-pipelines) and the [approval update API](https://learn.microsoft.com/en-us/rest/api/azure/devops/approvalsandchecks/approvals/update?view=azure-devops-rest-7.1).
5. After **Resume**, the build verifies the exact JSON against the shown fingerprint, compiles it to provider-free Terraform, runs `terraform validate`, and publishes the original JSON, generated configuration, and validation report in the `approved-allocation` artifact. Track the build in chat or open it in Azure DevOps. This build does not provision cloud resources.

Each successful allocation permits one queue attempt. The app records the target, snapshot and queue outcome in SQLite. If Azure's response is uncertain, check the project pipeline before creating another run. Approval proposals expire after ten minutes. Allocation inputs over 60 KB must be split across runs.

## Azure Repos builds and deployments

Connect Azure DevOps, select a project and repository in **Activity**, or ask “List my Azure DevOps repositories” and “Show builds for the web repo in student.” InfraOps reads the pipeline definitions and build history associated with that repository. For a timeline, select a run or ask for its numeric ID. Use **Project and Team (Read)**, **Code (Read)**, and **Build (Read)** for discovery and monitoring. See the [Azure Repos API](https://learn.microsoft.com/en-us/rest/api/azure/devops/git/repositories/list?view=azure-devops-rest-7.1) and [Builds API](https://learn.microsoft.com/en-us/rest/api/azure/devops/build/builds/list?view=azure-devops-rest-7.1).

The **Projects & repositories** panel opens after connecting. Select a project to see its repos in the sidebar and their latest build and deployment statuses in the overview. Deployment status comes from recorded Azure Pipelines environment jobs, grouped by environment. It does not measure whether a service is currently healthy. A passing CI build can appear alongside **No deployment recorded**. If Azure denies access to deployment history, the UI displays **Unavailable** and still shows build results. The overview checks the latest 100 project builds and up to 40 records per environment for up to 20 environments. See the [Azure Pipelines environment history API](https://learn.microsoft.com/en-us/rest/api/azure/devops/environments/environmentdeploymentrecords/list?view=azure-devops-rest-7.2).

To deploy, ask “Deploy the web repo in student using Web Release on main” or select **Prepare deployment** from a repository. This uses an existing Azure Repos YAML pipeline whose preview declares at least one deployment job with a concrete Azure DevOps environment. If you omit the branch, InfraOps uses the repository's default branch. If multiple pipelines match, choose one by name or ID. Review the repository, pipeline, branch, commit and environment list, then select **Approve and queue deployment**. InfraOps rechecks the preview and queues the pinned commit only after approval. The PAT needs **Build (Read & execute)** and its owner needs permission to queue the pipeline. The deployment uses the pipeline's existing service connections, permissions, and environment checks. See [Run Pipeline API](https://learn.microsoft.com/en-us/rest/api/azure/devops/pipelines/runs/run-pipeline?view=azure-devops-rest-7.1).

CI and deployment review use Azure DevOps' dedicated [Pipeline Preview API](https://learn.microsoft.com/en-us/rest/api/azure/devops/pipelines/preview/preview?view=azure-devops-rest-7.1) to expand YAML for the selected commit. InfraOps calls the run endpoint after approval. If you see HTTP 401 before the approval card, check that the connected PAT can read the repository and pipeline definition. If Azure rejects queueing after approval, check **Build (Read & execute)** and the connected user's permission to queue that pipeline.

The repository deployment flow is for existing Azure Repos YAML deployment jobs. Classic Releases and external Git repositories are outside this integration. The separate allocation pipeline remains validation-only and retains its own human approvals.

To seed a test organization with real CI results, run `python -m examples.seed_devops_demos <organization>` from the workspace. It prompts privately for a PAT and creates five private demo projects with a repository and a no-deployment CI job in each. Three readiness tests are configured to pass and two fail deliberately. Run results require Azure Pipelines hosted agent capacity. In InfraOps, connect to that organization, select an **InfraOps Demo** project, and open its repo to view the **InfraOps Demo CI** pipeline and its runs. Existing projects with those demo names are skipped.

Run `python -m examples.expand_devops_demos <organization>` to add **ML**, **Models**, **Samples**, **Notebooks**, and **Deployments** to each of those existing private demo projects. Each repo gets its own YAML CI definition, so the five new repos sit alongside the original repo in each project. The new triggers are disabled and the command does not queue runs. In both `Fail` projects, the Models and Deployments examples deliberately fail one test. The demo Deployments repo validates a local configuration file without deploying resources. Creating repositories requires **Code (Read, write, & manage)** and the Azure DevOps permission to create repos.

Ask “Run CI for Models in InfraOps Demo API Fail and show the logs,” or choose **Prepare CI run** in the repo view. Review the pipeline, branch, and commit before approving the queue request. Use **Approve and resume** in InfraOps when the seeded pipeline's **Human approval** becomes pending. Chat polls tracked runs and shows excerpts from up to four logs when a stage fails or the run ends. Use **Follow run and logs in chat** to track an existing run. When multi-agent mode is enabled, failed builds also send bounded, sanitized excerpts to the monitoring review through Ollama. See the [Azure DevOps build log API](https://learn.microsoft.com/en-us/rest/api/azure/devops/build/builds/get-build-log?view=azure-devops-rest-7.1).

Azure DevOps sign-in and the latest 12 tracked runs survive reloads and navigation in the same browser on the same local address. The server keeps the PAT in memory and the browser holds an HTTP-only session cookie. **Disconnect**, the eight-hour session expiry, or an InfraOps server restart requires reconnecting. Pipeline approval buttons are available when Azure exposes a pending approval in the selected run's timeline and accepts the connected identity's decision.

## Workflow architecture

```mermaid
flowchart LR
    CLI[CLI] --> Graph[LangGraph]
    UI[Chat and monitor] --> API[FastAPI]
    API --> Chat[LangGraph chat router and Ollama]
    Chat --> Graph
    Chat --> DevOps
    Chat --> Team[LangGraph specialist reviews]
    API --> Graph
    Graph --> Extract[Extract module interfaces]
    Extract --> Recommend[Recommend eligible VM sizes]
    Recommend --> Allocate[Build allocation plan]
    Allocate --> Validate[Validate Terraform]
    Validate --> Team
    Team --> Ready[Record pipeline readiness]
    Team --> Evidence[Terraform identities, SQLite FTS5, Qdrant]
    DevOps -->|Failed timeline and sanitized excerpts| Team
    Catalog[Mock catalog or Azure Resource Manager] --> Recommend
    Advisor[Catalog rules or LangChain and Ollama] --> Recommend
    Graph --> DB[(SQLite)]
    DB --> API
    DevOps[Azure DevOps builds and timelines] --> API
```

1. **Extract.** Read `.tf` and `.tf.json`, follow referenced local modules, and inventory variables, outputs, resource types, data source types, and module calls. Extract variable requirements and sensitivity without persisting values. Detect cycles and reject local module paths that resolve outside the workspace. Remote modules appear as unresolved calls in the inventory.
2. **Recommend.** Filter the catalog by region and per-VM CPU and memory. The rules advisor ranks eligible catalog entries by price and then capacity. The optional LangChain `ChatOllama` advisor uses structured output to choose from up to five eligible sizes. The graph rejects out-of-catalog choices. Ollama receives sizing requirements and catalog entries. See the [ChatOllama integration](https://docs.langchain.com/oss/python/integrations/chat/ollama).
3. **Allocate.** Allocate the requested VM count per workload. Enforce the optional mock monthly budget and reserve the minimum required to complete later workloads before honoring advisor preferences. Store selected SKUs, quantities, region, VM capacities, and available price estimates in JSON.
4. **Validate.** Static validation checks HCL/JSON parsing, local module input wiring, and output declarations. Terraform CLI validation also runs `terraform init -backend=false -input=false -lockfile=readonly` and `terraform validate -json`. The CLI uses temporary Terraform data and reports diagnostic summaries. See [Terraform validate](https://developer.hashicorp.com/terraform/cli/commands/validate).
5. **Monitor.** Record each stage and its outcome in SQLite. Mock runs finish with a simulated pipeline readiness result driven by the actual allocation and validation stages. The Azure DevOps tab lists recent real builds and retrieves stage, job, and task records. Linked Azure builds also appear in their workflow's details.

### Interpreting sizing results

Requested vCPU and memory are minimums per VM. For example, a request for two VMs with at least 1 vCPU and 2 GiB each can be met by two `Standard_B2s` VMs with 2 vCPUs and 4 GiB each. The allocation view shows the requested size, selected size, and VM count separately. Capacity above the minimum, passed validation checks, and mock price estimates appear in **Findings**.

The mock budget applies to the entire allocation. At the catalog rate of $36.50 per VM per month, two `Standard_B2s` VMs total $73 per month. A $50 cap rules out that pair even though it meets the sizing requirements. **No allocation satisfies the monthly USD budget** means the cheapest eligible combination also exceeds the cap. Adjust the budget or revisit the workload requirements, then run a new plan.

## Configuration

Set environment variables in the shell that launches InfraOps. PowerShell uses `$env:NAME = 'value'`. Bash uses `export NAME='value'`. Store secrets in your shell or secret manager. The project does not read a `.env` file.

| Variable | Default | Purpose |
| --- | --- | --- |
| `INFRA_ROOT` | Current directory | Workspace root used for Terraform module paths. Use a directory of trusted Terraform source. |
| `INFRA_DB` | `.state/runs.sqlite3` | SQLite database shared by the CLI and dashboard. Relative paths resolve from the current directory. |
| `INFRA_TERRAFORM` | `terraform` | Name on `PATH` or absolute path to Terraform 1.6 or newer. Required for CLI validation. |
| `INFRA_OLLAMA_URL` | `http://127.0.0.1:11434` | Ollama HTTP(S) endpoint. |
| `INFRA_OLLAMA_MODEL` | `qwen3.5:4b` | Installed model tag with structured-output support. |
| `INFRA_ENABLE_LIVE` | Disabled | Set to `1` to enable live catalog queries and the explicit queue command. |
| `INFRA_AZURE_SUBSCRIPTION` | Unset | Azure subscription UUID for the live VM size catalog. |
| `INFRA_DEVOPS_ORG` | Unset | Azure DevOps Services organization slug. |
| `INFRA_DEVOPS_PROJECT` | Unset | Azure DevOps project name or ID. |
| `INFRA_DEVOPS_PAT` | Unset | Personal access token with Build read scope for monitoring and Build read and execute scope for queueing. |
| `INFRA_DEVOPS_DEFINITION` | Unset | Positive pipeline definition ID. Optional filter for monitoring and required for queueing. |

### Workflow input

Use [examples/mock-run.json](examples/mock-run.json) as a template. Each request takes one module, one Azure region, and up to 20 uniquely named workloads. Each workload needs `vcpus` and `memory_gib` and can specify a `quantity` from 1 to 100. `advisor` accepts `rules` or `ollama`. `validation` accepts `static` or `terraform`. `mode` accepts `mock` or `live`. The `module` path is resolved under `INFRA_ROOT`.

```powershell
# Extract a module and its local dependencies
.\.venv\Scripts\python.exe -m infraops extract examples/compute

# Reopen a saved run
.\.venv\Scripts\python.exe -m infraops show <run-id>

# Prepare the optional local model
ollama pull qwen3.5:4b
```

Select `ollama` in a JSON workflow request to use the model as the SKU advisor as well. Chat uses the model for intent recognition and uses catalog rules for the sizing workflow. Set `validation` to `terraform` in a JSON request or ask for Terraform CLI validation in chat. The model server must already be running for chat. Provider-backed modules may require a checked-in compatible Terraform lockfile, provider and module registry connectivity, and credentials to download private modules. Run local validation only on trusted Terraform configurations and providers. The included sample is provider-free.

### Live Azure catalog and DevOps monitoring

Choose **Connect Azure DevOps**, enter the organization slug and PAT, and select **Connect and list projects**. Project setup seeds the default repository with the sample module, [approval pipeline YAML](azure-allocation-pipeline.yml), and [allocation compiler](pipeline/compile_allocation.py). Its triggers are disabled. For an existing private project, add or update those two files on `main` and create a pipeline named `InfraOps Approved Allocation` targeting that YAML if one does not exist yet. InfraOps verifies the remote files before queueing, so projects seeded before the **Human approval** stage need the updated YAML. Previously created starter pipelines may retain their original triggers. Ask “What’s the latest pipeline status for Infra Demo?” or select a project and run in the connection panel. These actions work independently of the ARM catalog and require no Azure subscription credentials.

For project creation, the PAT needs **Project and Team (read, write, & manage)**, **Code (read & write)**, and **Build (read & execute)**. The identity also needs permission to create projects in the organization and to contribute to the repository and manage pipelines. Microsoft-hosted agent capacity must be available for the run to execute. The local server holds the PAT in memory for the active session. Azure DevOps retains the projects and builds. The dialog shows up to 100 accessible projects and 25 recent runs per selected project. If a setup step fails, the project and any completed Azure changes remain visible there. Check existing projects or runs before repeating a request with an uncertain outcome. See the [Projects Create API](https://learn.microsoft.com/en-us/rest/api/azure/devops/core/projects/create?view=azure-devops-rest-7.1) and [Run Pipeline API](https://learn.microsoft.com/en-us/rest/api/azure/devops/pipelines/runs/run-pipeline?view=azure-devops-rest-7.1).

For configurations supplied through environment variables, use the following steps.

1. Install Azure CLI, sign in with `az login`, and set `INFRA_AZURE_SUBSCRIPTION` and `INFRA_ENABLE_LIVE=1`. The signed-in identity needs access to list Compute SKUs in that subscription. Use a live request with `validation` set to `terraform` and omit `budget_usd`. The application reads the public-cloud ARM SKU API with the CLI's token. See the [Azure Resource SKU API](https://learn.microsoft.com/en-us/rest/api/compute/resource-skus/list?view=rest-compute-2024-07-01).
2. To monitor builds, set the DevOps organization, project and a Build-read PAT, then start the dashboard. Azure DevOps monitoring can be configured independently of the live catalog. The dashboard fetches the 25 most recent builds and refreshes about every eight seconds. Select a build for its timeline. See the [Builds API](https://learn.microsoft.com/en-us/rest/api/azure/devops/build/builds/list?view=azure-devops-rest-7.1) and [Timeline API](https://learn.microsoft.com/en-us/rest/api/azure/devops/build/timeline/get?view=azure-devops-rest-7.1).
3. To enable optional queueing, create an Azure YAML pipeline for [azure-pipelines.yml](azure-pipelines.yml) from a branch containing the workspace source. Set `INFRA_DEVOPS_DEFINITION` and use a PAT with Build read and execute. The checked-in template has manual triggers. It installs Terraform, validates the selected module, and publishes the validation report. Pipelines configured with a different YAML file must accept the `modulePath` parameter to use this integration. For Azure Repos, check that branch policies do not independently trigger the pipeline.

Queueing is an explicit CLI operation after a successful live run. Review the selected pipeline and branch before authorizing it. This command was not run against Azure during implementation.

```powershell
.\.venv\Scripts\python.exe -m infraops queue <run-id> --branch refs/heads/main --approve-queue
```

An inconclusive queue response blocks duplicate submissions for that run. After identifying the matching build in Azure DevOps, associate it with the workflow using `python -m infraops reconcile <run-id> <build-id>`. This only reads Azure and updates the local record. The application never runs `terraform plan`, `apply`, or `destroy`. The supplied pipeline has no provisioning steps.

## Verification and limits

- The 45-test suite covers Terraform extraction and planning, simulated Azure operations, queue approval and rejection, workflow stages, Studio events, and allocation downloads. Chrome smoke testing exercised live Studio events, replay, inspection, responsive layout, knowledge previews, and Evaluation Lab.
- The sample passed Terraform 1.13.5 initialization and validation on Windows. The local `qwen3.5:4b` model was exercised for chat routing and a structured SKU recommendation.
- Live checks verified Azure DevOps demo project and repository discovery, successful demo CI runs, a pipeline preview, and build logs fetched through chat. Azure Resource Manager catalog calls, in-app approval submission, and repository deployment queueing were covered by simulated responses. The demos did not provision Azure resources.
- Allocation covers Azure VMs in one region per run. Mock estimates assume 730 hours per month and omit storage, network, licensing, and taxes. Live catalog results include regional subscription SKU restrictions. They do not check quotas, zonal capacity, OS compatibility, spot pricing, or reservation pricing. A live budget cannot be verified with the current catalog.
- The approved allocation build compiles the reviewed VM data using Terraform's built-in `terraform_data` resource. Existing resource addresses from the source module are inventory metadata. This build does not recreate arbitrary module resources or generate a deployable Azure VM stack. The separate legacy CLI queue command runs its configured branch validation pipeline.
- The dashboard is intended for one trusted local operator. It binds to loopback, has no user accounts, and stores state in local SQLite. In-progress work cannot resume after a process stops. A run with no progress for an hour appears interrupted and can be recreated. Recent views are limited to 100 local runs and 25 Azure builds.
