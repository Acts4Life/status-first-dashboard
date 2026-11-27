# Workstation reporter for the status dashboard.
# Runs every minute from the "Status Board - workstation report" scheduled task (via run-hidden.vbs).
# Samples CPU, memory, fixed disks and uptime, then copies workstation.json to app-server,
# where collector.py picks it up. Read-only on this machine.
$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$out = Join-Path $here "workstation.json"

$cpu = (Get-CimInstance Win32_Processor | Measure-Object LoadPercentage -Average).Average
$os = Get-CimInstance Win32_OperatingSystem
$cs = Get-CimInstance Win32_ComputerSystem
$disks = @(Get-CimInstance Win32_LogicalDisk -Filter "DriveType=3" | ForEach-Object {
    @{ d = $_.DeviceID; label = $_.VolumeName; size = [int64]$_.Size; free = [int64]$_.FreeSpace }
})

$report = @{
    ts      = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
    name    = "workstation"
    cpu     = [math]::Round([double]$cpu, 1)
    mem     = [math]::Round(100 * (1 - $os.FreePhysicalMemory / $os.TotalVisibleMemorySize), 1)
    mem_gb  = [math]::Round($os.TotalVisibleMemorySize / 1MB, 1)
    cores   = $cs.NumberOfLogicalProcessors
    uptime  = [int]((Get-Date) - $os.LastBootUpTime).TotalSeconds
    disks   = $disks
}
$report | ConvertTo-Json -Depth 4 -Compress | Set-Content -Path $out -Encoding ascii

& "$env:SystemRoot\System32\OpenSSH\scp.exe" -q -o BatchMode=yes -o ConnectTimeout=10 $out "app-server:/opt/status-board/inbox/workstation.json"
