# Deployment Guide: Azure Blob Storage Ingestion

This guide covers deploying the Azure Blob Storage ingestion pipeline to production environments.

## Deployment Options

Choose the deployment option that best fits your infrastructure:

1. **Azure Container Instance** - Simple, serverless container execution
2. **Azure Function** - Event-driven, scheduled execution
3. **Azure Logic App** - Low-code workflow orchestration
4. **Azure ML Pipeline** - Data science workflow integration
5. **VM/Container App** - Traditional VM or long-running container
6. **Azure Kubernetes Service (AKS)** - Kubernetes-based deployment

## Prerequisites

Before deploying, ensure you have:

- [ ] Azure subscription with appropriate permissions
- [ ] Azure Blob Storage account with SAS7BDAT files
- [ ] Azure PostgreSQL Flexible Server
- [ ] Azure OpenAI or OpenAI.com API access
- [ ] Resource group for deployment
- [ ] Tested configuration (see README_AZURE_INGESTION.md)

## Option 1: Azure Container Instance (Recommended)

### Why ACI?

- ✓ Simple deployment model
- ✓ Pay only for execution time
- ✓ Automatic scaling
- ✓ Managed identity support
- ✓ Schedule with Azure Logic App

### Step 1: Build Container Image

Create a `Dockerfile` in the project root:

```dockerfile
# Use Python 3.10 slim image
FROM python:3.10-slim

# Install system dependencies
RUN apt-get update && apt-get install -y \
    gcc \
    g++ \
    libpq-dev \
    && rm -rf /var/lib/apt/lists/*

# Set working directory
WORKDIR /app

# Copy requirements first (for caching)
COPY src/backend/requirements.txt .
COPY scripts/requirements-ingestion.txt ./scripts/
RUN pip install --no-cache-dir -r requirements.txt
RUN pip install --no-cache-dir -r scripts/requirements-ingestion.txt

# Copy application code
COPY config/ ./config/
COPY scripts/ ./scripts/
COPY src/ ./src/

# Set Python path
ENV PYTHONPATH=/app/src/backend

# Run ingestion script
CMD ["python", "scripts/ingest_azure_tables.py", "--config", "config/azure_tables_config.yaml"]
```

### Step 2: Build and Push to Azure Container Registry

```bash
# Login to Azure
az login

# Create Azure Container Registry (if not exists)
az acr create --resource-group cir-rag-rg \
  --name YOUR-REGISTRY-NAME \
  --sku Basic

# Build and push image
az acr build --registry YOUR-REGISTRY-NAME \
  --image cir-ingestion:latest \
  --file Dockerfile .
```

### Step 3: Deploy Container Instance

```bash
# Create container instance with managed identity
az container create \
  --resource-group cir-rag-rg \
  --name cir-ingestion-instance \
  --image YOUR-REGISTRY-NAME.azurecr.io/cir-ingestion:latest \
  --registry-login-server YOUR-REGISTRY-NAME.azurecr.io \
  --assign-identity \
  --restart-policy OnFailure \
  --cpu 2 \
  --memory 8 \
  --environment-variables \
    AZURE_STORAGE_ACCOUNT=yourstorageaccount \
    AZURE_STORAGE_CONTAINER=yourcontainer \
    POSTGRES_HOST=your-postgres.database.azure.com \
    POSTGRES_DATABASE=cir_database \
    POSTGRES_USERNAME=yourusername \
    OPENAI_CHAT_HOST=azure \
    AZURE_OPENAI_ENDPOINT=https://your-openai.openai.azure.com/ \
    AZURE_OPENAI_EMB_DEPLOYMENT=text-embedding-3-large \
  --secure-environment-variables \
    POSTGRES_PASSWORD=yourpassword \
    AZURE_OPENAI_KEY=youropenaikey
```

### Step 4: Schedule with Logic App

Create an Azure Logic App to run the container on a schedule:

1. **Trigger**: Recurrence (daily at 2 AM)
2. **Action**: Create Azure Container Instance
   - Resource Group: `cir-rag-rg`
   - Container Name: `cir-ingestion-{utcnow()}`
   - Image: `YOUR-REGISTRY-NAME.azurecr.io/cir-ingestion:latest`
   - Restart Policy: `OnFailure`

Logic App definition (JSON):

