$ErrorActionPreference = 'Stop'

$Root = Split-Path -Parent $PSScriptRoot
$Runtime = Join-Path $Root '.runtime'
$Logs = Join-Path $Root 'logs'
$Pids = Join-Path $Root '.pids'
$Data = Join-Path $Root 'data'

New-Item -ItemType Directory -Force -Path $Logs, $Pids, (Join-Path $Data 'prometheus'), (Join-Path $Data 'alertmanager'), (Join-Path $Data 'grafana') | Out-Null

# Locate binaries inside .runtime
$PromExe = Get-ChildItem -Path $Runtime -Filter 'prometheus.exe' -Recurse | Select-Object -First 1
$AmExe   = Get-ChildItem -Path $Runtime -Filter 'alertmanager.exe' -Recurse | Select-Object -First 1
$GfExe   = Get-ChildItem -Path $Runtime -Filter 'grafana-server.exe' -Recurse | Select-Object -First 1
if (-not $GfExe) {
  $GfExe = Get-ChildItem -Path $Runtime -Filter 'grafana.exe' -Recurse | Select-Object -First 1
}

if (-not $PromExe -or -not $AmExe) {
  throw "Prometheus or Alertmanager binary not found in $Runtime. Extract them first."
}

# Resolve Python (prefer local venv if present)
$PythonExe = Join-Path $Root '.venv\Scripts\python.exe'
if (-not (Test-Path $PythonExe)) {
  $PythonExe = (Get-Command python).Source
}

function Start-LabProcess {
  param([string]$Name, [string]$FilePath, [string[]]$ArgumentList, [string]$WorkDir)
  $outLog = Join-Path $Logs "$Name.out.log"
  $errLog = Join-Path $Logs "$Name.err.log"
  $proc = Start-Process -FilePath $FilePath -ArgumentList $ArgumentList -WorkingDirectory $WorkDir -RedirectStandardOutput $outLog -RedirectStandardError $errLog -PassThru -WindowStyle Hidden
  Set-Content -Path (Join-Path $Pids "$Name.pid") -Value $proc.Id -Encoding UTF8
  Write-Host "[STARTED] $Name (PID=$($proc.Id))"
}

# Lab only: enables the /simulate-* endpoints (off by default)
$env:ENABLE_FAULT_HOOKS = 'true'

# 1. Start sample_app
Start-LabProcess -Name 'sample_app' -FilePath $PythonExe -ArgumentList @((Join-Path $Root 'services\sample_app\app.py')) -WorkDir $Root

# 2. Start auto-remediator webhook
$env:REMEDIATION_MODE = 'local'
$env:TARGET_HEALTH_URL = 'http://127.0.0.1:5001/health'
$env:COOLDOWN_SECONDS = '30'
$env:MAX_RESTARTS_IN_WINDOW = '3'
$env:WINDOW_SECONDS = '300'
Start-LabProcess -Name 'remediator' -FilePath $PythonExe -ArgumentList @((Join-Path $Root 'services\remediator\remediator.py')) -WorkDir $Root

# 3. Start Alertmanager
$AmCfg = Join-Path $Root 'config\alertmanager\alertmanager.yml'
Start-LabProcess -Name 'alertmanager' -FilePath $AmExe.FullName -ArgumentList @(
  "--config.file=$AmCfg",
  "--storage.path=$(Join-Path $Data 'alertmanager')",
  "--web.listen-address=127.0.0.1:9093"
) -WorkDir $AmExe.DirectoryName

# 4. Start Prometheus
$PromCfg = Join-Path $Root 'config\prometheus\prometheus.yml'
Start-LabProcess -Name 'prometheus' -FilePath $PromExe.FullName -ArgumentList @(
  "--config.file=$PromCfg",
  "--storage.tsdb.path=$(Join-Path $Data 'prometheus')",
  "--storage.tsdb.retention.time=24h",
  "--web.listen-address=127.0.0.1:9090"
) -WorkDir $PromExe.DirectoryName

# 5. Start Grafana (if installed) with auto-provisioned datasource & dashboard
if ($GfExe) {
  $GfRoot = Split-Path -Parent $GfExe.DirectoryName
  $ProvDir = Join-Path $Data 'grafana\provisioning'
  $DashFilesDir = Join-Path $Root 'config\grafana\dashboards'
  New-Item -ItemType Directory -Force -Path (Join-Path $ProvDir 'datasources'), (Join-Path $ProvDir 'dashboards') | Out-Null
  Copy-Item (Join-Path $Root 'config\grafana\provisioning\datasources\prometheus.yml') (Join-Path $ProvDir 'datasources\prometheus.yml') -Force
  $dashTemplate = Get-Content (Join-Path $Root 'config\grafana\provisioning\dashboards\dashboards.yml.template') -Raw
  $dashRendered = $dashTemplate.Replace('__DASHBOARD_PATH__', ($DashFilesDir -replace '\\', '/'))
  Set-Content -Path (Join-Path $ProvDir 'dashboards\dashboards.yml') -Value $dashRendered -Encoding UTF8

  $env:GF_PATHS_DATA = (Join-Path $Data 'grafana\data')
  $env:GF_PATHS_LOGS = (Join-Path $Logs 'grafana')
  $env:GF_PATHS_PROVISIONING = $ProvDir
  $env:GF_SERVER_HTTP_ADDR = '127.0.0.1'
  $env:GF_SERVER_HTTP_PORT = '3000'
  $env:GF_SECURITY_ADMIN_USER = 'admin'
  $env:GF_SECURITY_ADMIN_PASSWORD = 'admin'
  $env:GF_USERS_ALLOW_SIGN_UP = 'false'

  New-Item -ItemType Directory -Force -Path $env:GF_PATHS_DATA, $env:GF_PATHS_LOGS | Out-Null

  if ($GfExe.Name -eq 'grafana.exe') {
    Start-LabProcess -Name 'grafana' -FilePath $GfExe.FullName -ArgumentList @('server', "--homepath=$GfRoot") -WorkDir $GfRoot
  } else {
    Start-LabProcess -Name 'grafana' -FilePath $GfExe.FullName -ArgumentList @("--homepath=$GfRoot") -WorkDir $GfRoot
  }
} else {
  Write-Host '[WARN] Grafana binary not found in .runtime; skipping Grafana.'
}

Write-Host ''
Write-Host 'Lab endpoints:'
Write-Host '  Sample App:   http://127.0.0.1:5001/health  (/metrics, /work)'
Write-Host '  Remediator:   http://127.0.0.1:5002/status  (/incidents, /metrics)'
Write-Host '  Prometheus:   http://127.0.0.1:9090/alerts  (/targets)'
Write-Host '  Alertmanager: http://127.0.0.1:9093'
Write-Host '  Grafana:      http://127.0.0.1:3000  (admin / admin)'
