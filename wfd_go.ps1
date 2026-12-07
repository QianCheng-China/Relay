param(
    [string]$Ssid = "DIRECT-73D7",
    [string]$Passphrase = "12345678",
    [int]$ParentPid = 0
)

# Relay direct network: Wi-Fi Direct autonomous GO (Legacy SoftAP).
#
# IMPORTANT: KEEP THIS FILE PURE ASCII (no Chinese, no BOM needed).
#   Windows PowerShell 5.1 reads .ps1 files without BOM using the system
#   ANSI codepage (GBK on Chinese Windows). Non-ASCII bytes get mis-decoded
#   and some byte sequences are read as a double-quote character, which
#   breaks string literals ("String is missing the terminator"). The script
#   then exits immediately and the watchdog restarts it every 5 minutes,
#   filling wfd_go.log with the same parse error.
#
# SSID must start with "DIRECT-" (Wi-Fi Alliance P2P GO specification).
#   A non-compliant SSID is silently replaced by Windows with the default
#   "DIRECT-xx-<computer name>" and the passphrase is reset to a random one.
#   wfd.py already forces the prefix; this is a second line of defence.
#
# Passphrase must be at least 8 characters (WPA2-PSK), otherwise the
#   advertisement is aborted.
#
# Startup state is detected by polling $pub.Status. Do NOT use the
#   StatusChanged event: Register-ObjectEvent callbacks run in a separate
#   dynamic-module scope, so $script: variables and param($sender,$args)
#   never reach the main script, and the main loop would always time out
#   and tear the network down.
#
# ParentPid polling: when the Relay main process exits (any way), this
#   script stops the SoftAP and exits within 10 seconds.
# stdout/stderr are redirected to platform_data/log/wfd_go.log by wfd.py.
# Exit codes: 4 bad SSID, 5 short passphrase, 6 Start() threw,
#             7 did not reach Started state.

$ErrorActionPreference = "Continue"

$mutex = New-Object System.Threading.Mutex($false, "RelayWfdGo")
if (-not $mutex.WaitOne(0)) { exit }

if ($Ssid -notmatch '^(?i)DIRECT-') {
    Write-Output ("ERR: SSID must start with DIRECT-, got '{0}'" -f $Ssid)
    exit 4
}
if ($Passphrase.Length -lt 8) {
    Write-Output ("ERR: passphrase must be at least 8 chars, got {0}" -f $Passphrase.Length)
    exit 5
}

[void][Windows.Devices.WiFiDirect.WiFiDirectAdvertisementPublisher, Windows.Devices.WiFiDirect, ContentType = WindowsRuntime]
[void][Windows.Security.Credentials.PasswordCredential, Windows.Security.Credentials, ContentType = WindowsRuntime]

function Wait-PubStatus($pub, $sec) {
    $deadline = (Get-Date).AddSeconds($sec)
    while ((Get-Date) -lt $deadline) {
        $st = [string]$pub.Status
        if ($st -eq "Started" -or $st -eq "Aborted") { return $st }
        Start-Sleep -Milliseconds 500
    }
    return [string]$pub.Status
}

$pub = New-Object Windows.Devices.WiFiDirect.WiFiDirectAdvertisementPublisher
$pub.Advertisement.IsAutonomousGroupOwnerEnabled = $true
$ls = $pub.Advertisement.LegacySettings
$ls.IsEnabled = $true
$ls.Ssid = $Ssid
$cred = New-Object Windows.Security.Credentials.PasswordCredential
$cred.Password = $Passphrase
$ls.Passphrase = $cred

Write-Output ("INFO: starting Legacy SoftAP SSID={0} pid={1}" -f $Ssid, $PID)
try {
    $pub.Start()
} catch {
    Write-Output ("ERR: Start() threw: {0}" -f $_.Exception.Message)
    exit 6
}

$r = Wait-PubStatus $pub 20
if ($r -ne "Started") {
    Write-Output ("ERR: start failed, Status={0}" -f $r)
    Write-Output "     common causes: passphrase < 8 chars / SSID not DIRECT- prefixed /"
    Write-Output "     driver does not support Wi-Fi Direct SoftAP"
    Write-Output "     check with: netsh wlan show drivers"
    try { $pub.Stop() } catch {}
    exit 7
}
Write-Output ("OK: Legacy SoftAP started SSID={0}" -f $Ssid)

try {
    while ($true) {
        Start-Sleep -Seconds 10
        if ($ParentPid -gt 0 -and -not (Get-Process -Id $ParentPid -ErrorAction SilentlyContinue)) { break }
        $st = [string]$pub.Status
        if ($st -ne "Started") {
            Write-Output ("WARN: SoftAP status={0}, restarting" -f $st)
            try {
                $pub.Start()
            } catch {
                Write-Output ("ERR: restart Start() threw: {0}" -f $_.Exception.Message)
                break
            }
            $r = Wait-PubStatus $pub 15
            if ($r -ne "Started") {
                Write-Output ("ERR: restart failed, Status={0}, exiting" -f $r)
                break
            }
            Write-Output "OK: SoftAP restarted"
        }
    }
} finally {
    try { $pub.Stop() } catch {}
    Write-Output "INFO: Legacy SoftAP stopped, exiting"
}
