$Root = Split-Path -Parent $PSScriptRoot
$Pids = Join-Path $Root '.pids'

if (Test-Path $Pids) {
  Get-ChildItem -Path $Pids -Filter '*.pid' | ForEach-Object {
    $name = $_.BaseName
    $pidVal = (Get-Content $_.FullName -ErrorAction SilentlyContinue | Select-Object -First 1)
    if ($pidVal -match '^\d+$') {
      $proc = Get-Process -Id ([int]$pidVal) -ErrorAction SilentlyContinue
      if ($proc) {
        Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue
        Write-Host "[STOPPED] $name (PID=$($proc.Id))"
      } else {
        Write-Host "[GONE]    $name (PID=$pidVal already stopped)"
      }
    }
    Remove-Item $_.FullName -Force -ErrorAction SilentlyContinue
  }
} else {
  Write-Host 'No PID directory found. Nothing to stop.'
}
