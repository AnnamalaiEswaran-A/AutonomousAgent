param(
    [switch]$Admin,
    [int]$Port = 8765
)

$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$Exe = Join-Path $Root ".venv\Scripts\desktop-agent.exe"

if ($Admin) {
    $principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
    if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        Start-Process powershell -Verb RunAs -ArgumentList "-NoExit", "-ExecutionPolicy", "Bypass", "-File", "`"$PSCommandPath`"", "-Admin", "-Port", "$Port"
        exit 0
    }
    # Allow mobile devices on your local Wi-Fi subnet (Private or Public profile) to reach the QR port
    $ruleName = "AutonomousDesktopAgent-UI-$Port"
    $null = netsh advfirewall firewall show rule name="$ruleName" 2>$null
    if ($LASTEXITCODE -ne 0) {
        netsh advfirewall firewall add rule name="$ruleName" dir=in action=allow protocol=TCP localport=$Port profile=any remoteip=localsubnet | Out-Null
    } else {
        netsh advfirewall firewall set rule name="$ruleName" new profile=any remoteip=localsubnet | Out-Null
    }
}

Set-Location $Root
$oldConns = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
foreach ($c in $oldConns) {
    $proc = Get-Process -Id $c.OwningProcess -ErrorAction SilentlyContinue
    if ($proc -and ($proc.ProcessName -like "desktop-agent*" -or $proc.Path -like "$Root*")) {
        Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue
        Start-Sleep -Milliseconds 500
    }
}
Start-Process "http://127.0.0.1:$Port"
& $Exe ui --port $Port
