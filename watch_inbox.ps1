<#
.SYNOPSIS
    Automated FileSystemWatcher for Obsidian _Inbox/
    Features 100% silent execution, dynamic folder creation (strict max depth = 2),
    intelligent synthesis, overlap detection, two-way wikilinking, and non-overlapping grid canvas sync.
#>

param(
    [string]$VaultPath = $PSScriptRoot
)

if (-not $VaultPath -or -not (Test-Path $VaultPath)) {
    $VaultPath = $PSScriptRoot
}

$RuntimeDir = Join-Path $env:LOCALAPPDATA 'VaultBot'
$PidsDir    = Join-Path $RuntimeDir 'pids'
if (-not (Test-Path $RuntimeDir)) { New-Item -ItemType Directory -Path $RuntimeDir -Force | Out-Null }
if (-not (Test-Path $PidsDir))    { New-Item -ItemType Directory -Path $PidsDir -Force | Out-Null }

$InboxDir   = Join-Path $VaultPath '_Inbox'
$WikiDir    = Join-Path $VaultPath '01_Wiki'
$ArchiveDir = Join-Path $VaultPath '_Archive'
$DashDir    = Join-Path $VaultPath '00_Dashboard'
$BoardPath  = Join-Path $DashDir 'Wiki_Board.md'
$CanvasPath = Join-Path $DashDir 'Wiki_System_Canvas.canvas'
$LogPath    = Join-Path $RuntimeDir 'watch_inbox.log'
$QuarantineDir = Join-Path (Join-Path $VaultPath '_Archive') 'Quarantine'
$Script:FileRetries = @{}

