$ErrorActionPreference = 'Stop'

Write-Host '=== Monitoring & Auto-Remediation Live Demo ==='
Write-Host '1. Checking initial health...'
$before = Invoke-RestMethod -Uri 'http://127.0.0.1:5001/health' -TimeoutSec 5
Write-Host "   UP before crash | PID=$($before.pid)"

Write-Host '2. Resetting remediator guard state...'
Invoke-RestMethod -Uri 'http://127.0.0.1:5002/simulate-reset' -Method Post -TimeoutSec 5 | Out-Null

Write-Host '3. Triggering simulated crash on sample_app (/simulate-crash)...'
$crashResp = Invoke-RestMethod -Uri 'http://127.0.0.1:5001/simulate-crash' -Method Post -TimeoutSec 5
Write-Host "   Crash sent (old PID=$($crashResp.pid)). Waiting for Prometheus -> Alertmanager -> Webhook auto-restart..."

$recovered = $false
for ($i = 1; $i -le 45; $i++) {
  Start-Sleep -Seconds 1
  try {
    $after = Invoke-RestMethod -Uri 'http://127.0.0.1:5001/health' -TimeoutSec 2
    if ($after.pid -ne $before.pid) {
      Write-Host "   [RECOVERED] in ~${i}s! New PID=$($after.pid) (was $($before.pid))"
      $recovered = $true
      break
    }
  } catch {
    Write-Host "   t+${i}s: service still DOWN..."
  }
}

if (-not $recovered) {
  Write-Host '   [TIMEOUT] Service did not auto-recover within 45s. Check logs/remediator.err.log and Prometheus alerts.'
}

Write-Host '4. Recent incident log entries:'
$incidents = Invoke-RestMethod -Uri 'http://127.0.0.1:5002/incidents' -TimeoutSec 5
$incidents.incidents | Select-Object -First 5 incident_id, alert_name, outcome, recovery_duration_s, details | Format-Table -AutoSize
