# IBEX ETL Agent

A conversational, LLM-based agent for SAP ETL. Users describe what they need in plain language; the agent plans and runs extraction and transformation, previews the results, and **loads data only after the user approves**.

Product site: https://www.ibexdata.ai/

> Status: scaffold only. See [docs/architecture.md](docs/architecture.md) for the Azure architecture (draft).

## How it works (target design)

1. **Chat**: the user talks to the agent in a web UI running on the customer's own IBEX Runtime.
2. **Plan**: the IBEX Brain, which we host, turns the request into an ETL plan using its prompts and the SAP/Oracle → S/4 mapping library.
3. **Extract**: the Runtime's Connector reads SAP ECC (RFC) and Oracle EBS (SQL, read-only) into local storage.
4. **Recommend and transform**: the Runtime profiles the data locally. The Brain proposes mappings, cleansing rules and dedupe settings from metadata, statistics and masked samples. The user adjusts them and sees a preview.
5. **Approve**: the Runtime signs an approval grant with a key that never leaves the customer's server.
6. **Load**: the Connector verifies the grant and writes to the S/4HANA Migration Cockpit staging tables.
7. **Reconcile and audit**: every plan, approval, run and payload sent to the Brain is logged.

## Deployment: hybrid

| Part | Where | Holds |
|---|---|---|
| **IBEX Runtime** | One VM in each customer's own cloud account (Google Cloud, AWS, Azure) or on-premise, shipped as compiled images with a licence key | All customer data and credentials, plus the approval gate |
| **IBEX Brain** | Our cloud, serverless (scales to zero) | Agent logic, prompts, mapping library, recommenders, licences. Our IP. |

Stack: Python (FastAPI, Microsoft Agent Framework, Polars/DuckDB), React, Postgres (+ pgvector in the Brain), S3-compatible storage, Keycloak, Docker Compose and Terraform. The LLM provider is pluggable: Claude, Azure OpenAI or OpenAI.

Development runs on a laptop with synthetic data, at about $20–150 a month, mostly LLM tokens. See [docs/architecture.md](docs/architecture.md) for details and costs.

## Repository layout

```
agent/        Agent workflow and tool schemas (Brain only)
brain/        IBEX Brain: prompts, mapping library, recommenders, LLM gateway, licences (never shipped)
api/          Runtime API: tool executor, approval service, licence check
web/          Chat front end
connectors/   IBEX Connector: ECC, Oracle EBS and S/4 readers/writers
pipelines/    Pipeline runner and migration object dependency graph
transforms/   Transformation logic (Python / Spark)
infra/        Docker Compose, Terraform modules per cloud
docs/         Architecture and design notes
tests/        Tests
```
