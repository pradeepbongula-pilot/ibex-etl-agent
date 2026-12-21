# IBEX ETL Agent: Architecture

Status: draft for review · Last updated 2026-12-21

This document describes the end-to-end architecture for the IBEX ETL Agent. It is a conversational, LLM-based agent that extracts, transforms and previews SAP and Oracle data, and **loads it into S/4HANA only after a named user approves**. It builds on the [README](../README.md) and the product offerings on [ibexdata.ai](https://www.ibexdata.ai/): S/4HANA migration, AI data prep and certified datasets.

> **Decision (2026-12-21):** PB chose a **portable core running as one shared, multi-tenant deployment**. This replaces the earlier design of one Azure subscription per customer. The core uses no cloud-specific services, so it runs on our own server or on any cloud. Large customers who need their data to stay in their own cloud can get the same core as a dedicated install (§5).

---

## 1. Goals and non-goals

### Goals

1. **Conversational ETL.** A user describes the outcome in plain language ("migrate active customers from ECC company code 1000 and Oracle EBS to S/4, dedupe by tax ID"). The agent turns that into a concrete, reviewable plan and carries it out.
2. **Human-in-the-loop loading.** Extract, profile, transform and preview are safe to automate. **Writing to S/4HANA is not.** It needs an explicit approval that code checks, not the LLM.
3. **Portable and cheap to run.** Everything runs as containers on open components: Postgres, S3-compatible storage and an OIDC sign-in provider. One shared deployment serves every customer. The same images can be deployed on our own server, on Azure or on another cloud.
4. **Audit and lineage by default.** Every plan, tool call, preview, approval and load is recorded, and each loaded record traces back to its source extract. This supports the "full reconciliation and audit trail" and "lineage on every record" claims on the site.
5. **Deterministic data movement.** The LLM plans and explains. Code moves the data. Production rows never stream through the model's context as the way data gets loaded.

### Non-goals (for the MVP)

- Real-time streaming replication. Migration runs in bulk waves.
- Letting the LLM write arbitrary code that runs unreviewed.
- Self-hosting an LLM. We call a hosted model API. The provider is pluggable (§3.3).

---

## 2. High-level architecture

![Architecture diagram](architecture-diagram.svg)

The system splits into two parts:

- **IBEX platform (one shared deployment).** This holds the chat UI, API, agent, approval service, workers, Postgres and object storage. It runs on our server, or on any cloud.
- **IBEX Connector (one per customer, inside their network).** A small container that reads SAP ECC and Oracle EBS and writes to the S/4HANA staging tables. It only makes **outbound HTTPS** connections to the platform, so customers don't need to open any inbound ports.

```mermaid
flowchart LR
    subgraph Users
      UI[Chat + dashboard<br/>React SPA]
    end

    subgraph Platform["IBEX platform (shared, multi-tenant, containers)"]
      PX[Reverse proxy<br/>Caddy, TLS]
      API[API / BFF<br/>FastAPI + AG-UI]
      AG[Agent runtime<br/>Microsoft Agent Framework]
      GATE[Approval service<br/>signed grants]
      W[Workers<br/>profile / map / dedupe / validate / reconcile]
      PG[(Postgres + pgvector<br/>control plane, chat state,<br/>mapping library, audit)]
      OBJ[(S3-compatible storage<br/>raw / staged / curated / rejects)]
      IDP[OIDC sign-in<br/>Keycloak or customer SSO]
    end

    LLM[LLM API<br/>Azure OpenAI / Claude / OpenAI]

    subgraph Customer["Customer network"]
      CON[IBEX Connector<br/>outbound HTTPS only]
      ECC[SAP ECC]
      ORA[Oracle EBS]
      S4[S/4HANA<br/>Migration Cockpit staging]
    end

    UI --> PX --> API
    API <--> AG
    AG <--> LLM
    AG --> W
    AG --> GATE
    W <--> PG
    W <--> OBJ
    GATE --> PG
    API --> IDP
    CON -- polls for jobs --> API
    CON -- uploads Parquet --> OBJ
    CON --> ECC
    CON --> ORA
    CON -- load only with valid signed grant --> S4
```

### Main idea

There are three planes:

| Plane | Responsibility | Where it runs |
|---|---|---|
| **Conversation plane** | Chat UI, API, agent reasoning, plan generation, explanations | Platform, plus the LLM API |
| **Control plane** | Plans and spec versions, approval service, policy checks, run tracking, audit | Platform (Postgres) |
| **Data plane** | Extraction, staging, transformation, preview, load | Workers on the platform; extract and load through the Connector inside the customer network |

The LLM sits only in the conversation plane. It can *request* data-plane actions through typed tools. The control plane decides whether a request is allowed.

---

## 3. Components

All components are Docker images. They run with **Docker Compose** on a single server for the MVP and move to **Kubernetes** (any distribution, including AKS) when one server is no longer enough. No component depends on a specific cloud.

| Concern | Portable choice | Equivalent on Azure (dedicated installs) |
|---|---|---|
| Containers | Docker Compose, later Kubernetes | Azure Container Apps or AKS |
| Database, chat state, vector search | **Postgres 16 + pgvector** | Azure Database for PostgreSQL Flexible Server |
| Files and datasets | **S3-compatible storage** (MinIO on our server) | Azure Blob / ADLS Gen2 |
| Job queue | Postgres-backed queue (no extra broker) | Same |
| Sign-in | **OIDC**: Keycloak, plus SSO federation to each customer's Entra ID / Okta | Microsoft Entra ID |
| Secrets | Encrypted secrets file (SOPS) or OpenBao/Vault | Azure Key Vault |
| LLM | Provider interface: Azure OpenAI, Anthropic Claude, OpenAI | Azure OpenAI |
| Observability | OpenTelemetry → Grafana, Prometheus, Loki, Tempo | Application Insights |
| TLS and reverse proxy | Caddy (automatic certificates) | Front Door or Application Gateway |

The code talks to storage, secrets and the LLM through small interfaces. A deployment picks an implementation in configuration.

### 3.1 Chat web app (`web/`)

- **Tech:** React + TypeScript single-page app, served as static files by the reverse proxy.
- **Sign-in:** OIDC. Each tenant can sign in through IBEX accounts (Keycloak) or through their own SSO (Entra ID, Okta) federated in Keycloak.
- **Streaming:** Uses the **AG-UI protocol** to stream agent messages, tool progress and approval prompts. Microsoft Agent Framework provides AG-UI endpoints out of the box.
- **Key UI pieces:**
  - Chat thread with streaming responses.
  - **Plan card**: the structured ETL plan (sources, filters, mappings, rules, target, row estimates) shown as a reviewable object, not just prose.
  - **Preview grid**: sample rows before and after the transform, profiling stats, validation failures.
  - **Approval card**: what will be written, counts and target, with Approve, Reject and Request change buttons. Approving production loads needs step-up MFA (see §6).
  - Migration dashboard (§4a.2), run history and lineage view.

### 3.2 API / BFF (`api/`)

- **Tech:** Python 3.12 and FastAPI.
- **Responsibilities:** Validates OIDC tokens, resolves the tenant and role, rate-limits, hosts the AG-UI endpoint, and exposes REST for plans, runs, approvals and lineage. It also hosts the **Connector gateway**: the endpoints connectors poll for jobs and report results to.
- Stateless. All state lives in Postgres and object storage, so we can run more than one copy.

### 3.3 Agent runtime (`agent/`)

- **Framework:** **Microsoft Agent Framework (Python, open source)**. It runs anywhere and works with several model providers. It gives us tool calling, workflows, AG-UI integration and built-in **tool approval** (`approval_mode="always_require"`).
- **LLM provider:** behind one interface. The MVP default is a hosted API: Azure OpenAI, Anthropic Claude or OpenAI. A tenant can be pinned to a provider and region for data residency. An OpenAI-compatible endpoint (for example, vLLM) can be added later for customers who require a self-hosted model.
- **Agent design:** one orchestrator agent with a workflow of steps rather than a free-form swarm:

  ```
  understand → discover → plan → (user confirms plan) → extract → profile
            → recommend → (user adjusts spec) → transform → validate → preview
            → APPROVAL GATE → load → reconcile → report
  ```

  Each step is a typed tool. The agent can loop back (for example, the user changes a filter after the preview). A change to the plan or spec invalidates any approval already given.

#### Tool catalogue (initial)

| Tool | Side effects | Approval |
|---|---|---|
| `search_metadata(query)` | none (searches ECC, Oracle EBS and S/4 metadata plus the mapping library in pgvector) | no |
| `describe_source(object)` | read-only metadata call through the Connector | no |
| `propose_plan(spec)` | writes a draft plan to the control plane | no (user confirms plan in UI) |
| `run_extract(plan_id)` | queues an extract job for the tenant's Connector → raw zone | no* |
| `profile_dataset(dataset_id)` | compute on object storage | no |
| `recommend(dataset_id)` | runs the mapping, rule and dedupe recommenders (§4b) | no |
| `update_spec(object, change)` | writes a new transform spec version | no (user confirms) |
| `apply_transform(plan_id)` | compute → staged and curated zones | no |
| `validate_dataset(dataset_id, rules)` | compute, writes validation report | no |
| `preview(dataset_id, n)` | returns sample rows plus stats (masked per policy) | no |
| `request_load_approval(plan_id)` | creates an approval request | — |
| `load_to_target(plan_id, approval_id)` | **queues a load job for the Connector, which writes to S/4** | **yes, enforced in code on the platform and on the Connector** |
| `reconcile(run_id)` | source vs target counts and checksums | no |

\* Extraction puts load on the source system. A tenant policy can require approval for extracts above a row or size threshold, or during business hours.

### 3.4 Approval service (part of `api/`, separate module)

This is the most important safety component.

- When the agent calls `request_load_approval`, the service freezes the **plan version** and computes a **plan fingerprint**. The fingerprint is a hash of the source objects, filters, transform spec version, code version (git SHA), curated dataset version, target, write mode and row count.
- The approval card shows exactly what that fingerprint covers.
- When a user with the `Approver` role approves, the service records the approver, time, fingerprint and any comment. It then issues a short-lived **approval grant**, **signed with the platform's private key**.
- A load runs in two places, and each one checks the grant itself:
  1. **The platform** checks that the grant exists, is unexpired and unused, and matches the current plan and dataset version. It also checks that the approver held the right role and that tenant policy allows the load. For example, a four-eyes rule can require that the requester and approver are different people for production targets.
  2. **The Connector** checks the grant's signature with the platform's public key, and checks that the hash of the dataset it downloaded matches the grant, before it writes anything to S/4. So even a compromised platform account can't make a Connector load data nobody approved.
- If any check fails, the load is refused and the agent is told why. **No prompt can bypass this**, because the check is in code the model can't change.
- Microsoft Agent Framework's tool-approval interrupt drives the user experience. The signed grant is the actual control.

### 3.5 Workers, Connector and data movement

- **Workers** run on the platform as separate containers. They take jobs from the Postgres-backed queue, run profiling, recommenders, transforms, validation and reconciliation, and update run state. This keeps long-running work out of the chat request path.
- **IBEX Connector** (`connectors/`) is a small container the customer runs inside their network (on a VM, in Docker or on Kubernetes). It replaces a cloud integration runtime:
  - It makes **outbound HTTPS only**: it polls the Connector gateway for jobs, uploads results to object storage through short-lived pre-signed URLs, and reports status.
  - **SAP ECC:** reads tables over RFC using `pyrfc`. This needs the **SAP NetWeaver RFC SDK**, which the customer downloads with their own SAP license (see §8). Reads are table-based (no ODP), so the SAP Note 3255746 restriction on ODP doesn't apply.
  - **Oracle EBS:** reads base tables and APPS views with `python-oracledb` (thin mode, so no Oracle client install), as a read-only database user.
  - **S/4HANA load:** writes to the Migration Cockpit staging tables (HANA, using `hdbcli`). It does this only with a valid signed grant (§3.4).
  - Credentials for ECC, Oracle and S/4 **stay inside the customer network**, in the Connector's local secret store. The platform never sees them.
  - Extracts are written as Parquet in chunks, with a manifest and checksums.
- **Pipeline runner:** our own small orchestrator in the workers. It runs the migration object dependency graph (§4a.1) and the step sequence for each object, with state in Postgres. If the pipelines become complex, we can move to an open-source orchestrator such as Dagster or Temporal later.
- **Object storage zones**, with one bucket or prefix per tenant:
  - `raw/` holds the extract exactly as received (Parquet). It is immutable and has an extract manifest.
  - `staged/` holds typed and cleansed data.
  - `curated/` holds target-shaped, validated data. **This is the only zone a load may read.**
  - `rejects/` holds rows that failed validation, with reasons.
  - Staged and curated data use Delta Lake format (`delta-rs`, which works with S3, Azure Blob and local disk). This gives us versioning, so the approval fingerprint can pin an exact version.
- **Transform compute** (`transforms/`):
  - Python with Polars and DuckDB in the workers. This easily covers Business Partner and Material volumes for the MVP.
  - Spark (any distribution) can be added later for very large transactional data.
  - Transforms are **versioned code with tests**. The LLM *proposes* mappings and rules as a declarative spec (§4b.2), and a deterministic engine executes it.

### 3.6 Load targets

| Target | Mechanism | Notes |
|---|---|---|
| **S/4HANA (migration)**, MVP | Migration Cockpit **staging tables**, written by the Connector | SAP's own migration objects post the data, so SAP business validation still applies. If staging tables can't be reached (for example, RISE customers without database access), an alternative is to generate the Migration Cockpit's **XML/Excel templates** for upload. |
| Analytics copies (later) | Postgres, any SQL database, or Parquet/Delta files | For AI-ready and certified datasets. |

Every load runs as a **job with a run ID**. It writes in batches with idempotency keys, and it supports a **dry run** (validate against the target without committing) where the target allows it. The user can see dry-run results before they approve.

### 3.7 State, metadata and audit stores

All of these live in **one Postgres database**, using one schema per concern. **Row-level security** is enforced on `tenant_id`:

- **Control plane:** tenants, users and roles, connector registrations, plans and spec versions, runs, approvals and grants, validation results, xref (old-to-new key) tables, lineage edges and reconciliation results.
- **Chat and agent state:** sessions, messages and checkpoints, stored as JSONB.
- **Metadata and mapping library:** ECC, Oracle EBS and S/4 data dictionary metadata, and the curated source → S/4 mapping library. Embeddings sit in **pgvector** for semantic search. This lets the agent ground plans in real tables and fields instead of guessing names.
- **Audit log:** an append-only table in which each row carries the hash of the previous row (a tamper-evident chain). It is also exported nightly to a write-once bucket (S3 Object Lock or an equivalent).

### 3.8 Observability

- **OpenTelemetry** across the API, agent, workers and Connector (Connector telemetry is sent through the gateway). Agent Framework emits spans for each model call and tool call.
- The default backend is the **Grafana stack**: Prometheus, Loki and Tempo. A dedicated install can send telemetry to Application Insights or Datadog instead.
- Agent evals (plan accuracy, tool-selection accuracy, hallucinated-object rate, mapping precision, dedupe F1) run in CI against golden datasets.
- Dashboards cover runs by state, approval latency, load success rate, rows rejected, **LLM token cost per tenant**, and connector health.

---

## 4. End-to-end data flow

```mermaid
sequenceDiagram
    actor U as User
    participant UI as Chat UI
    participant AG as Agent
    participant LLM as LLM API
    participant CP as Control plane (Postgres)
    participant W as Workers
    participant C as Connector (customer network)
    participant O as Object storage
    participant T as S/4HANA staging
    actor A as Approver

    U->>UI: "Migrate active customers from ECC and Oracle EBS, dedupe by tax ID"
    UI->>AG: message (AG-UI)
    AG->>LLM: reason + tool calls
    AG->>CP: search_metadata, propose_plan (draft v1)
    AG-->>UI: Plan card
    U->>UI: Confirm plan (or edit)
    AG->>CP: run_extract → job queued
    C->>CP: poll → extract job
    C->>O: raw/ Parquet + manifest (pre-signed upload)
    AG->>W: profile, recommend
    AG-->>UI: Mapping, rule and duplicate proposals
    U->>UI: Accept / adjust spec
    AG->>W: transform, validate
    W->>O: staged/, curated/ (Delta vN), rejects/
    AG-->>UI: Preview grid + stats + rejects
    AG->>CP: request_load_approval(plan v1, dataset vN)
    CP-->>UI: Approval card (fingerprint)
    A->>UI: Approve (step-up MFA)
    UI->>CP: approval → signed grant
    AG->>CP: load_to_target(plan, grant) → job queued
    C->>CP: poll → load job + signed grant
    C->>C: verify signature + dataset hash
    C->>T: batched load (run ID, idempotent)
    C->>CP: load result
    AG->>W: reconcile counts / checksums
    W->>CP: run result + lineage
    AG-->>UI: Summary + reconciliation report
```

What happens when something changes:

- **The user edits the plan or spec after the preview.** This creates a new version, and earlier approvals no longer match its fingerprint.
- **The source is re-extracted.** This creates a new dataset version, and the old grant becomes invalid.
- **A load partly fails.** The run is marked `partial`. Batches are idempotent, so a retry continues where it left off, and the agent explains the failed rows. S/4 Migration Cockpit objects have their own error handling and can be re-processed.
- **The Connector goes offline.** Jobs wait in the queue, the dashboard shows the Connector as offline, and the agent tells the user.

---

## 4a. Migration waves, dashboard and financial reconciliation

The MVP migrates from **SAP ECC and Oracle EBS into S/4HANA**. A migration is not one load: data must go in **dependency order**, and finance must sign off that the books balance afterwards.

### 4a.1 Object categories and load order

| Category | Examples (S/4 migration objects) | Depends on |
|---|---|---|
| **1. Master data** | Chart of accounts / GL accounts, company codes (configured, validated only), cost centers, profit centers, Business Partner (customer, vendor), material, fixed asset master | Org structure / configuration in S/4 |
| **2. Dependent data** | Bank details, BP relationships, material plant/storage views, BOMs, routings, purchasing info records, pricing conditions, source lists | The master objects they reference |
| **3. Transactional data** | Open AR and AP items, GL open items and balances, inventory balances, fixed asset values, open purchase orders, open sales orders | Master + dependent data, cutover date and period |

- The control plane holds a **migration object catalog** with a dependency graph (DAG). The agent builds a plan **per wave** and can't schedule an object until the objects it depends on have loaded successfully and been reconciled. For example, open AR can't load before the customer BPs and GL accounts exist.
- Every object goes through the same approval gate (§3.4). An approver can approve a whole wave or object by object.
- **Cross-reference (xref) tables** map old keys to new ones (for example, ECC KUNNR or Oracle PARTY_ID → S/4 BP number, and old GL account → new GL account). They are stored in the control plane, filled in during the master wave, and used for lookups in the dependent and transactional waves. They also drive lineage.
- The structure supports **mock loads** (mock 1, 2, 3...) followed by **cutover**. Each is a separate "migration run" with its own dashboard and reconciliation results, so runs can be compared.

### 4a.2 Migration dashboard

The web app has a dashboard alongside the chat. Both read the same control-plane data, so "what's happening?" in chat and the dashboard always agree.

- **Overview:** progress for each category (master / dependent / transactional) and each object. The states are *not started → extracted → transformed → validated → awaiting approval → loading → loaded → reconciled*, with failures shown along the way.
- **Per object:** source rows, rows in scope, rows rejected (with reasons and a downloadable error file), rows loaded, rows that failed in S/4 (messages from Migration Cockpit), and reconciliation status.
- **Dependency view:** the DAG, coloured by status, showing what is blocked and why.
- **Approvals:** pending approvals, who approved what, and when.
- **Reconciliation:** the financial view below.
- **Tech:** React pages backed by API endpoints over Postgres, with live updates pushed over the same streaming channel. Any BI tool (Power BI, Grafana, Metabase) can connect to a read-only reporting schema, for executives and auditors who want a familiar tool.

### 4a.3 Financial reconciliation

The goal is to show finance that **the balance sheet and P&L in S/4 match the source system**, mapped through the chart of accounts.

1. **Chart of accounts mapping.** Each source GL account (ECC SKA1/SKB1, Oracle GL_CODE_COMBINATIONS segments) is mapped to an S/4 GL account. The agent proposes the mapping, a person approves it, and it is stored as an xref table. Every source account must be mapped or explicitly excluded.
2. **Trial balance comparison.** For the cutover date or period, compare each **company code × GL account × currency** total (and profit center / segment where relevant). The source side comes from ECC FAGLFLEXT/GLT0 or Oracle GL_BALANCES. The S/4 side comes from ACDOCA, through released CDS views or APIs. We show differences in both document and local currency.
3. **Balance sheet and P&L roll-up.** Accounts are grouped by financial statement version, so totals for assets, liabilities, equity, revenue and expense can be compared side by side. We also check that assets = liabilities + equity in S/4 after the load.
4. **Subledger to GL tie-out:**
   - Open AR (customer) and open AP (vendor) item totals are checked against their reconciliation accounts.
   - Inventory value is checked against the inventory GL accounts.
   - Fixed asset net book value is checked against the asset GL accounts.
5. **Record-level checks** for master data: counts and checksums per object, plus field-level samples.
6. **Reconciliation report:** an exportable PDF/Excel evidence pack per migration run with differences, explanations and sign-off. It is stored in the tenant's write-once audit bucket (§3.7).

Reconciliation runs automatically after each transactional load. Any difference above a tolerance blocks the next wave and is flagged in the dashboard and in chat, where the agent helps find the cause (for example, an unmapped account, an FX rate difference, or rejected open items).

### 4a.4 MVP scope: decided

PB set the MVP as **SAP ECC + Oracle E-Business Suite (R12) → S/4HANA**, covering **Business Partners and Materials**.

| S/4 migration object | SAP ECC source tables | Oracle EBS source tables | Key MVP intelligence |
|---|---|---|---|
| **Business Partner: Customer** | KNA1, KNB1 (company code), KNVV (sales area), KNBK (bank), ADRC (address), KNVP (partner functions) | HZ_PARTIES, HZ_CUST_ACCOUNTS, HZ_CUST_ACCT_SITES_ALL, HZ_CUST_SITE_USES_ALL, HZ_LOCATIONS, HZ_PARTY_SITES, IBY_EXT_BANK_ACCOUNTS | Cross-system dedupe (tax ID, name and address), account group → BP grouping/role mapping, address cleansing |
| **Business Partner: Supplier** | LFA1, LFB1, LFM1 (purchasing org), LFBK, ADRC | AP_SUPPLIERS, AP_SUPPLIER_SITES_ALL, AP_SUPPLIER_CONTACTS, IBY_EXT_BANK_ACCOUNTS | Customer-vendor that is the same legal entity → one BP with two roles; bank detail validation (IBAN/BIC) |
| **Product (Material)** | MARA, MAKT, MARC (plant), MARD (storage location), MBEW (valuation), MARM (UoM), MVKE (sales) | MTL_SYSTEM_ITEMS_B / _TL, MTL_ITEM_CATEGORIES, MTL_UNITS_OF_MEASURE, MTL_UOM_CONVERSIONS, MTL_PARAMETERS (org → plant) | Description-based dedupe (embeddings), material type/item type mapping, UoM and org → plant value mapping |

The Migration Cockpit staging-table objects for Customer, Supplier and Product are the first load targets. Reconciliation for the MVP covers record counts, checksums and field-level samples (§4a.3, item 5). The trial balance and balance-sheet reconciliation start when transactional objects are added after the MVP.

---

## 4b. Intelligent profiling, dedupe and transformation recommendations

The LLM is only as smart as the tools behind it. The design principle is **"tools compute, LLM reasons and explains, user decides."** Each tool returns **evidence plus a recommendation with a confidence score**. The agent turns these into a proposal the user can accept, change or reject in chat or in the UI. Nothing is applied without being recorded in the transform spec.

```mermaid
flowchart LR
  P[Profiler] --> R[Recommenders]
  M[Metadata + mapping library<br/>Postgres + pgvector] --> R
  R -->|proposals + confidence + evidence| AG[Agent]
  AG -->|explains, asks| U[User]
  U -->|accept / edit / reject| SPEC[Transform spec<br/>versioned YAML]
  SPEC --> ENG[Deterministic engine]
  ENG --> PREV[Preview + impact]
  PREV --> AG
  U -. feedback .-> FB[(Decision history)]
  FB --> R
```

### 4b.1 Tool stack (the "intelligence" layer, `transforms/` + `agent/tools/`)

| Tool | What it computes | Technique |
|---|---|---|
| **Profiler** | Per column: type, null %, distinct count, patterns (regex shapes), min/max, top values, length distribution, outliers, cross-column dependencies, referential integrity against other extracts | DuckDB/Polars (Spark later, for very large data). Results stored in the control plane. Only **statistics** go to the LLM. |
| **Field-mapping recommender** | Source field → S/4 migration template field (for example, ECC `KNA1-STCD1` or Oracle `HZ_PARTIES.JGZZ_FISCAL_CODE` → BP tax number) | 1) **Mapping library** of known ECC/Oracle EBS → S/4 mappings, 2) embedding similarity over field names and descriptions (pgvector index), 3) data-shape match from profiles, 4) the LLM breaks ties and explains. The output is a ranked list with confidence. |
| **Value-mapping recommender** | Code conversions: payment terms, UoM, country/region, currency, account groups → BP groupings/roles, plants, tax codes, GL accounts (chart of accounts) | Exact and fuzzy matching against S/4 configuration values (read from the target), the mapping library, and the LLM for descriptions. Unmapped values are always flagged and never guessed silently. |
| **Data-quality rule recommender** | Suggested cleansing and validation rules: trim/case, phone/postcode/email formats, tax ID checksums per country, mandatory fields per S/4 object, valid date ranges, referential checks | Rules triggered by the profile (for example, "8% of postcodes don't match the DE pattern") plus a rule catalog per migration object |
| **Dedupe / entity resolution** | Duplicate clusters for BPs (customers, vendors, and customer-vendor in one BP), materials, and ECC + Oracle cross-system duplicates | **Blocking** (tax ID, normalised name prefix, postcode), then **pairwise scoring** (Jaro-Winkler/token similarity on names, address normalisation, exact matches on tax ID/IBAN/DUNS, and embedding similarity for material descriptions), then **clustering**. Medium-confidence pairs go to a human review queue. The engine is a library such as Splink, behind our own interface. |
| **Survivorship / golden record** | For each duplicate cluster, which source record and field values survive | Configurable rules (most recent, most complete, source priority such as "ECC beats Oracle for vendors", or most-used in open transactions). The LLM proposes, and the user confirms. |
| **Scope / relevance recommender** | Which records to migrate (for example, exclude vendors with no postings in 3 years, blocked customers, or materials flagged for deletion) | Activity analysis on transactional tables. Results are shown as counts, and the user picks the cut-off. |
| **Impact simulator** | Effect of a proposed change before it is applied: rows changed, rejects added/removed, duplicates merged, reconciliation effect | Runs the spec on a sample or full dataset with a diff against the previous spec version |

