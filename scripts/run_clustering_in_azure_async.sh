#!/bin/bash
#
# Run clustering in Azure Container App (async with log streaming)
# This script triggers clustering and streams logs so you can track progress
#

set -e

echo "=== Running clustering in Azure Container App ==="

# Get Azure environment values
RESOURCE_GROUP=$(azd env get-value AZURE_RESOURCE_GROUP)
CONTAINER_APP_NAME=$(azd env get-value AZURE_CONTAINER_APP_NAME)

if [ -z "$RESOURCE_GROUP" ] || [ -z "$CONTAINER_APP_NAME" ]; then
    echo "ERROR: Could not find Azure resource group or container app name"
    echo "Make sure you have run 'azd up' first"
    exit 1
fi

echo "Resource Group: $RESOURCE_GROUP"
echo "Container App: $CONTAINER_APP_NAME"

# Create a temporary script to run clustering
CLUSTER_SCRIPT="
cd /app
echo 'Starting clustering pipeline...'
python scripts/cluster_embeddings.py --min-cluster-size 50 --min-samples 10 --n-components 50
echo 'Starting cluster labeling...'
python scripts/label_clusters.py --samples-per-cluster 15
echo 'Clustering complete!'
"

echo "Triggering clustering job in background..."
az containerapp exec \
    --name $CONTAINER_APP_NAME \
    --resource-group $RESOURCE_GROUP \
    --command "/bin/bash -c '$CLUSTER_SCRIPT'" &

EXEC_PID=$!

# Stream logs to track progress
echo ""
echo "Streaming logs to track progress (press Ctrl+C to stop watching, clustering will continue)..."
sleep 3
az containerapp logs show \
    --name $CONTAINER_APP_NAME \
    --resource-group $RESOURCE_GROUP \
    --follow \
    --tail 100

# Wait for exec to complete
wait $EXEC_PID

echo "=== Clustering complete ==="
