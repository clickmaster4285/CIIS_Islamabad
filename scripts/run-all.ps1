# Starts the whole CIIS stack in ONE terminal: go2rtc, ML services, Django backend, Vite frontend.
# Output from every service is shown here with a [name] prefix. Press Ctrl+C to stop everything.
# Requires PostgreSQL (5432) and Redis (6379) to already be running.
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot

$services = @(
    @{ Name = "go2rtc";   Dir = "$root\tools\go2rtc"; Exe = "$root\tools\go2rtc\go2rtc.exe";      Args = "-config go2rtc.yaml" },
    @{ Name = "ml";       Dir = "$root\ml_services";  Exe = "$root\ml_services\venv\Scripts\python.exe"; Args = "-u api_server.py" },
    @{ Name = "backend";  Dir = "$root\backend";      Exe = "$root\backend\venv\Scripts\python.exe";     Args = "-u manage.py runserver 0.0.0.0:8000" },
    @{ Name = "frontend"; Dir = "$root\frontend";     Exe = "cmd.exe";                                   Args = "/c npm run dev" }
)

foreach ($p in @(5432, 6379)) {
    if (-not (Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction SilentlyContinue)) {
        Write-Warning "Nothing is listening on port $p (PostgreSQL=5432, Redis=6379). Start it first."
    }
}

$jobs = foreach ($s in $services) {
    Start-Job -Name $s.Name -ArgumentList $s.Dir, $s.Exe, $s.Args -ScriptBlock {
        param($dir, $exe, $argLine)
        Set-Location $dir
        $env:PYTHONUNBUFFERED = "1"
        & cmd.exe /c "`"$exe`" $argLine 2>&1"
    }
}

$colors = @{ go2rtc = "DarkCyan"; ml = "Magenta"; backend = "Green"; frontend = "Yellow" }
Write-Host "Started: go2rtc :1984 | ML :8100 | backend :8000 | frontend https://localhost:3000  (Ctrl+C stops all)" -ForegroundColor Cyan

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
}