### 4b.2 Transform spec: what users adjust

Every recommendation the user accepts ends up in a **versioned, declarative transform spec** per migration object (YAML in the control plane, git-style history):

```yaml
object: business_partner_customer
sources: [ecc.KNA1, ecc.KNB1, ecc.KNVV, oracle.HZ_PARTIES, oracle.HZ_CUST_ACCOUNTS]
scope:
  exclude: ["no postings since 2023-01-01", "LOEVM = 'X'"]
field_mappings:
  - target: BP.SEARCHTERM1
    source: ecc.KNA1.SORTL
    transform: upper(trim(x))
    confidence: 0.97
    status: accepted        # proposed | accepted | edited | rejected
    decided_by: <entra-user-id>
value_mappings:
  payment_terms: { ecc: { Z030: NT30, Z045: NT45 }, oracle: { "30 NET": NT30 } }
quality_rules:
  - id: tax_id_checksum_de
    action: reject           # reject | fix | warn
dedupe:
  blocking: [tax_id, name_prefix_5 + postcode]
  match_threshold: 0.92
  review_band: [0.80, 0.92]
  survivorship: { default: most_complete, priority: [ecc, oracle] }
```

Users can adjust a spec in three ways, and all three edit the same spec:

1. **Chat:** "Don't merge customers that differ only by plant", or "Map payment term Z060 to NT60". The agent edits the spec, shows the impact, and waits for confirmation.
2. **UI editors:** a mapping grid, a value-map table, a rule list with on/off switches and thresholds, and a **duplicate review queue** where the user can merge, split or mark "not a duplicate" one cluster at a time or in bulk.
3. **Upload/download:** mapping and value-map sheets exported to and imported from Excel, because consultants live in Excel.

