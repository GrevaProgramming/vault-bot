#requires -Version 5.1
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'Continue'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
Add-Type -AssemblyName System.Windows.Forms
[System.Windows.Forms.Application]::EnableVisualStyles()

function Show-Info([string]$Text, [string]$Title = 'Vault Bot Setup') {
    [void][System.Windows.Forms.MessageBox]::Show($Text, $Title, [System.Windows.Forms.MessageBoxButtons]::OK, [System.Windows.Forms.MessageBoxIcon]::Information)
}
function Show-Warning([string]$Text, [string]$Title = 'Vault Bot Setup') {
    [void][System.Windows.Forms.MessageBox]::Show($Text, $Title, [System.Windows.Forms.MessageBoxButtons]::OK, [System.Windows.Forms.MessageBoxIcon]::Warning)
}
function Find-PythonExe {
    $candidates = New-Object System.Collections.Generic.List[string]
    $launcher = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($launcher) {
        foreach ($line in (& $launcher.Source -0p 2>$null)) {
            if ($line -match '(?<path>[A-Za-z]:\\.*python\.exe)\s*$' -and (Test-Path -LiteralPath $Matches.path)) {
                $candidates.Add($Matches.path)
            }
        }
    }
    foreach ($version in @('314','313','312','311')) {
        $candidates.Add((Join-Path $env:LOCALAPPDATA "Programs\Python\Python$version\python.exe"))
        if ($env:ProgramFiles) { $candidates.Add((Join-Path $env:ProgramFiles "Python$version\python.exe")) }
    }
    $command = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($command -and $command.Source -notmatch '\\WindowsApps\\') { $candidates.Add($command.Source) }
    foreach ($candidate in ($candidates | Select-Object -Unique)) {
        if (-not (Test-Path -LiteralPath $candidate)) { continue }
        try {
            $version = & $candidate -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")' 2>$null
            if ($version -in @('3.11','3.12','3.13','3.14')) { return $candidate }
        } catch { }
    }
    return $null
}
function Test-MatrixConfig($Config) {
    if (-not $Config) { return $false }
    $token = [string]$Config.access_token
    return ([bool]$Config.homeserver_url -and [bool]$Config.user_id -and [bool]$Config.room_id -and [bool]$Config.allowed_user_id -and $token -and $token -ne 'PASTE_A_MATRIX_ACCESS_TOKEN_HERE' -and $token -notmatch '^PASTE_')
}
function Show-MatrixSetupDialog($ExistingConfig) {
    $form = New-Object System.Windows.Forms.Form
    $form.Text = 'Connect Element X'
    $form.StartPosition = 'CenterScreen'
    $form.Size = [System.Drawing.Size]::new(620, 420)
    $form.FormBorderStyle = [System.Windows.Forms.FormBorderStyle]::FixedDialog
    $form.MaximizeBox = $false
    $form.MinimizeBox = $false
    $form.Font = [System.Drawing.Font]::new('Segoe UI', 9)

    $intro = New-Object System.Windows.Forms.Label
    $intro.Text = 'Add your Matrix bot details. The access token is saved only in matrix_config.json inside your vault.'
    $intro.Location = [System.Drawing.Point]::new(20, 15)
    $intro.Size = [System.Drawing.Size]::new(560, 38)
    $form.Controls.Add($intro)

    $fields = @{}
    $rows = @(
        [pscustomobject]@{ Key='homeserver_url'; Label='Homeserver URL'; Value=$(if ($ExistingConfig.homeserver_url) { $ExistingConfig.homeserver_url } else { 'https://matrix.org' }); Secret=$false },
        [pscustomobject]@{ Key='user_id'; Label='Bot account ID'; Value=$ExistingConfig.user_id; Secret=$false },
        [pscustomobject]@{ Key='access_token'; Label='Bot access token'; Value=''; Secret=$true },
        [pscustomobject]@{ Key='room_id'; Label='Private room ID'; Value=$ExistingConfig.room_id; Secret=$false },
        [pscustomobject]@{ Key='allowed_user_id'; Label='Your Element X account ID'; Value=$ExistingConfig.allowed_user_id; Secret=$false }
    )
    $y = 65
    foreach ($row in $rows) {
        $label = New-Object System.Windows.Forms.Label
        $label.Text = $row.Label
        $label.Location = [System.Drawing.Point]::new(22, ($y + 4))
        $label.Size = [System.Drawing.Size]::new(175, 22)
        $box = New-Object System.Windows.Forms.TextBox
        $box.Location = [System.Drawing.Point]::new(205, $y)
        $box.Size = [System.Drawing.Size]::new(365, 25)
        $box.Text = [string]$row.Value
        if ($row.Secret) { $box.UseSystemPasswordChar = $true }
        $form.Controls.Add($label)
        $form.Controls.Add($box)
        $fields[$row.Key] = $box
        $y += 42
    }
    $script:MatrixDialogFields = $fields
    $script:MatrixDialogExisting = $ExistingConfig
    $script:MatrixDialogForm = $form

    $save = New-Object System.Windows.Forms.Button
    $save.Text = 'Save and continue'
    $save.Location = [System.Drawing.Point]::new(330, 290)
    $save.Size = [System.Drawing.Size]::new(145, 34)
    $save.Add_Click({
        $fields = $script:MatrixDialogFields
        $ExistingConfig = $script:MatrixDialogExisting
        $form = $script:MatrixDialogForm
        foreach ($key in @('homeserver_url','user_id','room_id','allowed_user_id')) {
            if ([string]::IsNullOrWhiteSpace($fields[$key].Text)) {
                [void][System.Windows.Forms.MessageBox]::Show('Please fill in each account and room field. You can choose “Set up later” if you need to find these details first.', 'A few details are missing', [System.Windows.Forms.MessageBoxButtons]::OK, [System.Windows.Forms.MessageBoxIcon]::Warning)
                return
            }
        }
        $token = $fields['access_token'].Text.Trim()
        if (-not $token) { $token = [string]$ExistingConfig.access_token }
        if ([string]::IsNullOrWhiteSpace($token) -or $token -eq 'PASTE_A_MATRIX_ACCESS_TOKEN_HERE' -or $token -match '^PASTE_') {
            [void][System.Windows.Forms.MessageBox]::Show('Add the bot access token, or choose “Set up later”.', 'Access token needed', [System.Windows.Forms.MessageBoxButtons]::OK, [System.Windows.Forms.MessageBoxIcon]::Warning)
            return
        }
        $form.DialogResult = [System.Windows.Forms.DialogResult]::OK
        $form.Close()
    })
    $later = New-Object System.Windows.Forms.Button
    $later.Text = 'Set up later'
    $later.Location = [System.Drawing.Point]::new(485, 290)
    $later.Size = [System.Drawing.Size]::new(100, 34)
    $later.Add_Click({ $form.DialogResult = [System.Windows.Forms.DialogResult]::Cancel; $form.Close() })
    $form.Controls.Add($save)
    $form.Controls.Add($later)
    $form.AcceptButton = $save
    $form.CancelButton = $later

    if ($form.ShowDialog() -ne [System.Windows.Forms.DialogResult]::OK) {
        $script:MatrixDialogFields = $null
        $script:MatrixDialogExisting = $null
        $script:MatrixDialogForm = $null
        return $null
    }
    $fields = $script:MatrixDialogFields
    $ExistingConfig = $script:MatrixDialogExisting
    $token = $fields['access_token'].Text.Trim()
    if (-not $token) { $token = [string]$ExistingConfig.access_token }
    $result = [pscustomobject]@{
        homeserver_url = $fields['homeserver_url'].Text.Trim().TrimEnd('/')
        user_id = $fields['user_id'].Text.Trim()
        access_token = $token
        room_id = $fields['room_id'].Text.Trim()
        allowed_user_id = $fields['allowed_user_id'].Text.Trim()
    }
    $script:MatrixDialogFields = $null
    $script:MatrixDialogExisting = $null
    $script:MatrixDialogForm = $null
    return $result
}

