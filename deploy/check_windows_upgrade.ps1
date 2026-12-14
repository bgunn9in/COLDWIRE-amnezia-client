$ErrorActionPreference = 'Stop'
if ($env:RUNNER_ENVIRONMENT -ne 'github-hosted' -or $env:RUNNER_OS -ne 'Windows') { throw 'Hosted Windows VM required' }
function Report($record) { Write-Output ($record | ConvertTo-Json -Compress) | Out-Host }
function Install-Package($path) {
    $operation = Start-Process msiexec.exe -WindowStyle Hidden -PassThru -Wait -ArgumentList @('/i', $path, '/qn', '/norestart')
    if ($operation.ExitCode -ne 0) { throw "MSI returned $($operation.ExitCode)" }
    if ((Get-Service 'AmneziaVPN-service').Status -ne 'Running') { throw 'VPN service did not start' }
}

Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
Add-Type -TypeDefinition 'using System.Runtime.InteropServices; public static class CwListMouse { [DllImport("user32")] public static extern bool ShowWindow(System.IntPtr handle,int mode); [DllImport("user32")] public static extern bool SetForegroundWindow(System.IntPtr handle); [DllImport("user32")] public static extern bool SetCursorPos(int x,int y); [DllImport("user32")] public static extern void mouse_event(uint flags,int x,int y,uint data,System.UIntPtr extra); }'

function Find-ClientNode($gui, $name, [switch]$prefix, [switch]$includeOffscreen, $seconds = 30) {
    $timer = [Diagnostics.Stopwatch]::StartNew()
    $sameProcess = [System.Windows.Automation.PropertyCondition]::new(
        [System.Windows.Automation.AutomationElement]::ProcessIdProperty, $gui.Id)
    $root = [System.Windows.Automation.AutomationElement]::RootElement
    $child = [System.Windows.Automation.TreeScope]::Children
    $descent = [System.Windows.Automation.TreeScope]::Descendants
    $labels = @()
    do {
        foreach ($window in $root.FindAll($child, $sameProcess)) {
            foreach ($node in $window.FindAll($descent, [System.Windows.Automation.Condition]::TrueCondition)) {
                try {
                    $label = $node.Current.Name
                    if ($label) { $labels += $label }
                    if (!$includeOffscreen -and ($node.Current.IsOffscreen -or $node.Current.BoundingRectangle.IsEmpty)) { continue }
                    if ($label -eq $name -or ($prefix -and $label -like "*$name*")) { return $node }
                } catch {}
            }
        }
        Start-Sleep -Milliseconds 550
    } until ($timer.Elapsed.TotalSeconds -ge $seconds)
    $short = @($labels | Where-Object { $_.Length -lt 65 -and $_ -notmatch '\d{1,3}\.\d{1,3}' } |
        Sort-Object -Unique | Select-Object -First 60)
    $gui.Refresh()
    Report @{step='ui-locator'; requested=$name; labels=$short; session=$gui.SessionId; exited=$gui.HasExited; window=[int64]$gui.MainWindowHandle; title=$gui.MainWindowTitle; interactive=[Environment]::UserInteractive}
    Get-Process -Name AmneziaVPN -ErrorAction SilentlyContinue | Select-Object Id,SessionId,MainWindowHandle,MainWindowTitle,Responding | Format-List | Out-Host
    if (Test-Path "$env:RUNNER_TEMP\cw-qt-stderr.txt") {
        Get-Content "$env:RUNNER_TEMP\cw-qt-stderr.txt" | Where-Object {$_ -match 'qml|error|failed|started|missing'} | Select-Object -Last 8 | Out-Host
    }
    throw "COLDWIRE control wasn't visible: $name"
}