```json
{
  "definition": {
    "$schema": "https://schema.management.azure.com/providers/Microsoft.Logic/schemas/2016-06-01/workflowdefinition.json#",
    "triggers": {
      "Recurrence": {
        "recurrence": {
          "frequency": "Day",
          "interval": 1,
          "schedule": {
            "hours": ["2"],
            "minutes": [0]
          },
          "timeZone": "Eastern Standard Time"
        },
        "type": "Recurrence"
      }
    },
    "actions": {
      "Create_Container_Instance": {
        "type": "ApiConnection",
        "inputs": {
          "host": {
            "connection": {
              "name": "@parameters('$connections')['aci']['connectionId']"
            }
          },
          "method": "put",
          "path": "/subscriptions/@{parameters('subscriptionId')}/resourceGroups/@{parameters('resourceGroupName')}/providers/Microsoft.ContainerInstance/containerGroups/@{concat('cir-ingestion-', utcnow())}",
          "queries": {
            "x-ms-api-version": "2021-09-01"
          },
          "body": {
            "location": "eastus",
            "properties": {
              "containers": [
                {
                  "name": "cir-ingestion",
                  "properties": {
                    "image": "YOUR-REGISTRY-NAME.azurecr.io/cir-ingestion:latest",
                    "resources": {
                      "requests": {
                        "cpu": 2,
                        "memoryInGB": 8
                      }
                    }
                  }
                }
              ],
              "restartPolicy": "OnFailure"
            }
          }
        }
      }
    }
  }
}
```

## Option 2: Azure Function (Timer Trigger)

### Why Azure Function?

- ✓ Event-driven execution
- ✓ Built-in scheduling
- ✓ Automatic scaling
- ✓ Consumption-based pricing

### Step 1: Create Function Project

```bash
func init cir-ingestion-function --python
cd cir-ingestion-function
func new --name IngestAzureBlob --template "Timer trigger"
```

### Step 2: Implement Function

Edit `IngestAzureBlob/__init__.py`:

```python
import logging
import subprocess
import azure.functions as func

def main(mytimer: func.TimerRequest) -> None:
    logging.info('Azure Blob ingestion function triggered')

    # Run ingestion script
    result = subprocess.run([
        "python", "/home/scripts/ingest_azure_tables.py",
        "--config", "/home/config/azure_tables_config.yaml"
    ], capture_output=True, text=True)

    if result.returncode == 0:
        logging.info(f'Ingestion completed successfully: {result.stdout}')
    else:
        logging.error(f'Ingestion failed: {result.stderr}')
        raise Exception(f'Ingestion failed: {result.stderr}')
```

### Step 3: Configure Schedule

Edit `IngestAzureBlob/function.json`:

```json
{
  "scriptFile": "__init__.py",
  "bindings": [
    {
      "name": "mytimer",
      "type": "timerTrigger",
      "direction": "in",
      "schedule": "0 0 2 * * *"
    }
  ]
}
```

Schedule format: `{second} {minute} {hour} {day} {month} {day-of-week}`
- `0 0 2 * * *` = Daily at 2:00 AM
- `0 0 2 * * 1` = Every Monday at 2:00 AM
- `0 0 */6 * * *` = Every 6 hours

### Step 4: Deploy Function

```bash
# Create Function App
az functionapp create \
  --resource-group cir-rag-rg \
  --consumption-plan-location eastus \
  --runtime python \
  --runtime-version 3.10 \
  --functions-version 4 \
  --name cir-ingestion-func \
  --storage-account cirragstrg

# Deploy code
func azure functionapp publish cir-ingestion-func

# Configure app settings
az functionapp config appsettings set \
  --name cir-ingestion-func \
  --resource-group cir-rag-rg \
  --settings \
    AZURE_STORAGE_ACCOUNT=yourstorageaccount \
    AZURE_STORAGE_CONTAINER=yourcontainer \
    POSTGRES_HOST=your-postgres.database.azure.com \
    POSTGRES_DATABASE=cir_database \
    POSTGRES_USERNAME=yourusername \
    POSTGRES_PASSWORD=yourpassword \
    AZURE_OPENAI_ENDPOINT=https://your-openai.openai.azure.com/ \
    AZURE_OPENAI_KEY=youropenaikey
```

## Option 3: Azure ML Pipeline

### Why Azure ML Pipeline?

- ✓ Data science workflow integration
- ✓ Experiment tracking
- ✓ Model versioning
- ✓ Distributed computing

### Step 1: Create ML Workspace

```bash
az ml workspace create \
  --resource-group cir-rag-rg \
  --name cir-ml-workspace
```

### Step 2: Create Pipeline Script

Create `pipeline/ingestion_pipeline.py`:

```python
from azure.ai.ml import MLClient, command
from azure.ai.ml.entities import Environment
from azure.identity import DefaultAzureCredential

# Connect to workspace
ml_client = MLClient(
    DefaultAzureCredential(),
    subscription_id="your-subscription-id",
    resource_group_name="cir-rag-rg",
    workspace_name="cir-ml-workspace"
)

# Define environment
environment = Environment(
    name="cir-ingestion-env",
    description="Environment for CIR ingestion",
    conda_file="environment.yml",
    image="mcr.microsoft.com/azureml/openmpi4.1.0-ubuntu20.04:latest"
)

# Define command job
job = command(
    code="./scripts",
    command="python ingest_azure_tables.py --config ../config/azure_tables_config.yaml",
    environment=environment,
    compute="cpu-cluster",
    display_name="Azure Blob Ingestion"
)

# Submit job
returned_job = ml_client.jobs.create_or_update(job)
print(f"Job submitted: {returned_job.name}")
```

### Step 3: Schedule Pipeline

```python
from azure.ai.ml.entities import JobSchedule, RecurrencePattern, RecurrenceTrigger

# Create schedule
schedule = JobSchedule(
    name="daily-ingestion",
    trigger=RecurrenceTrigger(
        frequency="day",
        interval=1,
        schedule=RecurrencePattern(hours=[2], minutes=[0])
    ),
    create_job=job
)

ml_client.schedules.begin_create_or_update(schedule)
```

## Option 4: VM with Cron Job

### Why VM/Cron?

- ✓ Simple, traditional approach
- ✓ Full control over environment
- ✓ Easy debugging

### Step 1: Set Up VM

```bash
# Create Ubuntu VM
az vm create \
  --resource-group cir-rag-rg \
  --name cir-ingestion-vm \
  --image Ubuntu2204 \
  --size Standard_D4s_v3 \
  --admin-username azureuser \
  --generate-ssh-keys \
  --public-ip-sku Standard
```

### Step 2: Install Dependencies

SSH into the VM and run:

```bash
# Update system
sudo apt update && sudo apt upgrade -y

# Install Python 3.10
sudo apt install -y python3.10 python3.10-venv python3-pip

# Clone repository
git clone https://github.com/your-org/cir-rag.git
cd cir-rag

# Install dependencies
python3.10 -m venv venv
source venv/bin/activate
pip install -r src/backend/requirements.txt
pip install -r scripts/requirements-ingestion.txt

# Create .env file
cp .env.example .env
nano .env  # Edit with your credentials
```

### Step 3: Create Cron Job

```bash
# Edit crontab
crontab -e

# Add this line for daily execution at 2 AM
0 2 * * * cd /home/azureuser/cir-rag && /home/azureuser/cir-rag/venv/bin/python scripts/ingest_azure_tables.py --config config/azure_tables_config.yaml >> logs/ingestion.log 2>&1
```

### Step 4: Set Up Logging

```bash
# Create log directory
mkdir -p logs

# Set up log rotation
sudo nano /etc/logrotate.d/cir-ingestion
```

Add this content:

```
/home/azureuser/cir-rag/logs/ingestion.log {
    daily
    rotate 7
    compress
    delaycompress
    missingok
    notifempty
}
```

## Security Best Practices

### 1. Use Managed Identity

Instead of API keys, use Azure Managed Identity:

```bash
# Assign managed identity to container/function/VM
az container identity assign \
  --resource-group cir-rag-rg \
  --name cir-ingestion-instance

# Grant blob storage access
az role assignment create \
  --assignee <managed-identity-principal-id> \
  --role "Storage Blob Data Reader" \
  --scope /subscriptions/<subscription-id>/resourceGroups/cir-rag-rg/providers/Microsoft.Storage/storageAccounts/<storage-account>

# Grant PostgreSQL access
az role assignment create \
  --assignee <managed-identity-principal-id> \
  --role "Azure Database for PostgreSQL Flexible Server Contributor" \
  --scope /subscriptions/<subscription-id>/resourceGroups/cir-rag-rg/providers/Microsoft.DBforPostgreSQL/flexibleServers/<postgres-server>
```

Then remove API keys from environment variables:

```bash
# No need for these with managed identity:
# AZURE_STORAGE_KEY (removed)
# POSTGRES_PASSWORD (use managed identity auth)
```

### 2. Use Azure Key Vault

Store sensitive credentials in Azure Key Vault:

```bash
# Create Key Vault
az keyvault create \
  --name cir-rag-kv \
  --resource-group cir-rag-rg \
  --location eastus

# Store secrets
az keyvault secret set --vault-name cir-rag-kv --name postgres-password --value "yourpassword"
az keyvault secret set --vault-name cir-rag-kv --name openai-key --value "youropenaikey"

# Grant access to managed identity
az keyvault set-policy \
  --name cir-rag-kv \
  --object-id <managed-identity-principal-id> \
  --secret-permissions get list
```