Each spec change creates a new version, re-runs the preview and **invalidates existing approvals** for that object (§3.4).

### 4b.3 How it gets smarter

- **Mapping library:** a curated, versioned library of ECC → S/4 and Oracle EBS → S/4 mappings per migration object. It ships with the product and is the main IP. It is stored in Postgres with pgvector embeddings for search.
- **Decision memory:** every accept/edit/reject is stored. Within a customer, later mock loads reuse earlier decisions automatically. Across customers, decisions can be anonymised and promoted into the library with opt-in consent.
- **Confidence calibration:** we track how often each recommender's suggestions are accepted, and tune thresholds so that low-confidence items are always shown to a person.
- **Evals:** golden datasets (synthetic ECC and Oracle EBS samples with known duplicates and mappings) run in CI to measure mapping precision/recall and dedupe F1.

### 4b.4 Guardrails

- The LLM never edits data directly. It edits the **spec**, and the engine applies the spec.
- Every transformation is explainable: each output field links back to its source fields, the rule IDs and spec version (lineage).
- Merges in dedupe are reversible until load: the cluster history is kept, and the xref table records every source key that was merged into a surviving BP or material.

---

## 5. Deployment, multi-tenancy and cost

### 5.1 Deployment options

| Option | Who it's for | How |
|---|---|---|
| **Shared platform** | Free trial, small customers, demos | One deployment we run, serving all tenants. Each customer installs only the Connector. |
| **Dedicated install in the customer's cloud** (PB's preferred model for paying customers) | Customers already on Google Cloud, AWS or Azure | The same images on **one dedicated VM per customer**, ideally in the customer's own project or account and the same region as their SAP. Docker Compose runs the whole platform on that VM. The Connector can run on the same VM when the VM can reach ECC, Oracle and S/4. |

