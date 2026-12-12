# Read-only data collection for the HIDDriver deployment gate.
# Nothing on the system is modified: this script only runs queries.
$ErrorActionPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$os = Get-CimInstance Win32_OperatingSystem
$control = Get-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Control'
$secureBoot = (Get-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Control\SecureBoot\State').UEFISecureBootEnabled
$guard = Get-CimInstance -Namespace root\Microsoft\Windows\DeviceGuard -ClassName Win32_DeviceGuard
$hvciEnabled = (Get-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Control\DeviceGuard\Scenarios\HypervisorEnforcedCodeIntegrity').Enabled
$driver = Get-CimInstance Win32_SystemDriver |
    Where-Object { $_.Name -eq 'hidriver' } |
    Select-Object -First 1 Name, State, StartMode, PathName
$devices = @(Get-PnpDevice |
    Where-Object { $_.InstanceId -like 'ROOT\HIDRIVER*' } |
    ForEach-Object {
        [ordered]@{
            status = $_.Status
            class = $_.Class
            name = $_.FriendlyName
            instance_id = $_.InstanceId
        }
    })

$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$isAdmin = (New-Object Security.Principal.WindowsPrincipal $identity).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)

$vswhere = "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\vswhere.exe"
$vsPath = $null
if (Test-Path $vswhere) {
    $vsPath = & $vswhere -latest -prerelease -products * `
        -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
}
$kits = "${env:ProgramFiles(x86)}\Windows Kits\10"
$sdkVersions = @(Get-ChildItem "$kits\Include" -Directory | Select-Object -ExpandProperty Name)
# A WDK installs the kernel-mode headers next to the user-mode SDK headers.
$wdkVersions = @(Get-ChildItem "$kits\Include" -Directory |
    Where-Object { Test-Path "$($_.FullName)\km\wdf.h" } |
    Select-Object -ExpandProperty Name)

$toolCandidates = [ordered]@{
    'devcon.exe'   = @("$kits\Tools\x64\devcon.exe")
    'signtool.exe' = @(Get-ChildItem "$kits\bin" -Recurse -Filter signtool.exe |
        Where-Object { $_.FullName -match '\\x64\\' } | Select-Object -ExpandProperty FullName)
    'inf2cat.exe'  = @(Get-ChildItem "$kits\bin" -Recurse -Filter inf2cat.exe |
        Where-Object { $_.FullName -match '\\x64\\' } | Select-Object -ExpandProperty FullName)
    'pnputil.exe'  = @("$env:SystemRoot\System32\pnputil.exe")
}
$tools = [ordered]@{}
foreach ($name in $toolCandidates.Keys) {
    $found = $toolCandidates[$name] | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
    $tools[$name] = $(if ($found) { $found } else { $null })
}

# Screen bounds come from a process that is not DPI-aware, so they are in logical pixels.
Add-Type -AssemblyName System.Windows.Forms
$screens = @([System.Windows.Forms.Screen]::AllScreens | ForEach-Object {
    [ordered]@{
        primary = $_.Primary
        x = $_.Bounds.X
        y = $_.Bounds.Y
        width = $_.Bounds.Width
        height = $_.Bounds.Height
    }
})
$videoControllers = @(Get-CimInstance Win32_VideoController | ForEach-Object {
    [ordered]@{
        name = $_.Name
        width = $_.CurrentHorizontalResolution
        height = $_.CurrentVerticalResolution
    }
})

$result = [ordered]@{
    os_caption = $os.Caption
    os_version = $os.Version
    os_build = [int]$os.BuildNumber
    os_architecture = $os.OSArchitecture
    is_admin = [bool]$isAdmin
    secure_boot = $(if ($null -eq $secureBoot) { $null } else { [int]$secureBoot -eq 1 })
    test_signing = [bool]($control.SystemStartOptions -match 'TESTSIGNING')
    no_integrity_checks = [bool]($control.SystemStartOptions -match 'NOINTEGRITYCHECKS')
    vbs_status = [int]$guard.VirtualizationBasedSecurityStatus
    hvci_running = [bool]($guard.SecurityServicesRunning -contains 2)
    hvci_configured = [bool]($hvciEnabled -eq 1)
    driver = $driver
    devices = $devices
    vs_path = $vsPath
    sdk_versions = $sdkVersions
    wdk_versions = $wdkVersions
    tools = $tools
    screens = $screens
    video_controllers = $videoControllers
}
ConvertTo-Json -InputObject $result -Depth 6 -Compress