# Enforce single instance of watch_inbox.ps1 via lightweight PID file (zero WMI)
$WatchPidFile = Join-Path $PidsDir 'watch_inbox.pid'
if (Test-Path $WatchPidFile) {
    $oldPidRaw = (Get-Content -Path $WatchPidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
    if ($oldPidRaw -match '^\d+$') {
        $oldPid = [int]$oldPidRaw
        if ($oldPid -ne $PID) {
            $oldProc = Get-Process -Id $oldPid -ErrorAction SilentlyContinue
            if ($oldProc -and $oldProc.ProcessName -match '^(powershell|pwsh)$') {
                exit 0
            }
        }
    }
}
Set-Content -Path $WatchPidFile -Value $PID -Encoding ASCII -Force

# Skip OS priority/affinity/IoPriority overrides if ProcessGovernor.exe (Process Lasso) is active
$Script:ProcessLassoActive = [bool](Get-Process -Name 'ProcessGovernor' -ErrorAction SilentlyContinue)
if (-not $Script:ProcessLassoActive) {
    # Enforce IDLE priority, E-core affinity (0xC00), EcoQoS, and IoPriorityVeryLow (0)
    try {
        $curProc = [System.Diagnostics.Process]::GetCurrentProcess()
        $curProc.PriorityClass = 'Idle'
        $ecoreMask = 0xC00
        $maxMask = ([int64]1 -shl [Environment]::ProcessorCount) - 1
        if (($ecoreMask -band $maxMask) -eq $ecoreMask) {
            $curProc.ProcessorAffinity = [IntPtr]$ecoreMask
        }
    } catch {}

    try {
        Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
public static class VaultStealth {
    [StructLayout(LayoutKind.Sequential)]
    public struct PROCESS_POWER_THROTTLING_STATE {
        public uint Version;
        public uint ControlMask;
        public uint StateMask;
    }
    [DllImport("kernel32.dll")]
    public static extern IntPtr GetCurrentProcess();
    [DllImport("kernel32.dll", SetLastError = true)]
    public static extern bool SetProcessInformation(IntPtr hProcess, int ProcessInformationClass, ref PROCESS_POWER_THROTTLING_STATE ProcessInformation, int ProcessInformationSize);
    [DllImport("ntdll.dll")]
    public static extern int NtSetInformationProcess(IntPtr ProcessHandle, int ProcessInformationClass, ref int ProcessInformation, int ProcessInformationLength);
    public static void ApplyZeroImpact() {
        IntPtr h = GetCurrentProcess();
        var throttle = new PROCESS_POWER_THROTTLING_STATE { Version = 1, ControlMask = 1, StateMask = 1 };
        SetProcessInformation(h, 4, ref throttle, Marshal.SizeOf(throttle));
        int ioVeryLow = 0;
        NtSetInformationProcess(h, 33, ref ioVeryLow, 4);
    }
}
"@ -ErrorAction SilentlyContinue
        [VaultStealth]::ApplyZeroImpact()
    } catch {}
}

# Auto-prune log file on startup (cap at 200 lines / 300KB)
try {
    if (Test-Path $LogPath) {
        $logFileItem = Get-Item $LogPath
        $logLines = Get-Content -Path $LogPath -ErrorAction SilentlyContinue
        if ($logLines.Count -gt 200 -or $logFileItem.Length -gt 300KB) {
            $logLines | Select-Object -Last 200 | Set-Content -Path $LogPath -Encoding UTF8 -Force
        }
    }
} catch {}

function Write-Log {
    param([string]$Message)
    $timestamp = (Get-Date).ToString('yyyy-MM-dd HH:mm:ss')
    $logEntry = '[' + $timestamp + '] ' + $Message
    Write-Host $logEntry

    try {
        if (Test-Path $LogPath) {
            $item = Get-Item $LogPath
            if ($item.Length -gt 200KB) {
                $lines = Get-Content -Path $LogPath -ErrorAction SilentlyContinue
                if ($lines.Count -gt 100) {
                    $lines | Select-Object -Last 100 | Set-Content -Path $LogPath -Encoding UTF8 -Force
                }
            }
        }
    } catch {}

    Add-Content -Path $LogPath -Value $logEntry -ErrorAction SilentlyContinue
}

function Write-Utf8NoBom {
    param([string]$Path, [string]$Content)
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($Path, $Content, $utf8NoBom)
}

function Normalize-String {
    param([string]$Text)
    return ($Text.ToLower() -replace '[^a-z0-9]', '')
}

function Sanitize-FolderName {
    param([string]$Name)
    $clean = $Name.Trim() -replace '[\\/:*?"<>|]', ''
    $clean = $clean -replace '\s+', '_'
    if ([string]::IsNullOrWhiteSpace($clean)) { $clean = 'General' }
    return $clean
}

function Find-DirectMatch {
    param(
        [string]$Title,
        [string]$Content,
        [System.IO.FileInfo[]]$ExistingNotes
    )

    $normNew = Normalize-String $Title

    $aliases = @{
        'pwm'         = 'pulsewidthmodulation'
        'bldc'        = 'brushlessdcmotors'
        'bldcmotor'   = 'brushlessdcmotors'
        'bldcmotors'  = 'brushlessdcmotors'
        'mcu'         = 'microcontrollers'
        'foc'         = 'fieldorientedcontrol'
    }
    if ($aliases.ContainsKey($normNew)) {
        $normNew = $aliases[$normNew]
    }

    foreach ($note in $ExistingNotes) {
        $baseName = $note.BaseName
        $normExisting = Normalize-String $baseName
        if ($aliases.ContainsKey($normExisting)) {
            $normExisting = $aliases[$normExisting]
        }

        if ($normNew -eq $normExisting -or ($normNew + 's') -eq $normExisting -or $normNew -eq ($normExisting + 's')) {
            return $note
        }

        $noteContent = Get-Content -Path $note.FullName -Raw -Encoding UTF8
        if ($noteContent -match '(?m)^aliases:\s*\[(.*?)\]') {
            $aliasList = $matches[1] -split ',' | ForEach-Object { Normalize-String $_.Trim() }
            if ($aliasList -contains $normNew) {
                return $note
            }
        }
    }
    return $null
}

function Classify-Hierarchy {
    param(
        [string]$Title,
        [string]$Content,
        [string[]]$ExtractedTags
    )

    $combined = ($Title + ' ' + $Content + ' ' + ($ExtractedTags -join ' ')).ToLower()

    $domain = 'Reference'
    $subcat = 'General'

    $hwKeywords = @('motor', 'bldc', 'switch', 'pwm', 'circuit', 'voltage', 'current',
                    'driver', 'h-bridge', 'mosfet', 'transistor', 'battery', 'analog',
                    'power', 'sensor', 'coil', 'inductor', 'capacitor', 'pcb', 'inverter', 'actuator')

    $sysKeywords = @('microcontroller', 'mcu', 'cpu', 'firmware', 'code', 'rtos',
                     'embedded', 'compiler', 'algorithm', 'memory', 'register', 'timer',
                     'interrupt', 'peripheral', 'can bus', 'spi', 'i2c', 'uart', 'gpio',
                     'model', 'llm', 'neural', 'benchmark', 'linux', 'kernel')

    $cvKeywords  = @('vision', 'opencv', 'camera', 'image', 'yolo', 'segmentation',
                     'detection', 'slam', 'lidar', 'pointcloud')

    $hwScore = 0
    foreach ($k in $hwKeywords) { if ($combined -match ('\b' + $k + '\b')) { $hwScore++ } }

    $sysScore = 0
    foreach ($k in $sysKeywords) { if ($combined -match ('\b' + $k + '\b')) { $sysScore++ } }

    $cvScore = 0
    foreach ($k in $cvKeywords) { if ($combined -match ('\b' + $k + '\b')) { $cvScore++ } }

    if ($cvScore -gt 2 -and $cvScore -gt $hwScore -and $cvScore -gt $sysScore) {
        $domain = 'Computer_Vision'
        if ($combined -match 'detection|yolo|bbox|anchor') {
            $subcat = 'Object_Detection'
        } elseif ($combined -match 'slam|odometry|lidar|depth') {
            $subcat = 'Spatial_AI_and_SLAM'
        } else {
            $subcat = 'Image_Processing'
        }
    } elseif ($hwScore -ge $sysScore -and $hwScore -gt 0) {
        $domain = 'Hardware'
        if ($combined -match 'motor|bldc|stepper|actuator|torque') {
            $subcat = 'Motors_and_Actuators'
        } elseif ($combined -match 'pwm|driver|h-bridge|mosfet|transistor|inverter|switching|regulator|power') {
            $subcat = 'Power_Electronics'
        } elseif ($combined -match 'sensor|adc|dac|measurement|imu|gyro') {
            $subcat = 'Sensors_and_Measurement'
        } elseif ($combined -match 'pcb|schematic|trace|layout') {
            $subcat = 'PCB_Design'
        } else {
            $subcat = 'General'
        }
    } elseif ($sysScore -gt 0) {
        $domain = 'Systems'
        if ($combined -match 'mcu|microcontroller|embedded|gpio|timer|interrupt|nvic|arm|cortex|rtos') {
            $subcat = 'Embedded'
        } elseif ($combined -match 'llm|benchmark|neural|inference|throughput|tokens|transformer') {
            $subcat = 'AI_and_Benchmarks'
        } elseif ($combined -match 'protocol|can|spi|i2c|uart|bus|ethernet|modbus') {
            $subcat = 'Protocols_and_Buses'
        } else {
            $subcat = 'Software_Architecture'
        }
    }

    foreach ($tag in $ExtractedTags) {
        $normTag = Normalize-String $tag
        if ($normTag -eq 'hardware') { $domain = 'Hardware' }
        elseif ($normTag -eq 'systems') { $domain = 'Systems' }
        elseif ($normTag -eq 'computervision' -or $normTag -eq 'cv') { $domain = 'Computer_Vision' }
        elseif ($normTag -eq 'powerelectronics') { $domain = 'Hardware'; $subcat = 'Power_Electronics' }
        elseif ($normTag -eq 'embedded') { $domain = 'Systems'; $subcat = 'Embedded' }
    }

    return @{
        Domain = (Sanitize-FolderName $domain)
        Subcat = (Sanitize-FolderName $subcat)
    }
}

function Update-DashboardHierarchy {
    param(
        [string]$Domain,
        [string]$Subcat
    )

    if (-not (Test-Path $BoardPath)) { return }
    $boardContent = Get-Content -Path $BoardPath -Raw -Encoding UTF8

    $relFolderPath = '01_Wiki/' + $Domain + '/' + $Subcat + '/'

    if ($boardContent -notmatch [regex]::Escape($relFolderPath)) {
        Write-Log ('Adding new section to Wiki_Board.md for folder: ' + $relFolderPath)

        $newSection = "`r`n### " + $Domain + ' / ' + $Subcat + ' (`' + $relFolderPath + "``)`r`n" +
'| Topic | Status | Summary | Key Connections |' + "`r`n" +
'| :--- | :---: | :--- | :--- |' + "`r`n"

        if ($boardContent -match '(?m)^##\s+.*Topic\s+Queue') {
            $boardContent = $boardContent -replace '(?m)(^##\s+.*Topic\s+Queue)', ($newSection + "`r`n`$1")
        } else {
            $boardContent += ("`r`n" + $newSection)
        }
        Write-Utf8NoBom -Path $BoardPath -Content $boardContent
    }
}

function Resolve-WikiTargetDirectory {
    param(
        [string]$Title,
        [string]$Content,
        [string[]]$ExtractedTags
    )

    $existingLvl1Dirs = @(Get-ChildItem -Path $WikiDir -Directory)

    $classification = Classify-Hierarchy -Title $Title -Content $Content -ExtractedTags $ExtractedTags
    $targetDomain = $classification.Domain
    $targetSubcat = $classification.Subcat

    $matchedLvl1 = $null
    foreach ($d in $existingLvl1Dirs) {
        if ((Normalize-String $d.Name) -eq (Normalize-String $targetDomain)) {
            $matchedLvl1 = $d
            break
        }
    }

    $lvl1Dir = $null
    $isNewLvl1 = $false
    if ($matchedLvl1) {
        $lvl1Dir = $matchedLvl1.FullName
    } else {
        $lvl1Dir = Join-Path $WikiDir $targetDomain
        New-Item -ItemType Directory -Path $lvl1Dir -Force | Out-Null
        $isNewLvl1 = $true
        Write-Log ('Created Level 1 directory: 01_Wiki/' + $targetDomain)
    }

    $existingLvl2Dirs = @(Get-ChildItem -Path $lvl1Dir -Directory)
    $matchedLvl2 = $null
    foreach ($d2 in $existingLvl2Dirs) {
        if ((Normalize-String $d2.Name) -eq (Normalize-String $targetSubcat)) {
            $matchedLvl2 = $d2
            break
        }
    }

    $lvl2Dir = $null
    $isNewLvl2 = $false
    if ($matchedLvl2) {
        $lvl2Dir = $matchedLvl2.FullName
    } else {
        $lvl2Dir = Join-Path $lvl1Dir $targetSubcat
        New-Item -ItemType Directory -Path $lvl2Dir -Force | Out-Null
        $isNewLvl2 = $true
        Write-Log ('Created Level 2 directory: 01_Wiki/' + (Split-Path $lvl1Dir -Leaf) + '/' + $targetSubcat)
    }

    $relFromWiki = $lvl2Dir.Substring($WikiDir.Length).TrimStart('\', '/')
    $parts = $relFromWiki -split '[\\/]'
    if ($parts.Count -gt 2) {
        Write-Log 'WARNING: Depth exceeded 2! Restricting to Level 2.'
        $lvl2Dir = Join-Path (Join-Path $WikiDir $parts[0]) $parts[1]
    }

    $lvl1Name = Split-Path $lvl1Dir -Leaf
    $lvl2Name = Split-Path $lvl2Dir -Leaf

    if ($isNewLvl1 -or $isNewLvl2) {
        Update-DashboardHierarchy -Domain $lvl1Name -Subcat $lvl2Name
    }

    return @{
        DirectoryPath = $lvl2Dir
        RelativePath  = ($lvl1Name + '/' + $lvl2Name)
        Domain        = $lvl1Name
        Subcat        = $lvl2Name
    }
}

function Add-TwoWayWikilink {
    param(
        [string]$TargetNotePath,
        [string]$LinkTitle
    )

    if (-not (Test-Path $TargetNotePath)) { return }
    $content = Get-Content -Path $TargetNotePath -Raw -Encoding UTF8

    $escLink = [regex]::Escape($LinkTitle)
    if ($content -notmatch ('\[\[' + $escLink + '\]\]')) {
        $leaf = Split-Path $TargetNotePath -Leaf
        Write-Log ('Injecting two-way link [[' + $LinkTitle + ']] into ' + $leaf + '...')
        if ($content -match '(?m)^##\s+Connections\s*$') {
            $insert = "`$1- [[" + $LinkTitle + "]]`r`n"
            $content = $content -replace '(?m)(^##\s+Connections\s*[\r\n]+)', $insert
        } else {
            $content += "`r`n`r`n## Connections`r`n- [[" + $LinkTitle + "]]"
        }
        Write-Utf8NoBom -Path $TargetNotePath -Content $content
    }
}

function Ingest-ClippedNote {
    param([string]$FilePath)

    if (-not (Test-Path $FilePath)) { return }

    $leaf = Split-Path $FilePath -Leaf
    Write-Log ('New file detected: ' + $leaf + '. Waiting for write lock...')

    # Dead-letter quarantine tracking
    $retryKey = $leaf
    if (-not $Script:FileRetries.ContainsKey($retryKey)) {
        $Script:FileRetries[$retryKey] = 0
    }

    # Robust file-locking retry with exponential backoff to handle WinError 32 / Errno 13
    $maxRetries = 30
    $retryDelayMs = 200
    for ($i = 0; $i -lt $maxRetries; $i++) {
        try {
            $stream = [System.IO.File]::Open($FilePath, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::None)
            $stream.Close()
            break
        } catch [System.IO.IOException] {
            if ($i -eq ($maxRetries - 1)) {
                Write-Log ('Warning: Could not acquire exclusive lock on ' + $leaf + ' after ' + $maxRetries + ' retries. Skipping.')
                return
            }
            Start-Sleep -Milliseconds $retryDelayMs
            $retryDelayMs = [Math]::Min($retryDelayMs * 2, 2000)
        } catch {
            Write-Log ('Warning: Unexpected error opening ' + $leaf + ': ' + $_)
            return
        }
    }

    $preprocessor = Join-Path $VaultPath 'ingest_preprocessor.py'
    $discoverScript = Join-Path $VaultPath 'discover_connections.py'

    if (Test-Path $preprocessor) {
        Write-Log ('Executing multi-modal pre-processor on ' + $leaf + '...')
        try {
            $pythonExe = (Get-Command pythonw -ErrorAction SilentlyContinue).Source
            if (-not (Test-Path $pythonExe)) { $pythonExe = 'pythonw' }
            $pinfo = New-Object System.Diagnostics.ProcessStartInfo
            $pinfo.FileName = $pythonExe
            $pinfo.Arguments = '"' + $preprocessor + '" "' + $FilePath + '"'
            $pinfo.RedirectStandardOutput = $true
            $pinfo.RedirectStandardError = $true
            $pinfo.UseShellExecute = $false
            $pinfo.CreateNoWindow = $true
            $pinfo.WindowStyle = [System.Diagnostics.ProcessWindowStyle]::Hidden

            $proc = [System.Diagnostics.Process]::Start($pinfo)
            $stdout = $proc.StandardOutput.ReadToEnd()
            $stderr = $proc.StandardError.ReadToEnd()
            $proc.WaitForExit()

            if ($stdout) {
                $stdout -split '[

]+' | ForEach-Object {
                    if ($_) { Write-Log ('[PREPROCESSOR] ' + $_) }
                }
            }
            if ($proc.ExitCode -eq 0) {
                Write-Log ('Multi-modal ingestion completed successfully for ' + $leaf + '.')
                $Script:FileRetries.Remove($retryKey) | Out-Null
                return
            } else {
                Write-Log ('Warning: Preprocessor failed with exit code ' + $proc.ExitCode + ': ' + $stderr)
                $Script:FileRetries[$retryKey] = $Script:FileRetries[$retryKey] + 1
            }
        } catch {
            Write-Log ('Warning: Could not invoke ingest_preprocessor.py: ' + $_)
            $Script:FileRetries[$retryKey] = $Script:FileRetries[$retryKey] + 1
        }
    }

    # Quarantine after 3 consecutive failures
    if ($Script:FileRetries[$retryKey] -ge 3) {
        $Script:FileRetries.Remove($retryKey) | Out-Null
        try {
            if (-not (Test-Path $QuarantineDir)) {
                New-Item -ItemType Directory -Path $QuarantineDir -Force | Out-Null
            }
            $ts = Get-Date -Format 'yyyyMMdd_HHmmss'
            $quarantineName = $ts + '_' + $leaf
            $quarantinePath = Join-Path $QuarantineDir $quarantineName
            Move-Item -Path $FilePath -Destination $quarantinePath -Force
            Write-Log ('CRITICAL: Quarantined ' + $leaf + ' to ' + $quarantinePath + ' after 3 failures.')
        } catch {
            Write-Log ('Warning: Could not quarantine ' + $leaf + ': ' + $_)
        }
    }
}