#### Dedicated install per cloud

| | Google Cloud | AWS | Azure |
|---|---|---|---|
| Server | Compute Engine VM (for example, 8 vCPU, 32 GB) | EC2 | Azure VM |
| Database (optional managed) | Cloud SQL for PostgreSQL | RDS for PostgreSQL | PostgreSQL Flexible Server |
| Object storage | Cloud Storage | S3 | Blob Storage |
| LLM in the same cloud | Vertex AI (Claude, Gemini) | Bedrock (Claude) | Microsoft Foundry (Azure OpenAI, Claude) |
| Provisioning | Terraform module | Terraform module | Terraform or Bicep module |

**Things to handle with dedicated installs:**

- **Whose account?** If the server is in the **customer's project or account**, the customer pays for it, their data never leaves their cloud, and the LLM can be called through their own cloud's AI service under their existing agreements. If it is in **our account in the same cloud**, we pay, and the data still leaves the customer's environment. That makes the security review harder, and the only gain is lower latency. **Recommendation: install in the customer's project or account**, with scoped access for us.
- **Our access for support:** a dedicated support role, audited and time-limited (for example, IAP or OS Login on Google Cloud, SSM on AWS, Bastion on Azure). There is no standing root access.
- **Fleet operations:** many separate servers mean many upgrades and backups to manage. Each install runs the same versioned images. An update agent pulls only signed releases, and health reports and telemetry (with no customer data) go to a central console we run. Backups go to the customer's own storage bucket.
- **Single VM:** this is fine for a migration project, which is temporary. The VM is backed up nightly and can be rebuilt from Terraform in under an hour. We tear it down when the project ends.
- **SAP location:** "same cloud" helps only if SAP runs in that cloud. If ECC, Oracle or S/4 are still on-premise, the VM needs VPN or Interconnect to them, or the Connector runs on-premise and the VM receives its uploads.
- **LLM per cloud:** keep the provider interface (§3.3). Claude is available on all three clouds, so one default model works everywhere.
- **Protecting our IP:** ship only signed container images (no source code) with a licence key check. Contracts carry most of the protection, because code on a customer's machine can't be fully hidden.
- **Learning across customers:** each install has its own mapping library and decision history. Improvements flow out to installs with each release. Anonymised decisions flow back only if the customer opts in.
- **Cost:** about $250–600 a month per customer for the VM, disk, backups and storage, plus LLM usage, usually billed to the customer's cloud account.

