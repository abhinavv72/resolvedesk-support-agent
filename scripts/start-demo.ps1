# Starts the support agent (service + CSM portal) for a local demo.
#   .\scripts\start-demo.ps1                       # service :8000, portal :4200
#   .\scripts\start-demo.ps1 -ApiPort 8021 -UiPort 4221 -CodeRepo C:\src\field-desk-api
# Settings come from service\.env (copy service\.env.example). Without a Gemini key the agent runs on its local
# rules engine. Open the portal at http://localhost:<UiPort>/runs?api=http://localhost:<ApiPort>
param(
  [int]$ApiPort = 8000,
  [int]$UiPort = 4200,
  [string]$CodeRepo = ""
)
$root = Split-Path -Parent $PSScriptRoot
$service = Join-Path $root "service"
$frontend = Join-Path $root "frontend"

if (-not (Test-Path (Join-Path $service ".env"))) {
  Copy-Item (Join-Path $service ".env.example") (Join-Path $service ".env")
  Write-Host "Created service\.env from .env.example. Edit CODE_REPO_PATH and (optionally) GEMINI_API_KEY."
}
if ($CodeRepo) { $env:CODE_REPO_PATH = $CodeRepo }

Write-Host "Starting the agent service on http://localhost:$ApiPort ..."
Start-Process -FilePath "python" -ArgumentList "-m", "uvicorn", "app:app", "--port", "$ApiPort" -WorkingDirectory $service

if (-not (Test-Path (Join-Path $frontend "node_modules"))) {
  Write-Host "Installing portal dependencies (npm ci) ..."
  Push-Location $frontend; npm ci --no-audit --no-fund; Pop-Location
}
Write-Host "Starting the CSM portal on http://localhost:$UiPort ..."
Start-Process -FilePath "npx" -ArgumentList "ng", "serve", "--port", "$UiPort" -WorkingDirectory $frontend

Write-Host ""
Write-Host "Portal:  http://localhost:$UiPort/runs?api=http://localhost:$ApiPort"
Write-Host "Check:   python service\eval\e2e.py http://localhost:$ApiPort <INBOUND_EMAIL_SECRET>"