# --- Watcher Service Loop ---
Write-Log 'Starting Obsidian Multi-Modal Ingestion Watcher...'
Write-Log ('Vault:   ' + $VaultPath)
Write-Log ('Inbox:   ' + $InboxDir)
Write-Log ('Wiki:    ' + $WikiDir)
Write-Log ('Archive: ' + $ArchiveDir)

if (-not (Test-Path $InboxDir)) { New-Item -ItemType Directory -Path $InboxDir -Force | Out-Null }
if (-not (Test-Path $WikiDir))  { New-Item -ItemType Directory -Path $WikiDir -Force | Out-Null }
if (-not (Test-Path $ArchiveDir)) { New-Item -ItemType Directory -Path $ArchiveDir -Force | Out-Null }
$StagingDir = Join-Path $RuntimeDir '_Staging'
if (-not (Test-Path $StagingDir)) { New-Item -ItemType Directory -Path $StagingDir -Force | Out-Null }

function Test-PidFileAlive {
    param([string]$ServiceName, [string]$ExpectedProcessRegex = '^pythonw$')
    $pFile = Join-Path $PidsDir ($ServiceName + '.pid')
    if (-not (Test-Path $pFile)) { return $null }
    $raw = (Get-Content -Path $pFile -ErrorAction SilentlyContinue | Select-Object -First 1)
    if ($raw -notmatch '^\d+$') { return $null }
    $proc = Get-Process -Id ([int]$raw) -ErrorAction SilentlyContinue
    if ($proc -and $proc.ProcessName -match $ExpectedProcessRegex) {
        return $proc.Id
    }
    return $null
}

