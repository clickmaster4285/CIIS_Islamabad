# Starts the whole CIIS stack in ONE terminal: go2rtc, ML service, Django backend, background
# workers (live polling, alerts), GPU load guard + balancer, Vite frontend.
# Output from every service is shown here with a [name] prefix. Press Ctrl+C to stop everything.
# Requires PostgreSQL (5432) and Redis (6379) to already be running.
#
# Run:  powershell -ExecutionPolicy Bypass -File E:\CIIS\CIIS_Islamabad\scripts\run-all.ps1
# Add -SkipMigrate to skip "manage.py migrate" at start.
param([switch]$SkipMigrate)
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot

# Project venv when there is one, else the Python on PATH.
function Resolve-Python([string]$dir) {
    foreach ($v in "venv", ".venv") {
        $exe = Join-Path $dir "$v\Scripts\python.exe"
        if (Test-Path $exe) { return $exe }
    }
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if (-not $cmd) { throw "Python not found (no venv in $dir and no python on PATH)." }
    return $cmd.Source
}
$mlPy = Resolve-Python "$root\ml_services"
$bePy = Resolve-Python "$root\backend"
Write-Host "ML python:      $mlPy" -ForegroundColor DarkGray
Write-Host "Backend python: $bePy" -ForegroundColor DarkGray

if (-not $SkipMigrate) {
    Write-Host "Applying database migrations..." -ForegroundColor Cyan
    Push-Location "$root\backend"
    try { & $bePy manage.py migrate --noinput } finally { Pop-Location }
    if ($LASTEXITCODE -ne 0) { throw "migrate failed (exit $LASTEXITCODE)" }
}

$services = @(
    @{ Name = "go2rtc";   Dir = "$root\tools\go2rtc"; Exe = "$root\tools\go2rtc\go2rtc.exe"; Args = "-config go2rtc.yaml" },
    @{ Name = "ml";       Dir = "$root\ml_services";  Exe = $mlPy;     Args = "-u api_server.py" },
    @{ Name = "backend";  Dir = "$root\backend";      Exe = $bePy;     Args = "-u manage.py runserver 0.0.0.0:8000" },
    # GPU guard + balancer runs in its own [gpu] process below, so the workers skip it.
    @{ Name = "workers";  Dir = "$root\backend";      Exe = $bePy;     Args = "-u manage.py run_background_workers"; Env = @{ GPU_GUARD_ENABLED = "false" } },
    @{ Name = "gpu";      Dir = "$root\backend";      Exe = $bePy;     Args = "-u manage.py run_gpu_balancer" },
    @{ Name = "frontend"; Dir = "$root\frontend";     Exe = "cmd.exe"; Args = "/c npm run dev" }
)

foreach ($p in @(5432, 6379)) {
    if (-not (Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction SilentlyContinue)) {
        Write-Warning "Nothing is listening on port $p (PostgreSQL=5432, Redis=6379). Start it first."
    }
}

$jobs = foreach ($s in $services) {
    $envVars = if ($s.Env) { $s.Env } else { @{} }
    Start-Job -Name $s.Name -ArgumentList $s.Dir, $s.Exe, $s.Args, $envVars -ScriptBlock {
        param($dir, $exe, $argLine, $envVars)
        Set-Location $dir
        $env:PYTHONUNBUFFERED = "1"
        foreach ($k in $envVars.Keys) { Set-Item -Path "env:$k" -Value $envVars[$k] }
        & cmd.exe /c "`"$exe`" $argLine 2>&1"
    }
}

$colors = @{ go2rtc = "DarkCyan"; ml = "Magenta"; backend = "Green"; workers = "Blue"; gpu = "Cyan"; frontend = "Yellow" }
Write-Host "Started: go2rtc :1984 | ML :8100 | backend :8000 | workers | gpu balancer | frontend https://localhost:3000  (Ctrl+C stops all)" -ForegroundColor Cyan

try {
    while ($true) {
        foreach ($j in $jobs) {
            foreach ($line in (Receive-Job $j)) {
                Write-Host ("[{0,-8}] {1}" -f $j.Name, $line) -ForegroundColor $colors[$j.Name]
            }
            if ($j.State -ne "Running" -and -not $j.HasMoreData -and -not $j.PSObject.Properties["Reported"]) {
                $j | Add-Member -NotePropertyName Reported -NotePropertyValue $true
                Write-Host "[$($j.Name)] exited ($($j.State))" -ForegroundColor Red
            }
        }
        Start-Sleep -Milliseconds 300
    }
}
finally {
    Write-Host "Stopping all services..." -ForegroundColor Cyan
    $jobs | Stop-Job -ErrorAction SilentlyContinue
    $jobs | Remove-Job -Force -ErrorAction SilentlyContinue
    foreach ($port in 1984, 8100, 8000, 3000) {
        Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue |
            ForEach-Object { Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue }
    }
    # Workers listen on no port: stop them (and runserver's reloader child) by command line.
    Get-CimInstance Win32_Process -Filter "Name like 'python%'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -match "run_background_workers|run_gpu_balancer|runserver 0\.0\.0\.0:8000|-u api_server\.py" } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
}
