#requires -Version 5.1
<#
.SYNOPSIS
    Relay network toolkit (stateless helper called by platform/network/wfd.py).

.DESCRIPTION
    Relay 3.2 CTU-61 does NOT create the Wi-Fi Direct GO itself and does NOT
    keep a resident carrier process anymore. The DIRECT-xx network (e.g.
    DIRECT-73D7) is provided by a resident component on this host
    (projection / vendor cast service that survived its main program being
    uninstalled). This script only manages the plumbing around that network:

        -StopHotspot   stop the Windows Mobile Hotspot (frees GO slot / ICS)
        -DnsTakeover   snapshot + uplink DNS -> 127.0.0.1 (clients get the
                       Relay portal) + NRPT "." rule -> real DNS (the host
                       itself keeps internet, resolution bypasses 127.0.0.1)
        -RestoreDns    restore the DNS snapshot + remove the Relay NRPT rule
        -ResetDns      DHCP-reset DNS on physical adapters + drop NRPT
                       (use when the snapshot is dirty or missing)
        -BindIcs       bind ICS: Private = Wi-Fi Direct GO adapter (-GoName),
                       Public = wired uplink (only needed when the GO itself
                       has no DHCP - see -Diag section [2]/[5])
        -UnbindIcs     remove ICS sharing from the GO adapter
        -Diag          read-only full forensic dump (saved to net_diag.txt)

    Contract with wfd.py (parsed from stdout):
        exit 0  + a line "TOOL_OK ..."    success
        exit 1  + a line "TOOL_FAIL ..."  failure

    Hard rules (bugs of the previous carrier script live here):
        1) Value-returning functions must not emit pipeline output:
           PowerShell merges Write-Output lines into the return value, the
           caller then receives [string, object] arrays and every method
           call fails with "[System.String] does not contain a method named
           ...". Log to file only; markers go through Write-Host (the
           information stream, which never pollutes return values).
        2) ASCII only (this file is saved without BOM).

    Every action is idempotent and safe to re-run.
#>

[CmdletBinding()]
param(
    [switch]$Diag,
    [switch]$DnsTakeover,
    [switch]$RestoreDns,
    [switch]$ResetDns,
    [switch]$StopHotspot,
    [switch]$BindIcs,
    [switch]$UnbindIcs,
    [string]$GoName = "",
    [string]$UpstreamName = "",
    [string]$PortalDns = "127.0.0.1",
    [string]$FallbackDns = "223.5.5.5"
)

$ErrorActionPreference = "Continue"
$ProgressPreference = "SilentlyContinue"
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$LogDir    = Join-Path $ScriptDir "platform_data\log"
try { New-Item -ItemType Directory -Force -Path $LogDir | Out-Null } catch { }
$LogFile   = Join-Path $LogDir "wfd_tool.log"
$DiagFile  = Join-Path $LogDir "net_diag.txt"
$DnsBackup = Join-Path $LogDir "wfd_dns_backup.json"
$NrptMark  = "RelayHostBypass"      # comment tag on our NRPT rule

function Write-Log {
    param([string]$Message, [string]$Level = "INFO")
    $line = "[{0}] [{1}] {2}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $Level, $Message
    Write-Host $line
    try { Add-Content -LiteralPath $LogFile -Value $line -Encoding UTF8 } catch { }
}

function Ok {
    param([string]$Note)
    Write-Host "TOOL_OK $Note"
    Write-Log "TOOL_OK $Note" "OK"
    exit 0
}

function Fail {
    param([string]$Reason)
    Write-Host "TOOL_FAIL $Reason"
    Write-Log "TOOL_FAIL $Reason" "ERROR"
    exit 1
}

# ------------------------------------------------------------
# WinRT async helpers (AsTask for IAsyncOperation / IAsyncAction)
# ------------------------------------------------------------
try {
    Add-Type -AssemblyName System.Runtime.WindowsRuntime -ErrorAction Stop
} catch {
    Fail ("no-winrt-extensions: " + $_.Exception.Message)
}

$AsTaskOp = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq "AsTask" -and $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
} | Select-Object -First 1)

$AsTaskAc = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq "AsTask" -and $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncAction'
} | Select-Object -First 1)

