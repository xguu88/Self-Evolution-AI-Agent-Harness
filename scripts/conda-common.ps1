Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$KoreRoot = Split-Path -Parent $PSScriptRoot
$KoreBackend = Join-Path $KoreRoot 'backend'
$KoreDesktop = Join-Path $KoreRoot 'desktop'
$KoreCondaHome = Join-Path $KoreRoot '.conda'
$KoreEnvName = 'koreagent-next-py312'
$KoreHealthUrl = 'http://127.0.0.1:8765/health'

function Invoke-KoreCommand {
    param([string]$Executable, [string[]]$Arguments)
    & $Executable @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "Command failed with exit code ${LASTEXITCODE}: $Executable $Arguments"
    }
}

function Invoke-KoreLoggedCommand {
    param([string]$Executable, [string[]]$Arguments, [string]$LogPath)
    Write-Host "Command log: $LogPath"
    $ErrorActionPreference = 'Continue'
    & $Executable @Arguments 2>&1 | ForEach-Object { $_.ToString() } | Tee-Object -FilePath $LogPath
    if ($LASTEXITCODE -ne 0) {
        throw "Command failed with exit code ${LASTEXITCODE}. See $LogPath"
    }
}

function Invoke-KoreInDirectory {
    param([string]$Directory, [scriptblock]$Action)
    Push-Location -LiteralPath $Directory
    try { & $Action } finally { Pop-Location }
}

function Get-KoreConda {
    $roots = @()
    $exe = Get-Command 'conda.exe' -ErrorAction SilentlyContinue
    if ($exe) {
        $roots += Split-Path -Parent (Split-Path -Parent $exe.Source)
    }
    if ($env:CONDA_EXE) {
        $roots += Split-Path -Parent (Split-Path -Parent $env:CONDA_EXE)
    }
    foreach ($root in ($roots | Select-Object -Unique)) {
        $basePython = Join-Path $root 'python.exe'
        if (Test-Path -LiteralPath $basePython -PathType Leaf) {
            $version = & $basePython -I -m conda --version 2>$null
            if ($LASTEXITCODE -eq 0 -and $version -match '^conda ') {
                return @{ Executable = $basePython; Arguments = @('-I', '-m', 'conda'); Version = $version }
            }
        }
    }
    if ($exe) {
        $version = & $exe.Source --version 2>$null
        if ($LASTEXITCODE -eq 0 -and $version -match '^conda ') {
            return @{ Executable = $exe.Source; Arguments = @(); Version = $version }
        }
    }
    throw 'Conda could not be started. Check the Anaconda installation or conda.exe on PATH.'
}

function Invoke-KoreConda {
    param([hashtable]$Conda, [string[]]$Arguments)
    Invoke-KoreCommand $Conda.Executable ($Conda.Arguments + $Arguments)
}

function Get-KoreEnvironmentCandidates {
    $localEnvs = Join-Path $KoreCondaHome 'envs'
    $primary = Join-Path $localEnvs $KoreEnvName
    $repairs = @(Get-ChildItem -LiteralPath $localEnvs -Directory -Filter "$KoreEnvName-repair-*" -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTime -Descending | Select-Object -ExpandProperty FullName)
    @($primary) + $repairs
}

function Find-KorePython {
    param([string[]]$Candidates)
    foreach ($prefix in $Candidates) {
        if (-not (Test-Path -LiteralPath (Join-Path $prefix 'conda-meta\history') -PathType Leaf)) { continue }
        $python = Join-Path $prefix 'python.exe'
        if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { continue }
        try {
            $version = & $python -I --version 2>$null
            if ($LASTEXITCODE -eq 0 -and $version -match '^Python 3\.12\.') { return $python }
        } catch {
            Write-Verbose "Could not run Python in $prefix"
        }
    }
}

function Get-KorePython {
    $python = Find-KorePython @(Get-KoreEnvironmentCandidates)
    if (-not $python) { throw 'A usable project Conda environment was not found. Run scripts\setup-conda.ps1.' }
    return $python
}

function Invoke-KorePython {
    param([string]$Python, [scriptblock]$Action)
    $prefix = Split-Path -Parent $Python
    $oldPath = $env:PATH
    $oldUserSite = $env:PYTHONNOUSERSITE
    $oldPythonPath = $env:PYTHONPATH
    try {
        $env:PATH = "$prefix;$prefix\Library\bin;$prefix\Scripts;$oldPath"
        $env:PYTHONNOUSERSITE = '1'
        $env:PYTHONPATH = $null
        Invoke-KoreInDirectory $KoreBackend $Action
    } finally {
        $env:PATH = $oldPath
        $env:PYTHONNOUSERSITE = $oldUserSite
        $env:PYTHONPATH = $oldPythonPath
    }
}

function Test-KoreBackend {
    param([string]$Python)
    $verificationScript = Join-Path $KoreRoot 'scripts\verify_backend.py'
    Invoke-KorePython $Python {
        Invoke-KoreCommand $Python @('--version')
        Invoke-KoreCommand $Python @('-m', 'pip', '--version')
        Invoke-KoreCommand $Python @('-m', 'pip', 'check')
        Invoke-KoreCommand $Python @($verificationScript)
        Invoke-KoreCommand $Python @('-m', 'compileall', '-q', 'kore_next')
        Write-Host 'Python compileall passed.'
    }
}