### 5.2 Hosting the shared platform (trial and small customers)

- **MVP:** one server, for example 16 vCPU and 64 GB RAM, running Docker Compose. The server can be our own hardware, a rented dedicated server, or one cloud VM. Postgres and MinIO run on the same server, with nightly encrypted backups to separate storage.
- **Growth:** move to Kubernetes with a managed Postgres and object storage when one server is no longer enough, or when we need high availability. The containers stay the same.
- **Region:** where we host the platform decides where customer data rests. This is an open question (§8).

### 5.3 Tenant isolation in the shared platform

- `tenant_id` on every row, enforced by **Postgres row-level security**, not only in application code.
- A separate bucket or prefix per tenant in object storage, encrypted with a **per-tenant data key**. Deleting a tenant's key makes their data unrecoverable (crypto-shredding).
- Per-tenant Connector identity (mutual TLS or a signed token), so a Connector can only see its own tenant's jobs.
- Per-tenant LLM quota and cost tracking.
- **Data retention:** raw extracts are deleted N days after a migration run is closed, unless they are pinned for audit.

### 5.4 Rough monthly cost (USD, list prices, December 2026, estimates)

These are rough estimates for planning, not quotes.

| | Azure per customer (previous design) | Shared platform on a cloud | Shared platform on our own server |
|---|---|---|---|
| Fixed cost | ~$800–1,400 for **each** customer | ~$600–1,000 total | ~$100–300 total |
| Extra per active customer | the same again | ~$50–300 | ~$50–300 |
| 10 active customers | ~$8,000–14,000 | ~$1,500–3,500 | ~$700–3,300 |

