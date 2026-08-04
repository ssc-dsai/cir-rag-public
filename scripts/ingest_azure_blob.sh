#!/bin/bash
# Ingest data from Azure Blob Storage to PostgreSQL
# Uses azd environment values for configuration

POSTGRES_HOST=$(azd env get-value POSTGRES_HOST)
if [ $? -ne 0 ]; then
    echo "Failed to find POSTGRES_HOST in your azd environment. Make sure you run azd up first."
    exit 1
fi
POSTGRES_USERNAME=$(azd env get-value POSTGRES_USERNAME)
POSTGRES_DATABASE=$(azd env get-value POSTGRES_DATABASE)
AZURE_TENANT_ID=$(azd env get-value AZURE_TENANT_ID)
AZURE_STORAGE_ACCOUNT=$(azd env get-value AZURE_STORAGE_ACCOUNT)
AZURE_STORAGE_CONTAINER=$(azd env get-value AZURE_STORAGE_CONTAINER)

# Azure OpenAI credentials for embeddings
OPENAI_EMBED_HOST=$(azd env get-value OPENAI_EMBED_HOST)
AZURE_OPENAI_ENDPOINT=$(azd env get-value AZURE_OPENAI_ENDPOINT)
AZURE_OPENAI_KEY=$(azd env get-value AZURE_OPENAI_KEY)
AZURE_OPENAI_VERSION=$(azd env get-value AZURE_OPENAI_VERSION)
AZURE_OPENAI_EMBED_DEPLOYMENT=$(azd env get-value AZURE_OPENAI_EMBED_DEPLOYMENT)

# Disable --user install which conflicts with virtualenv
export PIP_USER=false

. ./scripts/load_python_env.sh

# Install ingestion-specific dependencies
echo "Installing ingestion dependencies..."
.venv/bin/python -m pip --quiet --disable-pip-version-check install -r scripts/requirements-ingestion.txt

echo "Connecting to PostgreSQL: $POSTGRES_HOST / $POSTGRES_DATABASE"
echo "Azure Storage: $AZURE_STORAGE_ACCOUNT / $AZURE_STORAGE_CONTAINER"
echo "=== Azure OpenAI Configuration ==="
echo "OPENAI_EMBED_HOST: $OPENAI_EMBED_HOST"
echo "AZURE_OPENAI_ENDPOINT: $AZURE_OPENAI_ENDPOINT"
echo "AZURE_OPENAI_EMBED_DEPLOYMENT: $AZURE_OPENAI_EMBED_DEPLOYMENT"
echo "AZURE_OPENAI_VERSION: $AZURE_OPENAI_VERSION"
echo "AZURE_OPENAI_KEY: ${AZURE_OPENAI_KEY:+(set)}"
echo "=================================="

# Export environment vars for the script
export AZURE_STORAGE_ACCOUNT
export AZURE_STORAGE_CONTAINER
export OPENAI_EMBED_HOST
export AZURE_OPENAI_ENDPOINT
export AZURE_OPENAI_KEY
export AZURE_OPENAI_VERSION
export AZURE_OPENAI_EMBED_DEPLOYMENT

.venv/bin/python ./scripts/ingest_azure_tables.py \
    --config config/azure_tables_config.yaml \
    --host "$POSTGRES_HOST" \
    --username "$POSTGRES_USERNAME" \
    --database "$POSTGRES_DATABASE" \
    --sslmode require \
    --tenant-id "$AZURE_TENANT_ID" \
    "$@"
