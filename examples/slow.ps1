# Takes ~30s, useful for trying Kill job / Live output / the channel lock.
1..30 | ForEach-Object { Write-Output "tick $_"; Start-Sleep -Seconds 1 }
