# Ingest data from Azure Blob Storage to PostgreSQL
# Uses azd environment values for configuration

$POSTGRES_HOST = azd env get-value POSTGRES_HOST
if ($LASTEXITCODE -ne 0) {
    Write-Error "Failed to find POSTGRES_HOST in your azd environment. Make sure you run azd up first."
    exit 1
}
$POSTGRES_USERNAME = azd env get-value POSTGRES_USERNAME
$POSTGRES_DATABASE = azd env get-value POSTGRES_DATABASE
$AZURE_TENANT_ID = azd env get-value AZURE_TENANT_ID
$AZURE_STORAGE_ACCOUNT = azd env get-value AZURE_STORAGE_ACCOUNT
$AZURE_STORAGE_CONTAINER = azd env get-value AZURE_STORAGE_CONTAINER

# Azure OpenAI credentials for embeddings
$OPENAI_EMBED_HOST = azd env get-value OPENAI_EMBED_HOST
$AZURE_OPENAI_ENDPOINT = azd env get-value AZURE_OPENAI_ENDPOINT
$AZURE_OPENAI_KEY = azd env get-value AZURE_OPENAI_KEY
$AZURE_OPENAI_VERSION = azd env get-value AZURE_OPENAI_VERSION
$AZURE_OPENAI_EMBED_DEPLOYMENT = azd env get-value AZURE_OPENAI_EMBED_DEPLOYMENT

# Disable --user install which conflicts with virtualenv
$env:PIP_USER = "false"

# Install ingestion-specific dependencies
Write-Host "Installing ingestion dependencies..."
.venv\Scripts\python.exe -m pip --quiet --disable-pip-version-check install -r scripts\requirements-ingestion.txt

Write-Host "Connecting to PostgreSQL: $POSTGRES_HOST / $POSTGRES_DATABASE"
Write-Host "Azure Storage: $AZURE_STORAGE_ACCOUNT / $AZURE_STORAGE_CONTAINER"
Write-Host "Azure OpenAI: $AZURE_OPENAI_ENDPOINT"

# Export environment vars for the script
$env:AZURE_STORAGE_ACCOUNT = $AZURE_STORAGE_ACCOUNT
$env:AZURE_STORAGE_CONTAINER = $AZURE_STORAGE_CONTAINER
$env:OPENAI_EMBED_HOST = $OPENAI_EMBED_HOST
$env:AZURE_OPENAI_ENDPOINT = $AZURE_OPENAI_ENDPOINT
$env:AZURE_OPENAI_KEY = $AZURE_OPENAI_KEY
$env:AZURE_OPENAI_VERSION = $AZURE_OPENAI_VERSION
$env:AZURE_OPENAI_EMBED_DEPLOYMENT = $AZURE_OPENAI_EMBED_DEPLOYMENT

.venv\Scripts\python.exe .\scripts\ingest_azure_tables.py `
    --config config\azure_tables_config.yaml `
    --host $POSTGRES_HOST `
    --username $POSTGRES_USERNAME `
    --database $POSTGRES_DATABASE `
    --sslmode require `
    --tenant-id $AZURE_TENANT_ID `
    $args
