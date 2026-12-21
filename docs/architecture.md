# IBEX ETL Agent: Architecture

Status: draft for review · Last updated 2026-12-21

This document describes the end-to-end architecture for the IBEX ETL Agent. It is a conversational, LLM-based agent that extracts, transforms and previews SAP and Oracle data, and **loads it into S/4HANA only after a named user approves**. It builds on the [README](../README.md) and the product offerings on [ibexdata.ai](https://www.ibexdata.ai/): S/4HANA migration, AI data prep and certified datasets.

> **Decisions (2026-12-21):**
> 1. **Hybrid deployment.** Each customer gets a **dedicated IBEX Runtime** in **their own cloud account** (Google Cloud, AWS or Azure) or data centre. It is shipped as compiled container images with a licence key, and customer data stays there. Our know-how stays in the **IBEX Brain**, a small service we host: the prompts, agent logic, SAP/Oracle → S/4 mapping library and recommenders. The Runtime calls the Brain over an API.
> 2. **Low development cost.** Development runs locally on a laptop with synthetic data. The Brain is serverless and scales to zero, so we pay mainly for LLM usage until customers arrive. Each customer's Runtime is billed to their own cloud account.

---

## 1. Goals and non-goals

### Goals

1. **Conversational ETL.** A user describes the outcome in plain language ("migrate active customers from ECC company code 1000 and Oracle EBS to S/4, dedupe by tax ID"). The agent turns that into a concrete, reviewable plan and carries it out.
2. **Human-in-the-loop loading.** Extract, profile, transform and preview are safe to automate. **Writing to S/4HANA is not.** It needs an explicit approval that code checks, not the LLM.
3. **Customer data stays with the customer.** Extracted rows, transformed datasets and credentials live only in the customer's environment. The Brain receives metadata, statistics and masked samples, and nothing else.
4. **Our IP stays with us.** Prompts, agent logic, the mapping library and recommenders never ship to customer environments.
5. **Low cost until revenue.** Near-zero fixed infrastructure during development. Per-customer costs start when we deploy at a customer and are mostly billed to that customer.
6. **Portable.** Open components only: containers, Postgres and S3-compatible storage. The Runtime installs the same way on Google Cloud, AWS, Azure or on-premise.
7. **Audit and lineage by default.** Every plan, tool call, preview, approval and load is recorded, and each loaded record traces back to its source extract.
8. **Deterministic data movement.** The LLM plans and explains. Code moves the data.

### Non-goals (for the MVP)

- Real-time streaming replication. Migration runs in bulk waves.
- Letting the LLM write arbitrary code that runs unreviewed.
- Self-hosting an LLM.
- High availability for the Runtime. A migration project is temporary, so we rely on backups and a fast rebuild.

---

## 2. High-level architecture

![Architecture diagram](architecture-diagram.svg)

There are three parts:

| Part | Where it runs | Who pays | What it holds |
|---|---|---|---|
| **IBEX Runtime** (one per customer) | A VM in the **customer's cloud account** (or on-premise), next to their SAP if possible | Customer | Web UI, local API, approval service, workers, transform and dedupe engines, Postgres, object storage, and the Connector for ECC, Oracle EBS and S/4. **All customer data and credentials.** |
| **IBEX Brain** (shared, ours) | Our cloud account, serverless | Us (LLM usage passed through to customers) | Agent orchestration and prompts, mapping library, recommenders, LLM calls, licence service, release channel. **Our IP. No customer datasets.** |
| **LLM** | Hosted model API called by the Brain | Us, passed through | Nothing persistent. Provider terms with no training on our data. |

```mermaid
flowchart LR
    subgraph Customer["Customer cloud account (GCP / AWS / Azure) or data centre"]
      UI[Web UI<br/>chat + dashboard]
      RT[Runtime API<br/>approval service · licence check]
      W[Workers<br/>profile · transform · dedupe · validate · reconcile]
      PG[(Postgres<br/>plans, specs, xref, audit)]
      OBJ[(Object storage<br/>raw / staged / curated / rejects)]
      CON[Connector<br/>ECC RFC · Oracle SQL · S/4 writer]
      ECC[SAP ECC]
      ORA[Oracle EBS]
      S4[S/4HANA staging]
    end

    subgraph Ours["IBEX cloud account"]
      BR[IBEX Brain<br/>agent + prompts · mapping library<br/>recommenders · licence · releases]
    end

    LLM[LLM API]

    UI --> RT
    RT --> W
    W <--> PG
    W <--> OBJ
    CON --> ECC
    CON --> ORA
    CON -- load only with locally signed grant --> S4
    W --> CON
    RT -- metadata, stats, masked samples (HTTPS out) --> BR
    BR -- plans, proposals, tool requests --> RT
    BR <--> LLM
```

### Main idea

- **The Brain thinks, the Runtime acts.** The Brain decides which tool to call next and what to propose. It sends *tool requests* back to the Runtime, which checks each request against its local policy and then runs it. The Brain never connects to customer systems. It only answers requests the Runtime makes over outbound HTTPS.
- **The approval gate lives in the Runtime.** Grants are signed with a key that exists only on the customer's server. So even a compromised Brain can't make a Runtime load data nobody approved.
- **Minimum data leaves the customer.** By default the Brain sees table and field metadata, profiling statistics and up to 20 masked sample rows per request. A customer can switch to **metadata-only mode**, where no row values leave their environment at all (recommendations are less accurate).

---

## 3. Components

All components are Docker images. The Runtime runs as **Docker Compose on one VM** per customer. The Brain runs on a **serverless container platform** that scales to zero.

| Concern | Runtime (customer) | Brain (ours) |
|---|---|---|
| Compute | One VM (for example, 8 vCPU, 32 GB) with Docker Compose | Serverless containers (Google Cloud Run, Azure Container Apps or AWS App Runner), scaling to zero |
| Database | Postgres 16 in a container, or the cloud's managed Postgres | Serverless Postgres + pgvector (for example, Neon, or Cloud SQL once we have revenue) |
| Files | Local MinIO, or the cloud's bucket (GCS, S3, Blob) | Small bucket for release artifacts |
| Sign-in | Keycloak in the Runtime, federated to the customer's SSO | API keys and mTLS per Runtime |
| Secrets | Encrypted local secret store | The cloud's secret manager |
| Observability | OpenTelemetry → local Grafana; health summary (no data) → Brain | Cloud logging + error tracking |

### 3.1 Web UI (`web/`, Runtime)

- React + TypeScript single-page app, served by Caddy on the Runtime VM. Users reach it on the customer's network or VPN, so it doesn't need to be on the public internet.
- **Sign-in:** OIDC through Keycloak, federated to the customer's own SSO (Google Workspace, Entra ID, Okta).
- **Streaming:** the AG-UI protocol carries agent messages, tool progress and approval prompts. The Runtime API relays them from the Brain.
- **Key screens:** chat, plan card, preview grid, approval card (step-up MFA for production), mapping and dedupe review grids, migration dashboard (§4a.2), lineage.

### 3.2 Runtime API (`api/`, Runtime)

- Python 3.12 and FastAPI, **compiled with Cython** and shipped in a signed image.
- Validates users, holds the **tool executor** (runs the tool requests the Brain sends after checking them against local policy), the **approval service** (§3.4) and the **licence check**.
- Keeps all run state in the local Postgres.
- Opens one outbound HTTPS connection to the Brain per chat session. There is no inbound path from the Brain.

### 3.3 IBEX Brain (`brain/`, ours)

The Brain holds everything that makes the product smart:

- **Agent orchestration:** Microsoft Agent Framework (Python, open source) with our prompts and workflow:

  ```
  understand → discover → plan → (user confirms plan) → extract → profile
            → recommend → (user adjusts spec) → transform → validate → preview
            → APPROVAL GATE → load → reconcile → report
  ```

- **Mapping library and recommenders** (§4b): field and value mapping, rule recommendations, dedupe keys and thresholds, survivorship rules, scope suggestions. These work from metadata, statistics and masked samples sent by the Runtime.
- **LLM gateway:** one interface over Anthropic Claude, Azure OpenAI, OpenAI or Vertex AI. It handles per-customer token metering for billing, and routing by region for data residency.
- **Licence service:** issues and checks licence keys per customer and per project, with expiry dates.
- **Release channel:** serves signed Runtime images and update metadata.
- **Stateless per request:** the Brain stores conversation state only as long as a session needs it, plus token usage. It doesn't keep customer samples after a request finishes. Decision history (accepted and rejected mappings) is stored only when the customer opts in, so that it can improve the library.

#### Tool catalogue (executed by the Runtime, requested by the Brain)

| Tool | Side effects in the customer environment | Approval |
|---|---|---|
| `describe_source(object)` | read-only metadata call through the Connector | no |
| `propose_plan(spec)` | writes a draft plan to local Postgres | no (user confirms plan in UI) |
| `run_extract(plan_id)` | Connector extracts → raw zone | no* |
| `profile_dataset(dataset_id)` | local compute; returns statistics to the Brain | no |
| `sample(dataset_id, n)` | returns up to n **masked** rows to the Brain (disabled in metadata-only mode) | no |
| `update_spec(object, change)` | writes a new transform spec version | no (user confirms) |
| `apply_transform(plan_id)` | local compute → staged and curated zones | no |
| `run_dedupe(object, config)` | local matching with Brain-supplied keys and thresholds | no (user reviews clusters) |
| `validate_dataset(dataset_id, rules)` | local compute, writes validation report | no |
| `request_load_approval(plan_id)` | creates a local approval request | — |
| `load_to_target(plan_id, grant_id)` | **Connector writes to S/4** | **yes, a locally signed grant is checked by the Runtime and the Connector** |
| `reconcile(run_id)` | local counts and checksums | no |

\* A tenant policy can require approval for extracts above a size threshold or during business hours.

### 3.4 Approval service (Runtime)

This is the most important safety component, and it runs only inside the customer's environment.

- `request_load_approval` freezes the **plan version** and computes a **plan fingerprint**. The fingerprint is a hash of the source objects, filters, transform spec version, Runtime version, curated dataset version, target, write mode and row count.
- The approval card shows exactly what that fingerprint covers.
- When a user with the `Approver` role approves (with step-up MFA for production), the Runtime records the approval and issues a short-lived **grant signed with a key generated on the Runtime at install time**. That key never leaves the customer's server.
- Before writing, the Connector checks the grant's signature, checks that it hasn't expired or been used, and checks that the dataset hash matches. Policy rules are also applied here, for example a four-eyes rule (requester ≠ approver) for production.
- The Brain can *ask* for a load, but it can't create or sign a grant. **No prompt and no Brain compromise can bypass the gate.**

### 3.5 Workers, Connector and data movement (Runtime)

- **Workers** take jobs from a Postgres-backed queue and run profiling, transforms, dedupe matching, validation and reconciliation locally, using Python with Polars and DuckDB.
- **Connector** (part of the Runtime, or a separate container on-premise if the VM can't reach the sources):
  - **SAP ECC:** reads tables over RFC using `pyrfc` and the SAP NetWeaver RFC SDK, which the customer supplies. It doesn't use ODP, so SAP Note 3255746 doesn't apply.
  - **Oracle EBS:** reads base tables and APPS views with `python-oracledb` in thin mode, as a read-only user.
  - **S/4HANA:** writes to the Migration Cockpit staging tables with `hdbcli`, only with a valid grant. Where the staging tables can't be reached (for example, RISE), it generates Migration Cockpit upload files instead.
  - Credentials stay in the Runtime's local secret store.
- **Object storage zones:** `raw/` (immutable Parquet plus manifest), `staged/`, `curated/` (the only zone a load may read), `rejects/`. Staged and curated data use Delta Lake (`delta-rs`) for versioning.
- **Pipeline runner:** runs the migration object dependency graph (§4a.1) locally, with state in Postgres.

### 3.6 Load targets

| Target | Mechanism | Notes |
|---|---|---|
| **S/4HANA (migration)**, MVP | Migration Cockpit staging tables, written by the Connector | SAP's own migration objects post the data, so SAP business validation still applies. Upload-file generation is the fallback. |
| Analytics copies (later) | Postgres or Parquet/Delta files in the customer's environment | For AI-ready and certified datasets. |

Every load is a job with a run ID, idempotent batches, and a dry-run option where the target allows it.

### 3.7 State, metadata and audit

- **Runtime Postgres:** users and roles, plans and spec versions, runs, approvals and grants, validation results, xref (old-to-new key) tables, lineage, reconciliation results, and source metadata. It also holds an **append-only, hash-chained audit log**, which is exported nightly to the customer's bucket with object lock.
- **Brain Postgres:** customers, licences, token usage, the mapping library (with pgvector embeddings), and opt-in decision history. No customer datasets.

### 3.8 Observability

- **Runtime:** OpenTelemetry with a local Grafana. It sends a **health summary** to the Brain: version, job counts, errors and disk usage, but no data values. This lets us support many installs from one console.
- **Brain:** cloud logging, error tracking, per-customer token cost, and agent eval results.
- Agent and recommender evals run in CI against synthetic ECC and Oracle EBS datasets.

---

## 4. End-to-end data flow

```mermaid
sequenceDiagram
    actor U as User
    participant RT as Runtime (customer)
    participant BR as IBEX Brain (ours)
    participant LLM as LLM API
    participant C as Connector
    participant T as S/4HANA staging
    actor A as Approver

    U->>RT: "Migrate active customers from ECC and Oracle EBS, dedupe by tax ID"
    RT->>BR: message + source metadata
    BR->>LLM: reason + tool calls
    BR-->>RT: propose_plan
    RT-->>U: Plan card
    U->>RT: Confirm plan
    BR-->>RT: run_extract, profile_dataset
    RT->>C: extract ECC + Oracle EBS
    C-->>RT: raw Parquet (local)
    RT->>BR: profile statistics + masked samples
    BR-->>RT: mapping, rule and dedupe proposals
    RT-->>U: Proposals with confidence
    U->>RT: Accept / adjust spec
    BR-->>RT: apply_transform, run_dedupe, validate
    RT-->>U: Preview + rejects + duplicate clusters
    BR-->>RT: request_load_approval
    RT-->>A: Approval card (fingerprint)
    A->>RT: Approve (step-up MFA)
    RT->>RT: sign grant with local key
    BR-->>RT: load_to_target(grant)
    RT->>C: load job + grant
    C->>C: verify signature + dataset hash
    C->>T: batched load (idempotent)
    RT->>RT: reconcile
    RT->>BR: summary counts
    BR-->>RT: report text
    RT-->>U: Summary + reconciliation report
```

What happens when something changes:

- **The user edits the plan or spec after the preview.** This creates a new version, and earlier approvals no longer match its fingerprint.
- **The source is re-extracted.** This creates a new dataset version, and the old grant becomes invalid.
- **A load partly fails.** The run is marked `partial`. Batches are idempotent, so a retry continues where it left off.
- **The Brain is unreachable.** Chat and recommendations pause. Data already in the Runtime is safe, and approved jobs that are already running finish. The dashboard and reports keep working locally.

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

The LLM is only as smart as the tools behind it. The design principle is **"tools compute, LLM reasons and explains, user decides."** Profiling, transforms and validation run on the customer's server (the runtime). The recommenders that depend on our know-how (mapping, rules, dedupe tuning) run in the **IBEX Brain** and receive only metadata, statistics and masked samples (§3.3). Each tool returns **evidence plus a recommendation with a confidence score**. The agent turns these into a proposal the user can accept, change or reject in chat or in the UI. Nothing is applied without being recorded in the transform spec.

```mermaid
flowchart LR
  P[Profiler] --> R[Recommenders]
  M[Mapping library<br/>IBEX Brain] --> R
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

- **Mapping library:** a curated, versioned library of ECC → S/4 and Oracle EBS → S/4 mappings per migration object. It is the main IP. It lives only in the IBEX Brain (§3.3), with pgvector embeddings for search, and is never shipped to customer installs.
- **Decision memory:** every accept/edit/reject is stored. Within a customer, later mock loads reuse earlier decisions automatically. Across customers, decisions can be anonymised and promoted into the library with opt-in consent.
- **Confidence calibration:** we track how often each recommender's suggestions are accepted, and tune thresholds so that low-confidence items are always shown to a person.
- **Evals:** golden datasets (synthetic ECC and Oracle EBS samples with known duplicates and mappings) run in CI to measure mapping precision/recall and dedupe F1.

### 4b.4 Guardrails

- The LLM never edits data directly. It edits the **spec**, and the engine applies the spec.
- Every transformation is explainable: each output field links back to its source fields, the rule IDs and spec version (lineage).
- Merges in dedupe are reversible until load: the cluster history is kept, and the xref table records every source key that was merged into a surviving BP or material.

---

## 5. Deployment and cost

### 5.1 Deploying at a customer

| | Google Cloud | AWS | Azure | On-premise |
|---|---|---|---|---|
| Runtime VM | Compute Engine | EC2 | Azure VM | Linux VM |
| Postgres | in container, or Cloud SQL | in container, or RDS | in container, or Flexible Server | in container |
| Object storage | MinIO, or Cloud Storage | MinIO, or S3 | MinIO, or Blob | MinIO |
| Provisioning | Terraform module | Terraform module | Terraform module | install script |

- **Install:** the customer (or we, with temporary access) runs the Terraform module in their account. It creates the VM, disk, bucket and firewall rules, then pulls the signed Runtime images using the licence key.
- **Network:** the VM needs to reach ECC, Oracle EBS and S/4 (same cloud, or VPN/Interconnect to on-premise), plus outbound HTTPS to the Brain. Nothing is exposed to the internet.
- **Our support access:** audited and time-limited (IAP/OS Login on Google Cloud, SSM on AWS, Bastion on Azure), granted per incident. No standing access.
- **Updates:** the Runtime checks the release channel and applies only signed versions, at times the customer approves. Customers can pin a version during cutover.
- **Teardown:** at project end, the audit pack and reconciliation evidence are exported to the customer, then the Terraform module destroys the VM. The licence key expires.

### 5.2 Protecting our IP

- **The valuable parts never ship.** Prompts, agent logic, the mapping library and the recommenders run only in the Brain.
- **The shipped Runtime is compiled.** Python modules are compiled with Cython, and images are signed and contain no source.
- **Licence key:** tied to the customer and project, with an expiry date. The Runtime checks it with the Brain at start-up and daily, and keeps working for a short grace period if the Brain is unreachable.
- **Contract:** the licence agreement bans reverse engineering and redistribution. Code on a customer's machine can never be fully hidden, so contracts carry most of the protection for the Runtime part.

### 5.3 Development cost: keep it near zero

| Item | Choice | Monthly cost |
|---|---|---|
| Development environment | Docker Compose on a laptop: Runtime and Brain locally, Postgres, MinIO, Keycloak, Oracle Database Free container, synthetic ECC and Oracle EBS data | $0 |
| Source control, CI, image registry | GitHub (private repo), GitHub Actions free minutes, GitHub Container Registry | $0–5 |
| LLM during development | Pay-as-you-go API, with a small model for routine tests and caching of repeated prompts | ~$20–100 |
| Brain hosting before the first customer | Not needed. Run it locally. Deploy to serverless only for demos. | $0 |
| Demo environment | Brain on serverless containers scaling to zero, plus a free-tier serverless Postgres. Runtime VM started only for demos, then stopped. | ~$0–30 |
| SAP sandbox | Only when testing real RFC: a temporary SAP trial or customer sandbox | $0 until needed |

**Total during development: about $20–150 a month**, mostly LLM usage.

### 5.4 Cost per customer deployment (USD, rough estimates, December 2026)

| Item | Who pays | Monthly |
|---|---|---|
| Runtime VM (8 vCPU, 32 GB), disk, bucket, backups | Customer, in their cloud account | ~$250–500 |
| LLM usage during an active migration | Us, billed to the customer at cost + margin | ~$50–300 |
| Share of Brain hosting (serverless, scales with use) | Us | ~$10–50 |

- **Our fixed cost once customers are live:** about $50–200 a month for the Brain in total, plus LLM usage, which we pass through.
- **Comparison:** the original Azure-per-customer design cost about $800–1,400 a month per customer, mostly on our bill.

### 5.5 Shared platform (optional, later)

For free trials and demos, a single shared Runtime with synthetic data can run beside the Brain. It holds no customer data, so tenant isolation stays simple.

---

## 6. Security

### Identity and access

- **Users** sign in to their Runtime through Keycloak, federated to the customer's SSO. The app roles are `Viewer`, `Operator`, `Approver` and `Admin`. Production approvals need step-up MFA.
- **Runtime ↔ Brain:** mutual TLS with a per-Runtime certificate, plus the licence key. A Brain request is accepted only on a session that the Runtime opened.
- **SAP and Oracle credentials** stay in the Runtime's local secret store. The SAP extraction user is read-only. A separate user writes to the S/4 staging tables.

### Data that crosses to the Brain

| Sent to the Brain | Never sent |
|---|---|
| Table and field metadata, code lists such as payment terms and units of measure, profiling statistics, up to 20 masked sample rows per request (off in metadata-only mode), the user's chat messages, row counts | Full datasets, unmasked personal data, credentials, approval keys, files in object storage |

- **PII masking** happens in the Runtime before anything is sent. It is configurable per field (names, bank details, tax IDs, emails, phone numbers).
- The Brain keeps samples only in memory for the request. Logs are scrubbed.
- LLM providers are used under API terms with **no training on our data**. We can pin the LLM region (EU or US) per customer.
- Every payload sent to the Brain is logged in the Runtime's audit log, so customers can see exactly what left their environment.

### Network

- **Runtime:** no inbound internet exposure. The web UI is reachable on the customer's network or VPN only. Outbound traffic is limited to the Brain and the release channel.
- **Brain:** HTTPS only, behind the cloud provider's managed TLS. Admin access is through the cloud console with MFA.

### LLM-specific controls

- The LLM never holds credentials and never reaches customer systems. Its tool calls go to the Runtime, which checks each one against a schema and local policy before running it.
- **The approval gate is local and enforced in code** (§3.4).
- **Prompt-injection defence:** sample values and metadata are wrapped as data, not instructions, and checked by an injection classifier. Tools are exposed only at the step that needs them. A red-team prompt set runs in CI.

### Data protection and audit

- Disk encryption on the Runtime VM, plus encrypted backups to the customer's bucket.
- The Runtime audit log is append-only and hash-chained, and it is exported to the customer's bucket with object lock. It covers approvals (who, when, fingerprint, MFA claim) and every payload sent to the Brain.
- **Compliance:** because customer data stays in the customer's account, security reviews focus on the Brain and on what crosses to it. SOC 2 for the Brain becomes relevant once enterprise deals start (§8).

---

## 7. DevOps

- **Repository layout:** one monorepo.
- **CI (GitHub Actions):** lint, unit tests, transform tests on synthetic ECC and Oracle EBS data, agent and recommender evals, Cython build of the Runtime, image signing (cosign) and scanning (Trivy).
- **Releases:**
  - Runtime images go to a private registry, pulled with the licence key.
  - The Brain deploys to serverless containers from `main`.
  - Terraform modules for Google Cloud, AWS and Azure are versioned with each release.
- **Environments:**
  - `dev`: Docker Compose on a laptop.
  - `demo`: Brain on serverless containers, and a Runtime VM started on demand.
  - `prod`: Brain, plus one Runtime per customer.

### Mapping to repository folders

| Folder | Contents | Ships to customers? |
|---|---|---|
| `web/` | React chat UI, dashboard, review grids | yes (built bundle) |
| `api/` | Runtime API: tool executor, approval service, licence check | yes (compiled) |
| `connectors/` | ECC (RFC), Oracle EBS and S/4 staging readers and writers, grant verification | yes (compiled) |
| `pipelines/` | Pipeline runner and dependency graph | yes (compiled) |
| `transforms/` | Spec engine, profiler, dedupe matcher, validation | yes (compiled) |
| `brain/` | Agent, prompts, mapping library, recommenders, LLM gateway, licence service | **no, Brain only** |
| `agent/` | Agent Framework workflow and tool schemas (used by `brain/`) | **no, Brain only** |
| `infra/` | Docker Compose, Terraform modules per cloud | yes (modules) |
| `tests/` | Unit, integration and eval suites, synthetic data | no |

---

## 8. Open questions for PB

### Decided

- **Deployment (2026-12-21):** a hybrid model. A dedicated Runtime runs in each customer's own cloud account, and the IBEX Brain is hosted by us and holds the IP (§2, §5).
- **Cost principle:** near-zero development cost, with per-customer costs mostly billed to the customer (§5.3, §5.4).
- **Use case:** migration into S/4HANA from SAP ECC and other ERPs.
- **MVP sources:** SAP ECC and Oracle E-Business Suite.
- **MVP objects:** Business Partner (customer and supplier) and Material (§4a.4).
- **SAP extraction:** table reads over RFC, with no ODP. Direct database reads only with a confirmed full-use licence.

### Still open

1. **Default LLM provider for the Brain.** Claude, Azure OpenAI or OpenAI? Claude is also available on Vertex AI, Bedrock and Foundry, if a customer later wants calls to go through their own cloud.
2. **Where to host the Brain.** Google Cloud Run, Azure Container Apps or AWS App Runner? All three scale to zero. Pick whichever cloud you have credits or a relationship with. In which region (EU, US)?
3. **Who installs the Runtime?** Does the customer run our Terraform themselves, or do we install it with temporary access?
4. **Metadata-only mode.** Should it be the default for cautious customers, accepting less accurate recommendations?
5. **Approvals.** Self-approval in non-production? A four-eyes rule for production?
6. **SAP NetWeaver RFC SDK.** OK for customers to supply it under their SAP licence?
7. **S/4 access.** Mostly on-premise or private cloud (staging tables), or RISE (upload files)?
8. **Pricing model.** Per project, per object or per record? Whatever we choose decides what the licence key and metering need to track.
9. **Transform authoring.** Is a declarative spec acceptable for the MVP?

---

## 9. Proposed build order

Everything up to step 7 runs on a laptop at near-zero cost.

1. **Skeleton:** Docker Compose with the Runtime (FastAPI, Postgres, MinIO, Keycloak, Caddy, React chat) and the Brain (FastAPI and Agent Framework, behind the LLM gateway), communicating over the Runtime → Brain API.
2. **Synthetic source data:** ECC and Oracle EBS fixtures for Business Partner and Material, with planted duplicates and quality problems. Oracle Database Free container for realistic Oracle reads.
3. **Plan and preview:** metadata discovery, declarative plan, transform engine and preview grid.
4. **Intelligence layer (§4b):** profiler (Runtime), mapping and rule recommenders with a starter mapping library (Brain), local dedupe with a review queue, impact simulator, and spec editing in chat, the UI and Excel.
5. **Approval gate:** local key, signed grants, verification in the Connector, and end-to-end tests for approved, rejected and stale approvals.
6. **Connector:** Oracle EBS reader (against Oracle Free), ECC RFC reader (needs an SAP sandbox, so this is the first point with SAP cost), and S/4 staging writer.
7. **Dashboard and reconciliation:** migration object graph, xref tables, dashboard, counts and checksums.
8. **Packaging:** Cython build, signed images, licence service, Terraform module for the first customer's cloud, update channel and health summaries. Deploy the Brain to serverless containers.
9. **First customer deployment.**
10. **Hardening:** PII masking tests, injection defences, backup and restore drills, and the SOC 2 groundwork for the Brain.