if (-not $AsTaskOp -or -not $AsTaskAc) { Fail "cannot resolve WinRT AsTask methods" }

function Await-Op {
    param($Operation, [Type]$ResultType)
    $t = $AsTaskOp.MakeGenericMethod($ResultType).Invoke($null, @($Operation))
    $t.Wait(-1) | Out-Null
    return $t.Result
}

function Await-Ac {
    param($Action)
    $t = $AsTaskAc.Invoke($null, @($Action))
    $t.Wait(-1) | Out-Null
}

function Load-WinRtTethering {
    $null = [Windows.Networking.Connectivity.NetworkInformation, Windows.Networking.Connectivity, ContentType = WindowsRuntime]
    $null = [Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager, Windows.Networking.NetworkOperators, ContentType = WindowsRuntime]
    $null = [Windows.Networking.NetworkOperators.NetworkOperatorTetheringOperationResult, Windows.Networking.NetworkOperators, ContentType = WindowsRuntime]
}

# ------------------------------------------------------------
# Adapter helpers (pipeline-clean: value functions never Write-Output)
# ------------------------------------------------------------
function Get-PhysicalAdapters {
    Get-NetAdapter -ErrorAction SilentlyContinue | Where-Object {
        $_.Status -eq "Up" -and
        $_.InterfaceDescription -notmatch
            "Wi-Fi Direct|Virtual|Loopback|Bluetooth|TAP|WAN Miniport|Hosted"
    }
}

function Get-UplinkAdapter {
    $cands = @(Get-PhysicalAdapters | Sort-Object ifIndex)
    if ($UpstreamName) {
        $u = $cands | Where-Object { $_.Name -eq $UpstreamName }
        if (-not $u) { $u = Get-NetAdapter -Name $UpstreamName -ErrorAction SilentlyContinue }
        return $u
    }
    foreach ($a in $cands) {
        $gw = Get-NetRoute -InterfaceIndex $a.ifIndex -DestinationPrefix "0.0.0.0/0" -ErrorAction SilentlyContinue
        if ($gw) { return $a }
    }
    if ($cands.Count -gt 0) { return $cands[0] }
    return $null
}

function Get-WfdAdapters {
    Get-NetAdapter -IncludeHidden -ErrorAction SilentlyContinue |
        Where-Object { $_.InterfaceDescription -match "Wi-Fi Direct" -and $_.Status -eq "Up" }
}

