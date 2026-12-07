# Removes what setup.ps1 created. Run in an Administrator PowerShell.
$dir = Split-Path -Parent $MyInvocation.MyCommand.Path
Unregister-ScheduledTask -TaskName 'PC Remote' -Confirm:$false -ErrorAction SilentlyContinue
Remove-ItemProperty -Path 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run' -Name 'PC Remote' -ErrorAction SilentlyContinue
Get-NetFirewallRule -DisplayName 'PC Remote (LAN)' -ErrorAction SilentlyContinue | Remove-NetFirewallRule
Remove-Item (Join-Path ([Environment]::GetFolderPath('Programs')) 'PC Remote.lnk') -ErrorAction SilentlyContinue
Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' or Name='python.exe'" |
    Where-Object { $_.CommandLine -like "*$dir*server.py*" -or $_.CommandLine -like "*$dir*tray.py*" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
Write-Host 'PC Remote removed (the network stays Private; change it in Settings if you want).'
