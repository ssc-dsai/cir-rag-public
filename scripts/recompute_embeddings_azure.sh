#!/bin/bash
# Recompute incident embeddings against Azure PostgreSQL + Azure OpenAI
# Uses azd environment values for credentials
#
# Usage:
#   ./scripts/recompute_embeddings_azure.sh
#   ./scripts/recompute_embeddings_azure.sh --batch-size 100

set -e

POSTGRES_HOST=$(azd env get-value POSTGRES_HOST)
if [ $? -ne 0 ]; then
    echo "Failed to find POSTGRES_HOST in your azd environment. Make sure you run azd up first."
    exit 1
fi
POSTGRES_USERNAME=$(azd env get-value POSTGRES_USERNAME)
POSTGRES_DATABASE=$(azd env get-value POSTGRES_DATABASE)
AZURE_TENANT_ID=$(azd env get-value AZURE_TENANT_ID)

# Azure OpenAI credentials
OPENAI_EMBED_HOST=$(azd env get-value OPENAI_EMBED_HOST)
AZURE_OPENAI_ENDPOINT=$(azd env get-value AZURE_OPENAI_ENDPOINT)
AZURE_OPENAI_KEY=$(azd env get-value AZURE_OPENAI_KEY)
AZURE_OPENAI_VERSION=$(azd env get-value AZURE_OPENAI_VERSION)
AZURE_OPENAI_EMBED_DEPLOYMENT=$(azd env get-value AZURE_OPENAI_EMBED_DEPLOYMENT)
AZURE_OPENAI_EMBED_MODEL=$(azd env get-value AZURE_OPENAI_EMBED_MODEL)
AZURE_OPENAI_EMBED_DIMENSIONS=$(azd env get-value AZURE_OPENAI_EMBED_DIMENSIONS)
AZURE_OPENAI_EMBEDDING_COLUMN=$(azd env get-value AZURE_OPENAI_EMBEDDING_COLUMN)

# Disable --user install which conflicts with virtualenv
export PIP_USER=false

. ./scripts/load_python_env.sh

echo "=== Recompute Incident Embeddings (Azure) ==="
echo "PostgreSQL: $POSTGRES_HOST / $POSTGRES_DATABASE"
echo "OpenAI endpoint: $AZURE_OPENAI_ENDPOINT"
echo "Embed model: $AZURE_OPENAI_EMBED_MODEL (${AZURE_OPENAI_EMBED_DIMENSIONS} dims)"
echo ""

# Export all required environment variables
export POSTGRES_HOST
export POSTGRES_USERNAME
export POSTGRES_DATABASE
export POSTGRES_SSL=require
export OPENAI_EMBED_HOST
export AZURE_OPENAI_ENDPOINT
export AZURE_OPENAI_KEY
export AZURE_OPENAI_VERSION
export AZURE_OPENAI_EMBED_DEPLOYMENT
export AZURE_OPENAI_EMBED_MODEL
export AZURE_OPENAI_EMBED_DIMENSIONS
export AZURE_OPENAI_EMBEDDING_COLUMN
export AZURE_TENANT_ID

.venv/bin/python src/backend/fastapi_app/update_embeddings.py --recompute "$@"
