#
# Add clustering schema to the database (tables and columns)
# Run this ONCE before running the clustering pipeline
#

$ErrorActionPreference = "Stop"

$POSTGRES_HOST = azd env get-value POSTGRES_HOST
if ($LASTEXITCODE -ne 0) {
    Write-Host "Failed to find a value for POSTGRES_HOST in your azd environment. Make sure you run azd up first."
    exit 1
}
$POSTGRES_USERNAME = azd env get-value POSTGRES_USERNAME
$POSTGRES_DATABASE = azd env get-value POSTGRES_DATABASE
$AZURE_TENANT_ID = azd env get-value AZURE_TENANT_ID

. .\scripts\load_python_env.ps1

.venv\Scripts\python ./src/backend/fastapi_app/setup_postgres_clusters.py --host $POSTGRES_HOST --username $POSTGRES_USERNAME --database $POSTGRES_DATABASE --sslmode require --tenant-id $AZURE_TENANT_ID
