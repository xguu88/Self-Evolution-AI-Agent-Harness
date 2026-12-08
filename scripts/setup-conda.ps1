param([switch]$SkipBackendInstall)

. (Join-Path $PSScriptRoot 'conda-common.ps1')

if (-not $SkipBackendInstall) {
    $tempDirectory = Join-Path $KoreCondaHome 'tmp'
    $wheelhouse = Join-Path $KoreCondaHome 'wheelhouse'
    $null = New-Item -ItemType Directory -Path $tempDirectory -Force
    $previousTemp = $env:TEMP
    $previousTmp = $env:TMP
    $previousPackageDirs = $env:CONDA_PKGS_DIRS
    try {
        $env:TEMP = $env:TMP = $tempDirectory
        $python = Find-KorePython @(Get-KoreEnvironmentCandidates)
        if (-not $python) {
            $conda = Get-KoreConda
            $env:CONDA_PKGS_DIRS = Join-Path $KoreCondaHome 'pkgs'
            $prefix = Join-Path $KoreCondaHome "envs\$KoreEnvName"
            if (Test-Path -LiteralPath $prefix) {
                $prefix += '-repair-' + (Get-Date -Format 'yyyyMMdd-HHmmss')
            }
            Invoke-KoreConda $conda @('create', '--yes', '--prefix', $prefix, '--override-channels', '-c', 'defaults', 'python=3.12', 'pip')
            $python = Get-KorePython
        }

        Invoke-KorePython $python {
            $pipArguments = @('-m', 'pip', 'install', '--retries', '1', '--timeout', '15')
            if (Test-Path -LiteralPath $wheelhouse -PathType Container) {
                $pipArguments += @('--find-links', $wheelhouse)
            }
            Invoke-KoreCommand $python ($pipArguments + @('-e', '.'))
        }
    } finally {
        $env:TEMP = $previousTemp
        $env:TMP = $previousTmp
        $env:CONDA_PKGS_DIRS = $previousPackageDirs
    }
}
$python = Get-KorePython
Test-KoreBackend $python

$npm = Get-KoreNpm
$logDirectory = Join-Path $KoreCondaHome 'logs'
$null = New-Item -ItemType Directory -Path $logDirectory -Force
$installLog = Join-Path $logDirectory ("npm-ci-{0:yyyyMMdd-HHmmss}-{1}.log" -f (Get-Date), $PID)
Invoke-KoreInDirectory $KoreDesktop {
    $installArguments = @(
        'ci', '--no-audit', '--no-fund', '--foreground-scripts',
        '--registry=https://registry.npmjs.org', '--replace-registry-host=registry.npmmirror.com',
        '--logs-dir', $logDirectory
    )
    Invoke-KoreLoggedCommand $npm $installArguments $installLog
    Test-KoreDesktop
    Invoke-KoreCommand $npm @('test')
    Invoke-KoreCommand $npm @('run', 'typecheck')
    Invoke-KoreCommand $npm @('run', 'build')
}

Write-Host 'Setup complete. Run scripts\start.ps1 to open KoreAgent Next.'
