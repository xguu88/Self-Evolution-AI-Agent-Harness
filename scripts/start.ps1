. (Join-Path $PSScriptRoot 'conda-common.ps1')

$python = Get-KorePython
$npm = Get-KoreNpm
Test-KoreBackend $python
Test-KoreDesktop
Assert-KorePortFree 5173

$environmentFile = Join-Path $KoreBackend '.env'
$environmentExample = Join-Path $KoreBackend '.env.example'
if (-not (Test-Path -LiteralPath $environmentFile) -and (Test-Path -LiteralPath $environmentExample)) {
    Copy-Item -LiteralPath $environmentExample -Destination $environmentFile
}

$hostProcess = Start-KoreHost $python
try {
    $null = Wait-KoreHost $hostProcess
    Write-Host "KoreAgent Host is ready at $KoreHealthUrl"
    Invoke-KoreInDirectory $KoreDesktop {
        Invoke-KoreCommand $npm @('run', 'electron:dev')
    }
} finally {
    Stop-KoreHost $hostProcess
}
