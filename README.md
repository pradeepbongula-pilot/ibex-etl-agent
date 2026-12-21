# IBEX ETL Agent

A conversational, LLM-based agent for SAP ETL. Users describe what they need in plain language; the agent plans and runs extraction and transformation, previews the results, and **loads data only after the user approves**.

Product site: https://www.ibexdata.ai/

> Status: scaffold only. See [docs/architecture.md](docs/architecture.md) for the Azure architecture (draft).

## How it works (target design)

1. **Chat**: the user talks to the agent through a web UI.
2. **Plan**: the agent (an LLM with tool calling) turns the request into an ETL plan: sources, filters, transforms and target.
3. **Extract**: the **IBEX Connector**, a small container in the customer's network, reads SAP ECC (RFC) and Oracle EBS (SQL, read-only) and uploads Parquet files to the platform.
4. **Recommend and transform**: the platform profiles the data and proposes mappings, cleansing rules and duplicate merges. The user adjusts them, and a preview is shown in chat.
5. **Approve**: the agent pauses and asks for approval. The platform issues a signed grant tied to the exact plan and data.
6. **Load**: the Connector verifies the grant and writes to the S/4HANA Migration Cockpit staging tables.
7. **Reconcile and audit**: every plan, approval and run is logged and reconciled.

## Stack: a portable core, run as one shared deployment

| Concern | Choice |
|---|---|
| Runtime | Docker containers (Compose for the MVP, Kubernetes later), on our own server or any cloud |
| Agent + API | Python, FastAPI, Microsoft Agent Framework |
| LLM | Pluggable: Azure OpenAI, Anthropic Claude, OpenAI |
| Database, vector search, queue | Postgres + pgvector |
| Files and datasets | S3-compatible storage (MinIO), Delta Lake |
| Sign-in | OIDC (Keycloak, with federation to customer SSO) |
| Customer side | IBEX Connector (outbound HTTPS only) |
| Observability | OpenTelemetry + Grafana |

Large customers can get a dedicated install of the same images in their own Azure. See [docs/architecture.md](docs/architecture.md) for details and costs.

## Repository layout

```
agent/        LLM agent: planner, tools (extract, transform, preview, load), approval gate
api/          HTTP/WebSocket API the web UI talks to
web/          Chat front end
connectors/   IBEX Connector: ECC, Oracle EBS and S/4 readers/writers
pipelines/    Pipeline runner and migration object dependency graph
transforms/   Transformation logic (Python / Spark)
infra/        Docker Compose, Helm chart, optional cloud modules
docs/         Architecture and design notes
tests/        Tests
```