# Real DNS of an interface (filters out 127.0.0.1 / 0.0.0.0 so we never
# snapshot the hijack value itself as "real" - this is what made the old
# backup unusable after a crash left 127.0.0.1 stuck on the adapter).
function Get-RealDnsOf {
    param([int]$Index)
    $cur = @(Get-DnsClientServerAddress -InterfaceIndex $Index -AddressFamily IPv4 `
                -ErrorAction SilentlyContinue).ServerAddresses
    return , @($cur | Where-Object { $_ -and $_ -ne "127.0.0.1" -and $_ -ne "0.0.0.0" })
}

function Remove-Nrpt {
    try {
        Get-DnsClientNrptRule -ErrorAction SilentlyContinue |
            Where-Object { $_.Comment -eq $NrptMark } |
            Remove-DnsClientNrptRule -Force -ErrorAction SilentlyContinue
    } catch { }
}

# ------------------------------------------------------------
# DNS takeover: snapshot -> uplink DNS=127.0.0.1 -> NRPT "." -> real DNS
# The NRPT rule makes the HOST's own resolver bypass 127.0.0.1 and go
# straight to the real upstream, so hijack can stay on permanently
# without breaking the teacher machine's internet.
# ------------------------------------------------------------
function Enable-PortalDns {
    $phys = @(Get-PhysicalAdapters)
    if ($phys.Count -eq 0) {
        Write-Log "DNS: no connected physical adapter, takeover skipped" "WARN"
        return $false
    }

    if (-not (Test-Path -LiteralPath $DnsBackup)) {
        $snap = @()
        foreach ($a in $phys) {
            $real = Get-RealDnsOf $a.ifIndex
            if (-not $real -or $real.Count -eq 0) { $real = @($FallbackDns) }
            $snap += [pscustomobject]@{ IfIndex = $a.ifIndex; Name = $a.Name; Dns = $real }
            Write-Log ("DNS: snapshot {0} ifIndex={1} real={2}" -f $a.Name, $a.ifIndex, ($real -join ",")) "INFO"
        }
        $snap | ConvertTo-Json -Depth 3 | Set-Content -LiteralPath $DnsBackup -Encoding UTF8
    } else {
        Write-Log "DNS: existing snapshot kept" "INFO"
    }

    foreach ($a in $phys) {
        try {
            Set-DnsClientServerAddress -InterfaceIndex $a.ifIndex -ServerAddresses $PortalDns
            Write-Log ("DNS: {0} -> {1}" -f $a.Name, $PortalDns) "OK"
        } catch {
            Write-Log ("DNS: set on {0} failed: {1}" -f $a.Name, $_.Exception.Message) "WARN"
        }
    }

    Remove-Nrpt
    try {
        $items = @(Get-Content -LiteralPath $DnsBackup -Raw | ConvertFrom-Json)
        $realDns = @()
        foreach ($it in $items) { $realDns += @($it.Dns) }
        $realDns = @($realDns | Select-Object -Unique)
        if ($realDns.Count -eq 0) { $realDns = @($FallbackDns) }
        try {
            Add-DnsClientNrptRule -Namespace "." -NameServers $realDns -Comment $NrptMark -ErrorAction Stop
            Write-Log ("DNS: NRPT '.' -> {0} (host bypass)" -f ($realDns -join ",")) "OK"
        } catch {
            Write-Log ("DNS: Add-DnsClientNrptRule failed ({0}), host-bypass unavailable" -f $_.Exception.Message) "WARN"
        }
    } catch {
        Write-Log ("DNS: NRPT setup failed: {0}" -f $_.Exception.Message) "WARN"
    }

    try { ipconfig /flushdns | Out-Null } catch { }
    return $true
}

function Restore-PortalDns {
    Remove-Nrpt
    if (-not (Test-Path -LiteralPath $DnsBackup)) {
        Write-Log "DNS: no backup to restore" "INFO"
        return
    }
    try {
        $items = @(Get-Content -LiteralPath $DnsBackup -Raw | ConvertFrom-Json)
        foreach ($it in $items) {
            try {
                if ($it.Dns -and @($it.Dns).Count -gt 0) {
                    Set-DnsClientServerAddress -InterfaceIndex $it.IfIndex -ServerAddresses @($it.Dns)
                } else {
                    Set-DnsClientServerAddress -InterfaceIndex $it.IfIndex -ResetServerAddresses
                }
                Write-Log ("DNS: restored ifIndex {0}" -f $it.IfIndex) "OK"
            } catch {
                Write-Log ("DNS: restore ifIndex {0} failed: {1}" -f $it.IfIndex, $_.Exception.Message) "WARN"
            }
        }
        Remove-Item -LiteralPath $DnsBackup -Force -ErrorAction SilentlyContinue
        try { ipconfig /flushdns | Out-Null } catch { }
    } catch {
        Write-Log ("DNS: restore failed: {0}" -f $_.Exception.Message) "WARN"
    }
}

function Reset-PortalDns {
    Remove-Nrpt
    $phys = @(Get-PhysicalAdapters)
    foreach ($a in $phys) {
        try {
            Set-DnsClientServerAddress -InterfaceIndex $a.ifIndex -ResetServerAddresses -ErrorAction SilentlyContinue
            Write-Log ("DNS: reset (DHCP) on {0}" -f $a.Name) "OK"
        } catch {
            Write-Log ("DNS: reset on {0} failed: {1}" -f $a.Name, $_.Exception.Message) "WARN"
        }
    }
    Remove-Item -LiteralPath $DnsBackup -Force -ErrorAction SilentlyContinue
    try { ipconfig /flushdns | Out-Null } catch { }
}

# ------------------------------------------------------------
# Stop the Windows Mobile Hotspot (correct, pipeline-clean WinRT call)
# ------------------------------------------------------------
function Stop-MobileHotspot {
    try { Load-WinRtTethering } catch { Write-Log ("hotspot: WinRT load failed: {0}" -f $_.Exception.Message) "WARN"; return $false }
    $profile = $null
    try { $profile = [Windows.Networking.Connectivity.NetworkInformation]::GetInternetConnectionProfile() } catch { }
    if (-not $profile) {
        Write-Log "hotspot: no internet connection profile (already off?)" "INFO"
        return $true
    }
    try {
        # Single variable, no function-level Write-Log before return:
        # this is the bug that made the old script return [string, manager].
        $m = [Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager]::CreateFromConnectionProfile($profile)
        $state = $m.TetheringOperationalState.ToString()
        Write-Log ("hotspot: state={0} profile={1}" -f $state, $profile.ProfileName) "INFO"
        if ($state -eq "On" -or $state -eq "Transitioning") {
            Await-Ac ($m.StopTetheringAsync())
            Start-Sleep -Seconds 2
            $state2 = $m.TetheringOperationalState.ToString()
            Write-Log ("hotspot: stopped (now {0})" -f $state2) "OK"
        }
        return $true
    } catch {
        Write-Log ("hotspot: stop failed: {0}" -f $_.Exception.Message) "WARN"
        return $false
    }
}

# ------------------------------------------------------------
# ICS binding (HNetCfg COM). Private = GO adapter, Public = uplink.
# Only needed when the GO itself has no DHCP (see -Diag [2]/[5]).
# ------------------------------------------------------------
function Get-IcsCom { return (New-Object -ComObject HNetCfg.HNetShare) }

function Find-IcsConnection {
    param($Share, [string]$AdapterName, [string]$DevicePattern)
    foreach ($c in $Share.EnumEveryConnection()) {
        $p = $Share.NetConnectionProps($c)
        if ($AdapterName -and $p.Name -eq $AdapterName) { return $c }
        if ($DevicePattern -and $p.DeviceName -match $DevicePattern) { return $c }
    }
    return $null
}

function Bind-Ics {
    $up = Get-UplinkAdapter
    if (-not $up) { Fail "BindIcs: no uplink adapter found" }
    Write-Log ("BindIcs: uplink={0} ifIndex={1}" -f $up.Name, $up.ifIndex) "INFO"

    $wfd = @(Get-WfdAdapters)
    $goAdapter = $null
    if ($GoName) {
        $goAdapter = $wfd | Where-Object { $_.Name -eq $GoName }
        if (-not $goAdapter) { $goAdapter = Get-NetAdapter -Name $GoName -ErrorAction SilentlyContinue }
    }
    if (-not $goAdapter -and $wfd.Count -gt 0) { $goAdapter = $wfd[0] }
    if (-not $goAdapter) { Fail "BindIcs: no Wi-Fi Direct GO adapter found (run -Diag first)" }
    Write-Log ("BindIcs: GO adapter={0}" -f $goAdapter.Name) "INFO"

    try { $s = Get-IcsCom } catch { Fail ("BindIcs: no HNetCfg COM: " + $_.Exception.Message) }

    $pubConn = Find-IcsConnection $s $up.Name $null
    if (-not $pubConn) { Fail ("BindIcs: uplink connection not found: " + $up.Name) }
    $privConn = Find-IcsConnection $s $null ($goAdapter.InterfaceDescription)
    if (-not $privConn) { Fail ("BindIcs: GO connection not found: " + $goAdapter.Name) }

    # Clear stale sharing on both, then set fresh.
    foreach ($c in @($pubConn, $privConn)) {
        try {
            $cfg = $s.INetSharingConfigurationForINetConnection($c)
            if ($cfg.SharingEnabled) { $cfg.DisableSharing() }
        } catch { }
    }
    Start-Sleep -Seconds 2
    try {
        $pubCfg = $s.INetSharingConfigurationForINetConnection($pubConn)
        $pubCfg.EnableSharing(0)   # 0 = Public
        Write-Log "BindIcs: uplink -> Public" "OK"
    } catch { Fail ("BindIcs: EnableSharing Public failed: " + $_.Exception.Message) }
    Start-Sleep -Seconds 2
    try {
        $privCfg = $s.INetSharingConfigurationForINetConnection($privConn)
        $privCfg.EnableSharing(1)   # 1 = Private
        Write-Log "BindIcs: GO -> Private" "OK"
    } catch { Fail ("BindIcs: EnableSharing Private failed: " + $_.Exception.Message) }
    Start-Sleep -Seconds 3
    Ok ("BindIcs: uplink={0} go={1}" -f $up.Name, $goAdapter.Name)
}

function Unbind-Ics {
    try { $s = Get-IcsCom } catch { Fail ("UnbindIcs: no HNetCfg COM: " + $_.Exception.Message) }
    $wfd = @(Get-WfdAdapters)
    foreach ($a in $wfd) {
        $c = Find-IcsConnection $s $null ($a.InterfaceDescription)
        if ($c) {
            try {
                $cfg = $s.INetSharingConfigurationForINetConnection($c)
                if ($cfg.SharingEnabled) { $cfg.DisableSharing(); Write-Log ("UnbindIcs: cleared {0}" -f $a.Name) "OK" }
            } catch { }
        }
    }
    Ok "UnbindIcs done"
}

# ------------------------------------------------------------
# Branch dispatchers
# ------------------------------------------------------------
if ($RestoreDns) {
    Restore-PortalDns
    Ok "DNS restored"
}

if ($ResetDns) {
    Reset-PortalDns
    Ok "DNS reset to DHCP"
}

if ($StopHotspot) {
    $r = Stop-MobileHotspot
    if ($r) { Ok "hotspot stopped" } else { Fail "hotspot stop failed (see log)" }
}

if ($BindIcs) { Bind-Ics }
if ($UnbindIcs) { Unbind-Ics }

# ------------------------------------------------------------
# -Diag branch: read-only full forensic dump -> net_diag.txt + stdout
# ------------------------------------------------------------
if ($Diag) {
    $sb = New-Object System.Text.StringBuilder
    function DL { param([string]$s) $sb.AppendLine($s) | Out-Null; Write-Host $s }

    DL ("=== Relay Network Diag {0} ===" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"))

    DL "[1] Physical adapters (uplink candidates)"
    Get-PhysicalAdapters | Format-Table Name, InterfaceDescription, Status, ifIndex, LinkSpeed -AutoSize | Out-String -Width 200 | ForEach-Object { DL $_ }

    DL "[2] Wi-Fi Direct adapters (GO candidates)"
    $wfd = @(Get-WfdAdapters)
    if ($wfd.Count -eq 0) { DL "  (none up)" }
    $wfd | Format-Table Name, InterfaceDescription, Status, ifIndex -AutoSize | Out-String -Width 200 | ForEach-Object { DL $_ }
    foreach ($a in $wfd) {
        $ips = @(Get-NetIPAddress -InterfaceIndex $a.ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue)
        foreach ($ip in $ips) { DL ("    {0}: {1} ({2})" -f $a.Name, $ip.IPAddress, $ip.PrefixOrigin) }
    }

    DL "[3] All IPv4 on 192.168.137.x"
    Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue | Where-Object { $_.IPAddress -like "192.168.137.*" } | Format-Table InterfaceAlias, IPAddress, PrefixOrigin -AutoSize | Out-String -Width 200 | ForEach-Object { DL $_ }
    $gw = Get-NetIPAddress -IPAddress 192.168.137.1 -ErrorAction SilentlyContinue
    DL ("  192.168.137.1 holder: {0}" -f ($(if ($gw) { $gw.InterfaceAlias } else { "NONE" })))

    DL "[4] Mobile Hotspot state"
    try {
        Load-WinRtTethering
        $p = [Windows.Networking.Connectivity.NetworkInformation]::GetInternetConnectionProfile()
        if ($p) {
            $m = [Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager]::CreateFromConnectionProfile($p)
            $st = $m.TetheringOperationalState.ToString()
            $cfg = $m.GetCurrentAccessPointConfiguration()
            DL ("  State={0} SSID={1} ClientCount={2} Max={3}" -f $st, $cfg.Ssid, $m.ClientCount, $m.MaxClientCount)
        } else { DL "  no internet connection profile" }
    } catch { DL ("  WinRT error: {0}" -f $_.Exception.Message) }

    DL "[5] ICS bindings"
    try {
        $s = Get-IcsCom
        foreach ($c in $s.EnumEveryConnection()) {
            $p = $s.NetConnectionProps($c)
            $cfg = $s.INetSharingConfigurationForINetConnection($c)
            $st = if ($cfg.SharingEnabled) { "shared " + $cfg.SharingConnectionType } else { "not shared" }
            DL ("  {0} | {1} | {2}" -f $p.Name, $p.DeviceName, $st)
        }
    } catch { DL ("  ICS COM error: {0}" -f $_.Exception.Message) }

    DL "[6] On-air networks (BSSID)"
    try { netsh wlan show networks mode=bssid 2>&1 | ForEach-Object { DL $_ } } catch { }

    DL "[7] DNS per interface"
    try { netsh interface ip show dns 2>&1 | ForEach-Object { DL $_ } } catch { }

    DL "[8] Resolution tests"
    try { $a1 = (& nslookup connectivitycheck.gstatic.com 127.0.0.1 2>&1) -join "`n"; DL "via 127.0.0.1 (expect 192.168.137.1):"; DL $a1 } catch { DL "  failed" }
    try { $a2 = (& nslookup connectivitycheck.gstatic.com 192.168.137.1 2>&1) -join "`n"; DL "via 192.168.137.1:"; DL $a2 } catch { DL "  failed" }
    try { $h = [System.Net.Dns]::GetHostAddresses("connectivitycheck.gstatic.com") | ForEach-Object { $_.IPAddressToString }; DL ("via host/NRPT (expect real IP): {0}" -f ($h -join ",")) } catch { DL ("via host: FAILED ({0})" -f $_.Exception.Message) }

    DL "[9] Services / processes that might carry the GO"
    Get-Service | Where-Object { $_.DisplayName -match "Seewo|Easi|Cast|Miracast|Projection|Display|Wireless|WFD|SharedAccess|icssvc|WlanSvc" } | Format-Table Name, Status, StartType -AutoSize | Out-String | ForEach-Object { DL $_ }
    Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match "WiFiDirect|SoftAp|Miracast|Cast|wfd" } | Select-Object ProcessId, Name, CommandLine | Format-List | Out-String | ForEach-Object { DL $_ }

    DL "[10] NRPT rules"
    try { Get-DnsClientNrptRule -ErrorAction SilentlyContinue | Format-Table Namespace, NameServers, Comment -AutoSize | Out-String | ForEach-Object { DL $_ } } catch { DL "  (none or error)" }

    DL "[11] Port 53 / 80 listeners"
    try { netstat -ano | Select-String ":53\s" | ForEach-Object { DL $_.Line } } catch { }
    try { netstat -ano | Select-String ":80\s" | ForEach-Object { DL $_.Line } } catch { }

    DL "=== DIAG END ==="
    try { $sb.ToString() | Set-Content -LiteralPath $DiagFile -Encoding UTF8 } catch { }
    Ok "diag saved to $DiagFile"
}