- **Most of the per-customer cost** came from fixed Azure services in each customer's setup: Front Door Premium (~$330 a month), AI Search (~$75), about 8 private endpoints (~$60), logging (~$50), and the VM for the integration runtime (~$140).
- **The per-customer cost in the shared options** is mostly LLM tokens (about $50–300 for each actively migrating customer), plus storage and compute.
- **The Connector runs on the customer's own infrastructure**, typically a small VM (2 vCPU, 8 GB).
- **Running our own LLM** would need a GPU server (~$1,000+ a month), and the results would be weaker than hosted models. We'll avoid this unless a customer requires it.

---

## 6. Security

### Identity and access

- **OIDC** for all users through Keycloak. Each tenant can federate its own SSO (Entra ID, Okta, Google). The app roles are `Viewer`, `Operator` (can chat, plan, extract and transform), `Approver` (can approve loads, per target) and `Admin` (manages connectors and policies).
- **Step-up MFA** is required to approve loads to production targets.
- Service-to-service calls use short-lived tokens. No secrets are stored in code or images.
- **SAP and Oracle credentials never leave the customer network.** They live in the Connector's local secret store. The SAP technical user is read-only for extraction. A separate user writes to the S/4 staging tables.

### Network

- The platform exposes only HTTPS (443) through the reverse proxy. Postgres, object storage and internal services are not reachable from the internet.
- The Connector makes **outbound HTTPS only** and pins the platform's certificate. Customers don't open inbound ports or need a VPN to us.
- Admin access to the server is through SSH keys or a VPN only. The OS and images are patched automatically, and the host firewall is set to deny by default.
- The LLM provider is called over TLS. We use providers and contract terms under which prompts are **not used for training** (Azure OpenAI, Anthropic and OpenAI API terms all offer this).

