# Azure Blob Storage Ingestion Pipeline

This document explains how to ingest SAS7BDAT tables from Azure Blob Storage into the CIR-RAG system.

## Overview

The pipeline performs these steps:
1. **Download** SAS7BDAT.zip files from Azure Blob Storage
2. **Transform** data to match the `cir_database` schema
3. **Incremental Update** PostgreSQL (only new/changed rows)
4. **Generate Embeddings** for new/updated rows
5. **Extract Entities** using LLM
6. **Update Clusters** (optional)

## Quick Start

### 1. Set Up Configuration

Edit `config/azure_tables_config.yaml`:

```yaml
azure:
  storage_account_name: "your_storage_account"
  container_name: "your_container"
  auth_method: "default_credential"

tables:
  - name: "dim_demand_cir_details"
    blob_name: "DIM_DEMAND_CIR_DETAILS.sas7bdat"
    is_zipped: true
    enabled: true
```

### 2. Set Environment Variables

```bash
# Azure Storage
export AZURE_STORAGE_ACCOUNT="your_storage_account"
export AZURE_STORAGE_CONTAINER="your_container"

# PostgreSQL
export POSTGRES_HOST="your-postgres.database.azure.com"
export POSTGRES_DATABASE="your_database"
export POSTGRES_USERNAME="your_username"

# OpenAI (for embeddings)
export AZURE_OPENAI_ENDPOINT="https://your-openai.openai.azure.com/"
export AZURE_OPENAI_KEY="your_key"
```

### 3. Test Configuration

```bash
# Test Azure connection and data transformation
python scripts/test_azure_ingestion.py --config config/azure_tables_config.yaml --sample 100
```

This will:
- ✓ Connect to Azure Blob Storage
- ✓ Download and extract the SAS7BDAT file
- ✓ Test column mapping
- ✓ Show sample transformed data
- ✓ Display data statistics

### 4. Run Ingestion (Dry Run First)

```bash
# Dry run (no database changes)
python scripts/ingest_azure_tables.py \\
    --config config/azure_tables_config.yaml \\
    --dry-run

# Actual run
python scripts/ingest_azure_tables.py \\
    --config config/azure_tables_config.yaml
```

## Configuration Reference

### Column Mapping

The `column_mapping` section maps SAS7BDAT columns to database columns:

```yaml
column_mapping:
  branch: "BRANCH_SRC"           # SAS column → DB column
  incident: "CIR_NMBR"
  incident_impact_description: "IMPACT_DESC"
  # ... etc
```

### Embedding Columns

These columns are concatenated to create the embedding text:

```yaml
embedding_columns:
  - name: "affected_customers"
    label: "Customer"
  - name: "branch"
    label: "Branch"
  - name: "incident"
    label: "Incident"
  - name: "actual_start_time"
    label: "Time"
  - name: "incident_impact_description"
    label: "Description"
  - name: "cause"
    label: "Cause"
  - name: "resolution"
    label: "Resolution"
```

This generates text like:
```
Customer: Public Services
Branch: Finance
Incident: 12345
Time: 2024-01-15
Description: Network outage...
Cause: Router failure
Resolution: Replaced hardware
```

### Date Transformations

```yaml
transformations:
  date_formats:
    actual_start_time: "%Y-%m-%d %H:%M:%S"
    reported_start_time: "%Y-%m-%d %H:%M:%S"
    resolution_time: "%Y-%m-%d %H:%M:%S"
```

### Processing Options

```yaml
processing:
  db_batch_size: 1000              # Commit every N rows
  update_existing: false           # Update if row exists?
  generate_embeddings: true        # Generate embeddings?
  auto_extract_entities: false     # Extract entities automatically?
  auto_cluster: false              # Re-cluster after ingestion?
```

## Incremental Updates

The pipeline detects changes by:
1. **Checking if incident exists** (by `incident` column)
2. **Computing content hash** (MD5 of all non-metadata columns)
3. **Comparing hashes** to detect changes
4. **Updating only changed rows**

### What Gets Updated

- ✓ New rows → Inserted
- ✓ Changed rows → Updated (with new embeddings)
- ✓ Unchanged rows → Skipped

### Change Detection

The hash includes all columns EXCEPT:
- `embedding_3l`, `embedding_nomic` (recomputed)
- `extracted_entities` (recomputed)
- `cluster_id` (recomputed)
- Auto-generated fields (`id`, `created_at`, etc.)

## Scheduling Options

### Option 1: Azure Logic App (Simplest)

1. Create Logic App in Azure Portal
2. Add trigger: **Recurrence** (e.g., daily at 2 AM)
3. Add action: **Azure Container Instances - Create or update**
4. Configure container to run the ingestion script

Cost: ~$0.01/day

### Option 2: Azure Function with Timer Trigger