# ------------------------------------------------------------
# -DnsTakeover branch
# ------------------------------------------------------------
if ($DnsTakeover) {
    $ok = Enable-PortalDns
    if (-not $ok) { Fail "dns-takeover failed (no physical adapter)" }
    $hostOk = $false
    try {
        $h = [System.Net.Dns]::GetHostAddresses("connectivitycheck.gstatic.com")
        $hostIp = ($h | ForEach-Object { $_.IPAddressToString }) -join ","
        if ($hostIp -ne "192.168.137.1") { $hostOk = $true }
        Write-Log ("DNS self-check: host->{0}" -f $hostIp) "INFO"
    } catch { Write-Log "DNS self-check: host resolution failed" "WARN" }
    $clientOk = $false
    try {
        $a = & nslookup connectivitycheck.gstatic.com 127.0.0.1 2>&1
        if (($a -join "`n") -match "192\.168\.137\.1") { $clientOk = $true }
    } catch { }
    if ($hostOk -and $clientOk) { Ok "dns-takeover ok (host-bypass=on hijack=on)" }
    elseif ($clientOk -and -not $hostOk) { Ok "dns-takeover ok-but-host-also-hijacked (NRPT-ineffective)" }
    else { Fail "dns-takeover incomplete (self-check failed)" }
}

# No action switch -> no-op
if (-not ($Diag -or $DnsTakeover -or $RestoreDns -or $ResetDns -or $StopHotspot -or $BindIcs -or $UnbindIcs)) {
    Ok "no-op (use -Diag / -DnsTakeover / -RestoreDns / -ResetDns / -StopHotspot / -BindIcs / -UnbindIcs)"
}