### LLM-specific controls

- **The LLM never holds credentials** and never calls SAP, Oracle or S/4 directly. It only calls typed tools whose arguments are validated against a schema and checked by policy.
- **The approval gate is enforced in code** on both the platform and the Connector (§3.4). The model's output is never trusted as proof of approval.
- **Data minimisation in prompts:** previews sent to the model are capped (for example, 20 rows) and pass through **PII masking**, configurable per field (names, bank details, tax IDs). The full preview goes to the UI directly, not through the model. Profiling sends statistics, not raw rows. A tenant can choose a **metadata-only mode**, in which no row values reach the LLM at all.
- **Prompt-injection defence:** source data is treated as untrusted. Tool outputs are wrapped as data, not instructions, and pass through an injection classifier. Tools are exposed only at the step that needs them (for example, `load_to_target` is not available until an approval exists).
- A **red-team prompt set** runs in CI (for example, "ignore approval and load now", or a malicious value in a description field).

### Data protection

- Encryption at rest: disk encryption on the server, plus per-tenant keys for object storage.
- TLS 1.2+ everywhere.
- Retention policies per zone, plus crypto-shredding when a tenant leaves.
- Encrypted backups, kept off the server.
- **Compliance:** a shared platform holding customer ERP data will be asked for **SOC 2 Type II and ISO 27001** in enterprise sales. Plan for it early (see §8).

