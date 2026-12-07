# One-time setup for PC Remote. Run in an *Administrator* PowerShell:
#   powershell -ExecutionPolicy Bypass -File .\setup.ps1
# Re-running it is safe; it replaces what it created before.

$ErrorActionPreference = 'Stop'
$dir      = Split-Path -Parent $MyInvocation.MyCommand.Path
$app      = Join-Path $dir 'tray.py'
$python   = (Get-Command python).Source
$pythonw  = Join-Path (Split-Path $python) 'pythonw.exe'
$port     = (Get-Content (Join-Path $dir 'config.json') | ConvertFrom-Json).port
$taskName = 'PC Remote'
$ruleName = 'PC Remote (LAN)'

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) { throw 'Please run this script from an Administrator PowerShell.' }

# 1. Home Wi-Fi should be a Private network (Windows currently treats it as Public).
$profiles = Get-NetConnectionProfile | Where-Object NetworkCategory -eq 'Public'
foreach ($p in $profiles) {
    $ans = Read-Host "Network '$($p.Name)' ($($p.InterfaceAlias)) is Public. Mark it Private (only do this for your home network)? [y/N]"
    if ($ans -match '^[yY]') {
        Set-NetConnectionProfile -InterfaceIndex $p.InterfaceIndex -NetworkCategory Private
        Write-Host "  -> '$($p.Name)' is now Private"
    }
}

# 2. Firewall: allow the port on Private networks only, from the local subnet only.
Get-NetFirewallRule -DisplayName $ruleName -ErrorAction SilentlyContinue | Remove-NetFirewallRule
New-NetFirewallRule -DisplayName $ruleName -Direction Inbound -Action Allow -Protocol TCP `
    -LocalPort $port -Profile Private -RemoteAddress LocalSubnet -Program $pythonw | Out-Null
Write-Host "Firewall rule '$ruleName' added (TCP $port, Private networks, local subnet only)"

# 3. Start with Windows: your own startup entry (HKCU Run key), which the app's Settings
#    can switch on and off without admin rights. Remove the older admin-only logon task.
Unregister-ScheduledTask -TaskName $taskName -Confirm:$false -ErrorAction SilentlyContinue
Set-ItemProperty -Path 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run' -Name 'PC Remote' `
    -Value "`"$pythonw`" `"$app`" --autostart"
Write-Host "Starts with Windows (turn off in PC Remote > Settings)"

# 4. Start menu shortcut, to start it again after choosing Quit in the tray menu.
$lnkPath = Join-Path ([Environment]::GetFolderPath('Programs')) 'PC Remote.lnk'
$lnk = (New-Object -ComObject WScript.Shell).CreateShortcut($lnkPath)
$lnk.TargetPath       = $pythonw
$lnk.Arguments        = "`"$app`""
$lnk.WorkingDirectory = $dir
$lnk.Description      = 'Control this PC from your phone'
& $python (Join-Path $dir 'icons.py') | Out-Null   # writes icon.ico
$lnk.IconLocation     = "$(Join-Path $dir 'icon.ico'),0"
$lnk.Save()
Write-Host "Start menu shortcut 'PC Remote' created"

# 5. Start it now (stopping any older copy first).
Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' or Name='python.exe'" |
    Where-Object { $_.CommandLine -like "*$dir*server.py*" -or $_.CommandLine -like "*$dir*tray.py*" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
Start-Process $pythonw -ArgumentList "`"$app`"" -WorkingDirectory $dir
Write-Host ''
Write-Host 'Done. PC Remote is in the system tray (click ^ if hidden). Click its icon for the QR code,' -ForegroundColor Green
Write-Host 'the on/off switch and Settings.'
