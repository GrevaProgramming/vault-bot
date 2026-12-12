#requires -Version 5.1
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

Add-Type -AssemblyName System.Windows.Forms
$dialog = New-Object System.Windows.Forms.FolderBrowserDialog
$dialog.Description = 'Select your Obsidian vault folder'
$dialog.ShowNewFolderButton = $false
if ($dialog.ShowDialog() -ne [System.Windows.Forms.DialogResult]::OK) { throw 'Installation cancelled: choose a vault folder.' }
$VaultPath = $dialog.SelectedPath
if (-not (Test-Path (Join-Path $VaultPath '.obsidian'))) {
    if ((Read-Host 'This folder has no .obsidian directory. Continue anyway? (y/N)') -ne 'y') { throw 'Installation cancelled.' }
}

$py = Get-Command python -ErrorAction SilentlyContinue
if (-not $py) { throw 'Python 3.12 is required. Install Python 3.12 from python.org, then rerun this installer.' }
$ver = & $py.Source -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")'
if ($ver -notin @('3.11','3.12','3.13','3.14')) { throw "Unsupported Python version $ver. Install Python 3.12." }
$Source = Split-Path -Parent $MyInvocation.MyCommand.Path
$AppData = Join-Path $env:LOCALAPPDATA 'VaultBot'
$LlamaDir = Join-Path $AppData 'llama'
$ModelDir = Join-Path $AppData 'models'
New-Item -ItemType Directory -Force -Path $AppData,$LlamaDir,$ModelDir | Out-Null

$files = @('ask_vault.py','canvas_layout_engine.py','discover_connections.py','ingest_preprocessor.py','local_llm_engine.py','matrix_listener.py','register_scheduled_task.ps1','silent_runner.vbs','vault_pixel_companion.pyw','vault_pixel_icon.ico','vault_runtime.py','watch_inbox.ps1','windows_ocr.ps1','requirements.txt')
foreach ($file in $files) { Copy-Item -LiteralPath (Join-Path $Source $file) -Destination (Join-Path $VaultPath $file) -Force }
New-Item -ItemType Directory -Force -Path (Join-Path $VaultPath '_Tools') | Out-Null
Copy-Item -LiteralPath (Join-Path $Source '_Tools\transcribe_cli.py') -Destination (Join-Path $VaultPath '_Tools\transcribe_cli.py') -Force

Write-Host 'Installing Python dependencies...' -ForegroundColor Cyan
& $py.Source -m pip install --user -r (Join-Path $VaultPath 'requirements.txt')
if ($LASTEXITCODE -ne 0) { throw 'Python dependency installation failed.' }

$llamaExe = Join-Path $LlamaDir 'llama-server.exe'
if (-not (Test-Path $llamaExe)) {
    $zip = Join-Path $env:TEMP 'vaultbot-llama-b13159.zip'
    $url = 'https://github.com/ggml-org/llama.cpp/releases/download/b13159/llama-b13159-bin-win-cpu-x64.zip'
    Write-Host 'Downloading the CPU llama.cpp server (this can take a few minutes)...' -ForegroundColor Cyan
    Invoke-WebRequest -Uri $url -OutFile $zip
    Expand-Archive -LiteralPath $zip -DestinationPath $LlamaDir -Force
    $found = Get-ChildItem -LiteralPath $LlamaDir -Filter 'llama-server.exe' -Recurse | Select-Object -First 1
    if (-not $found) { throw 'llama-server.exe was not found in the downloaded release.' }
    if ($found.FullName -ne $llamaExe) { Copy-Item $found.FullName $llamaExe -Force; Copy-Item (Join-Path $found.DirectoryName '*.dll') $LlamaDir -Force }
    Remove-Item -LiteralPath $zip -Force
}

