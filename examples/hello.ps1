# Simple job: prints some info and writes a file into its output folder.
Write-Output "Hello from ClaudeRunner"
Write-Output "Channel: $env:CLAUDERUNNER_CHANNEL  Project: $env:CLAUDERUNNER_PROJECT"
Write-Output "Working dir: $(Get-Location)"
"created at $(Get-Date -Format o)" | Out-File -FilePath (Join-Path $env:CLAUDERUNNER_OUTPUT 'artifact.txt')
