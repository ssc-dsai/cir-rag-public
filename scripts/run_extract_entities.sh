#!/bin/bash
# Extract entities from incident data using LLM
# Uses azd environment values for configuration

POSTGRES_HOST=$(azd env get-value POSTGRES_HOST)
if [ $? -ne 0 ]; then
    echo "Failed to find POSTGRES_HOST in your azd environment. Make sure you run azd up first."
    exit 1
fi
POSTGRES_USERNAME=$(azd env get-value POSTGRES_USERNAME)
POSTGRES_DATABASE=$(azd env get-value POSTGRES_DATABASE)
AZURE_TENANT_ID=$(azd env get-value AZURE_TENANT_ID)

# Azure OpenAI credentials for entity extraction (uses gpt-4o-mini)
OPENAI_CHAT_HOST=$(azd env get-value OPENAI_CHAT_HOST)
AZURE_OPENAI_ENDPOINT=$(azd env get-value AZURE_OPENAI_ENDPOINT)
AZURE_OPENAI_KEY=$(azd env get-value AZURE_OPENAI_KEY)
AZURE_OPENAI_VERSION=$(azd env get-value AZURE_OPENAI_VERSION)

# Disable --user install which conflicts with virtualenv
export PIP_USER=false

. ./scripts/load_python_env.sh

echo "=== Entity Extraction ==="
echo "Connecting to PostgreSQL: $POSTGRES_HOST / $POSTGRES_DATABASE"
echo "Azure OpenAI endpoint: $AZURE_OPENAI_ENDPOINT"
echo "Azure OpenAI key: ${AZURE_OPENAI_KEY:+(set)}"
echo "========================="

# Export environment vars for the script
export OPENAI_CHAT_HOST
export AZURE_OPENAI_ENDPOINT
export AZURE_OPENAI_KEY
export AZURE_OPENAI_VERSION

.venv/bin/python ./scripts/extract_entities.py \
    --host "$POSTGRES_HOST" \
    --username "$POSTGRES_USERNAME" \
    --database "$POSTGRES_DATABASE" \
    --sslmode require \
    --tenant-id "$AZURE_TENANT_ID" \
    "$@"
