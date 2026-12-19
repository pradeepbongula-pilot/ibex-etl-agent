# IBEX ETL Agent

A conversational, LLM-based agent for SAP ETL on Azure. Users describe what they need in plain language; the agent plans and runs extraction and transformation, previews the results, and **loads data only after the user approves**.

Product site: https://www.ibexdata.ai/

> Status: scaffold only. See [docs/architecture.md](docs/architecture.md) for the Azure architecture (draft).

## How it works (target design)

1. **Chat** – user talks to the agent through a web UI.
2. **Plan** – the agent (Azure OpenAI with tool calling) turns the request into an ETL plan: SAP sources, filters, transforms, target.
3. **Extract** – SAP data is pulled via OData / RFC / SAP CDC through Azure Data Factory into ADLS Gen2 (raw zone).
4. **Transform** – cleansing and mapping run as code (Python / Spark) into a curated zone, with a preview shown in chat.
5. **Approve** – the agent pauses and asks the user to approve the load (human-in-the-loop gate).
6. **Load** – on approval, data is written to the target (e.g. Azure SQL, Synapse / Fabric).
7. **Audit** – every plan, approval and run is logged.

## Azure stack (proposed)

| Concern | Service |
|---|---|
| LLM | Azure OpenAI |
| Agent + API | Azure Container Apps (Python, FastAPI) |
| Orchestration | Azure Data Factory (SAP connectors, self-hosted IR) |
| Storage | ADLS Gen2 (raw / curated zones) |
| State & audit | Azure Cosmos DB or Azure SQL |
| Secrets | Azure Key Vault + managed identity |
| Auth | Microsoft Entra ID |
| Monitoring | Application Insights / Log Analytics |
| IaC | Bicep |

## Repository layout

```
agent/        LLM agent: planner, tools (extract, transform, preview, load), approval gate
api/          HTTP/WebSocket API the web UI talks to
web/          Chat front end
connectors/   SAP connection helpers and metadata discovery
pipelines/    Azure Data Factory pipeline definitions
transforms/   Transformation logic (Python / Spark)
infra/        Bicep templates for all Azure resources
docs/         Architecture and design notes
tests/        Tests
```