trap {
    $message = $_.Exception.Message
    Write-Host "`nSetup stopped: $message" -ForegroundColor Red
    try { [void][System.Windows.Forms.MessageBox]::Show("Vault Bot could not finish installing.`n`n$message`n`nFix the issue and double-click the installer again; it will keep what it already downloaded.", 'Vault Bot Setup', [System.Windows.Forms.MessageBoxButtons]::OK, [System.Windows.Forms.MessageBoxIcon]::Error) } catch { }
    exit 1
}

[Console]::Title = 'Vault Bot Setup'
Write-Host ''
Write-Host '  VAULT BOT' -ForegroundColor Cyan
Write-Host '  Your Obsidian vault, one chat away.' -ForegroundColor White
Write-Host ''
$welcome = @'
Welcome! This setup will copy Vault Bot into your Obsidian vault, install what it needs, and download its local AI model.

The model is a one-time download of about 21 GB. Have a stable internet connection and at least 30 GB free on your computer.

Choose OK when you are ready. You can cancel safely at any prompt.
'@
if ([System.Windows.Forms.MessageBox]::Show($welcome, 'Welcome to Vault Bot', [System.Windows.Forms.MessageBoxButtons]::OKCancel, [System.Windows.Forms.MessageBoxIcon]::Information) -ne [System.Windows.Forms.DialogResult]::OK) { exit 0 }

