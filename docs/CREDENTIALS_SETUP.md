# Credentials Setup Guide

This guide explains how to securely store and use Azure credentials without committing them to Git.

## Quick Setup

### 1. Copy the example file

```bash
cp .env.example .env
```

### 2. Edit `.env` with your actual credentials

```bash
# Open in your editor
nano .env
# or
code .env
```

### 3. Fill in your values

```bash
# Azure Storage
AZURE_STORAGE_ACCOUNT="myaccount"
AZURE_STORAGE_CONTAINER="mycontainer"
AZURE_STORAGE_KEY="AbCdEf123456..."  # Your storage account key

# PostgreSQL
POSTGRES_HOST="my-postgres.database.azure.com"
POSTGRES_DATABASE="mydatabase"
POSTGRES_USERNAME="myuser"
POSTGRES_PASSWORD="MyP@ssw0rd"

# OpenAI
AZURE_OPENAI_ENDPOINT="https://my-openai.openai.azure.com/"
AZURE_OPENAI_KEY="1234567890abcdef..."
```

### 4. Verify `.env` is git-ignored

```bash
# Check if .env is in .gitignore
grep .env .gitignore

# If not, add it:
echo ".env" >> .gitignore
echo "*.env" >> .gitignore
```

## Where to Find Your Credentials

### Azure Storage Account Key

**Option 1: Azure Portal**
1. Go to Azure Portal → Storage Accounts
2. Select your storage account
3. Left sidebar → **Access keys** (under Security + networking)
4. Click **Show** next to key1 or key2
5. Copy the **Key** value

**Option 2: Azure CLI**
```bash
az storage account keys list \\
    --account-name <your-account> \\
    --resource-group <your-rg> \\
    --query "[0].value" -o tsv
```

### PostgreSQL Password

If you don't know it, you can reset it:

1. Azure Portal → Azure Database for PostgreSQL
2. Select your server
3. Left sidebar → **Reset password**
4. Set new password

### OpenAI API Key

1. Azure Portal → Azure OpenAI
2. Select your OpenAI resource
3. Left sidebar → **Keys and Endpoint**
4. Copy **KEY 1** or **KEY 2**
5. Copy **Endpoint**

## Authentication Methods

The scripts support two authentication methods:

### Method 1: API Key (Simpler)

Set `AZURE_STORAGE_KEY` in `.env`:
```bash
AZURE_STORAGE_KEY="your_key_here"
```

**Pros:**
- Simple and straightforward
- Works everywhere (local, Azure VMs, containers)
- No additional Azure setup needed

**Cons:**
- Key in a file (but git-ignored)
- Need to rotate keys manually

### Method 2: Managed Identity (More Secure)

Don't set `AZURE_STORAGE_KEY`, let the script use `DefaultAzureCredential`:

**Pros:**
- No secrets in files
- Automatic credential rotation
- More secure for production

**Cons:**
- Requires Azure setup
- Harder to debug
- Only works in Azure or with `az login`

**When this works:**
- Azure ML Compute Instance
- Azure Container Instances
- Azure VMs with managed identity
- Local machine with `az login`

**Setup:**
```bash
# For local development, login with Azure CLI
az login

# Verify access
az storage blob list \\
    --account-name <your-account> \\
    --container-name <your-container> \\
    --auth-mode login
```

## Best Practices

### ✅ DO:
- ✅ Use `.env` file for secrets (git-ignored)
- ✅ Use `.env.example` as template (committed)
- ✅ Use managed identity in production
- ✅ Rotate keys regularly
- ✅ Use separate keys for dev/prod
- ✅ Document which keys are needed

### ❌ DON'T:
- ❌ Commit `.env` file
- ❌ Commit secrets in config files
- ❌ Hardcode secrets in scripts
- ❌ Share keys in Slack/email
- ❌ Use production keys in development
- ❌ Commit Azure credentials to Git

## Troubleshooting

### "DefaultAzureCredentialError"

If you see this error:
```
DefaultAzureCredentialError: No credential available
```

