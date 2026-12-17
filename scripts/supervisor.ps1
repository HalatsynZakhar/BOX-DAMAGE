[CmdletBinding()]
param([string]$Branch = 'main', [ValidateRange(1, 60)][int]$CheckIntervalMinutes = 5)

$ErrorActionPreference = 'Stop'
$AppDir = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$Logs = Join-Path $AppDir 'logs'
$ServerFile = Join-Path $AppDir 'server.py'
$Python = Join-Path $AppDir '.venv\Scripts\python.exe'
$Worker = $null
$env:GIT_TERMINAL_PROMPT = '0'
$env:GCM_INTERACTIVE = 'never'
$git = Get-Command git.exe -ErrorAction SilentlyContinue
$GitExe = if ($git) { $git.Source } else { Join-Path $env:ProgramFiles 'Git\cmd\git.exe' }
$GitRepo = @('-C', $AppDir, '-c', "safe.directory=$($AppDir.Replace('\', '/'))")
$TrackingRef = "refs/remotes/origin/$Branch"
$mutex = [Threading.Mutex]::new($false, 'Global\ATTOYSBoxDamagedSupervisor')

function Write-Log([string]$Message) {
    $path = Join-Path $Logs 'supervisor.log'
    if ((Test-Path -LiteralPath $path) -and (Get-Item -LiteralPath $path).Length -gt 1MB) {
        Move-Item -LiteralPath $path -Destination (Join-Path $Logs 'supervisor.previous.log') -Force
    }
    Add-Content -LiteralPath $path -Value "[$(Get-Date -Format s)] $Message" -Encoding UTF8
}

function Stop-Worker {
    # Windows venv launchers spawn a second python.exe. Stop only this service's command line.
    $entryPoint = '(?i)"' + [regex]::Escape($ServerFile) + '"(?:\s|$)'
    Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" | Where-Object {
        $_.CommandLine -match $entryPoint
    } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    if ($script:Worker -and !$script:Worker.HasExited) {
        Stop-Process -InputObject $script:Worker -Force -ErrorAction SilentlyContinue
        $null = $script:Worker.WaitForExit(5000)
    }
    $script:Worker = $null
}

function Start-Worker {
    $env:BOX_DMG_REVISION = & $GitExe @GitRepo rev-parse HEAD
    if ($LASTEXITCODE -ne 0) { throw 'Could not resolve the Git revision.' }
    $script:Worker = Start-Process -FilePath $Python -ArgumentList @('-u', ('"{0}"' -f $ServerFile)) `
        -WorkingDirectory $AppDir -WindowStyle Hidden -PassThru `
        -RedirectStandardError (Join-Path $Logs 'startup-error.log')
    Write-Log "Started worker $($script:Worker.Id) at $env:BOX_DMG_REVISION."
}

function Update-Checkout {
    $previous = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        & $GitExe @GitRepo fetch --quiet origin "refs/heads/${Branch}:$TrackingRef" 2>&1 | Out-Null
        if ($LASTEXITCODE -ne 0) { Write-Log 'Git fetch failed.'; return $false }
        $local = & $GitExe @GitRepo rev-parse HEAD
        $remote = & $GitExe @GitRepo rev-parse $TrackingRef
        if ($LASTEXITCODE -ne 0 -or !$local -or !$remote -or $local -eq $remote) { return $false }
        & $GitExe @GitRepo merge-base --is-ancestor $local $remote
        if ($LASTEXITCODE -ne 0) { Write-Log 'Git update skipped because HEAD cannot fast-forward.'; return $false }
        $trackedChanges = & $GitExe @GitRepo status --porcelain --untracked-files=no
        if ($LASTEXITCODE -ne 0 -or $trackedChanges) { Write-Log 'Git update skipped because the checkout has tracked changes.'; return $false }

        Stop-Worker
        & $GitExe @GitRepo merge --ff-only $remote 2>&1 | Out-Null
        if ($LASTEXITCODE -ne 0) { Write-Log 'Git fast-forward failed.'; return $false }
        Write-Log "Updated checkout to $remote."
        return $true
    } finally {
        $ErrorActionPreference = $previous
    }
}

$owned = $false
try {
    try { $owned = $mutex.WaitOne(0) } catch [Threading.AbandonedMutexException] { $owned = $true }
    if (!$owned) { exit 0 }
    New-Item -ItemType Directory -Path $Logs -Force | Out-Null
    Stop-Worker
    Start-Worker
    $nextUpdate = (Get-Date).AddMinutes($CheckIntervalMinutes)
    while ($true) {
        Start-Sleep -Seconds 5
        if ((Get-Date) -ge $nextUpdate) {
            $nextUpdate = (Get-Date).AddMinutes($CheckIntervalMinutes)
            if (Update-Checkout) { exit 0 }
        }
        if (!$Worker -or $Worker.HasExited) {
            if ($Worker) { Write-Log "Worker exited with code $($Worker.ExitCode)." }
            Stop-Worker
            Start-Worker
        }
    }
} catch {
    if (Test-Path -LiteralPath $Logs) { Write-Log $_.Exception.Message }
    throw
} finally {
    if ($owned) {
        try { Stop-Worker } finally { $mutex.ReleaseMutex() }
    }
    $mutex.Dispose()
}
