#!/bin/bash
#
# Run clustering with temporary resource scaling
# This scales up the container app before clustering, then scales back down
#

set -e

echo "=== Running clustering in Azure Container App (with scaling) ==="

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

# Get current configuration
echo "Getting current container configuration..."
CURRENT_CONFIG=$(az containerapp show --name $CONTAINER_APP_NAME --resource-group $RESOURCE_GROUP --query "properties.template.containers[0].resources" -o json)
CURRENT_CPU=$(echo $CURRENT_CONFIG | jq -r '.cpu')
CURRENT_MEMORY=$(echo $CURRENT_CONFIG | jq -r '.memory')

echo "Current resources: CPU=$CURRENT_CPU, Memory=$CURRENT_MEMORY"

# Scale up for clustering
echo "Scaling up to CPU=2.0, Memory=4Gi for clustering..."
az containerapp update \
    --name $CONTAINER_APP_NAME \
    --resource-group $RESOURCE_GROUP \
    --cpu 2.0 \
    --memory 4Gi

echo "Waiting for scale-up to complete..."
sleep 10

# Run clustering
echo "Executing clustering pipeline..."
az containerapp exec \
    --name $CONTAINER_APP_NAME \
    --resource-group $RESOURCE_GROUP \
    --command "/bin/bash -c 'cd /app && python scripts/cluster_embeddings.py --min-cluster-size 50 --min-samples 10 --n-components 50 && python scripts/label_clusters.py --samples-per-cluster 15'"

# Scale back down
echo "Scaling back to original configuration: CPU=$CURRENT_CPU, Memory=$CURRENT_MEMORY..."
az containerapp update \
    --name $CONTAINER_APP_NAME \
    --resource-group $RESOURCE_GROUP \
    --cpu $CURRENT_CPU \
    --memory $CURRENT_MEMORY

echo "=== Clustering complete and resources restored ==="
