# Run InfraOps and an Azure DevOps pipeline

Run these commands from the InfraOps project folder in PowerShell.

## 1. Set up Python and download the models

Run once.

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
ollama pull qwen3.5:4b
ollama pull bge-m3
```

If Ollama is stopped, run `ollama serve` in a separate terminal and leave it open. If the Ollama desktop app is running, use that instance.

## 2. Start the InfraOps backend

```powershell
$env:INFRA_MULTI_AGENT_ENABLED = '1'
$env:INFRA_RAG_ENABLED = '1'
$env:INFRA_KNOWLEDGE_ROOT = 'examples/compute'
$env:INFRA_LLM_JUDGE_ENABLED = '1'
.\.venv\Scripts\python.exe -m infraops serve --port 8001
```

Open [InfraOps](http://127.0.0.1:8001). In **Knowledge Base**, select **Re-index workspace** to load the example Terraform documents.

## 3. Prepare and run the Azure pipeline

Connect Azure DevOps using your organisation and a PAT with **Build (Read & execute)**. In InfraOps chat, enter the following request with your repository and project names.

```text
Run CI for the Models repository in InfraOps Demo API Fail and show me the logs.
```

Review the pinned branch and commit, then select **Approve and queue CI**. If the pipeline pauses at **Human approval**, select **Approve and resume**.

For the Terraform allocation pipeline, start the mock workflow in **Agent Studio**. Select **Prepare build** on the completed allocation and choose the Azure DevOps project configured for allocation builds. Review the fingerprint before approving.
