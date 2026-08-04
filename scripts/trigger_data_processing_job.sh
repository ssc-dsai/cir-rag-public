#!/bin/bash
# Trigger the data processing Container App Job in Azure
# This script:
# 1. Builds the job Docker image in Azure Container Registry
# 2. Updates the Container App Job with the new image
# 3. Triggers the job and polls for completion

set -e

# Parse arguments
NO_WAIT=false
for arg in "$@"; do
    case $arg in
        --no-wait) NO_WAIT=true ;;
    esac
done

echo "=== Data Processing Job Trigger ==="

# Get environment values from azd
RESOURCE_GROUP=$(azd env get-value AZURE_RESOURCE_GROUP)
if [ $? -ne 0 ]; then
    echo "Failed to find AZURE_RESOURCE_GROUP in your azd environment. Make sure you run azd up first."
    exit 1
fi

ACR_NAME=$(azd env get-value AZURE_CONTAINER_REGISTRY_NAME)
JOB_NAME=$(azd env get-value DATA_PROCESSING_JOB_NAME)

echo "Resource Group: $RESOURCE_GROUP"
echo "Container Registry: $ACR_NAME"
echo "Job Name: $JOB_NAME"

# Step 1: Build the job image in Azure Container Registry
ACR_LOGIN_SERVER=$(az acr show --name "$ACR_NAME" --query loginServer -o tsv)
IMAGE_TAG="${ACR_LOGIN_SERVER}/data-processing-job:$(date +%Y%m%d%H%M%S)"

echo ""
echo "Step 1/3: Building job image in Azure Container Registry..."
echo "Image: $IMAGE_TAG"
az acr build \
    --registry "$ACR_NAME" \
    --image "data-processing-job:$(date +%Y%m%d%H%M%S)" \
    --file Dockerfile.jobs \
    . \
    --no-logs

echo "Image built successfully."

# Get the latest image tag from ACR
LATEST_TAG=$(az acr repository show-tags --name "$ACR_NAME" --repository data-processing-job --orderby time_desc --top 1 -o tsv)
IMAGE_TAG="${ACR_LOGIN_SERVER}/data-processing-job:${LATEST_TAG}"
echo "Using image: $IMAGE_TAG"

# Step 2: Update the Container App Job with the new image
echo ""
echo "Step 2/3: Updating Container App Job with new image..."
az containerapp job update \
    --name "$JOB_NAME" \
    --resource-group "$RESOURCE_GROUP" \
    --image "$IMAGE_TAG"

echo "Job updated successfully."

# Step 3: Trigger the job
echo ""
echo "Step 3/3: Triggering data processing job..."
EXECUTION_NAME=$(az containerapp job start \
    --name "$JOB_NAME" \
    --resource-group "$RESOURCE_GROUP" \
    --query name -o tsv)

echo "Job execution started: $EXECUTION_NAME"

if [ "$NO_WAIT" = true ]; then
    echo ""
    echo "=== Job triggered successfully (--no-wait mode) ==="
    echo "The data pipeline is running in Azure. Check status with:"
    echo "  az containerapp job execution show --name $JOB_NAME --resource-group $RESOURCE_GROUP --job-execution-name $EXECUTION_NAME --query properties.status -o tsv"
    exit 0
fi

echo ""
echo "Polling for completion (timeout: 2 hours)..."

# Poll for completion
MAX_WAIT=7200  # 2 hours in seconds
POLL_INTERVAL=30
ELAPSED=0

while [ $ELAPSED -lt $MAX_WAIT ]; do
    STATUS=$(az containerapp job execution show \
        --name "$JOB_NAME" \
        --resource-group "$RESOURCE_GROUP" \
        --job-execution-name "$EXECUTION_NAME" \
        --query "properties.status" -o tsv 2>/dev/null || echo "Unknown")

    echo "[$(date +%H:%M:%S)] Status: $STATUS (elapsed: ${ELAPSED}s)"

    if [ "$STATUS" = "Succeeded" ]; then
        echo ""
        echo "=== Data processing job completed successfully! ==="
        exit 0
    elif [ "$STATUS" = "Failed" ]; then
        echo ""
        echo "=== Data processing job FAILED ==="
        echo "Check logs with: az containerapp job execution logs show --name $JOB_NAME --resource-group $RESOURCE_GROUP --job-execution-name $EXECUTION_NAME"
        exit 1
    fi

    sleep $POLL_INTERVAL
    ELAPSED=$((ELAPSED + POLL_INTERVAL))
done

echo ""
echo "=== Job timed out after ${MAX_WAIT}s ==="
echo "The job may still be running. Check status with:"
echo "  az containerapp job execution show --name $JOB_NAME --resource-group $RESOURCE_GROUP --job-execution-name $EXECUTION_NAME"
exit 1