# --- Matrix Listener Watchdog (Zero-WMI PID-file check) ---
function Maintain-MatrixListener {
    param([switch]$Startup)
    $matrixListenerScript = Join-Path $VaultPath 'matrix_listener.py'
    if (-not (Test-Path $matrixListenerScript)) { return }

    $alivePid = Test-PidFileAlive -ServiceName 'matrix_listener' -ExpectedProcessRegex '^pythonw$'
    if (-not $alivePid) {
        try {
            Write-Log 'Watchdog: matrix_listener.py not running. Launching daemon...'
            $pywExe = (Get-Command pythonw -ErrorAction SilentlyContinue).Source
            if (-not (Test-Path $pywExe)) { $pywExe = 'pythonw' }
            $pinfo = New-Object System.Diagnostics.ProcessStartInfo
            $pinfo.FileName = $pywExe
            $pinfo.Arguments = ('"' + $matrixListenerScript + '"')
            $pinfo.WorkingDirectory = $VaultPath
            $pinfo.UseShellExecute = $false
            $pinfo.CreateNoWindow = $true
            $pinfo.WindowStyle = [System.Diagnostics.ProcessWindowStyle]::Hidden
            $started = [System.Diagnostics.Process]::Start($pinfo)
            if ($started) {
                Set-Content -Path (Join-Path $PidsDir 'matrix_listener.pid') -Value $started.Id -Encoding ASCII -Force
            }
        } catch {
            Write-Log ('Warning: Could not launch matrix_listener.py: ' + $_)
        }
    } elseif ($Startup) {
        Write-Log ("Matrix Intake Listener daemon is active (PID $alivePid).")
    }
}