Update ingestion script to read from Key Vault:

```python
from azure.identity import DefaultAzureCredential
from azure.keyvault.secrets import SecretClient

credential = DefaultAzureCredential()
vault_url = "https://cir-rag-kv.vault.azure.net/"
client = SecretClient(vault_url=vault_url, credential=credential)

postgres_password = client.get_secret("postgres-password").value
openai_key = client.get_secret("openai-key").value
```

### 3. Network Security

Lock down network access:

```bash
# Create Virtual Network
az network vnet create \
  --resource-group cir-rag-rg \
  --name cir-vnet \
  --address-prefix 10.0.0.0/16 \
  --subnet-name default \
  --subnet-prefix 10.0.0.0/24

# Create private endpoint for Blob Storage
az network private-endpoint create \
  --resource-group cir-rag-rg \
  --name blob-endpoint \
  --vnet-name cir-vnet \
  --subnet default \
  --private-connection-resource-id <storage-account-id> \
  --group-id blob \
  --connection-name blob-connection

# Create private endpoint for PostgreSQL
az network private-endpoint create \
  --resource-group cir-rag-rg \
  --name postgres-endpoint \
  --vnet-name cir-vnet \
  --subnet default \
  --private-connection-resource-id <postgres-server-id> \
  --group-id postgresqlServer \
  --connection-name postgres-connection

# Disable public access
az storage account update \
  --name yourstorageaccount \
  --resource-group cir-rag-rg \
  --public-network-access Disabled

az postgres flexible-server update \
  --resource-group cir-rag-rg \
  --name your-postgres \
  --public-network-access Disabled
```

### 4. Least Privilege Access

Grant minimal required permissions:

- Blob Storage: `Storage Blob Data Reader` (not Contributor)
- PostgreSQL: Database-specific access (not admin)
- Key Vault: `Get` and `List` secrets only (not Set/Delete)

## Monitoring and Alerting

### 1. Application Insights

Enable Application Insights for monitoring:

```bash
# Create Application Insights
az monitor app-insights component create \
  --app cir-ingestion-insights \
  --location eastus \
  --resource-group cir-rag-rg

# Get instrumentation key
az monitor app-insights component show \
  --app cir-ingestion-insights \
  --resource-group cir-rag-rg \
  --query instrumentationKey
```

Add to environment variables:

```bash
APPLICATIONINSIGHTS_CONNECTION_STRING=InstrumentationKey=your-key-here
```

### 2. Log Analytics

Query logs in Azure Portal:

```kusto
// Failed ingestion runs
ContainerInstanceLog_CL
| where Message contains "ERROR"
| project TimeGenerated, Message

// Ingestion metrics
ContainerInstanceLog_CL
| where Message contains "Total processing time"
| parse Message with * "Total processing time: " ProcessingTime:real " minutes"
| summarize avg(ProcessingTime), max(ProcessingTime) by bin(TimeGenerated, 1d)
```

### 3. Alerts

Create alert rules:

```bash
# Alert on ingestion failure
az monitor metrics alert create \
  --name ingestion-failure-alert \
  --resource-group cir-rag-rg \
  --scopes /subscriptions/<subscription-id>/resourceGroups/cir-rag-rg/providers/Microsoft.ContainerInstance/containerGroups/cir-ingestion-instance \
  --condition "count FailedContainerCount > 0" \
  --window-size 5m \
  --evaluation-frequency 1m \
  --action email support@example.com

# Alert on long execution time
az monitor metrics alert create \
  --name ingestion-slow-alert \
  --resource-group cir-rag-rg \
  --scopes /subscriptions/<subscription-id>/resourceGroups/cir-rag-rg/providers/Microsoft.ContainerInstance/containerGroups/cir-ingestion-instance \
  --condition "average Duration > 3600" \
  --window-size 5m \
  --evaluation-frequency 1m \
  --action email support@example.com
```

## Disaster Recovery

### 1. Backup Strategy

- **PostgreSQL**: Enable automated backups with point-in-time restore
- **Blob Storage**: Enable soft delete and versioning
- **Configuration**: Store in git repository

```bash
# Enable PostgreSQL backup
az postgres flexible-server update \
  --resource-group cir-rag-rg \
  --name your-postgres \
  --backup-retention 30 \
  --geo-redundant-backup Enabled

# Enable blob soft delete
az storage blob service-properties delete-policy update \
  --days-retained 30 \
  --account-name yourstorageaccount \
  --enable true

# Enable blob versioning
az storage account blob-service-properties update \
  --account-name yourstorageaccount \
  --resource-group cir-rag-rg \
  --enable-versioning true
```

