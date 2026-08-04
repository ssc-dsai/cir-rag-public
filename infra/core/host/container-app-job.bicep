// Create an Azure Container Apps Job for data processing tasks
// This runs with dedicated resources, separate from the web app

param name string
param location string = resourceGroup().location
param tags object = {}

param containerAppsEnvironmentName string
param containerRegistryName string
param imageName string = ''

param cpu string = '2.0'
param memory string = '4Gi'

@description('Name of the container')
param containerName string = 'data-processing-job'

@description('Command to run in the container')
param command array = [
  '/bin/bash'
  '-c'
  'echo "No command configured"'
]

@description('Environment variables for the container')
param environmentVariables array = []

@description('Secret environment variables (name -> value)')
@secure()
param secrets object = {}

@description('Name of the user-assigned managed identity')
param identityName string = ''

resource containerAppsEnvironment 'Microsoft.App/managedEnvironments@2023-05-01' existing = {
  name: containerAppsEnvironmentName
}

resource containerRegistry 'Microsoft.ContainerRegistry/registries@2023-01-01-preview' existing = {
  name: containerRegistryName
}

resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = if (!empty(identityName)) {
  name: identityName
}

var hasIdentity = !empty(identityName)
var identityId = hasIdentity ? identity.id : ''

// Build secrets array from the secrets object
var secretList = [for secret in items(secrets): {
  name: secret.key
  value: secret.value
}]

// Build env vars that reference secrets
var secretEnvVars = [for secret in items(secrets): {
  name: toUpper(replace(secret.key, '-', '_'))
  secretRef: secret.key
}]

var identityEnvVars = hasIdentity ? [
  {
    name: 'APP_IDENTITY_ID'
    value: identity.properties.clientId
  }
  {
    name: 'APP_IDENTITY_NAME'
    value: identity.name
  }
] : []

var allEnvVars = union(environmentVariables, secretEnvVars, identityEnvVars)

resource job 'Microsoft.App/jobs@2023-05-01' = {
  name: name
  location: location
  tags: tags
  properties: {
    environmentId: containerAppsEnvironment.id
    configuration: {
      triggerType: 'Manual'
      replicaTimeout: 7200 // 2 hours max
      replicaRetryLimit: 1
      secrets: !empty(secretList) ? secretList : null
      registries: [
        {
          server: containerRegistry.properties.loginServer
          identity: hasIdentity ? identityId : 'system'
        }
      ]
    }
    template: {
      containers: [
        {
          name: containerName
          image: !empty(imageName) ? imageName : 'mcr.microsoft.com/azuredocs/containerapps-helloworld:latest'
          resources: {
            cpu: json(cpu)
            memory: memory
          }
          command: command
          env: !empty(allEnvVars) ? allEnvVars : null
        }
      ]
    }
  }
  identity: hasIdentity ? {
    type: 'UserAssigned'
    userAssignedIdentities: {
      '${identityId}': {}
    }
  } : {
    type: 'SystemAssigned'
  }
}

output jobName string = job.name
output jobId string = job.id