$model = Join-Path $ModelDir 'Qwen3.6-35B-A3B-Q4_K_M.gguf'
if (-not (Test-Path $model)) {
    Write-Host 'Downloading Qwen3.6 35B-A3B Q4_K_M (~20.5 GB). This is a one-time download...' -ForegroundColor Cyan
    & $py.Source -c "from huggingface_hub import hf_hub_download; hf_hub_download(repo_id='ggml-org/Qwen3.6-35B-A3B-GGUF', filename='Qwen3.6-35B-A3B-Q4_K_M.gguf', local_dir=r'$ModelDir')"
    if ($LASTEXITCODE -ne 0) { throw 'Model download failed. Rerun after checking internet access and disk space.' }
}

$configPath = Join-Path $VaultPath 'vault_config.json'
if (Test-Path $configPath) { $config = Get-Content -Raw -LiteralPath $configPath | ConvertFrom-Json }
else { $config = [pscustomobject]@{} }
if (-not $config.PSObject.Properties['local_llm']) { $config | Add-Member -NotePropertyName local_llm -NotePropertyValue ([pscustomobject]@{}) }
$llm = $config.local_llm
$llm | Add-Member -Force -NotePropertyName enabled -NotePropertyValue $true
$llm | Add-Member -Force -NotePropertyName model_name -NotePropertyValue 'Qwen3.6-35B-A3B-Q4_K_M'
$llm | Add-Member -Force -NotePropertyName model_path -NotePropertyValue $model
$llm | Add-Member -Force -NotePropertyName server_exe -NotePropertyValue $llamaExe
$llm | Add-Member -Force -NotePropertyName primary_endpoint -NotePropertyValue 'http://127.0.0.1:8083'
$llm | Add-Member -Force -NotePropertyName fallback_endpoint -NotePropertyValue 'http://127.0.0.1:8089'
$llm | Add-Member -Force -NotePropertyName endpoint -NotePropertyValue 'http://127.0.0.1:8089'
$llm | Add-Member -Force -NotePropertyName threads -NotePropertyValue ([Math]::Max(4,[Environment]::ProcessorCount - 2))
$llm | Add-Member -Force -NotePropertyName context_size -NotePropertyValue 8192
$llm | Add-Member -Force -NotePropertyName timeout_seconds -NotePropertyValue 300
$llm | Add-Member -Force -NotePropertyName startup_timeout_seconds -NotePropertyValue 240
$jsonConfig = $config | ConvertTo-Json -Depth 20
$utf8NoBom = New-Object System.Text.UTF8Encoding $false
[System.IO.File]::WriteAllText($configPath, $jsonConfig, $utf8NoBom)

$matrixPath = Join-Path $VaultPath 'matrix_config.json'
if (-not (Test-Path $matrixPath)) {
    Copy-Item (Join-Path $Source 'matrix_config.example.json') $matrixPath
    Write-Warning 'Edit matrix_config.json with your Matrix homeserver, access token, room ID, and allowed user before starting the listener.'
}
Write-Host "Installed Vault Bot into $VaultPath" -ForegroundColor Green
Write-Host "Model: Qwen3.6-35B-A3B Q4_K_M. First answers can take a few minutes on CPU." -ForegroundColor Green
Write-Host 'Start the Matrix listener with: python matrix_listener.py'
$matrixConfig = Get-Content -Raw -LiteralPath $matrixPath | ConvertFrom-Json
if ($matrixConfig.access_token -and $matrixConfig.allowed_user_id -and $matrixConfig.room_id -and $matrixConfig.access_token -ne 'PASTE_A_MATRIX_ACCESS_TOKEN_HERE') {
    $startup = Read-Host 'Register the inbox and Matrix listener to start at sign-in? (Y/n)'
    if ($startup -notmatch '^(n|no)$') {
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $VaultPath 'register_scheduled_task.ps1')
        if ($LASTEXITCODE -eq 0) { Write-Host 'Startup task registered. It will run on your next sign-in.' -ForegroundColor Green }
        else { Write-Warning 'Startup task registration failed. You can run register_scheduled_task.ps1 manually.' }
    }
}
