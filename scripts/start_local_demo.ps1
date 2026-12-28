$ErrorActionPreference = 'Stop'
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$python = (Get-Command python).Source
$stateDir = Join-Path $projectRoot '.local-demo'
New-Item -ItemType Directory -Path $stateDir -Force | Out-Null

$gate = @'
from app.config import settings
assert settings.whatsapp_runtime_environment == "test", "local demo requires WHATSAPP_RUNTIME_ENVIRONMENT=test"
assert settings.whatsapp_outgoing_test_mode, "local demo requires WHATSAPP_OUTGOING_TEST_MODE=true"
assert not settings.whatsapp_live_outgoing_delivery_enabled, "live WhatsApp delivery must remain disabled"
assert not settings.whatsapp_agent_external_ai_enabled, "external WhatsApp AI must remain disabled"
print("Local demo gates are safe.")
'@
Push-Location $projectRoot
try {
    $gate | & $python -
    if ($LASTEXITCODE -ne 0) { throw 'Safety configuration check failed; no processes were started.' }

    $commands = @(
        @{ Name = 'main-api'; Args = @('-m','uvicorn','app.main:app','--host','127.0.0.1','--port','8000') },
        @{ Name = 'webhook'; Args = @('-m','uvicorn','app.webhook_main:app','--host','127.0.0.1','--port','8001','--no-access-log') },
        @{ Name = 'incoming-worker'; Args = @('-m','app.workers.whatsapp_worker') },
        @{ Name = 'outgoing-worker'; Args = @('-m','app.workers.whatsapp_outgoing_worker') },
        @{ Name = 'scheduler-worker'; Args = @('-m','app.workers.scheduler_worker') }
    )
    $records = @()
    foreach ($item in $commands) {
        $stdout = Join-Path $stateDir ($item.Name + '.out.log')
        $stderr = Join-Path $stateDir ($item.Name + '.err.log')
        $process = Start-Process -FilePath $python -ArgumentList $item.Args -WorkingDirectory $projectRoot `
            -WindowStyle Hidden -PassThru -RedirectStandardOutput $stdout -RedirectStandardError $stderr
        $records += [pscustomobject]@{ Name = $item.Name; ProcessId = $process.Id; Expected = ($item.Args -join ' ') }
    }
    $records | ConvertTo-Json -Depth 3 | Set-Content -LiteralPath (Join-Path $stateDir 'processes.json') -Encoding UTF8
    Write-Output 'Started local-only StudyPilot processes. Logs and process manifest are in .local-demo.'
    Write-Output 'Main API: http://127.0.0.1:8000 | webhook: http://127.0.0.1:8001'
} finally {
    Pop-Location
}
