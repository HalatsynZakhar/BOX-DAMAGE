[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$AppDir = $PSScriptRoot
$TaskName = 'AttoysBoxDamaged'
$ConfigPath = Join-Path $AppDir 'config.json'
$Python = Join-Path $AppDir '.venv\Scripts\python.exe'

$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = [Security.Principal.WindowsPrincipal]::new($identity)
if (!$principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Run this installer from an elevated PowerShell.'
}

if (!(Test-Path -LiteralPath $ConfigPath)) {
    Copy-Item -LiteralPath (Join-Path $AppDir 'config.example.json') -Destination $ConfigPath
}
$config = Get-Content -LiteralPath $ConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
$port = [int]$config.port
if ($port -lt 1 -or $port -gt 65535) { throw 'Invalid server port in config.json.' }
if (!$config.admin_password -or !$config.horoshop.login -or !$config.horoshop.password) {
    throw 'Set admin_password and the Horoshop credentials in config.json.'
}

if (!(Test-Path -LiteralPath $Python)) {
    $systemPython = Join-Path $env:ProgramFiles 'Python313\python.exe'
    if (!(Test-Path -LiteralPath $systemPython)) {
        $systemPython = (Get-Command python.exe -ErrorAction Stop).Source
    }
    & $systemPython -m venv (Join-Path $AppDir '.venv')
    if ($LASTEXITCODE -ne 0) { throw 'Could not create the Python virtual environment.' }
}

& $Python -m pip install --disable-pip-version-check -r (Join-Path $AppDir 'requirements.txt')
if ($LASTEXITCODE -ne 0) { throw 'Could not install the project dependencies.' }

$firewallRule = "AttoysBoxDamaged-$port"
$officeNetworks = @('LocalSubnet', '10.10.100.0/23')
if (Get-NetFirewallRule -Name $firewallRule -ErrorAction SilentlyContinue) {
    Set-NetFirewallRule -Name $firewallRule -RemoteAddress $officeNetworks
} else {
    New-NetFirewallRule -Name $firewallRule -DisplayName $firewallRule -Direction Inbound -Action Allow `
        -Protocol TCP -LocalPort $port -RemoteAddress $officeNetworks | Out-Null
}

$oldTask = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($oldTask -and $oldTask.State -eq 'Running') {
    Stop-ScheduledTask -InputObject $oldTask
}

$launcher = Join-Path $AppDir 'scripts\auto_update.bat'
$taskAction = New-ScheduledTaskAction -Execute $env:ComSpec -Argument ('/d /c ""{0}" main 5"' -f $launcher) -WorkingDirectory $AppDir
$trigger = New-ScheduledTaskTrigger -AtStartup
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew `
    -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName $TaskName -Action $taskAction -Trigger $trigger -Settings $settings `
    -User 'SYSTEM' -RunLevel Highest -Force | Out-Null
Start-ScheduledTask -TaskName $TaskName

$git = Get-Command git.exe -ErrorAction SilentlyContinue
$gitExe = if ($git) { $git.Source } else { Join-Path $env:ProgramFiles 'Git\cmd\git.exe' }
$revision = (& $gitExe -C $AppDir -c "safe.directory=$($AppDir.Replace('\', '/'))" rev-parse HEAD)
if ($LASTEXITCODE -ne 0) { throw 'Could not resolve the Git revision.' }
for ($attempt = 0; $attempt -lt 40; $attempt++) {
    try {
        $health = Invoke-RestMethod "http://127.0.0.1:$port/health" -TimeoutSec 2
        if ($health.service -eq 'BOX-DAMAGE' -and $health.revision -eq $revision) {
            Write-Host "Service is running on port $port at $revision"
            exit 0
        }
    } catch {
        Start-Sleep -Seconds 1
        continue
    }
    Start-Sleep -Seconds 1
}
throw 'Service health check failed. Review logs\supervisor.log and logs\startup-error.log.'
