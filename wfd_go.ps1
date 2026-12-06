param(
  [string]$Ssid = "Relay-Direct",
  [string]$Passphrase = "relay12345",
  [int]$ParentPid = 0
)

# Relay 直连网络:Wi-Fi Direct 自主 GO(Legacy SoftAP)。
# ParentPid 轮询:主进程退出(任何方式,含直接关控制台)后 10 秒内自动关网并退出,
# 不留残留进程(残留进程是"循环弹黑窗/空网络"的根源)。
$ErrorActionPreference = "Continue"

$mutex = New-Object System.Threading.Mutex($false, "RelayWfdGo")
if (-not $mutex.WaitOne(0)) { exit }

[void][Windows.Devices.WiFiDirect.WiFiDirectAdvertisementPublisher, Windows.Devices.WiFiDirect, ContentType = WindowsRuntime]
[void][Windows.Security.Credentials.PasswordCredential, Windows.Security.Credentials, ContentType = WindowsRuntime]

$pub = New-Object Windows.Devices.WiFiDirect.WiFiDirectAdvertisementPublisher
$pub.Advertisement.IsAutonomousGroupOwnerEnabled = $true
$ls = $pub.Advertisement.LegacySettings
$ls.Ssid = $Ssid
$cred = New-Object Windows.Security.Credentials.PasswordCredential
$cred.Password = $Passphrase
$ls.Passphrase = $cred

$pub.Start()

try {
    while ($true) {
        Start-Sleep -Seconds 10
        if ($ParentPid -gt 0) {
            $p = Get-Process -Id $ParentPid -ErrorAction SilentlyContinue
            if (-not $p) { break }
        }
        if ($pub.Status -ne "Started") { $pub.Start() }
    }
} finally {
    try { $pub.Stop() } catch {}
}
