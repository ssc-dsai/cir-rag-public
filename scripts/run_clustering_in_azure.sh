#!/bin/bash
#
# Run clustering in Azure Container App
# This script executes the clustering pipeline inside the deployed container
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

# Execute clustering command in the container
echo "Executing clustering pipeline in Azure container..."
az containerapp exec \
    --name $CONTAINER_APP_NAME \
    --resource-group $RESOURCE_GROUP \
    --command "/bin/bash -c 'cd /app && python scripts/cluster_embeddings.py --min-cluster-size 50 --min-samples 10 --n-components 50'"

echo "Executing cluster labeling in Azure container..."
az containerapp exec \
    --name $CONTAINER_APP_NAME \
    --resource-group $RESOURCE_GROUP \
    --command "/bin/bash -c 'cd /app && python scripts/label_clusters.py --samples-per-cluster 15'"

echo "=== Clustering complete ==="
