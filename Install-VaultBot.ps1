#requires -Version 5.1
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
Add-Type -AssemblyName System.Windows.Forms
[System.Windows.Forms.Application]::EnableVisualStyles()

function Show-Info([string]$Text, [string]$Title = 'Vault Bot Setup') {
    [void][System.Windows.Forms.MessageBox]::Show($Text, $Title, [System.Windows.Forms.MessageBoxButtons]::OK, [System.Windows.Forms.MessageBoxIcon]::Information)
}
function Show-Warning([string]$Text, [string]$Title = 'Vault Bot Setup') {
    [void][System.Windows.Forms.MessageBox]::Show($Text, $Title, [System.Windows.Forms.MessageBoxButtons]::OK, [System.Windows.Forms.MessageBoxIcon]::Warning)
}
function Get-DiskSpace([string]$Path) {
    try {
        $root = [System.IO.Path]::GetPathRoot([System.IO.Path]::GetFullPath($Path))
        if (-not $root) { return $null }
        $drive = New-Object System.IO.DriveInfo($root)
        if (-not $drive.IsReady) { return $null }
        return [pscustomobject]@{
            Root = $root
            FreeBytes = [int64]$drive.AvailableFreeSpace
            FreeGB = [Math]::Round($drive.AvailableFreeSpace / 1GB, 1)
        }
    } catch { return $null }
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
    $managedRoot = Join-Path $env:LOCALAPPDATA 'Python'
    if (Test-Path -LiteralPath $managedRoot) {
        foreach ($runtime in (Get-ChildItem -LiteralPath $managedRoot -Directory -Filter 'pythoncore-*' -ErrorAction SilentlyContinue)) {
            $candidates.Add((Join-Path $runtime.FullName 'python.exe'))
        }
        $candidates.Add((Join-Path $managedRoot 'bin\python.exe'))
    }
    foreach ($version in @('314','313','312','311')) {
        $candidates.Add((Join-Path $env:LOCALAPPDATA "Programs\Python\Python$version\python.exe"))
        if ($env:ProgramFiles) { $candidates.Add((Join-Path $env:ProgramFiles "Python$version\python.exe")) }
    }
    foreach ($command in (Get-Command python.exe -All -ErrorAction SilentlyContinue)) {
        if ($command.Source -and $command.Source -notmatch '\\WindowsApps\\') { $candidates.Add($command.Source) }
    }
    foreach ($command in (Get-Command pythonw.exe -All -ErrorAction SilentlyContinue)) {
        if ($command.Source -and $command.Source -notmatch '\\WindowsApps\\') {
            $pythonExe = Join-Path (Split-Path -Parent $command.Source) 'python.exe'
            $candidates.Add($pythonExe)
        }
    }
    foreach ($candidate in ($candidates | Select-Object -Unique)) {
        if (-not (Test-Path -LiteralPath $candidate)) { continue }
        try {
            $version = & $candidate -c 'import sys; print(chr(46).join(map(str, sys.version_info[:2])))' 2>$null
            if ($version -match '^3\.(\d+)$' -and [int]$Matches[1] -ge 10) { return $candidate }
        } catch { }
    }
    return $null
}
function Test-MatrixConfig($Config) {
    if (-not $Config) { return $false }
    $token = [string]$Config.access_token
    return ([bool]$Config.homeserver_url -and [bool]$Config.user_id -and [bool]$Config.allowed_user_id -and $token -and $token -ne 'PASTE_A_MATRIX_ACCESS_TOKEN_HERE' -and $token -notmatch '^PASTE_')
}
function Get-ObsidianVaults {
    $paths = New-Object System.Collections.Generic.List[object]
    $registry = Join-Path $env:APPDATA 'Obsidian\obsidian.json'
    if (Test-Path -LiteralPath $registry) {
        try {
            $state = Get-Content -Raw -LiteralPath $registry | ConvertFrom-Json
            foreach ($entry in $state.vaults.PSObject.Properties) {
                $vaultPath = [string]$entry.Value.path
                if ($vaultPath -and (Test-Path -LiteralPath $vaultPath -PathType Container)) {
                    $paths.Add([pscustomobject]@{ Path=(Resolve-Path -LiteralPath $vaultPath).Path; Timestamp=[double]$entry.Value.ts })
                }
            }
        } catch { }
    }
    $documents = [Environment]::GetFolderPath('MyDocuments')
    foreach ($candidate in @((Join-Path $documents 'Obsidian'), (Join-Path $documents 'Obsidian Vault'))) {
        if ((Test-Path -LiteralPath (Join-Path $candidate '.obsidian')) -and -not ($paths.Path -contains (Resolve-Path -LiteralPath $candidate).Path)) {
            $paths.Add([pscustomobject]@{ Path=(Resolve-Path -LiteralPath $candidate).Path; Timestamp=0 })
        }
    }
    return @($paths | Sort-Object -Property Timestamp -Descending)
}
function Find-ObsidianExe {
    $keys = @(
        'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\*',
        'HKLM:\Software\Microsoft\Windows\CurrentVersion\Uninstall\*',
        'HKLM:\Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*'
    )
    foreach ($key in $keys) {
        foreach ($app in (Get-ItemProperty $key -ErrorAction SilentlyContinue)) {
            if ($app.DisplayName -notmatch '^Obsidian(\s|$)') { continue }
            $icon = [string]$app.DisplayIcon
            if ($icon -match '^"?(?<path>.*?Obsidian\.exe)"?(,\d+)?$' -and (Test-Path -LiteralPath $Matches.path)) { return $Matches.path }
            if ($app.InstallLocation) {
                $found = Get-ChildItem -LiteralPath $app.InstallLocation -Filter 'Obsidian.exe' -File -Recurse -ErrorAction SilentlyContinue | Select-Object -First 1
                if ($found) { return $found.FullName }
            }
        }
    }
    $roots = @(
        (Join-Path $env:LOCALAPPDATA 'Obsidian'),
        (Join-Path $env:LOCALAPPDATA 'Programs\Obsidian'),
        (Join-Path $env:ProgramFiles 'Obsidian')
    )
    if (${env:ProgramFiles(x86)}) { $roots += Join-Path ${env:ProgramFiles(x86)} 'Obsidian' }
    foreach ($root in $roots) {
        if (-not $root -or -not (Test-Path -LiteralPath $root)) { continue }
        $found = Get-ChildItem -LiteralPath $root -Filter 'Obsidian.exe' -File -Recurse -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($found) { return $found.FullName }
    }
    return $null
}
function Install-Obsidian {
    Write-Host 'Getting the official Obsidian installer...' -ForegroundColor Cyan
    $release = Invoke-RestMethod -Uri 'https://api.github.com/repos/obsidianmd/obsidian-releases/releases/latest' -Headers @{ 'User-Agent'='VaultBot-Setup' } -TimeoutSec 30
    $asset = $release.assets | Where-Object { $_.name -match '^Obsidian-\d+\.\d+\.\d+\.exe$' } | Select-Object -First 1
    if (-not $asset) { throw 'I could not find the official Windows installer on the Obsidian releases page.' }
    $installer = Join-Path $env:TEMP $asset.name
    Invoke-WebRequest -UseBasicParsing -Uri $asset.browser_download_url -OutFile $installer
    if ($asset.digest -match '^sha256:(?<hash>[0-9a-fA-F]{64})$') {
        $expectedHash = $Matches.hash
        $actual = (Get-FileHash -LiteralPath $installer -Algorithm SHA256).Hash
        if ($actual -ne $expectedHash) { throw 'The downloaded Obsidian installer did not pass its file check.' }
    }
    Write-Host 'Obsidian setup is opening. Choose the install options and location you prefer.' -ForegroundColor Cyan
    $process = Start-Process -FilePath $installer -Wait -PassThru
    if ($process.ExitCode -ne 0) { throw 'Obsidian setup did not finish. You can run Vault Bot setup again later.' }
    return (Find-ObsidianExe)
}
function Show-MatrixSetupDialog($ExistingConfig) {
    $form = New-Object System.Windows.Forms.Form
    $form.Text = 'Connect your Element X bot'
    $form.StartPosition = 'CenterScreen'
    $form.AutoScaleMode = [System.Windows.Forms.AutoScaleMode]::Dpi
    $form.AutoSize = $true
    $form.AutoSizeMode = [System.Windows.Forms.AutoSizeMode]::GrowAndShrink
    $form.Padding = [System.Windows.Forms.Padding]::new(16)
    $form.FormBorderStyle = [System.Windows.Forms.FormBorderStyle]::FixedDialog
    $form.MaximizeBox = $false
    $form.MinimizeBox = $false
    $form.Font = [System.Drawing.Font]::new('Segoe UI', 9)

    $intro = New-Object System.Windows.Forms.Label
    $intro.Text = 'Create a separate Matrix account for the bot in Element X first. Enter that account below. In Element X, open your profile to find your own Matrix ID. The bot password is sent securely to its homeserver and is not saved.'
    $intro.Location = [System.Drawing.Point]::new(16, 14)
    $intro.Size = [System.Drawing.Size]::new(610, 46)
    $form.Controls.Add($intro)

    $fields = @{}
    $rows = @(
        [pscustomobject]@{ Key='homeserver_url'; Label='Homeserver (e.g. https://matrix.org)'; Value=$(if ($ExistingConfig.homeserver_url) { $ExistingConfig.homeserver_url } else { 'https://matrix.org' }); Secret=$false },
        [pscustomobject]@{ Key='user_id'; Label='Bot ID (e.g. @my_bot:matrix.org)'; Value=$ExistingConfig.user_id; Secret=$false },
        [pscustomobject]@{ Key='bot_password'; Label='Bot account password'; Value=''; Secret=$true },
        [pscustomobject]@{ Key='allowed_user_id'; Label='Your ID (e.g. @you:matrix.org)'; Value=$ExistingConfig.allowed_user_id; Secret=$false }
    )
    $y = 75
    foreach ($row in $rows) {
        $label = New-Object System.Windows.Forms.Label
        $label.Text = $row.Label
        $label.Location = [System.Drawing.Point]::new(18, ($y + 4))
        $label.Size = [System.Drawing.Size]::new(215, 22)
        $box = New-Object System.Windows.Forms.TextBox
        $box.Location = [System.Drawing.Point]::new(238, $y)
        $box.Size = [System.Drawing.Size]::new(386, 25)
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
    $script:MatrixDialogResult = $null
    $status = New-Object System.Windows.Forms.Label
    $status.Text = 'Create the bot account in Element X first if you do not have one yet.'
    $status.Location = [System.Drawing.Point]::new(18, 250)
    $status.Size = [System.Drawing.Size]::new(606, 32)
    $status.ForeColor = [System.Drawing.Color]::FromArgb(80, 80, 80)
    $form.Controls.Add($status)

    $connect = New-Object System.Windows.Forms.Button
    $connect.Text = 'Connect account'
    $connect.Location = [System.Drawing.Point]::new(374, 295)
    $connect.Size = [System.Drawing.Size]::new(140, 34)
    $connect.Add_Click({
        $fields = $script:MatrixDialogFields
        $ExistingConfig = $script:MatrixDialogExisting
        $form = $script:MatrixDialogForm
        $status = $form.Controls | Where-Object { $_ -is [System.Windows.Forms.Label] } | Select-Object -Last 1
        foreach ($key in @('homeserver_url','user_id','allowed_user_id')) {
            if ([string]::IsNullOrWhiteSpace($fields[$key].Text)) {
                [void][System.Windows.Forms.MessageBox]::Show('Fill in the homeserver and both Matrix account IDs, or choose “Set up later”.', 'A few details are missing', [System.Windows.Forms.MessageBoxButtons]::OK, [System.Windows.Forms.MessageBoxIcon]::Warning)
                return
            }
        }
        if ([string]::IsNullOrWhiteSpace($fields['bot_password'].Text)) {
            [void][System.Windows.Forms.MessageBox]::Show('Enter the bot account password, or choose “Set up later”.', 'Bot password needed', [System.Windows.Forms.MessageBoxButtons]::OK, [System.Windows.Forms.MessageBoxIcon]::Warning)
            return
        }
        $homeUrl = $fields['homeserver_url'].Text.Trim().TrimEnd('/')
        if ($homeUrl -and $homeUrl -notmatch '^[a-zA-Z]+://') {
            $homeUrl = "https://$homeUrl"
            $fields['homeserver_url'].Text = $homeUrl
        }
        if ($homeUrl -notmatch '^https://') {
            [void][System.Windows.Forms.MessageBox]::Show('Use the secure https:// address for your Matrix homeserver.', 'Check the homeserver address', [System.Windows.Forms.MessageBoxButtons]::OK, [System.Windows.Forms.MessageBoxIcon]::Warning)
            return
        }
        $status.Text = 'Signing in to your Matrix homeserver...'
        $form.Enabled = $false
        [System.Windows.Forms.Application]::DoEvents()
        try {
            $loginBody = @{
                type = 'm.login.password'
                identifier = @{ type = 'm.id.user'; user = $fields['user_id'].Text.Trim() }
                password = $fields['bot_password'].Text
                initial_device_display_name = 'Vault Bot'
            } | ConvertTo-Json -Depth 5
            $login = Invoke-RestMethod -Uri "$homeUrl/_matrix/client/v3/login" -Method Post -ContentType 'application/json' -Body $loginBody -TimeoutSec 45
            if (-not $login.access_token -or -not $login.user_id) { throw 'The homeserver did not return a usable Matrix login.' }
            $script:MatrixDialogResult = [pscustomobject]@{
                homeserver_url = $homeUrl
                user_id = [string]$login.user_id
                access_token = [string]$login.access_token
                room_id = ''
                allowed_user_id = $fields['allowed_user_id'].Text.Trim()
            }
            $fields['bot_password'].Clear()
            $form.DialogResult = [System.Windows.Forms.DialogResult]::OK
            $form.Close()
        } catch {
            $fields['bot_password'].Clear()
            $form.Enabled = $true
            $status.Text = 'Sign-in did not work. Check the account details, or choose Set up later.'
            [void][System.Windows.Forms.MessageBox]::Show('Vault Bot could not sign in. Check the homeserver, account ID, and password. Some homeservers require single sign-on; in that case, choose “Set up later” and add an access token to matrix_config.json.', 'Could not connect', [System.Windows.Forms.MessageBoxButtons]::OK, [System.Windows.Forms.MessageBoxIcon]::Warning)
        }
    })
    $later = New-Object System.Windows.Forms.Button
    $later.Text = 'Set up later'
    $later.Location = [System.Drawing.Point]::new(524, 295)
    $later.Size = [System.Drawing.Size]::new(100, 34)
    $later.Add_Click({ $f = $script:MatrixDialogForm; $f.DialogResult = [System.Windows.Forms.DialogResult]::Cancel; $f.Close() })
    $form.Controls.Add($connect)
    $form.Controls.Add($later)
    $form.AcceptButton = $connect
    $form.CancelButton = $later

    if ($form.ShowDialog() -ne [System.Windows.Forms.DialogResult]::OK) {
        $script:MatrixDialogFields = $null
        $script:MatrixDialogExisting = $null
        $script:MatrixDialogForm = $null
        $script:MatrixDialogResult = $null
        return $null
    }
    $result = $script:MatrixDialogResult
    $script:MatrixDialogFields = $null
    $script:MatrixDialogExisting = $null
    $script:MatrixDialogForm = $null
    $script:MatrixDialogResult = $null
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
Welcome! This setup can install Obsidian, connect your Element X bot, add Vault Bot to your vault, and download its local AI model.

The AI model is a one-time download of about 21 GB. Have a stable internet connection and at least 30 GB free on your computer.

Choose OK when you are ready. You can cancel safely at any prompt.
'@
if ([System.Windows.Forms.MessageBox]::Show($welcome, 'Welcome to Vault Bot', [System.Windows.Forms.MessageBoxButtons]::OKCancel, [System.Windows.Forms.MessageBoxIcon]::Information) -ne [System.Windows.Forms.DialogResult]::OK) { exit 0 }

Write-Host 'Step 1 of 6 — Check Obsidian' -ForegroundColor Cyan
$knownVaults = @(Get-ObsidianVaults)
$obsidianExe = Find-ObsidianExe
if ($obsidianExe) {
    Write-Host "Found Obsidian at $obsidianExe" -ForegroundColor Green
} else {
    $installObsidian = [System.Windows.Forms.MessageBox]::Show('Obsidian is not installed yet. Install it now? Its official setup will open so you can choose the installation options and location.', 'Install Obsidian', [System.Windows.Forms.MessageBoxButtons]::YesNo, [System.Windows.Forms.MessageBoxIcon]::Question)
    if ($installObsidian -eq [System.Windows.Forms.DialogResult]::Yes) { $obsidianExe = Install-Obsidian }
}
if (-not $obsidianExe) {
    $continue = [System.Windows.Forms.MessageBox]::Show('Obsidian setup was skipped or not detected. Continue with Vault Bot anyway?', 'Obsidian is not ready yet', [System.Windows.Forms.MessageBoxButtons]::YesNo, [System.Windows.Forms.MessageBoxIcon]::Question, [System.Windows.Forms.MessageBoxDefaultButton]::Button2)
    if ($continue -ne [System.Windows.Forms.DialogResult]::Yes) { exit 0 }
}

Write-Host 'Step 2 of 6 — Choose your vault' -ForegroundColor Cyan
$VaultPath = $null
$makeDefaultVault = $false
if ($knownVaults.Count -eq 1) {
    $VaultPath = $knownVaults[0].Path
    Write-Host "Using your Obsidian vault: $VaultPath" -ForegroundColor Green
} elseif ($knownVaults.Count -gt 1) {
    $recentVault = $knownVaults[0].Path
    $useRecent = [System.Windows.Forms.MessageBox]::Show("I found $($knownVaults.Count) Obsidian vaults. Use the most recently opened one?`n`n$recentVault`n`nChoose No to pick a different vault.", 'Choose your vault', [System.Windows.Forms.MessageBoxButtons]::YesNo, [System.Windows.Forms.MessageBoxIcon]::Question)
    if ($useRecent -eq [System.Windows.Forms.DialogResult]::Yes) { $VaultPath = $recentVault }
}
if (-not $VaultPath) {
    $documents = [Environment]::GetFolderPath('MyDocuments')
    $defaultVault = Join-Path $documents 'Obsidian'
    if ($knownVaults.Count -eq 0) {
        $useDefault = [System.Windows.Forms.MessageBox]::Show("I couldn't find an existing vault. Create one at the default location?`n`n$defaultVault`n`nChoose No to pick another folder.", 'Create your Obsidian vault', [System.Windows.Forms.MessageBoxButtons]::YesNo, [System.Windows.Forms.MessageBoxIcon]::Question)
        if ($useDefault -eq [System.Windows.Forms.DialogResult]::Yes) {
            $VaultPath = $defaultVault
            $makeDefaultVault = $true
        }
    }
    if (-not $VaultPath) {
        $dialog = New-Object System.Windows.Forms.FolderBrowserDialog
        $dialog.Description = 'Choose the folder for your Obsidian vault'
        $dialog.ShowNewFolderButton = $true
        if (Test-Path -LiteralPath $defaultVault) { $dialog.SelectedPath = $defaultVault } else { $dialog.SelectedPath = $documents }
        if ($dialog.ShowDialog() -ne [System.Windows.Forms.DialogResult]::OK) { exit 0 }
        $VaultPath = $dialog.SelectedPath
    }
}
$Source = Split-Path -Parent $MyInvocation.MyCommand.Path
$AppData = Join-Path $env:LOCALAPPDATA 'VaultBot'
$LlamaDir = Join-Path $AppData 'llama'
$ModelDir = Join-Path $AppData 'models'
$modelPath = Join-Path $ModelDir 'Qwen3.6-35B-A3B-Q4_K_M.gguf'
$customServerExe = $null

$configPath = Join-Path $VaultPath 'vault_config.json'
$existingConfig = $null
if (Test-Path -LiteralPath $configPath) {
    try {
        $existingConfig = Get-Content -Raw -LiteralPath $configPath | ConvertFrom-Json
        $existingModel = [string]$existingConfig.local_llm.model_path
        if ($existingModel -and (Test-Path -LiteralPath $existingModel -PathType Leaf)) {
            if ((Get-Item -LiteralPath $existingModel).Length -ge 1GB) {
                $modelPath = $existingModel
                $ModelDir = Split-Path -Parent $modelPath
            }
        }
        $existingRunner = [string]$existingConfig.local_llm.server_exe
        if ($existingRunner -and (Test-Path -LiteralPath $existingRunner -PathType Leaf)) {
            $customServerExe = $existingRunner
        }
    } catch { }
}

$modelAlreadyDownloaded = $false
if (Test-Path -LiteralPath $modelPath -PathType Leaf) {
    try { $modelAlreadyDownloaded = (Get-Item -LiteralPath $modelPath).Length -ge 1GB } catch { }
}
$modelDrive = Get-DiskSpace $ModelDir
if (-not $modelAlreadyDownloaded -and $modelDrive -and $modelDrive.FreeBytes -lt 30GB) {
    $pickModelDrive = [System.Windows.Forms.MessageBox]::Show("The default AI model drive ($($modelDrive.Root)) only has $($modelDrive.FreeGB) GB free (about 30 GB is recommended for the 21 GB model).`n`nChoose Yes to pick another drive or folder for the AI model, or No to keep the default location.", 'Choose AI model drive', [System.Windows.Forms.MessageBoxButtons]::YesNo, [System.Windows.Forms.MessageBoxIcon]::Question)
    if ($pickModelDrive -eq [System.Windows.Forms.DialogResult]::Yes) {
        $modelDialog = New-Object System.Windows.Forms.FolderBrowserDialog
        $modelDialog.Description = 'Choose a folder with at least 30 GB free for the AI model'
        $modelDialog.ShowNewFolderButton = $true
        if ($modelDialog.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK -and $modelDialog.SelectedPath) {
            $ModelDir = $modelDialog.SelectedPath
            $modelPath = Join-Path $ModelDir 'Qwen3.6-35B-A3B-Q4_K_M.gguf'
            if (Test-Path -LiteralPath $modelPath -PathType Leaf) {
                try { $modelAlreadyDownloaded = (Get-Item -LiteralPath $modelPath).Length -ge 1GB } catch { }
            }
            $modelDrive = Get-DiskSpace $ModelDir
        }
    }
}
$vaultDrive = Get-DiskSpace $VaultPath
$spaceWarnings = New-Object System.Collections.Generic.List[string]
$minimumModelSpace = if ($modelAlreadyDownloaded) { 2GB } else { 30GB }
if (-not $modelDrive) {
    $spaceWarnings.Add("I couldn't check free space on the drive used for the AI model: $ModelDir")
} elseif ($modelDrive.FreeBytes -lt $minimumModelSpace) {
    $neededGB = [Math]::Round($minimumModelSpace / 1GB)
    $spaceWarnings.Add("AI model drive ($($modelDrive.Root)) has $($modelDrive.FreeGB) GB free; about $neededGB GB is recommended$(if ($modelAlreadyDownloaded) { ' to install the remaining pieces' } else { ' for the first model download' }).")
}
if ($vaultDrive -and $modelDrive -and $vaultDrive.Root.TrimEnd('\') -ine $modelDrive.Root.TrimEnd('\') -and $vaultDrive.FreeBytes -lt 1GB) {
    $spaceWarnings.Add("Vault drive ($($vaultDrive.Root)) has only $($vaultDrive.FreeGB) GB free. Free at least 1 GB before installing into this vault.")
} elseif (-not $vaultDrive) {
    $spaceWarnings.Add("I couldn't check free space on the drive that will hold your vault: $VaultPath")
}
if ($spaceWarnings.Count -gt 0) {
    $modelSpaceNote = if ($modelAlreadyDownloaded) { 'The AI model is already downloaded.' } else { 'The model download is about 21 GB; 30 GB free is recommended for the first install.' }
    $spaceMessage = "Low disk space may stop setup or fill your drive:`n`n$($spaceWarnings -join "`n")`n`nFree some space and rerun setup, or choose Yes to try anyway.`n`n$modelSpaceNote"
    $continueForSpace = [System.Windows.Forms.MessageBox]::Show($spaceMessage, 'Check your free disk space', [System.Windows.Forms.MessageBoxButtons]::YesNo, [System.Windows.Forms.MessageBoxIcon]::Warning, [System.Windows.Forms.MessageBoxDefaultButton]::Button2)
    if ($continueForSpace -ne [System.Windows.Forms.DialogResult]::Yes) { exit 0 }
}
if ($makeDefaultVault) {
    New-Item -ItemType Directory -Force -Path (Join-Path $VaultPath '.obsidian') | Out-Null
} elseif (-not (Test-Path (Join-Path $VaultPath '.obsidian'))) {
    $answer = [System.Windows.Forms.MessageBox]::Show('This folder is not an Obsidian vault yet. Create a new vault here?', 'Create a vault here?', [System.Windows.Forms.MessageBoxButtons]::YesNo, [System.Windows.Forms.MessageBoxIcon]::Question, [System.Windows.Forms.MessageBoxDefaultButton]::Button2)
    if ($answer -ne [System.Windows.Forms.DialogResult]::Yes) { exit 0 }
    New-Item -ItemType Directory -Force -Path (Join-Path $VaultPath '.obsidian') | Out-Null
}

New-Item -ItemType Directory -Force -Path $AppData,$LlamaDir,$ModelDir | Out-Null

Write-Host 'Step 3 of 6 — Connect Element X (optional)' -ForegroundColor Cyan
$matrixPath = Join-Path $VaultPath 'matrix_config.json'
if (Test-Path $matrixPath) { $matrixConfig = Get-Content -Raw -LiteralPath $matrixPath | ConvertFrom-Json }
else {
    Copy-Item (Join-Path $Source 'matrix_config.example.json') $matrixPath
    $matrixConfig = Get-Content -Raw -LiteralPath $matrixPath | ConvertFrom-Json
}
if (-not (Test-MatrixConfig $matrixConfig)) {
    $connect = [System.Windows.Forms.MessageBox]::Show('Have you created a separate Matrix account for Vault Bot? Choose Yes to sign in to that account now. After setup, invite it to a private room in Element X and it will join automatically. Choose No to connect it later.', 'Connect Element X', [System.Windows.Forms.MessageBoxButtons]::YesNo, [System.Windows.Forms.MessageBoxIcon]::Question)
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

Write-Host 'Step 4 of 6 — Check Python' -ForegroundColor Cyan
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
$pythonVersion = & $pythonExe -c 'import sys; print(chr(46).join(map(str, sys.version_info[:2])))'
Write-Host "Found Python $pythonVersion" -ForegroundColor Green

Write-Host 'Step 5 of 6 — Install Vault Bot and its AI' -ForegroundColor Cyan
$files = @('ask_vault.py','canvas_layout_engine.py','discover_connections.py','ingest_preprocessor.py','local_llm_engine.py','matrix_listener.py','register_scheduled_task.ps1','silent_runner.vbs','vault_pixel_companion.pyw','vault_pixel_icon.ico','vault_runtime.py','watch_inbox.ps1','windows_ocr.ps1','requirements.txt')
foreach ($file in $files) { Copy-Item -LiteralPath (Join-Path $Source $file) -Destination (Join-Path $VaultPath $file) -Force }
New-Item -ItemType Directory -Force -Path (Join-Path $VaultPath '_Tools') | Out-Null
Copy-Item -LiteralPath (Join-Path $Source '_Tools\transcribe_cli.py') -Destination (Join-Path $VaultPath '_Tools\transcribe_cli.py') -Force

Write-Host 'Installing the pieces Vault Bot needs...' -ForegroundColor Cyan
& $pythonExe -m pip --version 2>$null | Out-Null
if ($LASTEXITCODE -ne 0) {
    & $pythonExe -m ensurepip --upgrade 2>$null | Out-Null
}
$inVenv = (& $pythonExe -c "import sys; print('1' if sys.prefix != getattr(sys, 'base_prefix', sys.prefix) else '0')" 2>$null) -eq '1'
if ($inVenv) {
    & $pythonExe -m pip install -r (Join-Path $VaultPath 'requirements.txt')
} else {
    & $pythonExe -m pip install --user -r (Join-Path $VaultPath 'requirements.txt')
}
if ($LASTEXITCODE -ne 0) { throw 'Python dependencies could not be installed. Check your internet connection and run the installer again.' }

$llamaExe = if ($customServerExe) { $customServerExe } else { Join-Path $LlamaDir 'llama-server.exe' }
if (-not (Test-Path -LiteralPath $llamaExe)) {
    $zip = Join-Path $env:TEMP 'vaultbot-llama.zip'
    $llamaUrls = New-Object System.Collections.Generic.List[string]
    try {
        $llamaRelease = Invoke-RestMethod -Uri 'https://api.github.com/repos/ggml-org/llama.cpp/releases/latest' -Headers @{ 'User-Agent'='VaultBot-Setup' } -TimeoutSec 20
        $vulkanAsset = $llamaRelease.assets | Where-Object { $_.name -match '^llama-.*-bin-win-vulkan-x64\.zip$' } | Select-Object -First 1
        if ($vulkanAsset) { $llamaUrls.Add($vulkanAsset.browser_download_url) }
        $cpuAsset = $llamaRelease.assets | Where-Object { $_.name -match '^llama-.*-bin-win-cpu-x64\.zip$' } | Select-Object -First 1
        if ($cpuAsset) { $llamaUrls.Add($cpuAsset.browser_download_url) }
    } catch { }
    $llamaUrls.Add('https://github.com/ggml-org/llama.cpp/releases/download/b13159/llama-b13159-bin-win-vulkan-x64.zip')
    $llamaUrls.Add('https://github.com/ggml-org/llama.cpp/releases/download/b13159/llama-b13159-bin-win-cpu-x64.zip')
    Write-Host 'Getting the local AI runner (Vulkan + CPU compatible)...' -ForegroundColor Cyan
    $downloadedLlama = $false
    foreach ($candidateUrl in ($llamaUrls | Select-Object -Unique)) {
        try {
            Invoke-WebRequest -UseBasicParsing -Uri $candidateUrl -OutFile $zip
            $downloadedLlama = $true
            break
        } catch { }
    }
    if (-not $downloadedLlama) { throw 'Could not download the local AI runner (llama.cpp). Check your internet connection and rerun setup.' }
    Expand-Archive -LiteralPath $zip -DestinationPath $LlamaDir -Force
    $found = Get-ChildItem -LiteralPath $LlamaDir -Filter 'llama-server.exe' -Recurse | Select-Object -First 1
    if (-not $found) { throw 'The AI runner download did not contain llama-server.exe.' }
    if ($found.FullName -ne $llamaExe) {
        Copy-Item $found.FullName $llamaExe -Force
        Get-ChildItem -LiteralPath $found.DirectoryName -Filter '*.dll' | Copy-Item -Destination $LlamaDir -Force
    }
    Remove-Item -LiteralPath $zip -Force -ErrorAction SilentlyContinue
}

$model = $modelPath
if (-not (Test-Path -LiteralPath $model)) {
    Write-Host "Downloading the local AI model (~21 GB, first install only) into $ModelDir..." -ForegroundColor Cyan
    $env:VAULTBOT_MODEL_DIR = $ModelDir
    & $pythonExe -c "import os; from huggingface_hub import hf_hub_download; hf_hub_download(repo_id='ggml-org/Qwen3.6-35B-A3B-GGUF', filename='Qwen3.6-35B-A3B-Q4_K_M.gguf', local_dir=os.environ['VAULTBOT_MODEL_DIR'])"
    Remove-Item Env:\VAULTBOT_MODEL_DIR -ErrorAction SilentlyContinue
    if ($LASTEXITCODE -ne 0) { throw 'The AI model download did not finish. Check your internet connection and free space, then rerun the installer.' }
}

$configPath = Join-Path $VaultPath 'vault_config.json'
if (Test-Path $configPath) { $config = Get-Content -Raw -LiteralPath $configPath | ConvertFrom-Json }
else { $config = [pscustomobject]@{} }
$config | Add-Member -Force -NotePropertyName python_exe -NotePropertyValue $pythonExe
if (-not $config.PSObject.Properties['local_llm']) { $config | Add-Member -NotePropertyName local_llm -NotePropertyValue ([pscustomobject]@{}) }
$llm = $config.local_llm
$llm | Add-Member -Force -NotePropertyName enabled -NotePropertyValue $true
$llm | Add-Member -Force -NotePropertyName model_name -NotePropertyValue 'Qwen3.6-35B-A3B-Q4_K_M'
$llm | Add-Member -Force -NotePropertyName model_path -NotePropertyValue $model
$llm | Add-Member -Force -NotePropertyName server_exe -NotePropertyValue $llamaExe
$llm | Add-Member -Force -NotePropertyName primary_endpoint -NotePropertyValue 'http://127.0.0.1:8089'
$llm | Add-Member -Force -NotePropertyName fallback_endpoint -NotePropertyValue 'http://127.0.0.1:8089'
$llm | Add-Member -Force -NotePropertyName endpoint -NotePropertyValue 'http://127.0.0.1:8089'
$llm | Add-Member -Force -NotePropertyName threads -NotePropertyValue ([Math]::Max(4,[Environment]::ProcessorCount - 2))
$llm | Add-Member -Force -NotePropertyName context_size -NotePropertyValue 8192
$llm | Add-Member -Force -NotePropertyName timeout_seconds -NotePropertyValue 300
$llm | Add-Member -Force -NotePropertyName startup_timeout_seconds -NotePropertyValue 240
if (-not $llm.PSObject.Properties['gpu_layers']) { $llm | Add-Member -NotePropertyName gpu_layers -NotePropertyValue 0 }
$utf8NoBom = New-Object System.Text.UTF8Encoding $false
[System.IO.File]::WriteAllText($configPath, ($config | ConvertTo-Json -Depth 20), $utf8NoBom)

Write-Host 'Step 6 of 6 — Finish up' -ForegroundColor Cyan
$companionScript = Join-Path $VaultPath 'vault_pixel_companion.pyw'
$pythonwExe = Join-Path (Split-Path -Parent $pythonExe) 'pythonw.exe'
if (-not (Test-Path -LiteralPath $pythonwExe)) {
    $pythonwCommand = Get-Command pythonw.exe -ErrorAction SilentlyContinue
    if ($pythonwCommand) { $pythonwExe = $pythonwCommand.Source }
}
$shortcutStatus = 'Shortcuts were not created.'
if ($pythonwExe -and (Test-Path -LiteralPath $pythonwExe)) {
    try {
        $shell = New-Object -ComObject WScript.Shell
        $desktopShortcut = Join-Path ([Environment]::GetFolderPath('Desktop')) 'Vault Bot.lnk'
        $startMenuFolder = Join-Path ([Environment]::GetFolderPath('Programs')) 'Vault Bot'
        New-Item -ItemType Directory -Force -Path $startMenuFolder | Out-Null
        $shortcutPaths = @($desktopShortcut, (Join-Path $startMenuFolder 'Vault Bot.lnk'))
        foreach ($shortcutPath in $shortcutPaths) {
            $shortcut = $shell.CreateShortcut($shortcutPath)
            $shortcut.TargetPath = $pythonwExe
            $shortcut.Arguments = ('"' + $companionScript + '"')
            $shortcut.WorkingDirectory = $VaultPath
            $shortcut.IconLocation = (Join-Path $VaultPath 'vault_pixel_icon.ico')
            $shortcut.Description = 'Open your Vault Bot companion'
            $shortcut.Save()
        }
        $shortcutStatus = 'A Vault Bot shortcut is on your Desktop and in the Start Menu.'
    } catch {
        Show-Warning 'Vault Bot is installed, but Windows could not create the Desktop and Start Menu shortcuts.'
    }
}
try {
    Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        $_.CommandLine -and $_.CommandLine.IndexOf($VaultPath, [System.StringComparison]::OrdinalIgnoreCase) -ge 0 -and (
            $_.CommandLine -match 'watch_inbox\.ps1|matrix_listener\.py|vault_pixel_companion\.pyw'
        )
    } | ForEach-Object {
        Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
    }
    Start-Sleep -Milliseconds 500
} catch { }
$companionRunning = $false
if (-not $companionRunning) {
    if ($pythonwExe -and (Test-Path -LiteralPath $pythonwExe)) {
        try { Start-Process -FilePath $pythonwExe -ArgumentList "`"$companionScript`"" -WorkingDirectory $VaultPath }
        catch { Show-Warning 'Vault Bot is installed, but the animated companion could not start. You can open vault_pixel_companion.pyw from your vault folder.' }
    } else {
        Show-Warning 'Could not find pythonw.exe, so the animated vault companion will not start automatically.'
    }
}
$startupText = if (Test-MatrixConfig $matrixConfig) { 'Vault Bot and its animated companion are starting now. If you enabled automatic sign-in, both will also start when you sign in to Windows.' } else { 'The animated companion is starting now. Connect Element X later to turn on messaging.' }
if (Test-MatrixConfig $matrixConfig) {
    $runner = Join-Path $VaultPath 'silent_runner.vbs'
    try { Start-Process -FilePath 'wscript.exe' -ArgumentList "//B //Nologo `"$runner`"" -WorkingDirectory $VaultPath }
    catch { Show-Warning 'Vault Bot is installed, but could not start automatically. Try opening the vault folder and double-clicking silent_runner.vbs.' }
    $startup = [System.Windows.Forms.MessageBox]::Show('Element X is configured. Start Vault Bot automatically when you sign in?', 'Start it for me', [System.Windows.Forms.MessageBoxButtons]::YesNo, [System.Windows.Forms.MessageBoxIcon]::Question)
    if ($startup -eq [System.Windows.Forms.DialogResult]::Yes) {
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $VaultPath 'register_scheduled_task.ps1')
        if ($LASTEXITCODE -ne 0) {
            Show-Warning 'Vault Bot is installed, but Windows could not add it to sign-in. You can run register_scheduled_task.ps1 later.'
        }
    }
} else {
    $openConfig = [System.Windows.Forms.MessageBox]::Show('Vault Bot is installed. Element X is not connected yet. Would you like to open its private settings file now?', 'One last step', [System.Windows.Forms.MessageBoxButtons]::YesNo, [System.Windows.Forms.MessageBoxIcon]::Question)
    if ($openConfig -eq [System.Windows.Forms.DialogResult]::Yes) { Start-Process notepad.exe -ArgumentList "`"$matrixPath`"" }
}
$done = @"
Vault Bot is installed in your chosen vault.

If you connected Element X, open a private room and invite the bot account shown below. Vault Bot will join the room. If you skipped connection, edit matrix_config.json in your vault when you are ready.

Your vault folder is:
$VaultPath

The AI model runs on this computer. Your Matrix messages travel through the homeserver you chose.
$shortcutStatus
$startupText
"@
$botInvite = if (Test-MatrixConfig $matrixConfig) { "`nBot account: $($matrixConfig.user_id)`nYour account: $($matrixConfig.allowed_user_id)`n`n" } else { "`n`n" }
[void][System.Windows.Forms.MessageBox]::Show(($done -replace 'If you connected Element X,', ($botInvite + 'If you connected Element X,')), 'Vault Bot is ready', [System.Windows.Forms.MessageBoxButtons]::OK, [System.Windows.Forms.MessageBoxIcon]::Information)
Write-Host 'All done. You can close this window.' -ForegroundColor Green
