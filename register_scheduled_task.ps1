# Run this script in an elevated PowerShell terminal (Run as Administrator) to register the Scheduled Task
$ErrorActionPreference = "Stop"

$taskName = "Obsidian Inbox Watcher"
$vaultPath = $PSScriptRoot
$vbsPath = Join-Path $vaultPath "silent_runner.vbs"

$existing = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
if ($existing) {
    $actionMatches = $existing.Actions | Where-Object {
        $_.Execute -match '(^|\\|/)wscript\.exe$' -and $_.Arguments -like "*$vbsPath*"
    }
    $hasLogonTrigger = $existing.Triggers | Where-Object { $_.CimClass.CimClassName -match 'LogonTrigger' }
    if ($actionMatches -and $hasLogonTrigger) {
        Write-Host "The existing sign-in task already launches this Vault Bot." -ForegroundColor Green
        exit 0
    }
}

Write-Host "Configuring Scheduled Task: '$taskName'..."

$action = New-ScheduledTaskAction `
    -Execute "wscript.exe" `
    -Argument "//B //Nologo `"$vbsPath`"" `
    -WorkingDirectory $vaultPath

$trigger = New-ScheduledTaskTrigger -AtLogOn

$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -DisallowHardTerminate `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -MultipleInstances IgnoreNew

$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited

$task = Register-ScheduledTask `
    -TaskName $taskName `
    -Action $action `
    -Trigger $trigger `
    -Settings $settings `
    -Principal $principal `
    -Description "Monitors Obsidian _Inbox for new Web Clipper notes and processes them into the wiki" `
    -Force

Write-Host "`nTask successfully registered!" -ForegroundColor Green
Get-ScheduledTask -TaskName $taskName | Select-Object TaskName, State, TaskPath | Format-List
(Get-ScheduledTask -TaskName $taskName).Actions | Select-Object Execute, Arguments, WorkingDirectory | Format-List
(Get-ScheduledTask -TaskName $taskName).Settings | Select-Object AllowStartIfOnBatteries, DontStopIfGoingOnBatteries, DisallowHardTerminate, ExecutionTimeLimit, MultipleInstances | Format-List