Write-Host 'Step 1 of 5 — Choose your Obsidian vault' -ForegroundColor Cyan
$dialog = New-Object System.Windows.Forms.FolderBrowserDialog
$dialog.Description = 'Choose the folder for your Obsidian vault'
$dialog.ShowNewFolderButton = $false
if ($dialog.ShowDialog() -ne [System.Windows.Forms.DialogResult]::OK) { exit 0 }
$VaultPath = $dialog.SelectedPath
if (-not (Test-Path (Join-Path $VaultPath '.obsidian'))) {
    $answer = [System.Windows.Forms.MessageBox]::Show('I could not find an .obsidian folder here. Is this still the folder you want Vault Bot to use?', 'Double-check this folder', [System.Windows.Forms.MessageBoxButtons]::YesNo, [System.Windows.Forms.MessageBoxIcon]::Question, [System.Windows.Forms.MessageBoxDefaultButton]::Button2)
    if ($answer -ne [System.Windows.Forms.DialogResult]::Yes) { exit 0 }
}

$Source = Split-Path -Parent $MyInvocation.MyCommand.Path
$AppData = Join-Path $env:LOCALAPPDATA 'VaultBot'
$LlamaDir = Join-Path $AppData 'llama'
$ModelDir = Join-Path $AppData 'models'
New-Item -ItemType Directory -Force -Path $AppData,$LlamaDir,$ModelDir | Out-Null

Write-Host 'Step 2 of 5 — Connect Element X (optional)' -ForegroundColor Cyan
$matrixPath = Join-Path $VaultPath 'matrix_config.json'
if (Test-Path $matrixPath) { $matrixConfig = Get-Content -Raw -LiteralPath $matrixPath | ConvertFrom-Json }
else {
    Copy-Item (Join-Path $Source 'matrix_config.example.json') $matrixPath
    $matrixConfig = Get-Content -Raw -LiteralPath $matrixPath | ConvertFrom-Json
}
if (-not (Test-MatrixConfig $matrixConfig)) {
    $connect = [System.Windows.Forms.MessageBox]::Show('Have your Matrix bot account ID, access token, private room ID, and your own Element X account ID ready? Choose Yes to enter them now, or No to finish this later.', 'Connect Element X', [System.Windows.Forms.MessageBoxButtons]::YesNo, [System.Windows.Forms.MessageBoxIcon]::Question)
    if ($connect -eq [System.Windows.Forms.DialogResult]::Yes) {
        $entered = Show-MatrixSetupDialog $matrixConfig
        if ($entered) {
            foreach ($name in @('homeserver_url','user_id','access_token','room_id','allowed_user_id')) {
                $matrixConfig | Add-Member -Force -NotePropertyName $name -NotePropertyValue $entered.$name
            }
            $utf8NoBom = New-Object System.Text.UTF8Encoding $false
            [System.IO.File]::WriteAllText($matrixPath, ($matrixConfig | ConvertTo-Json -Depth 10), $utf8NoBom)
            $matrixConfig = Get-Content -Raw -LiteralPath $matrixPath | ConvertFrom-Json
        }
    }
}