**Solution:**
1. Set `AZURE_STORAGE_KEY` in `.env`, OR
2. Run `az login` to authenticate Azure CLI

### "AuthenticationFailed"

If you see this error:
```
AuthenticationFailed: Server failed to authenticate the request
```

**Possible causes:**
- Wrong storage account key
- Key has been rotated
- Wrong storage account name

**Solution:**
1. Verify storage account name in `.env`
2. Get fresh key from Azure Portal
3. Update `AZURE_STORAGE_KEY` in `.env`

### "Container not found"

```
ResourceNotFoundError: The specified container does not exist
```

**Solution:**
- Verify container name in `.env`
- Check you have access to the container
- List containers: `az storage container list --account-name <account> --auth-mode login`

## Testing Credentials

Test your setup before running the full pipeline:

```bash
# Test Azure Storage connection
python scripts/test_azure_ingestion.py \\
    --config config/azure_tables_config.yaml \\
    --sample 10

# Test PostgreSQL connection
psql "host=$POSTGRES_HOST dbname=$POSTGRES_DATABASE user=$POSTGRES_USERNAME sslmode=require"

# Test OpenAI connection
python -c "from openai import AzureOpenAI; import os; \\
client = AzureOpenAI(api_key=os.getenv('AZURE_OPENAI_KEY'), \\
                      azure_endpoint=os.getenv('AZURE_OPENAI_ENDPOINT'), \\
                      api_version='2024-12-01-preview'); \\
print('✓ OpenAI connected')"
```

## Environment-Specific Setup

### Local Development

Use `.env` file with your dev credentials:
```bash
cp .env.example .env
# Edit .env with dev credentials
```

### Azure ML Studio

Set environment variables in the compute instance:
1. Terminal → `nano ~/.bashrc`
2. Add exports:
   ```bash
   export AZURE_STORAGE_KEY="..."
   export POSTGRES_PASSWORD="..."
   ```
3. Source: `source ~/.bashrc`

Or use Key Vault (recommended):
```python
from azure.keyvault.secrets import SecretClient
from azure.identity import DefaultAzureCredential

client = SecretClient(
    vault_url="https://your-keyvault.vault.azure.net/",
    credential=DefaultAzureCredential()
)

storage_key = client.get_secret("AZURE-STORAGE-KEY").value
```

### Azure Container/Function

Use **Application Settings** or **Environment Variables**:
1. Azure Portal → Your resource
2. Configuration → Application settings
3. Add each environment variable
4. Save and restart

Or use **Key Vault references**:
```
@Microsoft.KeyVault(SecretUri=https://myvault.vault.azure.net/secrets/storage-key/)
```

### CI/CD Pipelines

Use **Azure DevOps Variable Groups** or **GitHub Secrets**:

**Azure DevOps:**
1. Pipelines → Library → Variable groups
2. Add variables
3. Mark as secret
4. Reference in pipeline: `$(AZURE_STORAGE_KEY)`

**GitHub Actions:**
1. Repository → Settings → Secrets
2. Add secrets
3. Reference: `${{ secrets.AZURE_STORAGE_KEY }}`

## Key Rotation

When rotating keys:

1. Generate new key in Azure Portal
2. Update `.env` or environment variables
3. Test with new key
4. Delete old key from Azure
5. Update documentation

## Security Checklist

Before deploying:

- [ ] `.env` file is git-ignored
- [ ] No secrets in code or configs
- [ ] Using latest version of azure-identity
- [ ] Keys are not in logs or error messages
- [ ] Separate keys for dev/staging/prod
- [ ] Keys stored in Key Vault (production)
- [ ] Principle of least privilege (minimal permissions)
- [ ] Regular key rotation schedule

## Additional Resources

- [Azure Storage Security Guide](https://docs.microsoft.com/azure/storage/common/storage-security-guide)
- [Azure Key Vault](https://docs.microsoft.com/azure/key-vault/)
- [DefaultAzureCredential](https://docs.microsoft.com/python/api/azure-identity/azure.identity.defaultazurecredential)
- [Managed Identities](https://docs.microsoft.com/azure/active-directory/managed-identities-azure-resources/overview)
