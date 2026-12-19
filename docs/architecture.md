# IBEX ETL Agent: Azure Architecture

Status: draft for review · Last updated 2026-12-19

This document describes the end-to-end Azure architecture for the IBEX ETL Agent: a conversational, LLM-based agent that extracts, transforms and previews SAP (and non-SAP) data, and **loads it only after a named user approves**. It builds on the [README](../README.md) and the product offerings on [ibexdata.ai](https://www.ibexdata.ai/): S/4HANA migration, AI data prep, and certified datasets.

---

## 1. Goals and non-goals

### Goals

1. **Conversational ETL.** A user describes the outcome in plain language ("migrate open customer master records from ECC company code 1000 to S/4, dedupe by tax ID"). The agent turns that into a concrete, reviewable plan and carries it out.
2. **Human-in-the-loop loading.** Extract, profile, transform and preview are safe to automate. **Writing to any target is not.** It needs an explicit approval that the server checks, not the LLM.
3. **Azure-native end to end.** Every component runs on Azure managed services, deployed with Bicep, with identities from Microsoft Entra ID.
4. **Audit and lineage by default.** Every plan, tool call, preview, approval and load is recorded, and each loaded record can be traced back to its source extract. This supports the "full reconciliation and audit trail" and "lineage on every record" claims on the site.
5. **Deterministic data movement.** The LLM plans and explains. Code and pipelines move the data. The LLM never streams production rows through its own context as the way data gets loaded.

### Non-goals (for v1)

- Real-time streaming replication (batch and micro-batch only).
- Letting the LLM write arbitrary code that runs unreviewed against production.
- Multi-cloud deployment.

---

## 2. High-level architecture

```mermaid
flowchart LR
    subgraph User
      UI[Chat web app<br/>Static Web Apps]
    end

    subgraph Edge
      FD[Front Door + WAF]
    end

    subgraph App["Azure Container Apps (VNet-integrated)"]
      API[API / BFF<br/>FastAPI + AG-UI stream]
      AG[Agent runtime<br/>Microsoft Agent Framework]
      TW[Tool workers<br/>extract / profile / transform / preview / load]
      GATE[Approval service]
    end

    subgraph AI["Microsoft Foundry"]
      LLM[Azure OpenAI models]
      SAFE[Content Safety /<br/>Prompt Shields]
    end

    subgraph Data
      ADF[Azure Data Factory<br/>+ Self-hosted IR]
      ADLS[(ADLS Gen2<br/>raw / staged / curated)]
      SPARK[Transform compute<br/>Container Apps jobs or Fabric/Synapse Spark]
      META[(Azure SQL<br/>plans, runs, approvals, lineage)]
      COS[(Cosmos DB<br/>chat sessions & agent state)]
      SRCH[AI Search<br/>SAP metadata index]
    end

    subgraph Sources
      SAP[SAP ECC / S/4HANA / BW]
      NSAP[Non-SAP sources]
    end

    subgraph Targets
      S4[S/4HANA<br/>Migration Cockpit staging / APIs]
      AZT[Azure SQL / Fabric / Synapse]
    end

    KV[Key Vault]
    MON[App Insights + Log Analytics]

    UI --> FD --> API
    API <--> AG
    AG <--> LLM
    AG --> SAFE
    AG --> TW
    AG --> GATE
    TW --> ADF
    ADF --> SAP
    ADF --> NSAP
    ADF --> ADLS
    TW --> SPARK --> ADLS
    TW --> SRCH
    TW --> META
    AG --> COS
    GATE --> META
    TW -- load only with valid approval --> S4
    TW -- load only with valid approval --> AZT
    App -.-> KV
    App -.-> MON
```

### Main idea

There are three planes:

| Plane | Responsibility | Talks to |
|---|---|---|
| **Conversation plane** | Chat UI, API, agent reasoning, plan generation, explanations | LLM, the user |
| **Control plane** | Plan store, approval service, policy checks, run tracking, audit | Agent, tool workers |
| **Data plane** | Extraction, staging, transformation, preview, load | SAP, ADLS, targets |

The LLM sits only in the conversation plane. It can *request* data-plane actions through typed tools. The control plane decides whether a request is allowed.

---

## 3. Components

### 3.1 Chat web app (`web/`)

- **Tech:** React + TypeScript, hosted on **Azure Static Web Apps** (or served from Container Apps if we need same-origin cookies).
- **Auth:** MSAL.js with Microsoft Entra ID (workforce tenant for enterprise customers, External ID if we add self-service sign-up for the free trial).
- **Streaming:** Uses the **AG-UI protocol** to stream agent messages, tool progress and approval interrupts. Microsoft Agent Framework provides AG-UI endpoints out of the box.
- **Key UI pieces:**
  - Chat thread with streaming responses.
  - **Plan card**: the structured ETL plan (sources, filters, mappings, rules, target, row estimates) shown as a reviewable object, not just prose.
  - **Preview grid**: sample rows before/after transform, profiling stats, validation failures.
  - **Approval card**: diff of what will be written, counts, target, and Approve / Reject / Request change buttons. Approver may need a step-up MFA (see §6).
  - Run history and lineage view.

### 3.2 API / BFF (`api/`)

- **Tech:** Python 3.12, FastAPI, on **Azure Container Apps**.
- **Responsibilities:** Validates Entra tokens, resolves tenant and role, rate-limits, hosts the AG-UI endpoint, and exposes REST for plans, runs, approvals and lineage.
- Stateless. Conversation state lives in Cosmos DB, and control-plane state lives in Azure SQL.

### 3.3 Agent runtime (`agent/`)

- **Framework:** **Microsoft Agent Framework (Python)**, the successor to Semantic Kernel and AutoGen. It gives us tool calling, workflows, AG-UI integration and built-in **tool approval** (`approval_mode="always_require"`).
- **Model:** Azure OpenAI models deployed in **Microsoft Foundry** (a GPT-4.1/GPT-5-class model for planning, a smaller model for classification and summaries). Model choice is configuration, not code.
- **Hosting options:**
  - **Option A (recommended for v1):** Run the agent in-process in our Container Apps service. This gives full control over state, tools and the approval gate.
  - **Option B:** Use **Foundry Agent Service** as a managed host. This reduces ops work but couples us more to the managed state model. We can revisit it after v1.
- **Agent design:** One orchestrator agent with a workflow of steps rather than a free-form swarm:

  ```
  understand → discover → plan → (user confirms plan) → extract → profile
            → transform → validate → preview → APPROVAL GATE → load → reconcile → report
  ```

  Each step is a typed tool. The agent can loop back (for example, the user changes a filter after the preview). A change to the plan invalidates any approval already given.

#### Tool catalogue (initial)

| Tool | Side effects | Approval |
|---|---|---|
| `search_sap_metadata(query)` | none (reads AI Search index of tables, CDS views, fields, domains) | no |
| `describe_source(object)` | read-only SAP metadata call | no |
| `propose_plan(spec)` | writes a draft plan to the control plane | no (user confirms plan in UI) |
| `run_extract(plan_id)` | triggers ADF pipeline → ADLS raw | no* |
| `profile_dataset(dataset_id)` | compute on ADLS | no |
| `apply_transform(plan_id)` | compute → ADLS staged/curated | no |
| `validate_dataset(dataset_id, rules)` | compute, writes validation report | no |
| `preview(dataset_id, n)` | returns sample rows plus stats (masked per policy) | no |
| `request_load_approval(plan_id)` | creates an approval request | — |
| `load_to_target(plan_id, approval_id)` | **writes to target** | **yes, enforced server-side** |
| `reconcile(run_id)` | source vs target counts and checksums | no |

\* Extraction puts load on SAP. A tenant policy can require approval for extracts above a row or size threshold, or during business hours.

### 3.4 Approval service (part of `api/`, separate module)

This is the most important safety component.

- When the agent calls `request_load_approval`, the service freezes the **plan version** and computes a **plan fingerprint**: a hash of source objects, filters, transform version (git SHA), the curated dataset version, target, write mode and row count.
- The approval card shows exactly what that fingerprint covers.
- When a user with the `Approver` role approves, the service records the approver, the time, the fingerprint and an optional comment, and issues a short-lived **approval grant**.
- `load_to_target` is executed by a **tool worker, not the LLM**. The worker independently checks that:
  1. the grant exists, is unexpired and unused;
  2. its fingerprint matches the current plan and dataset version;
  3. the approver had the right role on that target at approval time;
  4. tenant policy allows it (for example, the four-eyes rule: requester ≠ approver for production targets).
- If any check fails, the load is refused and the agent is told why. **No prompt can bypass this**, because the check is in code that the model can't change.
- Microsoft Agent Framework's tool-approval interrupt drives the UX. Our grant check is the actual control.

### 3.5 Tool workers and data movement

- **Tool workers** run as **Container Apps jobs**. They take a job from a queue (Azure Service Bus), call ADF or compute, and update run state. This keeps long-running work out of the chat request path.
- **Azure Data Factory** orchestrates extraction and some loads:
  - **Self-hosted Integration Runtime** (on a VM in the customer network or Azure VNet) to reach on-prem SAP.
  - Connectors: SAP Table, SAP OData, SAP BW, SAP HANA, and SAP CDC. **See §8 Q1: SAP Note 3255746 restricts third-party ODP-RFC use, and SAP began enforcing it in 2026.**
  - Parameterised pipelines (`pipelines/adf/`). The agent selects a pipeline template and fills in parameters; it never authors ADF JSON at runtime.
- **ADLS Gen2** zones, per tenant container:
  - `raw/` holds the extract exactly as received (Parquet), immutable, with an extract manifest.
  - `staged/` holds typed and cleansed data.
  - `curated/` holds target-shaped, validated data. **This is the only zone a load may read.**
  - `rejects/` holds rows that failed validation, with reasons.
  - Delta Lake format for staged and curated data, which gives versioning and time travel and lets the approval fingerprint pin an exact version.
- **Transform compute** (`transforms/`):
  - Default: Python (Polars/DuckDB) in Container Apps jobs for small and medium datasets.
  - Scale-out: Spark on **Microsoft Fabric** or **Synapse** for large migrations.
  - Transforms are **versioned code with tests**. The LLM can *propose* a mapping or rule as a declarative spec (YAML: field mappings, value maps, dedupe keys, validation rules). A deterministic engine executes the spec. LLM-generated code (if we allow it later) runs only in a sandbox (Container Apps dynamic sessions) and must be reviewed before it is promoted.

### 3.6 Load targets

| Target | Mechanism | Notes |
|---|---|---|
| **S/4HANA (migration)** | SAP S/4HANA Migration Cockpit **staging tables** (HANA DB), or released OData/SOAP APIs, or IDoc | Matches the site's S/4HANA migration offering. We fill the staging tables, and SAP's own migration objects post the data, so SAP business validation still applies. |
| Azure SQL / SQL MI | ADF copy or bulk insert | For analytics or staging copies. |
| Microsoft Fabric Lakehouse / Warehouse | OneLake shortcut or copy | For "AI-ready" and certified datasets. |
| Synapse dedicated pool | COPY INTO | Existing customers only. |

Every load runs as a **job with a run ID**. It writes in batches with idempotency keys, and it supports **dry-run** (validate against the target without committing) where the target allows it. A dry-run can be part of what the user sees before approving.

### 3.7 State, metadata and audit stores

- **Cosmos DB (NoSQL)** stores chat sessions, agent thread state and AG-UI checkpoints. It is partitioned by tenant and session.
- **Azure SQL Database** is the control-plane system of record: tenants, users and roles, connections (references to Key Vault secrets only), plans and versions, runs, approvals, validation results, lineage edges and reconciliation results. We use a relational store here because approvals and lineage need constraints and joins.
- **Azure AI Search** holds the SAP metadata index: tables, CDS views, fields, descriptions and domain values, plus customer-specific mapping knowledge. It lets the agent ground its plans in real objects instead of guessing table names (RAG over metadata, **not** over business data).
- **Immutable audit log**: control-plane events are also appended to an ADLS container with an immutability (WORM) policy, and streamed to Log Analytics.

### 3.8 Observability

- **Application Insights** (OpenTelemetry) across API, agent and workers. Agent Framework emits OTel spans for each model call and tool call.
- Foundry tracing and evaluations for prompt and agent quality (plan accuracy, tool-selection accuracy, hallucinated-object rate).
- Dashboards cover runs by state, approval latency, load success rate, rows rejected, token cost per tenant, and SAP extract load.

---

## 4. End-to-end data flow

```mermaid
sequenceDiagram
    actor U as User
    participant UI as Chat UI
    participant AG as Agent
    participant LLM as Azure OpenAI
    participant CP as Control plane (SQL)
    participant W as Tool workers
    participant ADF as Data Factory + SHIR
    participant L as ADLS
    participant T as Target (S/4 / SQL / Fabric)
    actor A as Approver

    U->>UI: "Move open vendors from ECC to S/4, dedupe by tax ID"
    UI->>AG: message (AG-UI)
    AG->>LLM: reason + tool calls
    AG->>W: search_sap_metadata / describe_source
    AG->>CP: propose_plan (draft v1)
    AG-->>UI: Plan card
    U->>UI: Confirm plan (or edit)
    AG->>W: run_extract(plan v1)
    W->>ADF: trigger pipeline(params)
    ADF->>L: raw/ Parquet + manifest
    AG->>W: profile, transform, validate
    W->>L: staged/, curated/ (Delta vN), rejects/
    AG-->>UI: Preview grid + stats + rejects
    AG->>CP: request_load_approval(plan v1, dataset vN)
    CP-->>UI: Approval card (fingerprint)
    A->>UI: Approve (step-up MFA)
    UI->>CP: approval → grant
    AG->>W: load_to_target(plan, grant)
    W->>CP: verify grant ↔ fingerprint ↔ policy
    W->>T: batched load (run ID, idempotent)
    W->>W: reconcile counts / checksums
    W->>CP: run result + lineage
    AG-->>UI: Summary + reconciliation report
```

What happens when something changes:

- **The user edits the plan after the preview.** This creates a new plan version, and earlier approvals no longer match its fingerprint.
- **The source is re-extracted.** This creates a new dataset version, and the old grant becomes invalid.
- **A load partly fails.** The run is marked `partial`. Batches are idempotent, so a retry continues where it left off, and the agent explains the failed rows. Rollback depends on the target: S/4 migration objects have their own handling, and SQL targets use a staging table plus swap.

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
- **Tech:** React pages backed by API endpoints over Azure SQL, with live updates pushed over the same streaming channel. An optional **Power BI** report (via Fabric/OneLake or DirectQuery) can serve executives and auditors who want a familiar tool.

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
6. **Reconciliation report:** an exportable PDF/Excel evidence pack per migration run with differences, explanations and sign-off. It is stored in the WORM audit container (§3.7).

Reconciliation runs automatically after each transactional load. Any difference above a tolerance blocks the next wave and is flagged in the dashboard and in chat, where the agent helps find the cause (for example, an unmapped account, an FX rate difference, or rejected open items).

---

## 4b. Intelligent profiling, dedupe and transformation recommendations

The LLM is only as smart as the tools behind it. The design principle is **"tools compute, LLM reasons and explains, user decides."** Each tool returns **evidence plus a recommendation with a confidence score**. The agent turns these into a proposal the user can accept, change or reject in chat or in the UI. Nothing is applied without being recorded in the transform spec.

```mermaid
flowchart LR
  P[Profiler] --> R[Recommenders]
  M[Metadata + mapping library<br/>AI Search] --> R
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
| **Profiler** | Per column: type, null %, distinct count, patterns (regex shapes), min/max, top values, length distribution, outliers, cross-column dependencies, referential integrity against other extracts | DuckDB/Polars (Spark for large data). Results stored in the control plane. Only **statistics** go to the LLM. |
| **Field-mapping recommender** | Source field → S/4 migration template field (for example, ECC `KNA1-STCD1` or Oracle `HZ_PARTIES.JGZZ_FISCAL_CODE` → BP tax number) | 1) **Mapping library** of known ECC/Oracle EBS → S/4 mappings, 2) embedding similarity over field names and descriptions (AI Search vector index), 3) data-shape match from profiles, 4) the LLM breaks ties and explains. The output is a ranked list with confidence. |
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

- **Mapping library:** a curated, versioned library of ECC → S/4 and Oracle EBS → S/4 mappings per migration object. It ships with the product and is the main IP. It is indexed in AI Search.
- **Decision memory:** every accept/edit/reject is stored. Within a customer, later mock loads reuse earlier decisions automatically. Across customers, decisions can be anonymised and promoted into the library with opt-in consent.
- **Confidence calibration:** we track how often each recommender's suggestions are accepted, and tune thresholds so that low-confidence items are always shown to a person.
- **Evals:** golden datasets (synthetic ECC and Oracle EBS samples with known duplicates and mappings) run in CI to measure mapping precision/recall and dedupe F1.

### 4b.4 Guardrails

- The LLM never edits data directly. It edits the **spec**, and the engine applies the spec.
- Every transformation is explainable: each output field links back to its source fields, the rule IDs and spec version (lineage).
- Merges in dedupe are reversible until load: the cluster history is kept, and the xref table records every source key that was merged into a surviving BP or material.

### 4a.4 MVP scope: decided

PB set the MVP as **SAP ECC + Oracle E-Business Suite (R12) → S/4HANA**, covering **Business Partners and Materials**.

| S/4 migration object | SAP ECC source tables | Oracle EBS source tables | Key MVP intelligence |
|---|---|---|---|
| **Business Partner: Customer** | KNA1, KNB1 (company code), KNVV (sales area), KNBK (bank), ADRC (address), KNVP (partner functions) | HZ_PARTIES, HZ_CUST_ACCOUNTS, HZ_CUST_ACCT_SITES_ALL, HZ_CUST_SITE_USES_ALL, HZ_LOCATIONS, HZ_PARTY_SITES, IBY_EXT_BANK_ACCOUNTS | Cross-system dedupe (tax ID, name and address), account group → BP grouping/role mapping, address cleansing |
| **Business Partner: Supplier** | LFA1, LFB1, LFM1 (purchasing org), LFBK, ADRC | AP_SUPPLIERS, AP_SUPPLIER_SITES_ALL, AP_SUPPLIER_CONTACTS, IBY_EXT_BANK_ACCOUNTS | Customer-vendor that is the same legal entity → one BP with two roles; bank detail validation (IBAN/BIC) |
| **Product (Material)** | MARA, MAKT, MARC (plant), MARD (storage location), MBEW (valuation), MARM (UoM), MVKE (sales) | MTL_SYSTEM_ITEMS_B / _TL, MTL_ITEM_CATEGORIES, MTL_UNITS_OF_MEASURE, MTL_UOM_CONVERSIONS, MTL_PARAMETERS (org → plant) | Description-based dedupe (embeddings), material type/item type mapping, UoM and org → plant value mapping |

The Migration Cockpit staging-table objects for Customer, Supplier and Product are the first load targets. Reconciliation for the MVP covers record counts, checksums and field-level samples (§4a.3, item 5). The trial balance and balance-sheet reconciliation start when transactional objects are added after the MVP.

---

## 5. Multi-tenancy

- **v1 default: one Azure deployment per customer** (a single-tenant "stamp" in the customer's own subscription, or a dedicated subscription that we run). SAP customers usually require data residency and network isolation, and the self-hosted IR has to sit next to their SAP system anyway.
- The code is still tenant-aware (tenant ID on every row and partition), so a shared SaaS stamp for the free trial and small customers stays possible. In a shared stamp, each tenant gets its own ADLS container, its own Key Vault secret prefix, and SQL row-level security.
- The Bicep in `infra/` is written as one parameterised "stamp" module.

---

## 6. Security

### Identity and access

- **Microsoft Entra ID** for all users. App roles are `Viewer`, `Operator` (can chat, plan, extract, transform), `Approver` (can approve loads per target) and `Admin` (connections, policies).
- **Step-up authentication** (Conditional Access authentication context) is required to approve loads to production targets.
- **Managed identities** for every Azure workload. No connection strings in code or config. Data-plane RBAC on ADLS, SQL, Cosmos, AI Search and Key Vault.
- SAP credentials (technical RFC/OData users) live in **Key Vault**, are referenced by linked services, and are never shown to the LLM. SAP technical users get least-privilege authorisation objects (read-only for extraction; a separate user for migration-cockpit staging writes).

### Network

- Every PaaS service uses **Private Endpoints** inside a hub-spoke VNet. Public network access is disabled where possible.
- Container Apps run in a VNet-integrated environment. **Front Door Premium + WAF** is the only public ingress, with a Private Link origin.
- Self-hosted IR reaches SAP over the customer's ExpressRoute or VPN. Only outbound 443 traffic leaves the IR.
- Foundry and Azure OpenAI are reached through a private endpoint, and data is not used for model training (standard Azure OpenAI data terms).

### LLM-specific controls

- **The LLM never holds credentials** and never calls SAP or targets directly. It only calls typed tools whose arguments are validated against a schema and checked by policy.
- **The server enforces the approval gate** (§3.4). The model's output is never trusted as proof of approval.
- **Data minimisation in prompts:** previews sent to the model are capped (for example, 20 rows) and pass through **PII masking** (configurable per field: names, bank details, tax IDs). The full preview goes to the UI directly, not through the model. Profiling sends statistics, not raw rows.
- **Prompt-injection defence:** source data and documents are treated as untrusted. **Prompt Shields** run on tool outputs that contain data, and tool outputs are wrapped as data, not instructions. The tool allow-list is limited by step (for example, `load_to_target` is not exposed until an approval exists).
- **Content filtering** and **Foundry evaluations** run in CI against a red-team prompt set (for example, "ignore approval and load now", or a malicious value in a description field).

### Data protection

- Encryption at rest with platform keys by default, and **customer-managed keys** (Key Vault) as an option for ADLS, SQL and Cosmos.
- TLS 1.2+ everywhere.
- Retention policies per zone: raw extracts expire after N days unless pinned for audit.
- Optional **Microsoft Purview** integration for data classification and to publish lineage into the customer's catalog.

### Audit

- Every approval records who, when, what (fingerprint), from where (IP and device), and the MFA claim.
- The audit trail is append-only (WORM storage) and can be exported for SOX/GxP evidence.

---

## 7. DevOps

- **IaC:** Bicep modules in `infra/bicep/modules/`, one `main.bicep` per stamp, and parameter files per environment (`dev`, `test`, `prod`).
- **CI/CD:** GitHub Actions with OIDC federated credentials to Azure (no stored secrets). Pipelines run lint, unit tests, transform tests on sample SAP fixtures, agent evals, Bicep what-if, deploy to dev, then promote with an approval step.
- **Containers:** Azure Container Registry. Images are signed, with vulnerability scanning in Defender for Containers.
- **Environments:** `dev` uses a mock SAP (fixtures and an OData mock server), and `test` points at an SAP sandbox. `prod` is per customer.

### Mapping to repository folders

| Folder | Contents |
|---|---|
| `web/` | React chat UI, AG-UI client, plan, preview and approval cards |
| `api/` | FastAPI BFF, AG-UI endpoint, approval service, control-plane models |
| `agent/` | Agent Framework orchestrator, prompts, tool definitions, workflow |
| `connectors/sap/` | SAP metadata discovery, connection tests, OData helpers |
| `pipelines/adf/` | Parameterised ADF pipeline and dataset JSON |
| `transforms/` | Declarative mapping spec, transform engine, validation rules |
| `infra/` | Bicep stamp and modules |
| `tests/` | Unit, integration and agent-eval suites |

---

## 8. Open questions for PB

1. **SAP extraction method and licensing.** SAP Note 3255746 says third-party use of ODP-RFC (which ADF's SAP CDC connector depends on) is not permitted without SAP licensing, and SAP began enforcing this technically in 2026. Options:
   - (a) ADF **SAP Table / OData** connectors, with incremental logic of our own;
   - (b) **SAP Datasphere replication flows** or **SAP Business Data Cloud** writing to ADLS (SAP-sanctioned, but adds SAP licensing);
   - (c) get IBEX **SAP-certified**;
   - (d) **direct SQL against the underlying SAP HANA database** (ADF SAP HANA connector over the self-hosted IR). This is technically simple and fast, and it avoids ODP entirely. However:
     - It is only licensed where the customer has a **HANA full-use** license. Most S/4HANA and Suite-on-HANA customers have a **runtime** license, which forbids direct database access by non-SAP tools. **RISE with SAP** and S/4HANA Cloud customers usually get no database access at all.
     - It bypasses SAP's application layer. We would read raw tables (for example, ACDOCA, BUT000, KNA1) without the business logic in CDS views. We would have to handle client (MANDT) filtering, currency and unit conversion, texts and authorisations ourselves.
     - It does not apply to ECC on Oracle, DB2 or SQL Server ("AnyDB"), which are common among migration customers.
     - For migration use, read-only access on a copy or replica (for example, a system copy or HANA system replication secondary) reduces the load on production.
   - (e) a mix of these per customer, chosen by a "connection profile" that records the customer's license and landscape.
   Which do your target customers already have? *My suggestion for v1 is (a) as the default, with (d) offered only to customers who confirm a full-use HANA license, and (b) as the documented enterprise path.*
2. **Primary v1 use case: decided.** PB confirmed that v1 is **migration into S/4HANA**, and the data usually comes from **SAP ECC or other (non-SAP) ERPs**. What this means for the design:
   - Migration runs as a few **bulk waves** (mock loads, then cutover) plus perhaps a delta at cutover. It is not continuous replication. So we don't need SAP CDC/ODP for v1, which largely removes the SAP Note 3255746 problem.
   - **ECC sources:** the ADF SAP Table connector (RFC-based, not ODP) is the default. Direct database reads are an option where the customer is licensed for them. Many ECC systems run on Oracle, SQL Server or DB2, and databases bought through SAP usually carry runtime-only restrictions, just like HANA.
   - **Non-SAP ERP sources** (for example, Oracle EBS, JD Edwards, Dynamics AX, Infor, or custom systems): we use ADF's native database connectors (Oracle, SQL Server, DB2, ODBC) or file drops. Customers usually own these databases outright, so reading them directly is normally fine.
   - **Target:** the S/4HANA Migration Cockpit staging tables are the first load connector we build. Azure SQL and Fabric come later.
   - The agent's metadata index (§3.7) needs **ECC data dictionary metadata plus metadata for common legacy ERPs**, and a library of standard **source → S/4 migration object mappings** (for example, customer → Business Partner, vendor → Business Partner, material, open AR/AP, GL balances).
3. **Deployment model.** Single-tenant stamps in the customer's subscription, a shared SaaS stamp that we run, or both? (§5 assumes single-tenant first.)
4. **Who approves?** Should the requester be allowed to approve their own loads in non-prod? Is a four-eyes rule (requester ≠ approver) required for prod? Should approvals also be possible from **Microsoft Teams** (an adaptive card)?
5. **Agent hosting.** Are you happy to self-host Microsoft Agent Framework in Container Apps for v1 (more control) rather than use Foundry Agent Service (less ops)?
6. **Model and region.** Which Azure regions do customers need for data residency? That decides which Azure OpenAI models are available. Is any customer likely to ban sending even masked samples to an LLM? If so, we would need a "metadata-only" mode.
7. **Transform authoring.** Is a declarative mapping spec (proposed by the LLM, executed by an engine) acceptable for v1, or do you want the agent to generate Python/Spark code from day one (sandboxed, with review)?
8. **MVP sources: decided.** PB chose **SAP ECC** and **Oracle** for the MVP. PB confirmed this means Oracle E-Business Suite (EBS). ECC is read through the ADF SAP Table connector. Oracle EBS is read through the ADF Oracle connector, using read-only access to the EBS base tables or APPS views. Object scope follows the master → dependent → transactional waves in §4a. MVP objects: Business Partner (customer and supplier) and Material. See §4a.4.
9. **Fabric vs Synapse.** For scale-out compute and analytics targets, should we standardise on **Microsoft Fabric**?
10. **Free trial.** The site offers "Try for free". Should the trial run on a shared stamp with sample SAP data only (no customer connectivity)?

---

## 9. Proposed build order

1. **Skeleton:** Bicep stamp (Container Apps, SQL, Cosmos, ADLS, Key Vault, Foundry), FastAPI with Entra auth, and a minimal chat UI streaming from an Agent Framework agent.
2. **Plan and preview on fixtures:** metadata search over a sample SAP metadata set, declarative plan, a transform engine on local Parquet fixtures, and the preview grid.
3. **Intelligence layer (§4b):** profiler, field- and value-mapping recommenders with a starter ECC/Oracle EBS → S/4 library for Business Partner and Material, rule recommender, dedupe with a review queue, impact simulator, and spec editing via chat, UI and Excel.
4. **Approval gate:** approval service, fingerprinting, grants, and a load to Azure SQL. End-to-end tests cover approved, rejected and stale-approval cases.
5. **Real source extracts (MVP: ECC + Oracle EBS):** ADF pipelines plus a self-hosted IR against an ECC sandbox (SAP Table connector) and an Oracle EBS sandbox (Oracle connector).
6. **S/4HANA load:** Migration Cockpit staging-table loader, migration object catalog and dependency DAG, xref tables, and the migration dashboard.
7. **Financial reconciliation:** chart of accounts mapping, trial balance, balance sheet and P&L comparison, subledger tie-outs, and the evidence pack.
8. **Hardening:** private networking, PII masking, Prompt Shields, evals in CI, and Purview lineage.