### 2. Recovery Procedures

**Scenario 1: Ingestion script corrupts data**

```bash
# Restore PostgreSQL to point-in-time before ingestion
az postgres flexible-server restore \
  --resource-group cir-rag-rg \
  --name your-postgres-restored \
  --source-server your-postgres \
  --restore-time "2024-01-15T14:00:00Z"
```

**Scenario 2: Blob storage data corruption**

```bash
# Restore from previous version
az storage blob restore \
  --account-name yourstorageaccount \
  --time-to-restore "2024-01-15T14:00:00Z" \
  --blob-range your-container/DIM_DEMAND_CIR_DETAILS.sas7bdat.zip
```

## Cost Optimization

### Estimated Monthly Costs

**Option 1: Azure Container Instance (scheduled daily)**
- Container execution: ~$20/month (2 CPU, 8 GB RAM, 1 hour/day)
- Storage: ~$20/month (100 GB blob storage)
- PostgreSQL: ~$150/month (4 vCore, 32 GB RAM)
- OpenAI embeddings: ~$100/month (assuming 100K rows/day)
- **Total: ~$290/month**

**Option 2: Azure Function**
- Function execution: ~$5/month (consumption plan)
- Storage: ~$20/month
- PostgreSQL: ~$150/month
- OpenAI embeddings: ~$100/month
- **Total: ~$275/month**

**Option 3: VM with Cron**
- VM (Standard_D4s_v3): ~$140/month (running 24/7)
- Storage: ~$20/month
- PostgreSQL: ~$150/month
- OpenAI embeddings: ~$100/month
- **Total: ~$410/month**

### Cost Reduction Strategies

1. **Use reserved instances** for PostgreSQL (up to 60% savings)
2. **Stop VM when not in use** (if using VM option)
3. **Use Azure OpenAI** instead of OpenAI.com (often cheaper)
4. **Batch processing** to reduce API calls
5. **Skip unchanged rows** (already implemented in script)

## Testing Deployment

Before going to production:

### 1. Test in Non-Production Environment

```bash
# Deploy to test environment
az container create \
  --resource-group cir-rag-test-rg \
  --name cir-ingestion-test \
  --image YOUR-REGISTRY-NAME.azurecr.io/cir-ingestion:latest \
  --environment-variables \
    POSTGRES_HOST=test-postgres.database.azure.com \
    # ... other test variables
```

### 2. Validate Data Quality

```sql
-- Check row counts
SELECT COUNT(*) FROM items;

-- Check for duplicates
SELECT incident, COUNT(*)
FROM items
GROUP BY incident
HAVING COUNT(*) > 1;

-- Check embeddings exist
SELECT COUNT(*) FROM items WHERE embedding IS NULL;

-- Check entities extracted
SELECT COUNT(DISTINCT incident_id) FROM incident_entities;

-- Check clusters assigned
SELECT cluster, COUNT(*) FROM items WHERE cluster IS NOT NULL GROUP BY cluster;
```

### 3. Performance Testing

```bash
# Run with sample data first
python scripts/ingest_azure_tables.py --config config/azure_tables_config.yaml --sample 1000 --dry-run

# Measure execution time
time python scripts/ingest_azure_tables.py --config config/azure_tables_config.yaml
```

## Rollback Plan

If deployment fails:

1. **Stop scheduled execution** (Logic App, cron, etc.)
2. **Restore database** from backup (see Disaster Recovery)
3. **Roll back to previous container image**:

```bash
az container create \
  --resource-group cir-rag-rg \
  --name cir-ingestion-instance \
  --image YOUR-REGISTRY-NAME.azurecr.io/cir-ingestion:previous-version
```

4. **Verify chatbot functionality**
5. **Investigate and fix issue** in development
6. **Retest and redeploy**

## Support and Troubleshooting

### Common Issues

1. **Container keeps restarting**: Check logs with `az container logs`
2. **Authentication failures**: Verify managed identity permissions
3. **Out of memory**: Increase container memory or use batching
4. **Slow performance**: Check database indexes, enable connection pooling

### Getting Help

- Check logs: `az container logs --resource-group cir-rag-rg --name cir-ingestion-instance`
- View metrics: Azure Portal → Container Instance → Metrics
- Check Application Insights: Azure Portal → Application Insights → Failures

## Next Steps

After successful deployment:

1. Monitor first few executions
2. Set up alerting for failures
3. Document any customizations
4. Train team on monitoring and troubleshooting
5. Schedule regular reviews of data quality
