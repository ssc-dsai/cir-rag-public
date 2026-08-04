# Extract entities from incident data using LLM
# Uses azd environment values for configuration

$POSTGRES_HOST = azd env get-value POSTGRES_HOST
if ($LASTEXITCODE -ne 0) {
    Write-Error "Failed to find POSTGRES_HOST in your azd environment. Make sure you run azd up first."
    exit 1
}
$POSTGRES_USERNAME = azd env get-value POSTGRES_USERNAME
$POSTGRES_DATABASE = azd env get-value POSTGRES_DATABASE
$AZURE_TENANT_ID = azd env get-value AZURE_TENANT_ID

# Azure OpenAI credentials for entity extraction (uses gpt-4o-mini)
$OPENAI_CHAT_HOST = azd env get-value OPENAI_CHAT_HOST
$AZURE_OPENAI_ENDPOINT = azd env get-value AZURE_OPENAI_ENDPOINT
$AZURE_OPENAI_KEY = azd env get-value AZURE_OPENAI_KEY
$AZURE_OPENAI_VERSION = azd env get-value AZURE_OPENAI_VERSION

# Disable --user install which conflicts with virtualenv
$env:PIP_USER = "false"

Write-Host "=== Entity Extraction ==="
Write-Host "Connecting to PostgreSQL: $POSTGRES_HOST / $POSTGRES_DATABASE"
Write-Host "Azure OpenAI endpoint: $AZURE_OPENAI_ENDPOINT"
Write-Host "========================="

# Export environment vars for the script
$env:OPENAI_CHAT_HOST = $OPENAI_CHAT_HOST
$env:AZURE_OPENAI_ENDPOINT = $AZURE_OPENAI_ENDPOINT
$env:AZURE_OPENAI_KEY = $AZURE_OPENAI_KEY
$env:AZURE_OPENAI_VERSION = $AZURE_OPENAI_VERSION

.venv\Scripts\python.exe .\scripts\extract_entities.py `
    --host $POSTGRES_HOST `
    --username $POSTGRES_USERNAME `
    --database $POSTGRES_DATABASE `
    --sslmode require `
    --tenant-id $AZURE_TENANT_ID `
    $args
