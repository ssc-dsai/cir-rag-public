# Trigger the data processing Container App Job in Azure
# This script:
# 1. Builds the job Docker image in Azure Container Registry
# 2. Updates the Container App Job with the new image
# 3. Triggers the job and polls for completion
#
# Usage:
#   .\scripts\trigger_data_processing_job.ps1              # trigger and poll
#   .\scripts\trigger_data_processing_job.ps1 --no-wait    # trigger and exit

param(
    [switch]$NoWait
)

$ErrorActionPreference = "Stop"

Write-Host "=== Data Processing Job Trigger ==="

# Get environment values from azd
$RESOURCE_GROUP = azd env get-value AZURE_RESOURCE_GROUP
if ($LASTEXITCODE -ne 0) {
    Write-Error "Failed to find AZURE_RESOURCE_GROUP in your azd environment. Make sure you run azd up first."
    exit 1
}

$ACR_NAME = azd env get-value AZURE_CONTAINER_REGISTRY_NAME
$JOB_NAME = azd env get-value DATA_PROCESSING_JOB_NAME

Write-Host "Resource Group: $RESOURCE_GROUP"
Write-Host "Container Registry: $ACR_NAME"
Write-Host "Job Name: $JOB_NAME"

# Step 1: Build the job image in Azure Container Registry
$ACR_LOGIN_SERVER = az acr show --name $ACR_NAME --query loginServer -o tsv
$TIMESTAMP = Get-Date -Format "yyyyMMddHHmmss"
$IMAGE_NAME = "data-processing-job:$TIMESTAMP"

Write-Host ""
Write-Host "Step 1/3: Building job image in Azure Container Registry..."
Write-Host "Image: ${ACR_LOGIN_SERVER}/${IMAGE_NAME}"
az acr build `
    --registry $ACR_NAME `
    --image $IMAGE_NAME `
    --file Dockerfile.jobs `
    . `
    --no-logs

if ($LASTEXITCODE -ne 0) {
    Write-Error "Failed to build image in ACR."
    exit 1
}
Write-Host "Image built successfully."

# Get the latest image tag from ACR
$LATEST_TAG = az acr repository show-tags --name $ACR_NAME --repository data-processing-job --orderby time_desc --top 1 -o tsv
$IMAGE_TAG = "${ACR_LOGIN_SERVER}/data-processing-job:${LATEST_TAG}"
Write-Host "Using image: $IMAGE_TAG"

# Step 2: Update the Container App Job with the new image
Write-Host ""
Write-Host "Step 2/3: Updating Container App Job with new image..."
az containerapp job update `
    --name $JOB_NAME `
    --resource-group $RESOURCE_GROUP `
    --image $IMAGE_TAG

if ($LASTEXITCODE -ne 0) {
    Write-Error "Failed to update Container App Job."
    exit 1
}
Write-Host "Job updated successfully."

# Step 3: Trigger the job
Write-Host ""
Write-Host "Step 3/3: Triggering data processing job..."
$EXECUTION_NAME = az containerapp job start `
    --name $JOB_NAME `
    --resource-group $RESOURCE_GROUP `
    --query name -o tsv

if ($LASTEXITCODE -ne 0) {
    Write-Error "Failed to start job."
    exit 1
}

Write-Host "Job execution started: $EXECUTION_NAME"

if ($NoWait) {
    Write-Host ""
    Write-Host "=== Job triggered successfully (--no-wait mode) ==="
    Write-Host "The data pipeline is running in Azure. Check status with:"
    Write-Host "  az containerapp job execution show --name $JOB_NAME --resource-group $RESOURCE_GROUP --job-execution-name $EXECUTION_NAME --query properties.status -o tsv"
    exit 0
}

Write-Host ""
Write-Host "Polling for completion (timeout: 2 hours)..."

# Poll for completion
$MAX_WAIT = 7200  # 2 hours in seconds
$POLL_INTERVAL = 30
$ELAPSED = 0

while ($ELAPSED -lt $MAX_WAIT) {
    try {
        $STATUS = az containerapp job execution show `
            --name $JOB_NAME `
            --resource-group $RESOURCE_GROUP `
            --job-execution-name $EXECUTION_NAME `
            --query "properties.status" -o tsv
    } catch {
        $STATUS = "Unknown"
    }

    $TIME = Get-Date -Format "HH:mm:ss"
    Write-Host "[$TIME] Status: $STATUS (elapsed: ${ELAPSED}s)"

    if ($STATUS -eq "Succeeded") {
        Write-Host ""
        Write-Host "=== Data processing job completed successfully! ==="
        exit 0
    } elseif ($STATUS -eq "Failed") {
        Write-Host ""
        Write-Host "=== Data processing job FAILED ==="
        Write-Host "Check logs with: az containerapp job execution logs show --name $JOB_NAME --resource-group $RESOURCE_GROUP --job-execution-name $EXECUTION_NAME"
        exit 1
    }

    Start-Sleep -Seconds $POLL_INTERVAL
    $ELAPSED += $POLL_INTERVAL
}

Write-Host ""
Write-Host "=== Job timed out after ${MAX_WAIT}s ==="
Write-Host "The job may still be running. Check status with:"
Write-Host "  az containerapp job execution show --name $JOB_NAME --resource-group $RESOURCE_GROUP --job-execution-name $EXECUTION_NAME"
exit 1