# Keep the visible vault companion running so its working animation and controls are available.
function Maintain-VaultCompanion {
    $companionScript = Join-Path $VaultPath 'vault_pixel_companion.pyw'
    if (-not (Test-Path $companionScript)) { return }

    # Give a companion launched moments earlier by the installer time to write its PID.
    for ($attempt = 0; $attempt -lt 20; $attempt++) {
        $alivePid = Test-PidFileAlive -ServiceName 'vault_pixel_companion' -ExpectedProcessRegex '^pythonw$'
        if ($alivePid) { return }
        Start-Sleep -Milliseconds 250
    }

    try {
        $pywExe = $null
        $vaultConfigPath = Join-Path $VaultPath 'vault_config.json'
        if (Test-Path -LiteralPath $vaultConfigPath) {
            try {
                $vaultConfig = Get-Content -Raw -LiteralPath $vaultConfigPath | ConvertFrom-Json
                if ($vaultConfig.python_exe) {
                    $candidate = Join-Path (Split-Path -Parent ([string]$vaultConfig.python_exe)) 'pythonw.exe'
                    if (Test-Path -LiteralPath $candidate) { $pywExe = $candidate }
                }
            } catch { }
        }
        if (-not $pywExe) { $pywExe = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source }
        if (-not $pywExe -or -not (Test-Path $pywExe)) { $pywExe = 'pythonw' }
        $pinfo = New-Object System.Diagnostics.ProcessStartInfo
        $pinfo.FileName = $pywExe
        $pinfo.Arguments = ('"' + $companionScript + '"')
        $pinfo.WorkingDirectory = $VaultPath
        $pinfo.UseShellExecute = $false
        $pinfo.CreateNoWindow = $true
        $pinfo.WindowStyle = [System.Diagnostics.ProcessWindowStyle]::Hidden
        $started = [System.Diagnostics.Process]::Start($pinfo)
        if ($started) {
            try { $started.PriorityClass = 'Normal' } catch { }
            Write-Log ("Watchdog: Started vault companion (PID $($started.Id)).")
        }
    } catch {
        Write-Log ('Warning: Could not launch vault_pixel_companion.pyw: ' + $_)
    }
}

