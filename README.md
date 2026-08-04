# CIR-RAG — Incident Reporting Chat over PostgreSQL

A web-based chat application that answers natural-language questions about **Critical Incident Report (CIR)** data held in PostgreSQL. A user asks a question, an LLM agent plans and executes SQL and/or semantic searches against the incident tables, and a second agent turns the results into an answer (with optional Plotly charts).

- **Backend:** Python 3.12 + FastAPI, SQLAlchemy (async), pgvector
- **Frontend:** React + TypeScript (Vite, FluentUI), compiled into the backend's static directory
- **Models:** Azure OpenAI (default), with OpenAI.com / Ollama / GitHub Models supported for local work
- **Hosting:** Azure Container Apps + Azure Database for PostgreSQL Flexible Server, deployed with the Azure Developer CLI (`azd`)

> This project began as the Microsoft sample [`Azure-Samples/rag-postgres-openai-python`](https://github.com/Azure-Samples/rag-postgres-openai-python) and has been substantially rewritten. The RAG flow, database schema, ingestion pipeline, and data-enrichment jobs are all custom.

---

## Read this first: you do not have access to the source data

> **The source data does not ship with this repository, and the storage it currently comes from is not reachable from your subscription.**
>
> **The `.sas7bdat.zip` files this pipeline ingests live in an Azure Blob Storage container inside _our_ Azure subscription. That container is not shared, and the receiving team will not have access to it.** No credential in this repo, and no `azd up`, will grant it. Nothing in the ingestion path will work until you have arranged your own copy of the data.
>
> **Those files are extracts pulled from the Enterprise Data Repository (EDR) within Shared Services Canada (SSC).** EDR is the system of record. The blob container is only a staging area holding periodic SAS exports of EDR tables.
>
> **The original EDR table name is the blob filename with `.sas7bdat.zip` removed.** `DIM_DEMAND_CIR_DETAILS.sas7bdat.zip` is an export of the EDR table **`DIM_DEMAND_CIR_DETAILS`**. Use that name when you request access or go looking for the table in EDR — the column names in `config/azure_tables_config.yaml` (`CIR_NMBR`, `IMPACT_DESC`, `INCDNT_CAUSE`, `RESOLUTION`, …) are EDR's column names, not ours.

### What you need to arrange before anything below will run

1. **Access to EDR within SSC** for the source table(s) — start with `DIM_DEMAND_CIR_DETAILS`. This is an SSC data-access request and is entirely outside this repository.
2. **A landing place for the extracts in _your_ subscription** — a storage account and container you control. Point `AZURE_STORAGE_ACCOUNT` / `AZURE_STORAGE_CONTAINER` at it.
3. **An export path from EDR into that container.** This repo does *not* automate the EDR → blob step. It begins at "a `.sas7bdat.zip` exists in a container I can read." How the extract is produced and how often it refreshes is a process you will need to confirm with the data owner and reproduce on your side.

> **Also confirm the data-handling rules before you ingest.** The pipeline is configured to drop rows for excluded customers (`DND`, `RCMP`) before they ever reach the database — see [Filtering](#filtering). Treat that as a control you must re-confirm for your environment, not a default to inherit.

**You can still run the whole application today.** `src/backend/fastapi_app/seed_data.json` ships with **99 synthetic incidents** in the real schema — enough to stand up the database, exercise every query path, and hold a working conversation with the chatbot without any EDR access. Everything in [Setting up from scratch](#setting-up-from-scratch) works from that seed; only [Ingesting and embedding the data](#ingesting-and-embedding-the-data) needs the real extract.

---

## Contents

- [Architecture](#architecture)
- [Where the data comes from](#where-the-data-comes-from)
- [Database schema](#database-schema)
- [Connecting to the tables](#connecting-to-the-tables)
- [Setting up from scratch](#setting-up-from-scratch)
- [Ingesting and embedding the data](#ingesting-and-embedding-the-data)
- [Data enrichment pipeline](#data-enrichment-pipeline)
- [Running the app](#running-the-app)
- [Deploying to Azure](#deploying-to-azure)
- [Monitoring, troubleshooting, and performance](#monitoring-troubleshooting-and-performance)
- [Handover notes](#handover-notes)
- [Repository map](#repository-map)

## Architecture

```mermaid
flowchart LR
    subgraph SSC["Shared Services Canada"]
        EDR[("Enterprise Data<br/>Repository (EDR)")]
    end

    subgraph Ours["OUR Azure subscription — no access for the new team"]
        BLOB["Blob container<br/>DIM_DEMAND_CIR_DETAILS<br/>.sas7bdat.zip"]
    end

    subgraph Job["Container App Job (batch)"]
        ING["ingest_azure_tables.py<br/>map · filter · embed · upsert"]
        ENT["extract_entities.py"]
        CLU["cluster_embeddings.py"]
        LAB["label_clusters.py"]
    end

    subgraph DB["PostgreSQL + pgvector"]
        CIR[("cir_database")]
        CL[("incident_clusters")]
        LK[("lookup tables")]
    end

    subgraph App["Container App (web)"]
        API["FastAPI backend<br/>+ static React frontend"]
    end

    EDR -->|"SAS export<br/>(manual, not in this repo)"| BLOB
    BLOB --> ING --> CIR
    ENT --> CIR
    CLU --> CL
    LAB --> CL
    CIR --> API
    CL --> API
    LK --> API
    API <--> AOAI["Azure OpenAI<br/>chat + embeddings"]
```

**Serving path.** In production the FastAPI server does two jobs: it serves the API routes (`/chat`, `/chat/stream`, `/search`, `/similar`, `/items/{id}`, `/metadata`) and it serves the pre-built React assets from `src/backend/static/`. No Node.js runtime is required — the frontend is compiled at build time by the `azd` prebuild hook.

**Agentic RAG.** Rather than a single retrieve-then-generate step, `rag_advanced.py` runs a two-agent flow built on the `openai-agents` library:

1. **`SQL_Query_Agent`** decides which tools to call. Its toolset is `execute_sql_query`, `analyze_results`, `create_plot`, `create_dynamic_plot`, `create_advanced_plot`, `list_entities`, `search_clusters`, `search_by_cluster`, and `search_by_entity`. Generated SQL passes through `sql_validator.py`, and entity mentions are resolved against the lookup tables by `entity_resolver.py` (fuzzy matching via `rapidfuzz`).
2. **`Answer_Agent`** turns the tool output into the final natural-language response.

`query_planner.py` handles intent classification and multi-step decomposition ahead of the search agent. `rag_simple.py` is the original single-shot hybrid-search flow, kept for comparison and selectable from Developer Settings in the UI.

**Retrieval.** `postgres_searcher.py` combines pgvector cosine similarity with PostgreSQL full-text search, fusing the two rankings with RRF (Reciprocal Rank Fusion).

## Where the data comes from

Four distinct places, in order along the chain.

### 1. Origin — the Enterprise Data Repository (EDR), SSC

> **EDR is the system of record for CIR incident data.** Everything in `cir_database` originates there. The tables are pulled from EDR and exported as SAS7BDAT files.

**The naming convention is the link back to EDR:** strip `.sas7bdat.zip` from the blob filename and you have the EDR table name.

| Blob in storage | EDR source table |
| --- | --- |
| `DIM_DEMAND_CIR_DETAILS.sas7bdat.zip` | `DIM_DEMAND_CIR_DETAILS` |

The column names in `config/azure_tables_config.yaml`'s `column_mapping` are EDR's column names on the right-hand side, and this project's schema on the left:

```yaml
column_mapping:          # our_column: EDR_COLUMN
  incident: "CIR_NMBR"
  incident_impact_description: "IMPACT_DESC"
  cause: "INCDNT_CAUSE"
```

So when you need to check whether a field exists, or find one this project doesn't yet use, the authoritative reference is the EDR table definition — not this repo.

### 2. Staging — Azure Blob Storage (⚠️ our subscription)

> **⚠️ The container currently referenced by this pipeline is in our Azure subscription and you will not be able to read it.** Substitute your own storage account and container. The pipeline does not care whose subscription it is, only that the blob is readable and correctly named.

Path format:

```
https://<AZURE_STORAGE_ACCOUNT>.blob.core.windows.net/<AZURE_STORAGE_CONTAINER>/<EDR_TABLE>.sas7bdat.zip
```

The account and container names are deliberately **not** committed. Set `AZURE_STORAGE_ACCOUNT` / `AZURE_STORAGE_CONTAINER` in `.env`, or `azure.storage_account_name` / `azure.container_name` in `config/azure_tables_config.yaml`.

Note how the config builds the filename — `blob_name` omits the `.zip`, and `is_zipped: true` appends it at fetch time:

```yaml
blob_name: "DIM_DEMAND_CIR_DETAILS.sas7bdat"   # EDR table name + .sas7bdat
is_zipped: true                                # → fetches DIM_DEMAND_CIR_DETAILS.sas7bdat.zip
```

Two auth paths, in order of preference:

| Method | How | Needed role |
| --- | --- | --- |
| Entra ID (preferred) | Leave `AZURE_STORAGE_KEY` unset; the script uses `DefaultAzureCredential` (`az login` locally, managed identity in Azure) | **Storage Blob Data Reader** on the container |
| Account key | Set `AZURE_STORAGE_KEY` in `.env` | — |

Verify your access before doing anything else:

```bash
az storage blob list \
  --account-name <AZURE_STORAGE_ACCOUNT> \
  --container-name <AZURE_STORAGE_CONTAINER> \
  --auth-mode login -o table
```

If this returns nothing or errors with `AuthorizationPermissionMismatch`, stop here and sort out access — every ingestion step below depends on it.

### 3. Application database — PostgreSQL with pgvector

The live tables sit in an Azure Database for PostgreSQL Flexible Server that `azd up` provisions. After deploying, the connection values are in your `azd` environment:

```bash
azd env get-values | grep POSTGRES
# POSTGRES_HOST=<name>.postgres.database.azure.com
# POSTGRES_USERNAME=<entra-principal>
# POSTGRES_DATABASE=postgres
```

Authentication is **Entra ID token-based**, not password-based. Any script whose `--host` ends in `.database.azure.com` automatically exchanges your `azd`/`az` login for a token scoped to `https://ossrdbms-aad.database.windows.net/.default` and uses that token as the password. Tokens expire in about an hour; `ingest_azure_tables.py` refreshes on each new connection, but long-running interactive sessions will need a reconnect.

For local development you run your own PostgreSQL 14+ with the `pgvector` extension — see [Setting up from scratch](#setting-up-from-scratch).

### 4. Models — Azure OpenAI

Chat and embedding deployments live in an Azure OpenAI resource (also provisioned by `azd up` unless you point at an existing one). The defaults are `gpt-4o` for chat and `text-embedding-3-large` for embeddings.

## Database schema

Defined in `src/backend/fastapi_app/postgres_models.py`. Created by `setup_postgres_database.py`, which also enables the `vector` extension and adds columns that `create_all` cannot add to pre-existing tables.

### `cir_database` — the main incident table

One row per CIR incident, ~50 columns, populated from the EDR extract. The ones that matter most:

| Column | Type | Notes |
| --- | --- | --- |
| `id` | serial PK | |
| `incident` | text | CIR number (EDR `CIR_NMBR`) — the natural key used for change detection |
| `affected_customers`, `branch`, `directorate`, `service` | text | Organisational attributes |
| `impacted_cbas_designated_site` | text | Location; critical for "where" questions |
| `incident_impact_description`, `cause`, `resolution` | text | The free-text fields that drive semantic search |
| `actual_start_time`, `reported_start_time`, `resolution_time` | timestamp | |
| `priority`, `ttr1`, `ttr2`, `business_outage_duration` | text | |
| `itsm_tool`, `problem`, `related_to_change` | text | |
| `*_problem_management`, `prbr_*` | text | Problem-management and PRBR follow-up fields |
| `embedding_3l` | `vector(3072)` | `text-embedding-3-large`. **HNSW cosine index.** |
| `embedding_nomic` | `vector(768)` | `nomic-embed-text` (Ollama). **HNSW cosine index.** |
| `text_search` | text | The exact string that was embedded; also used for full-text search |
| `cluster_id` | int FK → `incident_clusters.id` | Set by the clustering step |
| `extracted_entities` | text (JSON) | `{"sites": [...], "systems": [...], "technologies": [...], "keywords": [...]}` |
| `extraction_date` | timestamp | When the EDR extract was produced — data-freshness tracking |

Which embedding column is used at query time is controlled by `AZURE_OPENAI_EMBEDDING_COLUMN` (or the `OLLAMA_`/`GITHUB_`/`OPENAICOM_` equivalent) — see `dependencies.py`.

### `incident_clusters`

Pre-computed semantic clusters: `cluster_label`, `cluster_description`, `incident_count`, `centroid vector(50)` (UMAP space), and quality metrics. Populated by `cluster_embeddings.py`, labelled by `label_clusters.py`.

### Lookup tables

These are **not** from EDR. They are loaded from CSVs committed alongside `setup_lookup_tables.py` in `src/backend/fastapi_app/`:

| Table | Source CSV | Contents |
| --- | --- | --- |
| `department_name` | `dept_name.csv` | Department names + acronyms, EN/FR |
| `service` | `service.csv` | Service names, EN/FR |
| `itsm_tool` | `itsm_tool.csv` | ITSM tool names |
| `itsm_tool_cir_to_edr` | `itsm_tool_cir_to_edr.csv` | ITSM tool → EDR code mapping |
| `degree_of_outage` | `degree_of_outage.csv` | Outage severity levels |

They back `entity_resolver.py` and `lookup_service.py`, which map user phrasing ("CBSA", "Border Services") onto the canonical values stored in `cir_database`. Because they ship with the repo, they work immediately — you do not need EDR access to load them.

### Seed data — 99 synthetic incidents, no EDR access required

`src/backend/fastapi_app/seed_data.json` holds **99 synthetic incident records** in the exact `cir_database` schema. `setup_postgres_seeddata.py` loads them:

```bash
python ./src/backend/fastapi_app/setup_postgres_seeddata.py
```

This is the fastest way to get a working chatbot without EDR access, and it is what the test suite seeds from. It runs automatically as part of the `azd` postprovision hook. Rows are inserted by `incident` id and skipped if already present, so it is safe to re-run.

> **These incidents are invented.** Department acronyms are real (public Government of Canada reference data, already shipped in the lookup tables), but every incident number, date, site, system, cause, and resolution is fabricated. **No real incident data is included in this repository.**
>
> The embedding vectors are deterministic pseudo-random unit vectors of the correct width — they make the file structurally valid so the app runs immediately, but they carry no semantic meaning, so vector-similarity results over the seed set are arbitrary. Full-text search works normally. To get meaningful vectors for the synthetic text, run:
>
> ```bash
> python src/backend/fastapi_app/update_embeddings.py --recompute
> ```

### `items` — legacy, still wired in

The outdoor-gear table from the Microsoft sample. Nothing in the CIR chat flow reads it, but it is **not** an isolated leftover — `Item` is still referenced by the `/items/{id}` and `/similar` API routes, by `update_embeddings.update_embeddings()`, and by `evals/generate_ground_truth.py`. Removing it means deleting or repointing those first. See [Handover notes](#handover-notes).

## Connecting to the tables

### psql against Azure PostgreSQL (Entra token as password)

```bash
export PGPASSWORD=$(az account get-access-token \
  --resource-type oss-rdbms \
  --query accessToken -o tsv)

psql "host=$(azd env get-value POSTGRES_HOST) \
      user=$(azd env get-value POSTGRES_USERNAME) \
      dbname=$(azd env get-value POSTGRES_DATABASE) \
      sslmode=require"
```

Useful first queries:

```sql
-- How much data is loaded, and how much of it is enriched?
SELECT count(*)                                                  AS incidents,
       count(embedding_3l)                                       AS embedded,
       count(*) FILTER (WHERE extracted_entities IS NOT NULL)     AS with_entities,
       count(cluster_id)                                          AS clustered,
       max(extraction_date)                                       AS newest_extract
FROM cir_database;

-- Cluster overview
SELECT id, cluster_label, incident_count
FROM incident_clusters
ORDER BY incident_count DESC
LIMIT 20;
```

### Local PostgreSQL

```bash
psql -h localhost -U postgres -d postgres
```

### From Python

Every script resolves connection details the same way — explicit CLI flags (`--host --username --database --sslmode --tenant-id`) if given, otherwise the `POSTGRES_*` variables from `.env`. The backend itself uses `create_postgres_engine_from_env()` in `postgres_engine.py`.

## Setting up from scratch

Everything in this section works **without** source-data access.

### Prerequisites

- Python 3.12 (3.10+ works; CI type-checks against 3.12)
- Node.js 18+
- PostgreSQL 14+ with the [pgvector](https://github.com/pgvector/pgvector) extension
- [Azure Developer CLI (`azd`)](https://aka.ms/install-azd) and [Azure CLI (`az`)](https://learn.microsoft.com/cli/azure/install-azure-cli)
- Docker Desktop (only for building the job image locally; `azd` builds remotely by default)

### 1. Python environment

```bash
python3 -m pip install -r requirements-dev.txt      # ~90s
python3 -m pip install -e src/backend               # installs the `fastapi_app` package
python3 -m pip install -r scripts/requirements-ingestion.txt   # only if you will run ingestion
pre-commit install
```

The ingestion extras pull in `azure-storage-blob`, `azure-identity`, `pandas`, `pyarrow` (SAS7BDAT support), `pyyaml`, `psycopg[binary]`, and `python-dotenv`.

Clustering additionally needs `umap-learn`, `hdbscan`, and `scikit-learn`. They are baked into `Dockerfile.jobs` but not into `requirements-dev.txt`, so install them locally if you plan to cluster:

```bash
python3 -m pip install umap-learn hdbscan scikit-learn
```

### 2. Local PostgreSQL

```bash
# Debian/Ubuntu
sudo apt update && sudo apt install -y postgresql-16-pgvector
sudo service postgresql start
sudo -u postgres psql -c "ALTER USER postgres PASSWORD 'postgres'"

# macOS
brew install postgresql@16 pgvector && brew services start postgresql@16
```

### 3. Environment file

```bash
cp .env.sample .env
```

Then set the following. The value marked ⚠️ is the one most commonly set wrong — read [Handover notes](#handover-notes).

```bash
# Database
POSTGRES_HOST=localhost
POSTGRES_USERNAME=postgres
POSTGRES_PASSWORD=postgres
POSTGRES_DATABASE=postgres
POSTGRES_SSL=disable            # 'require' against Azure

# Model provider
OPENAI_CHAT_HOST=azure          # azure | openai | ollama | github
OPENAI_EMBED_HOST=azure
AZURE_OPENAI_ENDPOINT=https://<your-resource>.openai.azure.com
AZURE_OPENAI_VERSION=2024-03-01-preview
AZURE_OPENAI_CHAT_DEPLOYMENT=gpt-4o
AZURE_OPENAI_CHAT_MODEL=gpt-4o
AZURE_OPENAI_EMBED_DEPLOYMENT=text-embedding-3-large
AZURE_OPENAI_EMBED_MODEL=text-embedding-3-large
AZURE_OPENAI_EMBED_DIMENSIONS=3072      # ⚠️ must match the vector(3072) column
AZURE_OPENAI_EMBEDDING_COLUMN=embedding_3l
AZURE_TENANT_ID=<tenant-guid>
AZURE_OPENAI_KEY=                       # leave blank to use Entra ID

# Blob storage (ingestion only) — YOUR container, not ours
AZURE_STORAGE_ACCOUNT=<account>
AZURE_STORAGE_CONTAINER=<container>
AZURE_STORAGE_KEY=                      # leave blank to use Entra ID
```

**Never commit `.env`.** It is already in `.gitignore`; keep it that way.

Sign in so the Entra-based paths work:

```bash
az login
azd auth login
```

### 4. Create the schema and load the lookup tables

Order matters — the schema must exist before anything writes to it.

```bash
python ./src/backend/fastapi_app/setup_postgres_database.py   # extension, tables, HNSW indexes
python ./src/backend/fastapi_app/setup_lookup_tables.py       # loads the five CSV lookups
```

Both accept `--host/--username/--database/--sslmode/--tenant-id` to target Azure instead of the `.env` database.

### 5. Build the frontend

```bash
cd src/frontend && npm install && npm run build && cd ../../
```

The build lands in `src/backend/static/`. The backend will not serve a UI until this has been run at least once.

At this point you have an empty but valid database. Next: load data.

## Ingesting and embedding the data

> **⚠️ This section requires source data you do not yet have.** See [Read this first](#read-this-first-you-do-not-have-access-to-the-source-data). You need an EDR extract landed as `<EDR_TABLE>.sas7bdat.zip` in a container you can read.

`scripts/ingest_azure_tables.py` is the single entry point. It downloads the blob, unzips it, reads the SAS7BDAT with pandas, renames EDR columns to this schema, filters, embeds, and upserts into `cir_database`.

### Configure the mapping

`config/azure_tables_config.yaml` drives everything. The committed copy has placeholder Azure names but a real, working EDR column mapping:

```yaml
azure:
  storage_account_name: "your_storage_account_name"   # or AZURE_STORAGE_ACCOUNT
  container_name: "your_container_name"               # or AZURE_STORAGE_CONTAINER
  auth_method: "default_credential"

tables:
  - name: "dim_demand_cir_details"
    blob_name: "DIM_DEMAND_CIR_DETAILS.sas7bdat"   # EDR table name
    is_zipped: true                                # → .sas7bdat.zip
    enabled: true

    column_mapping:          # our_column: EDR_COLUMN
      incident: "CIR_NMBR"
      incident_impact_description: "IMPACT_DESC"
      cause: "INCDNT_CAUSE"
      resolution: "RESOLUTION"
      extraction_date: "EXTRACTION_DATE"
      # ...30 more

    embedding_columns:       # concatenated, in order, to form the embedded text
      - {name: affected_customers, label: Customer}
      - {name: branch,             label: Branch}
      - {name: incident,           label: Incident}
      - {name: actual_start_time,  label: Time}
      - {name: incident_impact_description, label: Description}
      - {name: cause,              label: Cause}
      - {name: resolution,         label: Resolution}

    important_fields:
      - impacted_cbas_designated_site   # null-checked and reported in statistics

    transformations:
      date_formats:
        actual_start_time: "%Y-%m-%d %H:%M:%S"

    filters:
      exclude_customers: ["DND", "RCMP"]

embedding:
  model: "text-embedding-3-large"
  dimensions: 3072
  batch_size: 100

processing:
  db_batch_size: 1000
  update_existing: false
  generate_embeddings: true
  auto_cluster: true
  auto_extract_entities: true

logging:
  level: "INFO"
  log_file: "logs/azure_ingestion.log"
```

### Configuration reference

Per-table keys:

| Key | Required | Meaning |
| --- | --- | --- |
| `name` | yes | Table identifier used in logs |
| `blob_name` | yes | Blob filename; EDR table name + `.sas7bdat` |
| `column_mapping` | yes | `our_column: EDR_COLUMN` |
| `embedding_columns` | yes | Columns concatenated to form the embedded text |
| `is_zipped` | no | Appends `.zip` to `blob_name` when fetching (default `false`) |
| `enabled` | no | Skip this table when `false` (default `true`) |
| `filters.exclude_customers` | no | Drop rows whose `affected_customers` matches |
| `filters.include_customers` | no | Keep only rows whose `affected_customers` matches |
| `transformations.date_formats` | no | `strptime` format per timestamp column |
| `transformations.value_mappings` | no | Value remapping per categorical column |
| `important_fields` | no | Null-checked and reported in run statistics |

Each `embedding_columns` entry takes a `name` (column in this schema) and a `label` (prefix in the embedded text). This config:

```yaml
embedding_columns:
  - name: "incident"
    label: "Incident Number"
  - name: "incident_impact_description"
    label: "Impact Description"
```

produces embedding text like:

```
Incident Number: CIR-12345
Impact Description: Service outage affecting multiple sites
```

That exact string is also stored in `cir_database.text_search`.

### Filtering

```yaml
filters:
  exclude_customers:
    - "DND"
    - "RCMP"
```

> **This is a data-handling control, not a performance tweak.** Filtering happens **before** date transformation, embedding generation, database insert, entity extraction, and clustering — so excluded rows never touch the database and never cost an API call. Do not remove `DND` / `RCMP` without confirming the data-sharing agreement that applies to your deployment.

During a test run you will see the filter accounted for explicitly:

```
Testing customer filtering (exclude: ['DND', 'RCMP']):
  Rows before filter: 3,847,291
  Rows with excluded customers: 12,456
  Rows after filter: 3,834,835
  ✓ Filtered out 12,456 rows
```

### Validate before you ingest

`scripts/test_azure_ingestion.py` is a standalone validator — it touches blob storage and nothing else:

```bash
python scripts/test_azure_ingestion.py --config config/azure_tables_config.yaml --sample 100
```

It checks the blob connection, downloads and extracts the SAS7BDAT, validates every mapped column exists, tests date parsing and transformations, verifies filtering, prints sample embedding text, and reports null rates on `important_fields`.

Options: `--config` (required), `--sample N` (default 100), `--storage-account`, `--container`.

This is also the fastest way to see what columns the EDR extract actually contains when a mapping fails.

### Dry runs

```bash
# Parse the blob only — no database, no OpenAI calls
python scripts/ingest_azure_tables.py --config config/azure_tables_config.yaml --skip-db --limit 100

# Full path against the database, but no writes and no embedding spend
python scripts/ingest_azure_tables.py --config config/azure_tables_config.yaml --dry-run --limit 100
```

### Run the ingestion

```bash
# Local database, from .env
python scripts/ingest_azure_tables.py --config config/azure_tables_config.yaml

# Azure PostgreSQL, Entra auth
python scripts/ingest_azure_tables.py \
  --config config/azure_tables_config.yaml \
  --host   $(azd env get-value POSTGRES_HOST) \
  --username $(azd env get-value POSTGRES_USERNAME) \
  --database $(azd env get-value POSTGRES_DATABASE) \
  --sslmode require \
  --tenant-id $(azd env get-value AZURE_TENANT_ID)
```

### Command-line options

| Flag | Meaning |
| --- | --- |
| `--config` | Path to the YAML configuration file (**required**) |
| `--dry-run` | Run the full path but make no database writes and no embedding calls |
| `--skip-db` | Skip the database entirely (blob download and parsing only) |
| `--limit N` | Process at most N rows |
| `--fail-fast` | Stop on the first error instead of continuing |
| `--storage-account`, `--container` | Override the storage location from config |
| `--host`, `--database`, `--username`, `--password`, `--sslmode` | PostgreSQL connection overrides |
| `--tenant-id` | Azure tenant ID for Entra ID authentication |

Behaviour controlled by the **config file** rather than by flags:

| Behaviour | Config key |
| --- | --- |
| Generate embeddings during ingestion | `processing.generate_embeddings` |
| Extract entities during ingestion | `processing.auto_extract_entities` |
| Cluster after ingestion | `processing.auto_cluster` |
| Update rows that already exist | `processing.update_existing` |
| Database insert batch size | `processing.db_batch_size` |
| Embedding batch size | `embedding.batch_size` |

### Incremental updates

The script is safe to re-run. Each row gets an MD5 content hash (computed over all fields except the vector, entity, cluster, and id columns):

1. **Unchanged hash** → row skipped entirely
2. **Changed hash** → row updated
3. **New incident number** → row inserted

```bash
# Initial ingestion
python scripts/ingest_azure_tables.py --config config/azure_tables_config.yaml

# Re-run after a fresh EDR extract lands — only processes what changed
python scripts/ingest_azure_tables.py --config config/azure_tables_config.yaml
```

### How embedding works during ingestion

For each incoming row the script builds the embedding text from `embedding_columns`, stores it verbatim in `text_search`, calls the embedding deployment, and writes the vector to `embedding_3l`.

**Embeddings are only generated for rows that are new.** Rows whose hash is unchanged are skipped before the embedding call — deliberately, so re-running ingestion does not re-spend. The consequence: if you change the embedding model, the dimensions, or `embedding_columns`, ingestion alone will **not** refresh existing rows.

### Re-embedding existing rows

```bash
# Local, using AZURE_OPENAI_EMBED_* from .env
python src/backend/fastapi_app/update_embeddings.py --recompute --batch-size 50

# Against Azure, pulling every value from the azd environment
./scripts/recompute_embeddings_azure.sh --batch-size 100
```

This walks every row in `cir_database`, rebuilds the text via `Incident.to_str_for_embedding()`, and writes to the column named by `AZURE_OPENAI_EMBEDDING_COLUMN`. Note that `to_str_for_embedding()` and the YAML `embedding_columns` are two separate definitions of "the text we embed" — keep them in sync or your recomputed vectors will not match your ingested ones.

If you change `dimensions`, you must also alter the column type, because pgvector fixes dimensionality at the column level:

```sql
ALTER TABLE cir_database ALTER COLUMN embedding_3l TYPE vector(1024);
-- then rebuild the HNSW index and re-embed everything
```

## Data enrichment pipeline

After rows land in `cir_database`, three steps make them useful to the agent. Run them in this order.

```bash
python scripts/run_data_pipeline.py --steps all
```

`run_data_pipeline.py` is the convenience orchestrator: it applies any missing-column migrations, runs the steps, and prints a coverage summary. It accepts the same `--host/--username/--database/--sslmode/--tenant-id` flags for Azure.

| Step | Script | What it does | Key options |
| --- | --- | --- | --- |
| 1. Entities | `scripts/extract_entities.py` | LLM extracts sites, systems, technologies, keywords into `extracted_entities`; only processes rows where it is null | `--batch-size 100`, `--limit N` |
| 2. Clustering | `scripts/cluster_embeddings.py` | UMAP reduces `embedding_3l` 3072 → 50 dims, HDBSCAN clusters, results written to `incident_clusters` + `cir_database.cluster_id` | `--min-cluster-size 50`, `--min-samples 10`, `--n-components 50`, `--sample-size N`, `--dry-run` |
| 3. Labelling | `scripts/label_clusters.py` | LLM reads sample incidents per cluster and writes human-readable `cluster_label` / `cluster_description` | `--samples-per-cluster 15` |

Run steps individually while iterating:

```bash
python scripts/run_data_pipeline.py --steps entities --limit 10     # cheap smoke test
python scripts/run_data_pipeline.py --steps clustering labeling
```

Each step can also be run standalone (this is what the Container App Job does):

```bash
python scripts/extract_entities.py --batch-size 100
python scripts/cluster_embeddings.py --min-cluster-size 50 --min-samples 10 --n-components 50
python scripts/label_clusters.py --samples-per-cluster 15
```

To run entities and clustering inline during ingestion instead, set `processing.auto_extract_entities` / `processing.auto_cluster` to `true` in the config file.

**Clustering is destructive by design.** It nulls every `cluster_id` and truncates `incident_clusters` before recomputing, so cluster IDs are not stable across runs. Anything you persist that references a cluster ID will break on the next run.

Every run ends with a summary of total incidents, entity coverage, cluster coverage, and label counts — use it to confirm the pipeline actually did something.

## Running the app

Backend (from the repo root):

```bash
python -m uvicorn fastapi_app:create_app --factory --reload    # http://localhost:8000
```

Frontend with hot reload, in a second terminal:

```bash
cd src/frontend && npm run dev                                  # http://localhost:5173
```

In VS Code, the **Frontend & Backend** configuration in Run & Debug starts both.

Smoke-test the API:

```bash
curl "http://localhost:8000/metadata"
curl "http://localhost:8000/search?query=network%20outage&limit=5"
curl -X POST http://localhost:8000/chat \
  -H "Content-Type: application/json" \
  -d '{"messages":[{"role":"user","content":"How many incidents affected CBSA last month?"}]}'
```

### Quality checks

```bash
ruff check . && ruff format .
mypy . --python-version 3.12        # ~42s; one known import error in evals/safety_evaluation.py
pytest -s -vv --cov --cov-fail-under=85    # ~25s

playwright install chromium --with-deps
pytest tests/e2e.py --tracing=retain-on-failure    # 2+ min
```

Never cancel these mid-run — set generous timeouts instead.

## Deploying to Azure

```bash
azd auth login
azd env new
azd up          # 10+ minutes
```

You will be prompted for two regions: one for Container Apps and PostgreSQL, one for Azure OpenAI (model availability differs — check [region availability](https://learn.microsoft.com/azure/ai-services/openai/concepts/models#standard-deployment-model-availability)).

Provisioned by `infra/main.bicep`: Container Apps environment, the `web` container app, a **data-processing Container App Job**, Container Registry, PostgreSQL Flexible Server, Azure OpenAI (unless `DEPLOY_AZURE_OPENAI=false`), Log Analytics, and Application Insights. Authentication between services uses a user-assigned managed identity.

Set the storage values before deploying so the job can find the source data:

```bash
azd env set AZURE_STORAGE_ACCOUNT   <your-account>
azd env set AZURE_STORAGE_CONTAINER <your-container>
```

> **⚠️ Point these at your own storage.** The job's managed identity needs **Storage Blob Data Reader** on the container you nominate. It cannot read ours.

### What the hooks do

| Hook | Runs | Effect |
| --- | --- | --- |
| `prebuild` (web) | `npm install && npm run build` in `src/frontend` | Compiles the React app into `src/backend/static/`, writes `version.txt` and `.deployment-timestamp` |
| `postprovision` | `setup_postgres_database.sh` → `setup_postgres_azurerole.sh` → `setup_postgres_seeddata.sh` → `setup_postgres_lookup_tables.sh` | Creates the schema, grants the managed identity a Postgres role, seeds the 99 synthetic incidents into `cir_database`, loads the lookup CSVs |
| `postdeploy` | `trigger_data_processing_job.sh --no-wait` | Builds `Dockerfile.jobs` in ACR, points the Container App Job at the new image, and starts it |

The job runs the full chain in one container:

```
ingest_azure_tables.py → extract_entities.py → cluster_embeddings.py → label_clusters.py
```

Trigger it manually and watch it:

```bash
./scripts/trigger_data_processing_job.sh          # polls to completion (2h timeout)
./scripts/trigger_data_processing_job.sh --no-wait

az containerapp job execution list \
  --name $(azd env get-value DATA_PROCESSING_JOB_NAME) \
  --resource-group $(azd env get-value AZURE_RESOURCE_GROUP) -o table
```

### Scheduling recurring ingestion

Once a refresh cadence for the EDR extract is established, the ingestion needs to run on a schedule. Options, roughly in order of how well they fit the existing deployment:

1. **Cron trigger on the existing Container App Job** — add a schedule to `infra/core/host/container-app-job.bicep`. Least new infrastructure, reuses the image and identity that already work.
2. **Azure Logic App** — recurrence trigger that starts the job or a container instance.
3. **Azure Function (timer trigger)** — shells out to the ingestion script.
4. **Azure Container Instance** — scheduled container running the same image.
5. **Cron on a VM or on-premises host**:

   ```bash
   # Run daily at 2 AM
   0 2 * * * cd /path/to/cir-rag && python scripts/ingest_azure_tables.py \
     --config config/azure_tables_config.yaml >> logs/ingestion.log 2>&1
   ```

Whichever you choose, the incremental hash check means a scheduled run over an unchanged extract is cheap — it will skip every row and spend nothing on embeddings.

### Costs

Pay-as-you-go across Container Apps (vCPU/memory), Azure OpenAI (per 1K tokens), PostgreSQL Flexible Server (Burstable, 1 vCore, 32 GB, hourly), and Azure Monitor (per GB ingested). The initial embedding run over a full extract is the single largest one-off cost — use `--limit` and `--dry-run` while you are still tuning the config.

## Monitoring, troubleshooting, and performance

### Logging and metrics

Logs go to the console at INFO by default, and to a file if configured:

```yaml
logging:
  level: "INFO"          # DEBUG, INFO, WARNING, ERROR
  log_file: "logs/azure_ingestion.log"
```

Each ingestion run reports rows downloaded, rows filtered out, rows inserted / updated / skipped, embeddings generated, and elapsed time:

```
✓ Connected successfully. Found 5 blobs in container
✓ Loaded DataFrame: 3,847,291 rows × 62 columns
Filtered out 12,456 rows with excluded customers: ['DND', 'RCMP']
Processing batch 1/3835: 1000 rows
Inserted: 856 rows
Updated: 144 rows
Skipped: 0 rows
Total processing time: 45.3 minutes
```

In Azure, the app and job both emit OpenTelemetry traces to Application Insights — see [`docs/monitoring.md`](docs/monitoring.md).

### Troubleshooting

**`AuthorizationPermissionMismatch`** — your identity lacks the role. Blob needs **Storage Blob Data Reader**; PostgreSQL needs a role granted by `setup_postgres_azurerole.sh`. Remember that the container in the committed config is not one you can be granted access to; use your own.

**`DefaultAzureCredential failed`** — run `az login`, or set `AZURE_STORAGE_KEY` in `.env` to fall back to key auth.

**`Missing SAS columns: ['BRANCH_SRC', 'CIR_NMBR']`** — your `column_mapping` does not match the EDR extract. Run the test script to see the columns actually present:

```bash
python scripts/test_azure_ingestion.py --config config/azure_tables_config.yaml --sample 10
```

If your extract genuinely differs from ours, the EDR table definition is the authority — update `column_mapping` to match it.

**`Failed to parse date column: actual_start_time`** — adjust `transformations.date_formats`:

| Format | Matches |
| --- | --- |
| `%Y-%m-%d %H:%M:%S` | `2024-01-15 14:30:00` |
| `%m/%d/%Y %I:%M:%S %p` | `01/15/2024 02:30:00 PM` |
| `%Y%m%d%H%M%S` | `20240115143000` |

**`MemoryError` on large files** — lower `processing.db_batch_size`, or cap the run:

```bash
python scripts/ingest_azure_tables.py --config config/azure_tables_config.yaml --limit 5000
```

**`Rate limit exceeded` from the embedding API** — lower `embedding.batch_size`. Retry logic is already in the script. Azure OpenAI generally has higher limits than OpenAI.com.

**`Embedding dimension mismatch`** — `embedding.dimensions`, `AZURE_OPENAI_EMBED_DIMENSIONS`, and the `vector(N)` column width must all agree. See [Handover notes](#handover-notes).

**`relation "cir_database" does not exist`** — run the schema setup first:

```bash
python src/backend/fastapi_app/setup_postgres_database.py
```

**`duplicate key value violates unique constraint`** — the script syncs the `cir_database_id_seq` sequence on startup to handle this. If it persists, check `processing.update_existing`.

### Performance tips

- **Batch sizes.** `processing.db_batch_size` controls memory during writes; `embedding.batch_size` controls embedding throughput.
- **Defer embeddings.** Set `processing.generate_embeddings: false` for a fast structural load, then embed everything afterwards with `update_embeddings.py --recompute`.
- **Prefer Azure OpenAI** over OpenAI.com for the higher rate limits on bulk embedding.
- **Parallelise tables.** If you add more EDR tables, give each its own config and run them concurrently:

  ```bash
  python scripts/ingest_azure_tables.py --config config/table1.yaml &
  python scripts/ingest_azure_tables.py --config config/table2.yaml &
  wait
  ```

### Verifying a load

```sql
SELECT COUNT(*) FROM cir_database;

SELECT incident, branch, incident_impact_description
FROM cir_database
LIMIT 10;

SELECT COUNT(*) FROM cir_database WHERE embedding_3l IS NOT NULL;
```

Then ask the chatbot a question you know the answer to, and confirm the cited incidents are real.

## Handover notes

### 1. Source data access is the critical path

Restating the top of this document because it determines your schedule: **the blob container is in our subscription, the data originates in SSC's EDR, and neither is transferable by anything in this repo.** Start the EDR access request early — the code will be ready long before the data is.

### 2. Embedding dimensions must match the column width

`cir_database.embedding_3l` is `vector(3072)`, and both `config/azure_tables_config.yaml` and the defaults in `.env.sample` / `infra/main.parameters.json` embed at `3072`. pgvector fixes dimensionality at the column level, so if ingestion and query time disagree, pgvector rejects the comparison at runtime rather than degrading quietly.

If you deliberately move to a different width, change all four places together: the config file, `AZURE_OPENAI_EMBED_DIMENSIONS` (locally *and* via `azd env set`), the column type, and then re-embed every row.

> Earlier revisions defaulted these to `1024` against the 3072-wide column. If you have an `azd` environment created before that fix, check it with `azd env get-value AZURE_OPENAI_EMBED_DIMENSIONS`.

### 3. Two definitions of "the text we embed"

`config/azure_tables_config.yaml → embedding_columns` (used at ingestion) and `Incident.to_str_for_embedding()` in `postgres_models.py` (used by `update_embeddings.py --recompute`) build similar but independently maintained strings. Consolidate them, or vectors from the two paths will drift apart.

### 4. Legacy code from the original sample

Still present, unused by the CIR flow, and safe to remove once you are confident:

- **The `items` table and the `Item` model.** Unused by the CIR chat flow, but still referenced by the `/items/{id}` and `/similar` routes, `update_embeddings.update_embeddings()`, and `evals/generate_ground_truth.py`. Deleting it is a small refactor, not a one-line removal — repoint or drop those three first. `tests/test_api_routes.py` covers the routes, so the tests will tell you if you miss one.
- **`tests/test_postgres_searcher.py` is stale.** It still asserts the sample's schema — a `brand` column that no longer exists, and a 2-tuple return from `build_filter_clause()` which now returns 3. Seven tests fail on a clean checkout for this reason alone (verified against `HEAD`, unrelated to the current changes). Worth either fixing or deleting so a green suite means something.
- `docs/images/screenshot_chat.png`, `advanced_hybrid_flow.png`, and the other sample images predate the rewrite and no longer reflect the UI or the flow.
- `rag_simple.py` and `query_rewriter.py` are the original simple flow — still reachable from Developer Settings, but not the default path.

Already removed during handover prep: `embed_CIR_data.py` (the superseded `CIR_Database.xlsm` loader, which carried a hardcoded lab Azure OpenAI endpoint) and a duplicate `seed_data()` in `setup_postgres_seeddata.py`.

### 5. Point-in-time design notes at the repo root

The agent's schema understanding is generated by `scripts/analyze_schema.py`, which profiles the live `cir_database` and writes an annotated schema description. Those generated annotations are **not** committed here, because profiling real data embeds real sample values in the output. Regenerate them against your own database once it is populated, and keep them out of version control for the same reason.

### 6. Secrets

`.env` is git-ignored and must stay that way. Nothing in this repo should carry a real storage key, OpenAI key, or connection string — prefer Entra ID everywhere (`DefaultAzureCredential` for blob, token auth for PostgreSQL, managed identity in Azure). [`docs/CREDENTIALS_SETUP.md`](docs/CREDENTIALS_SETUP.md) covers where to find each credential in the portal.

## Repository map

```
src/backend/fastapi_app/
  __init__.py               App factory; lifespan sets up DB + OpenAI clients
  dependencies.py           FastAPI DI: sessions, credentials, model config
  routes/api_routes.py      /chat, /chat/stream, /search, /similar, /items, /metadata
  rag_advanced.py           Two-agent flow (default) — SQL, plots, clusters, entities
  rag_simple.py             Original single-shot hybrid search flow
  query_planner.py          Intent classification and multi-step planning
  sql_validator.py          Guards agent-generated SQL
  entity_resolver.py        Fuzzy resolution of user terms to canonical values
  lookup_service.py         Queries the five lookup tables
  postgres_searcher.py      Hybrid vector + full-text search with RRF
  postgres_models.py        SQLAlchemy models — the schema of record
  postgres_engine.py        Engine construction, Entra token auth
  embeddings.py             Embedding generation
  openai_clients.py         Azure OpenAI / OpenAI.com / Ollama / GitHub Models clients
  prompts/                  query.txt, answer.txt, query_fewshots.json
  setup_postgres_database.py  Schema + extension + indexes
  setup_lookup_tables.py      Loads the five lookup CSVs
  update_embeddings.py        Re-embed existing rows
  *.csv                       Lookup table source data

scripts/
  ingest_azure_tables.py    Blob → PostgreSQL ingestion (the main data entry point)
  test_azure_ingestion.py   Config/connection validation against a sample
  run_data_pipeline.py      Orchestrates entities → clustering → labelling
  extract_entities.py       Step 1
  cluster_embeddings.py     Step 2 (UMAP + HDBSCAN)
  label_clusters.py         Step 3 (LLM labels)
  analyze_schema.py         Regenerates schema annotations
  trigger_data_processing_job.{sh,ps1}  Build + run the Container App Job
  setup_postgres_*.{sh,ps1}             azd postprovision hooks
  recompute_embeddings_azure.sh         Re-embed against Azure

config/azure_tables_config.yaml   EDR column mapping, filters, embedding config
infra/                            Bicep templates
Dockerfile.jobs                   Image for the data-processing job
azure.yaml                        azd services and hooks
tests/                            Unit tests; e2e.py for Playwright
evals/                            Quality and safety evaluation harnesses
```

## Further documentation

- [`docs/CREDENTIALS_SETUP.md`](docs/CREDENTIALS_SETUP.md) — where to find each Azure credential
- [`docs/AZURE_BLOB_INGESTION.md`](docs/AZURE_BLOB_INGESTION.md) — additional ingestion detail
- [`docs/DEPLOYMENT_AZURE_INGESTION.md`](docs/DEPLOYMENT_AZURE_INGESTION.md) — deploying the ingestion job
- [`docs/monitoring.md`](docs/monitoring.md) — Azure Monitor / OpenTelemetry tracing
- [`docs/evaluation.md`](docs/evaluation.md), [`docs/safety_evaluation.md`](docs/safety_evaluation.md) — evaluation harnesses
- [`docs/loadtesting.md`](docs/loadtesting.md) — Locust load testing
- [`docs/using_entra_auth.md`](docs/using_entra_auth.md) — Entra auth with PostgreSQL tooling
- [`docs/deploy_existing.md`](docs/deploy_existing.md) — deploying against existing Azure resources

Inherited from the upstream sample and only partly applicable: [`docs/rag_flow.md`](docs/rag_flow.md), [`docs/customize_data.md`](docs/customize_data.md).
