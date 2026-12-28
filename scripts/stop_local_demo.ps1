$ErrorActionPreference = 'Stop'
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$stateDir = Join-Path $projectRoot '.local-demo'
$manifest = Join-Path $stateDir 'processes.json'
if (-not (Test-Path -LiteralPath $manifest)) {
    Write-Output 'No local demo process manifest found.'
    exit 0
}

$python = (Get-Command python).Source
$records = Get-Content -Raw -LiteralPath $manifest | ConvertFrom-Json
foreach ($record in @($records)) {
    $process = Get-CimInstance Win32_Process -Filter "ProcessId = $($record.ProcessId)" -ErrorAction SilentlyContinue
    if ($null -eq $process) { continue }
    $sameExecutable = [string]::Equals($process.ExecutablePath, $python, [System.StringComparison]::OrdinalIgnoreCase)
    $sameProject = $process.CommandLine -like "*$projectRoot*"
    $sameCommand = $process.CommandLine -like "*$($record.Expected)*"
    if ($sameExecutable -and $sameProject -and $sameCommand) {
        Stop-Process -Id $record.ProcessId -ErrorAction SilentlyContinue
        Write-Output ("Stopped {0}." -f $record.Name)
    } else {
        Write-Warning ("Skipped PID {0}; it no longer matches the recorded StudyPilot process." -f $record.ProcessId)
    }
}
Remove-Item -LiteralPath $manifest -Force -ErrorAction SilentlyContinue
