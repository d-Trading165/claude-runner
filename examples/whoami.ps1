# Shows whether the job ran elevated (admin mode) or not.
$id = [Security.Principal.WindowsIdentity]::GetCurrent()
$admin = (New-Object Security.Principal.WindowsPrincipal $id).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
Write-Output "User: $($id.Name)"
Write-Output "Elevated: $admin"