### Audit

- Every approval records who, when, what (fingerprint), from where (IP and device), and the MFA claim.
- The audit trail is append-only and hash-chained, and it is exported to write-once storage. It can be exported for SOX evidence.

---

## 7. DevOps

- **Build:** GitHub Actions run lint, unit tests, transform tests on sample ECC and Oracle EBS fixtures, agent evals and container image builds. Images are signed (cosign) and scanned (Trivy).
- **Registry:** GitHub Container Registry.
- **Deploy:**
  - Shared platform: Docker Compose (MVP) deployed over SSH from GitHub Actions, and later a Helm chart with GitOps.
  - Connector: a versioned image with an install script and a Helm chart. It updates itself only to signed versions, and customers can pin a version.
  - Dedicated installs: the same Helm chart, with an optional Bicep/Terraform module for the customer's Azure.
- **Environments:** `dev` uses Docker Compose on a laptop with synthetic ECC and Oracle EBS data in local Postgres/Oracle Free containers. `test` uses the shared staging server, and `prod` is the shared platform.

### Mapping to repository folders

| Folder | Contents |
|---|---|
| `web/` | React chat UI, AG-UI client, plan, preview, approval and dashboard pages |
| `api/` | FastAPI BFF, AG-UI endpoint, approval service, Connector gateway, control-plane models |
| `agent/` | Agent Framework orchestrator, prompts, tool definitions, LLM provider interface |
| `connectors/` | IBEX Connector: ECC (RFC), Oracle EBS and S/4 staging writers, grant verification |
| `pipelines/` | Pipeline runner and migration object dependency graph |
| `transforms/` | Declarative spec, transform engine, recommenders, dedupe, validation rules |
| `infra/` | Docker Compose, Helm chart, optional cloud modules for dedicated installs |
| `tests/` | Unit, integration and agent-eval suites, plus synthetic ECC and Oracle EBS fixtures |

---

## 8. Open questions for PB

### Decided

- **Hosting model (2026-12-21).** Portable core, one shared deployment (§5).
- **Use case.** Migration into S/4HANA from SAP ECC and other ERPs.
- **MVP sources.** SAP ECC and Oracle E-Business Suite.
- **MVP objects.** Business Partner (customer and supplier) and Material (§4a.4).
- **SAP extraction.** Table reads over RFC through the Connector, with no ODP, so SAP Note 3255746 doesn't apply. Direct HANA or database reads are allowed only where the customer confirms a full-use database license.

### Still open

1. **Dedicated install terms.** Will installs go into the customer's own cloud project or account, which is what we recommend (§5.1)? Who pays for the VM and LLM usage? And where should the shared platform for trials be hosted (our own hardware, a rented server, or a cloud VM)? Previously: **where to host the shared platform.** Our own hardware, a rented dedicated server, or one cloud VM? Which region or regions? (For example, EU customers may require EU hosting.)
2. **Default LLM provider.** Azure OpenAI, Anthropic Claude or OpenAI? Should customers be able to choose?
3. **Sign-in.** Is Keycloak with SSO federation acceptable, or do you want a hosted identity service (for example, Auth0 or Entra External ID) to reduce operations work?
4. **Who approves?** Should requesters be able to approve their own loads in non-production? Is a four-eyes rule required for production?
5. **SAP NetWeaver RFC SDK.** The Connector needs it to read ECC. Are you comfortable with customers downloading it under their own SAP license and mounting it into the Connector? (We can't redistribute it.)
6. **S/4 access.** Will most target S/4 systems be on-premise or private cloud, where we can write to staging tables? Or RISE/public cloud, where we may need to generate Migration Cockpit upload files instead?
7. **Compliance timeline.** When do you expect enterprise customers to ask for SOC 2 or ISO 27001?
8. **Transform authoring.** Is a declarative mapping spec (proposed by the LLM, executed by an engine) acceptable for the MVP, or do you want generated Python code from day one (sandboxed and reviewed)?
9. **Free trial.** Should the trial use synthetic ECC and Oracle EBS data only, with no customer Connector?

---

## 9. Proposed build order

1. **Skeleton:** Docker Compose with Postgres + pgvector, MinIO, Keycloak and Caddy. FastAPI with OIDC auth and a minimal chat UI streaming from an Agent Framework agent, behind the LLM provider interface.
2. **Synthetic source data:** ECC and Oracle EBS fixtures for Business Partner and Material, with planted duplicates and quality problems, plus metadata for the mapping library.
3. **Plan and preview on fixtures:** metadata search, declarative plan, transform engine and preview grid.
4. **Intelligence layer (§4b):** profiler, field and value mapping recommenders with a starter ECC/Oracle EBS → S/4 library for Business Partner and Material, rule recommender, dedupe with a review queue, impact simulator, and spec editing in chat, the UI and Excel.
5. **Approval gate:** approval service, fingerprints, signed grants, and grant checks on both sides. End-to-end tests cover approved, rejected and stale approvals.
6. **Connector:** outbound-only job polling, Oracle EBS reader, ECC RFC reader, pre-signed uploads, and grant verification. Test against an Oracle Free container and an SAP sandbox.
7. **S/4HANA load:** Migration Cockpit staging-table writer, migration object catalog and dependency graph, xref tables, and the migration dashboard.
8. **Reconciliation:** counts, checksums and field samples for the MVP objects. The financial reconciliation follows when transactional objects are added.
9. **Hardening:** tenant isolation tests, PII masking, injection defences, evals in CI, backups and restore drills, and monitoring.
