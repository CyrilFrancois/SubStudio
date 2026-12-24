# queue.ps1 - Pause, resume or show the SubStudio job queue, for a batch run over several nights. Exports: none (script).
#
#   .\scripts\queue.ps1 resume -MediaRoot C:/Videos   starts the backend if it is not running, then resumes the queue
#   .\scripts\queue.ps1 pause                         the running video finishes, no next one starts, then the backend
#                                                     stops (no CPU, GPU or RAM left in use)
#   .\scripts\queue.ps1 status                        paused or not, the running job, how many wait
#
# The queue and the pause flag live in backend\state\jobs.sqlite3 (SUBSTUDIO_STATE_DIR), so a backend started while
# paused stays paused, and a resume continues with the first job still queued. Why (Cyril, 2026-12-23): « we gonna
# do it on multiple days, so when Substudio finishes with the current files it saves its states to continue tonight ».
# ASCII only: Windows PowerShell 5.1 reads a script without a byte-order mark as ANSI.

param(
    [Parameter(Position = 0)][ValidateSet('pause', 'resume', 'status')][string]$Action = 'status',
    [string]$MediaRoot = $env:SUBSTUDIO_MEDIA_ROOT,
    [int]$Port = 8000,
    [int]$WaitMinutes = 240
)
$ErrorActionPreference = 'Stop'
$Repo = Split-Path -Parent $PSScriptRoot
$Api = "http://127.0.0.1:$Port"
$StateDir = if ($env:SUBSTUDIO_STATE_DIR) { $env:SUBSTUDIO_STATE_DIR } else { Join-Path $Repo 'backend\state' }
$LogFile = Join-Path $StateDir 'queue.log'

function Write-Log([string]$Message) {
    $line = '{0}  {1}  {2}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Action, $Message
    Write-Output $line
    New-Item -ItemType Directory -Force $StateDir | Out-Null
    Add-Content -Path $LogFile -Value $line -Encoding ASCII
}

function Get-BackendPid {
    $c = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($c) { return $c.OwningProcess }
    return $null
}

function Get-Queue { Invoke-RestMethod -Uri "$Api/api/queue" -TimeoutSec 60 }

function Set-Paused([bool]$Paused) {
    $body = if ($Paused) { '{"paused": true}' } else { '{"paused": false}' }
    Invoke-RestMethod -Uri "$Api/api/queue" -Method Put -Body $body -ContentType 'application/json' -TimeoutSec 60
}

function Format-Queue($q) {
    $running = if ($q.running_job_id) { "job $($q.running_job_id) running" } elseif ($q.busy) { 'other work running' } else { 'nothing running' }
    $mode = if ($q.paused) { 'paused' } else { 'running' }
    return "queue $mode; $running; $($q.queued) queued"
}

# Every failure leaves its reason in queue.log: a scheduled run has no window (2026-12-23: the 08:00 pause failed
# against a backend without /api/queue and logged nothing; Task Scheduler only showed result 1).
try {
switch ($Action) {
    'status' {
        if (-not (Get-BackendPid)) { Write-Log "backend stopped on port $Port (queue kept in $StateDir\jobs.sqlite3)"; break }
        Write-Log (Format-Queue (Get-Queue))
    }
    'resume' {
        if (-not (Get-BackendPid)) {
            if (-not $MediaRoot) { throw 'No media folder: pass -MediaRoot C:/Videos (or set SUBSTUDIO_MEDIA_ROOT).' }
            $env:SUBSTUDIO_MEDIA_ROOT = $MediaRoot
            $python = Join-Path $Repo '.venv\Scripts\python.exe'
            if (-not (Test-Path $python)) { throw "No virtual environment at $python (readme: Run it natively)." }
            $stamp = Get-Date -Format 'yyyyMMdd-HHmm'   # one pair per start: the last night's trace is never overwritten
            $out = Join-Path $StateDir "backend-$stamp.out.log"
            $err = Join-Path $StateDir "backend-$stamp.err.log"
            # -X utf8: a redirected stdout is cp1252 otherwise, and a log line holding a check mark would fail.
            $p = Start-Process -FilePath $python -WorkingDirectory (Join-Path $Repo 'backend') -WindowStyle Hidden `
                -ArgumentList '-X', 'utf8', '-m', 'uvicorn', 'main:app', '--host', '127.0.0.1', '--port', "$Port" `
                -RedirectStandardOutput $out -RedirectStandardError $err -PassThru
            Write-Log "backend started (pid $($p.Id), media $MediaRoot, logs $err)"
            $deadline = (Get-Date).AddMinutes(3)
            while ($true) {
                try { Invoke-RestMethod -Uri "$Api/health" -TimeoutSec 10 | Out-Null; break } catch { }
                if ($p.HasExited) { throw "The backend exited at start (code $($p.ExitCode)); read $err" }
                if ((Get-Date) -gt $deadline) { throw "The backend did not answer $Api/health within 3 min; read $err" }
                Start-Sleep -Seconds 3
            }
        }
        Write-Log (Format-Queue (Set-Paused $false))
    }
    'pause' {
        $backend = Get-BackendPid
        if (-not $backend) { Write-Log 'backend already stopped: nothing runs'; break }
        # Only a native backend (python) is stopped: under Docker the port belongs to Docker's own relay.
        $name = (Get-Process -Id $backend).ProcessName
        if ($name -notlike 'python*') { throw "Port $Port belongs to '$name' (pid $backend), not a native backend: not stopped." }
        $q = Set-Paused $true
        Write-Log ("pause asked: " + (Format-Queue $q))
        $deadline = (Get-Date).AddMinutes($WaitMinutes)
        while ($q.running_job_id -or $q.busy) {
            if ((Get-Date) -gt $deadline) {
                Write-Log "job $($q.running_job_id) still running after $WaitMinutes min: left running, queue paused"
                exit 2
            }
            Start-Sleep -Seconds 20
            $q = Get-Queue
        }
        Stop-Process -Id $backend -Force
        # llama-server is stopped after each video; one left behind by a crash would hold the GPU and RAM.
        $llama = Get-NetTCPConnection -LocalPort 8092 -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($llama -and (Get-Process -Id $llama.OwningProcess).ProcessName -eq 'llama-server') {
            Stop-Process -Id $llama.OwningProcess -Force
        }
        # The port frees a few seconds after the process is stopped (2026-12-24: still held after 2 s, so the next
        # resume saw a dying backend, started none and failed): wait for it, up to 30 s.
        $freeBy = (Get-Date).AddSeconds(30)
        while ((Get-BackendPid) -and (Get-Date) -lt $freeBy) { Start-Sleep -Seconds 1 }
        if (Get-BackendPid) { throw "Port $Port still has a listener 30 s after stopping pid $backend" }
        Write-Log ("paused and backend stopped: $($q.queued) queued, kept in $StateDir\jobs.sqlite3")
    }
}
} catch {
    Write-Log ("FAILED: " + $_.Exception.Message)
    exit 1
}