function Get-KoreNpm {
    $node = Get-Command 'node.exe' -ErrorAction Stop
    $npm = Get-Command 'npm.cmd' -ErrorAction Stop
    $version = Invoke-KoreCommand $node.Source @('--version')
    if ($version -notmatch '^v(\d+)\.' -or [int]$Matches[1] -lt 20) { throw "Node.js 20+ is required. Found $version." }
    Write-Host "Node.js $version; npm $(Invoke-KoreCommand $npm.Source @('--version'))"
    return $npm.Source
}

function Get-KoreLockedElectronVersion {
    param([string]$LockPath)
    $json = Get-Content -LiteralPath $LockPath -Raw
    if ($PSVersionTable.PSVersion.Major -lt 6) {
        # package-lock.json uses an empty key for the root package.
        Add-Type -AssemblyName System.Web.Extensions
        $serializer = New-Object System.Web.Script.Serialization.JavaScriptSerializer
        $jsonLock = $serializer.DeserializeObject($json)
    } else {
        $jsonLock = $json | ConvertFrom-Json -AsHashtable
    }
    return $jsonLock['packages']['node_modules/electron']['version']
}

function Test-KoreDesktop {
    $modules = Join-Path $KoreDesktop 'node_modules'
    foreach ($relative in @('electron\dist\electron.exe', '.bin\vite.cmd', '.bin\tsc.cmd', '.bin\vitest.cmd', '.bin\concurrently.cmd', '.bin\wait-on.cmd')) {
        if (-not (Test-Path -LiteralPath (Join-Path $modules $relative) -PathType Leaf)) {
            throw "Desktop dependency missing: $relative. Run scripts\setup-conda.ps1."
        }
    }
    $electron = Get-Content -LiteralPath (Join-Path $modules 'electron\package.json') -Raw | ConvertFrom-Json
    $lockedVersion = Get-KoreLockedElectronVersion (Join-Path $KoreDesktop 'package-lock.json')
    if ($electron.version -ne $lockedVersion) {
        throw 'Installed Electron version differs from package-lock.json. Run scripts\setup-conda.ps1.'
    }
    Write-Host "Electron $($electron.version)"
}

function Assert-KorePortFree {
    param([int]$Port)
    $listener = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, $Port)
    $listener.ExclusiveAddressUse = $true
    try {
        $listener.Start()
    } catch {
        throw "Cannot bind to 127.0.0.1:${Port}. $($_.Exception.GetBaseException().Message)"
    } finally {
        $listener.Stop()
    }
}

function Start-KoreHost {
    param([string]$Python)
    Assert-KorePortFree 8765
    $logDirectory = Join-Path $KoreCondaHome 'logs'
    New-Item -ItemType Directory -Path $logDirectory -Force | Out-Null
    $stem = Join-Path $logDirectory ("host-{0:yyyyMMdd-HHmmss}-{1}" -f (Get-Date), $PID)
    Write-Host "Host logs: $stem.stdout.log and $stem.stderr.log"
    Invoke-KorePython $Python {
        $computer = $env:KORENEXT_COMPUTER_ENABLED
        try {
            $env:KORENEXT_COMPUTER_ENABLED = 'false'
            Start-Process -FilePath $Python -ArgumentList @('-m', 'kore_next.server', '--host', '127.0.0.1', '--port', '8765') `
                -WorkingDirectory $KoreBackend -WindowStyle Hidden -PassThru `
                -RedirectStandardOutput "$stem.stdout.log" -RedirectStandardError "$stem.stderr.log"
        } finally {
            $env:KORENEXT_COMPUTER_ENABLED = $computer
        }
    }
}

function Wait-KoreHost {
    param([System.Diagnostics.Process]$Process)
    $deadline = [DateTime]::UtcNow.AddSeconds(30)
    do {
        if ($Process -and $Process.HasExited) {
            throw "Host PID $($Process.Id) exited with code $($Process.ExitCode). See the Host stderr log."
        }
        try { $health = Invoke-RestMethod -Uri $KoreHealthUrl -TimeoutSec 2 -ErrorAction Stop } catch { $health = $null }
        if ($health -and $health.status -eq 'ok' -and $health.version -eq '0.1.0' -and $health.provider -and $health.model) {
            if (-not $Process -or -not $Process.HasExited) { return $health }
        }
        Start-Sleep -Milliseconds 350
    } while ([DateTime]::UtcNow -lt $deadline)
    throw "Host health check timed out: $KoreHealthUrl"
}

function Stop-KoreHost {
    param([System.Diagnostics.Process]$Process)
    if ($Process -and -not $Process.HasExited) {
        try {
            $Process.Kill()
            [void]$Process.WaitForExit(5000)
        } catch {
            if (-not $Process.HasExited) { throw }
        }
    }
}
