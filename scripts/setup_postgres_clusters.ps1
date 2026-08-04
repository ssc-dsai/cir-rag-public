#
# Setup clustering for incident data
# This script runs after seed data is loaded to:
# 1. Run UMAP + HDBSCAN clustering on embeddings
# 2. Generate human-readable labels for clusters using LLM
#
# Note: Cluster schema is created by setup_postgres_database.py
#

$ErrorActionPreference = "Stop"

# Get Azure environment values
$POSTGRES_HOST = azd env get-value POSTGRES_HOST
if ($LASTEXITCODE -ne 0) {
    Write-Host "Failed to find POSTGRES_HOST in azd environment. Make sure you run azd up first."
    exit 1
}
$POSTGRES_USERNAME = azd env get-value POSTGRES_USERNAME
$POSTGRES_DATABASE = azd env get-value POSTGRES_DATABASE
$AZURE_TENANT_ID = azd env get-value AZURE_TENANT_ID

# Azure OpenAI credentials for cluster labeling (uses gpt-4o-mini)
$OPENAI_CHAT_HOST = azd env get-value OPENAI_CHAT_HOST
$AZURE_OPENAI_ENDPOINT = azd env get-value AZURE_OPENAI_ENDPOINT
$AZURE_OPENAI_KEY = azd env get-value AZURE_OPENAI_KEY
$AZURE_OPENAI_VERSION = azd env get-value AZURE_OPENAI_VERSION

$env:OPENAI_CHAT_HOST = $OPENAI_CHAT_HOST
$env:AZURE_OPENAI_ENDPOINT = $AZURE_OPENAI_ENDPOINT
$env:AZURE_OPENAI_KEY = $AZURE_OPENAI_KEY
$env:AZURE_OPENAI_VERSION = $AZURE_OPENAI_VERSION

Write-Host "=== Setting up incident clusters ===" -ForegroundColor Cyan

# Load python environment
. .\scripts\load_python_env.ps1

# Install clustering dependencies (not included in main app dependencies)
Write-Host "Installing clustering dependencies..." -ForegroundColor Yellow
.venv\Scripts\pip install --quiet hdbscan umap-learn scikit-learn "psycopg[binary]>=3.1.0" azure-identity

Write-Host "Step 1/2: Running clustering pipeline..." -ForegroundColor Yellow
# Use reasonable defaults for production:
# - No sampling (cluster all data)
# - min-cluster-size=50 (clusters need at least 50 incidents)
# - min-samples=10 (core point threshold)
.venv\Scripts\python .\scripts\cluster_embeddings.py `
    --min-cluster-size 50 `
    --min-samples 10 `
    --n-components 50 `
    --host $POSTGRES_HOST `
    --username $POSTGRES_USERNAME `
    --database $POSTGRES_DATABASE `
    --sslmode require `
    --tenant-id $AZURE_TENANT_ID

Write-Host "Step 2/2: Generating cluster labels with LLM..." -ForegroundColor Yellow
.venv\Scripts\python .\scripts\label_clusters.py `
    --samples-per-cluster 15 `
    --host $POSTGRES_HOST `
    --username $POSTGRES_USERNAME `
    --database $POSTGRES_DATABASE `
    --sslmode require `
    --tenant-id $AZURE_TENANT_ID

Write-Host "=== Clustering setup complete ===" -ForegroundColor Green