```python
# function_app.py
import azure.functions as func
import subprocess

app = func.FunctionApp()

@app.schedule(schedule="0 0 2 * * *", arg_name="myTimer")  # 2 AM daily
def ingest_azure_tables(myTimer: func.TimerRequest):
    subprocess.run([
        "python", "scripts/ingest_azure_tables.py",
        "--config", "config/azure_tables_config.yaml"
    ])
```

Cost: Nearly free (consumption plan)

### Option 3: Azure ML Pipeline Schedule

If you're using Azure ML Studio:

1. Convert notebook to pipeline
2. Add schedule trigger
3. Configure to run daily/weekly

### Option 4: Cron Job (Simple)

On a VM or your local machine:

```bash
# Add to crontab
0 2 * * * cd /path/to/project && python scripts/ingest_azure_tables.py --config config/azure_tables_config.yaml
```

## Post-Ingestion Tasks

### 1. Extract Entities (Recommended)

After ingestion, extract entities from new rows:

```bash
python scripts/extract_entities.py --batch-size 100
```

This uses GPT-4o-mini to extract:
- Sites/Locations
- Systems/Applications
- Technologies/Tools
- Keywords

### 2. Update Clusters

If significant data was added, re-cluster:

```bash
# Full re-cluster (recommended weekly/monthly)
python scripts/cluster_embeddings.py

# Label clusters with human-readable names
python scripts/label_clusters.py
```

For incremental clustering (assign new rows to existing clusters):
```bash
python scripts/cluster_embeddings.py --incremental
```

## Troubleshooting

### Azure Authentication Issues

```bash
# Login with Azure CLI
az login

# Verify access to storage
az storage blob list --account-name <account> --container-name <container> --auth-mode login
```

### PostgreSQL Connection Issues

```bash
# Test PostgreSQL connection
psql "host=your-host.database.azure.com port=5432 dbname=your_db user=your_user sslmode=require"
```

### Missing SAS Columns

If you see "Missing SAS columns" warnings:
1. Check the actual column names in your SAS file
2. Update `column_mapping` in config
3. Re-run test script

### Date Parsing Errors

If date parsing fails:
1. Check sample dates in your data
2. Update `date_formats` in config
3. Common formats:
   - `%Y-%m-%d %H:%M:%S` → 2024-01-15 14:30:00
   - `%Y-%m-%d` → 2024-01-15
   - `%d/%m/%Y` → 15/01/2024

### Memory Issues

For large tables (>1M rows):
1. Process in batches
2. Use a larger compute instance
3. Or use Azure Data Factory with Spark

## Monitoring

### Ingestion Statistics

After each run, you'll see:

```
INGESTION STATISTICS
================================================================================
Rows processed: 385,234
Rows inserted: 1,245
Rows updated: 523
Rows skipped: 383,466
Embeddings generated: 1,768
Entities extracted: 1,768
================================================================================
```

### Log Files

Logs are written to `logs/azure_ingestion.log`:

```bash
# View recent logs
tail -f logs/azure_ingestion.log

# Search for errors
grep ERROR logs/azure_ingestion.log
```

## Dependencies

Required Python packages:

```bash
pip install pandas azure-storage-blob azure-identity pyyaml sqlalchemy psycopg2-binary openai pgvector
```

## Best Practices

1. **Always dry-run first** - Use `--dry-run` to test before making changes
2. **Test with samples** - Use test script with `--sample 100` first
3. **Schedule during off-hours** - Run ingestion when chatbot usage is low
4. **Monitor logs** - Check logs after each run for errors
5. **Backup database** - Take snapshots before major ingestions
6. **Re-cluster periodically** - Full re-cluster weekly or monthly
7. **Update entities separately** - Entity extraction is slow, run it as a separate scheduled job

## Next Steps

1. ✓ Test configuration with `test_azure_ingestion.py`
2. ✓ Run dry-run ingestion
3. ✓ Run actual ingestion
4. ✓ Extract entities for new rows
5. ✓ Update clusters if needed
6. ✓ Set up scheduling
7. ✓ Monitor first few runs

## Support

For issues or questions:
1. Check the troubleshooting section above
2. Review logs in `logs/azure_ingestion.log`
3. Test with sample data first
4. Verify Azure and PostgreSQL connectivity

## Architecture Diagram

```
Azure Blob Storage (SAS7BDAT.zip)
         ↓
    Download & Extract
         ↓
   Column Mapping & Transform
         ↓
    Incremental Update Check
    (hash-based change detection)
         ↓
   ┌─────┴─────┬────────────┐
   ↓           ↓            ↓
New Rows   Changed Rows  Unchanged
   ↓           ↓            ↓
Insert     Update       Skip
   ↓           ↓
Generate Embeddings
   ↓
Extract Entities
   ↓
PostgreSQL cir_database
   ↓
Update Clusters
   ↓
CIR-RAG Chatbot
```
