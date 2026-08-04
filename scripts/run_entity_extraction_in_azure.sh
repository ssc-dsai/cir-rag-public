#!/bin/bash
#
# Run entity extraction in Azure Container App
# This script executes entity extraction inside the deployed container
#

set -e

echo "=== Running entity extraction in Azure Container App ==="

# Get Azure environment values
RESOURCE_GROUP=$(azd env get-value AZURE_RESOURCE_GROUP)
CONTAINER_APP_NAME=$(azd env get-value AZURE_CONTAINER_APP_NAME)
POSTGRES_HOST=$(azd env get-value POSTGRES_HOST)
POSTGRES_DATABASE=$(azd env get-value POSTGRES_DATABASE)
POSTGRES_USERNAME=$(azd env get-value POSTGRES_USERNAME)
AZURE_TENANT_ID=$(azd env get-value AZURE_TENANT_ID)

if [ -z "$RESOURCE_GROUP" ] || [ -z "$CONTAINER_APP_NAME" ]; then
    echo "ERROR: Could not find Azure resource group or container app name"
    echo "Make sure you have run 'azd up' first"
    exit 1
fi

echo "Resource Group: $RESOURCE_GROUP"
echo "Container App: $CONTAINER_APP_NAME"
echo "Database Host: $POSTGRES_HOST"
echo ""
echo "This may take several hours depending on incident count..."
echo ""

# Execute entity extraction command in the container
echo "Executing entity extraction in Azure container..."
az containerapp exec \
    --name $CONTAINER_APP_NAME \
    --resource-group $RESOURCE_GROUP \
    --command "/bin/bash -c 'cd /app && python scripts/extract_entities.py --host $POSTGRES_HOST --database $POSTGRES_DATABASE --username $POSTGRES_USERNAME --sslmode require --tenant-id $AZURE_TENANT_ID --batch-size 50'"

echo ""
echo "=== Entity extraction complete ==="
echo "Entities have been extracted and stored in the extracted_entities column."
echo "Users can now query by sites, systems, technologies, and keywords."