Write-Host 'Step 3 of 5 — Check Python' -ForegroundColor Cyan
$pythonExe = Find-PythonExe
if (-not $pythonExe) {
    $winget = Get-Command winget.exe -ErrorAction SilentlyContinue
    if ($winget) {
        $installPython = [System.Windows.Forms.MessageBox]::Show('Python is missing. May Vault Bot install Python 3.12 for your Windows account?', 'One more helper is needed', [System.Windows.Forms.MessageBoxButtons]::YesNo, [System.Windows.Forms.MessageBoxIcon]::Question)
        if ($installPython -eq [System.Windows.Forms.DialogResult]::Yes) {
            Write-Host 'Installing Python 3.12 for this Windows account...' -ForegroundColor Cyan
            & $winget.Source install --id Python.Python.3.12 --exact --scope user --silent --accept-package-agreements --accept-source-agreements
            if ($LASTEXITCODE -ne 0) { throw 'Python setup did not finish. Rerun the installer and try again.' }
            foreach ($version in @('312','313','314','311')) { $env:PATH = (Join-Path $env:LOCALAPPDATA "Programs\Python\Python$version") + ';' + $env:PATH }
            $pythonExe = Find-PythonExe
        }
    } else {
        [void][System.Windows.Forms.MessageBox]::Show('Python is not installed and Windows Package Manager is unavailable. I will open the official Python download page; install Python 3.12, then double-click this installer again.', 'Python is needed', [System.Windows.Forms.MessageBoxButtons]::OK, [System.Windows.Forms.MessageBoxIcon]::Information)
        Start-Process 'https://www.python.org/downloads/windows/'
    }
}
if (-not $pythonExe) {
    [void][System.Windows.Forms.MessageBox]::Show('Install Python 3.12, then double-click this installer again.', 'Python is needed', [System.Windows.Forms.MessageBoxButtons]::OK, [System.Windows.Forms.MessageBoxIcon]::Information)
    Start-Process 'https://www.python.org/downloads/windows/'
    throw 'Python 3.11–3.14 is needed. Install it, then double-click the installer again.'
}
$pythonVersion = & $pythonExe -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")'
Write-Host "Found Python $pythonVersion" -ForegroundColor Green

Write-Host 'Step 4 of 5 — Install Vault Bot and its AI' -ForegroundColor Cyan
$files = @('ask_vault.py','canvas_layout_engine.py','discover_connections.py','ingest_preprocessor.py','local_llm_engine.py','matrix_listener.py','register_scheduled_task.ps1','silent_runner.vbs','vault_pixel_companion.pyw','vault_pixel_icon.ico','vault_runtime.py','watch_inbox.ps1','windows_ocr.ps1','requirements.txt')
foreach ($file in $files) { Copy-Item -LiteralPath (Join-Path $Source $file) -Destination (Join-Path $VaultPath $file) -Force }
New-Item -ItemType Directory -Force -Path (Join-Path $VaultPath '_Tools') | Out-Null
Copy-Item -LiteralPath (Join-Path $Source '_Tools\transcribe_cli.py') -Destination (Join-Path $VaultPath '_Tools\transcribe_cli.py') -Force

Write-Host 'Installing the pieces Vault Bot needs...' -ForegroundColor Cyan
& $pythonExe -m pip install --user -r (Join-Path $VaultPath 'requirements.txt')
if ($LASTEXITCODE -ne 0) { throw 'Python dependencies could not be installed. Check your internet connection and run the installer again.' }

