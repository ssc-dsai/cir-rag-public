#!/bin/bash
#
# Setup clustering for incident data
# This script runs after seed data is loaded to:
# 1. Run UMAP + HDBSCAN clustering on embeddings
# 2. Generate human-readable labels for clusters using LLM
#
# Note: Cluster schema is created by setup_postgres_database.py
#

# Check if we should skip clustering (useful for local deployments)
if [ "$SKIP_CLUSTERING" = "true" ]; then
    echo "SKIP_CLUSTERING is set - skipping clustering setup"
    echo "Cluster schema is ready. You can run clustering later with:"
    echo "  python scripts/cluster_embeddings.py --host <host> --username <user> --database <db> --sslmode require --tenant-id <tenant>"
    exit 0
fi

set -e

# Get Azure environment values
POSTGRES_HOST=$(azd env get-value POSTGRES_HOST)
if [ $? -ne 0 ]; then
    echo "Failed to find POSTGRES_HOST in azd environment. Make sure you run azd up first."
    exit 1
fi
POSTGRES_USERNAME=$(azd env get-value POSTGRES_USERNAME)
POSTGRES_DATABASE=$(azd env get-value POSTGRES_DATABASE)
AZURE_TENANT_ID=$(azd env get-value AZURE_TENANT_ID)

# Azure OpenAI credentials for cluster labeling (uses gpt-4o-mini)
OPENAI_CHAT_HOST=$(azd env get-value OPENAI_CHAT_HOST)
AZURE_OPENAI_ENDPOINT=$(azd env get-value AZURE_OPENAI_ENDPOINT)
AZURE_OPENAI_KEY=$(azd env get-value AZURE_OPENAI_KEY)
AZURE_OPENAI_VERSION=$(azd env get-value AZURE_OPENAI_VERSION)

export OPENAI_CHAT_HOST
export AZURE_OPENAI_ENDPOINT
export AZURE_OPENAI_KEY
export AZURE_OPENAI_VERSION

echo "=== Setting up incident clusters ==="

# Load python environment
. ./scripts/load_python_env.sh

# Install clustering dependencies (not included in main app dependencies)
echo "Installing clustering dependencies..."
if ! .venv/bin/pip install --quiet hdbscan umap-learn scikit-learn "psycopg[binary]>=3.1.0" azure-identity; then
    echo "ERROR: Failed to install clustering dependencies."
    echo "This is likely due to Python version or compiler issues on your local machine."
    echo "Cluster schema is ready. You can run clustering later from Azure Cloud Shell:"
    echo "  1. SSH into the container or use Azure Cloud Shell"
    echo "  2. Run: python scripts/cluster_embeddings.py --host <host> --username <user> --database <db> --sslmode require --tenant-id <tenant>"
    exit 0  # Exit successfully to not block deployment
fi

echo "Step 1/2: Running clustering pipeline..."
# Use reasonable defaults for production:
# - No sampling (cluster all data)
# - min-cluster-size=50 (clusters need at least 50 incidents)
# - min-samples=10 (core point threshold)
.venv/bin/python ./scripts/cluster_embeddings.py \
    --min-cluster-size 50 \
    --min-samples 10 \
    --n-components 50 \
    --host $POSTGRES_HOST \
    --username $POSTGRES_USERNAME \
    --database $POSTGRES_DATABASE \
    --sslmode require \
    --tenant-id $AZURE_TENANT_ID

echo "Step 2/2: Generating cluster labels with LLM..."
.venv/bin/python ./scripts/label_clusters.py \
    --samples-per-cluster 15 \
    --host $POSTGRES_HOST \
    --username $POSTGRES_USERNAME \
    --database $POSTGRES_DATABASE \
    --sslmode require \
    --tenant-id $AZURE_TENANT_ID

echo "=== Clustering setup complete ==="