if ($Script:ProcessLassoActive) {
    Write-Log 'Stealth: Skipped priority/affinity overrides because ProcessGovernor.exe is active.'
}
Maintain-MatrixListener -Startup
Maintain-VaultCompanion
$Script:LastListenerAudit = Get-Date

$validExtensions = @('.md', '.m4a', '.mp3', '.wav', '.aac', '.ogg', '.png', '.jpg', '.jpeg')

$watcher = New-Object System.IO.FileSystemWatcher
$watcher.Path = $InboxDir
$watcher.Filter = '*.*'
$watcher.IncludeSubdirectories = $false
$watcher.EnableRaisingEvents = $true

Write-Log 'Watcher active and monitoring for markdown, voice memos, and image diagrams...'

while ($true) {
    # Check and auto-prune orphaned listeners every 60 seconds
    if (((Get-Date) - $Script:LastListenerAudit).TotalSeconds -ge 60) {
        Maintain-MatrixListener
        Maintain-VaultCompanion
        $Script:LastListenerAudit = Get-Date
    }

    $pendingFiles = Get-ChildItem -Path $InboxDir -File -ErrorAction SilentlyContinue | Where-Object {
        $validExtensions -contains $_.Extension.ToLower()
    }
    foreach ($file in $pendingFiles) {
        Ingest-ClippedNote -FilePath $file.FullName
    }

    # Rely primarily on event-driven FileSystemWatcher triggers
    $change = $watcher.WaitForChanged([System.IO.WatcherChangeTypes]::Created -bor [System.IO.WatcherChangeTypes]::Renamed, 5000)
    if (-not $change.TimedOut) {
        Start-Sleep -Milliseconds 300
    }
}