$llamaExe = Join-Path $LlamaDir 'llama-server.exe'
if (-not (Test-Path $llamaExe)) {
    $zip = Join-Path $env:TEMP 'vaultbot-llama-b13159.zip'
    $url = 'https://github.com/ggml-org/llama.cpp/releases/download/b13159/llama-b13159-bin-win-cpu-x64.zip'
    Write-Host 'Getting the local AI runner...' -ForegroundColor Cyan
    Invoke-WebRequest -Uri $url -OutFile $zip
    Expand-Archive -LiteralPath $zip -DestinationPath $LlamaDir -Force
    $found = Get-ChildItem -LiteralPath $LlamaDir -Filter 'llama-server.exe' -Recurse | Select-Object -First 1
    if (-not $found) { throw 'The AI runner download did not contain llama-server.exe.' }
    if ($found.FullName -ne $llamaExe) {
        Copy-Item $found.FullName $llamaExe -Force
        Get-ChildItem -LiteralPath $found.DirectoryName -Filter '*.dll' | Copy-Item -Destination $LlamaDir -Force
    }
    Remove-Item -LiteralPath $zip -Force
}

$model = Join-Path $ModelDir 'Qwen3.6-35B-A3B-Q4_K_M.gguf'
if (-not (Test-Path $model)) {
    Write-Host 'Downloading the local AI model (~21 GB, first install only)...' -ForegroundColor Cyan
    $env:VAULTBOT_MODEL_DIR = $ModelDir
    & $pythonExe -c "import os; from huggingface_hub import hf_hub_download; hf_hub_download(repo_id='ggml-org/Qwen3.6-35B-A3B-GGUF', filename='Qwen3.6-35B-A3B-Q4_K_M.gguf', local_dir=os.environ['VAULTBOT_MODEL_DIR'])"
    Remove-Item Env:\VAULTBOT_MODEL_DIR -ErrorAction SilentlyContinue
    if ($LASTEXITCODE -ne 0) { throw 'The AI model download did not finish. Check your internet connection and free space, then rerun the installer.' }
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
if (-not $llm.PSObject.Properties['gpu_layers']) { $llm | Add-Member -NotePropertyName gpu_layers -NotePropertyValue 0 }
$utf8NoBom = New-Object System.Text.UTF8Encoding $false
[System.IO.File]::WriteAllText($configPath, ($config | ConvertTo-Json -Depth 20), $utf8NoBom)

Write-Host 'Step 5 of 5 — Finish up' -ForegroundColor Cyan
if (Test-MatrixConfig $matrixConfig) {
    $startup = [System.Windows.Forms.MessageBox]::Show('Element X is configured. Start Vault Bot automatically when you sign in?', 'Start it for me', [System.Windows.Forms.MessageBoxButtons]::YesNo, [System.Windows.Forms.MessageBoxIcon]::Question)
    if ($startup -eq [System.Windows.Forms.DialogResult]::Yes) {
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $VaultPath 'register_scheduled_task.ps1')
        if ($LASTEXITCODE -ne 0) { Show-Warning 'Vault Bot is installed, but Windows could not add it to sign-in. You can run register_scheduled_task.ps1 later.' }
    }
} else {
    $openConfig = [System.Windows.Forms.MessageBox]::Show('Vault Bot is installed. Element X is not connected yet. Would you like to open its private settings file now?', 'One last step', [System.Windows.Forms.MessageBoxButtons]::YesNo, [System.Windows.Forms.MessageBoxIcon]::Question)
    if ($openConfig -eq [System.Windows.Forms.DialogResult]::Yes) { Start-Process notepad.exe -ArgumentList "`"$matrixPath`"" }
}

$done = @'
Vault Bot is ready in your Obsidian vault.

Open Element X and send a message in your private room. The local AI may take a few minutes on its first reply while it warms up.

The AI model runs on this computer. Your Matrix messages travel through the homeserver you chose.
'@
[void][System.Windows.Forms.MessageBox]::Show($done, 'Vault Bot is ready', [System.Windows.Forms.MessageBoxButtons]::OK, [System.Windows.Forms.MessageBoxIcon]::Information)
Write-Host 'All done. You can close this window.' -ForegroundColor Green