function Click-ClientNode($gui, $name) {
    $node = Find-ClientNode $gui $name
    $pattern = $null
    if ($node.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern,[ref]$pattern)) {
        $pattern.Invoke()
        Start-Sleep -Milliseconds 450
        return
    }
    $gui.Refresh()
    if ($gui.MainWindowHandle -ne [IntPtr]::Zero) {
        $null = [CwListMouse]::ShowWindow($gui.MainWindowHandle, 9)
        $null = [CwListMouse]::SetForegroundWindow($gui.MainWindowHandle)
        Start-Sleep -Milliseconds 250
    }
    $box = $node.Current.BoundingRectangle
    Report @{step='ui-click'; name=$name; x=[int]($box.X+$box.Width/2); y=[int]($box.Y+$box.Height/2)}
    $null = [CwListMouse]::SetCursorPos([int]($box.X + $box.Width/2), [int]($box.Y + $box.Height/2))
    [CwListMouse]::mouse_event(2,0,0,0,[UIntPtr]::Zero)
    [CwListMouse]::mouse_event(4,0,0,0,[UIntPtr]::Zero)
}


$msi = @(Get-ChildItem -LiteralPath installer -Filter '*.msi')
if ($msi.Length -ne 1) {throw 'Expected one MSI'}
Get-FileHash $msi[0].FullName | Format-List
$previous = Join-Path $env:RUNNER_TEMP 'previous.msi'
curl.exe -fsSL --retry 3 'https://github.com/bgunn9in/COLDWIRE-amnezia-client/releases/download/coldwire-spa-b102aa3a4b4e/COLDWIRE-Windows-x64.msi' -o $previous
if ((Get-FileHash $previous).Hash -ne '9a5b0cf2a8e5543e5c999b8052eca927d1cc590203cbf88ad78d63f142faaa44') {throw 'Previous checksum mismatch'}
Install-Package $previous
$cwExe = Join-Path $env:ProgramFiles 'AmneziaVPN\AmneziaVPN.exe'
$env:QT_ACCESSIBILITY='1'
Install-Package $msi[0].FullName
Write-Output 'PASS Windows MSI upgrade and service'
$helper=Join-Path (Split-Path $cwExe) 'coldwire-admin-helper.exe'
$inputJson=@{action='state';stateKey=('0'*64)} | ConvertTo-Json -Compress
$reply=$inputJson | & $helper --state "$env:RUNNER_TEMP\qa.bin" | ConvertFrom-Json
if (!$reply.ok -or $reply.installed) {throw 'Installed helper did not return its initial state'}
Write-Output 'PASS installed helper'
$env:QT_FORCE_STDERR_LOGGING='1'
# Interactive UI automation runs only on the disposable hosted desktop.
$gui=Start-Process -FilePath $cwExe -PassThru -RedirectStandardError "$env:RUNNER_TEMP\cw-qt-stderr.txt"
Start-Sleep -Seconds 4
$gui.Refresh()
if ($gui.HasExited) { throw "COLDWIRE exited too early ($($gui.ExitCode))" }
if ($gui.MainWindowHandle -ne [IntPtr]::Zero) {
    $null=[CwListMouse]::ShowWindow($gui.MainWindowHandle, 9)
}
Click-ClientNode $gui "Let's get started"
Click-ClientNode $gui 'COLDWIRE administration'
# Qt does not expose decorative H3 labels as UIA buttons. Check interactive controls.
$null=Find-ClientNode $gui 'Check SSH fingerprints'
$install=Find-ClientNode $gui 'Trust fingerprints and install' -includeOffscreen
if ($install.Current.IsEnabled) { throw 'Installation must be disabled until SSH fingerprints and credentials are available' }
Write-Output 'PASS disabled installation on an unconfigured client'
# The scroll view exposes the remaining controls outside the initial viewport.
foreach ($control in @('Attach existing relay','Restore operator access','Selected Russian services directly','Extended Russian list directly','All sites through the VPN')) {
    $null=Find-ClientNode $gui $control -includeOffscreen
    Write-Output "PASS $control"
}
Write-Output 'PASS Windows administration page'
