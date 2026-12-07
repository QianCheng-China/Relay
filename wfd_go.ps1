param(
    [string]$Ssid = "DIRECT-73D7",
    [string]$Passphrase = "12345678",
    [int]$ParentPid = 0
)

# Relay 直连网络:Wi-Fi Direct 自主 GO(Legacy SoftAP)。
#
# SSID 必须以 "DIRECT-" 开头(Wi-Fi Alliance P2P GO 规范硬约束)。
# 不合规的 SSID 会被 Windows 静默回退到默认 "DIRECT-xx-<计算机名>" 格式,
# 且密码也会被重置为随机——这就是"SSID 与设置不同/密码错误"的根因。
# wfd.py 的 ssid() 函数已强制 DIRECT- 前缀,此处作二次防御。
#
# Passphrase 至少 8 字符(WPA2-PSK 要求),否则会触发 Aborted。
#
# 启动状态用轮询 $pub.Status 判定,不使用 StatusChanged 事件:
#   Register-ObjectEvent 的回调运行在独立动态模块作用域,回调内 $script: 变量
#   与 param($sender,$args) 均与主脚本不互通(事件参数以 $EventArgs 自动变量
#   提供),会导致主脚本永远等到超时并拆网。
#
# 本脚本 stdout/stderr 由 wfd.py 重定向到 platform_data/log/wfd_go.log。
# ParentPid 轮询:主进程退出(任何方式)后 10 秒内自动关网并退出。

$ErrorActionPreference = "Continue"
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}

$mutex = New-Object System.Threading.Mutex($false, "RelayWfdGo")
if (-not $mutex.WaitOne(0)) { exit }

if ($Ssid -notmatch '^(?i)DIRECT-') {
    Write-Host ("ERR: SSID 必须以 DIRECT- 开头,收到 '{0}'" -f $Ssid)
    exit 4
}
if ($Passphrase.Length -lt 8) {
    Write-Host ("ERR: 密码长度至少 8 字符,收到 {0} 字符" -f $Passphrase.Length)
    exit 5
}

[void][Windows.Devices.WiFiDirect.WiFiDirectAdvertisementPublisher, Windows.Devices.WiFiDirect, ContentType = WindowsRuntime]
[void][Windows.Security.Credentials.PasswordCredential, Windows.Security.Credentials, ContentType = WindowsRuntime]

function Wait-PubStatus($pub, $sec) {
    # 轮询 Status:Started → 成功;Aborted → 失败;超时返回当前状态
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

Write-Host ("INFO: 启动 Legacy SoftAP SSID={0} pid={1}" -f $Ssid, $PID)
try {
    $pub.Start()
} catch {
    Write-Host ("ERR: Start() 异常: {0}" -f $_.Exception.Message)
    exit 6
}

$r = Wait-PubStatus $pub 20
if ($r -ne "Started") {
    Write-Host ("ERR: 启动失败 Status={0}" -f $r)
    Write-Host "     常见原因:密码<8字符 / SSID 不合规 / 驱动不支持 Wi-Fi Direct SoftAP"
    Write-Host "     检查命令:netsh wlan show drivers"
    try { $pub.Stop() } catch {}
    exit 7
}
Write-Host ("OK: Legacy SoftAP 已启动 SSID={0}" -f $Ssid)

# 守护循环:ParentPid 退出→停止;意外停止→自动重启
try {
    while ($true) {
        Start-Sleep -Seconds 10
        if ($ParentPid -gt 0 -and -not (Get-Process -Id $ParentPid -ErrorAction SilentlyContinue)) { break }
        $st = [string]$pub.Status
        if ($st -ne "Started") {
            Write-Host ("WARN: SoftAP 状态={0},尝试重启" -f $st)
            try {
                $pub.Start()
            } catch {
                Write-Host ("ERR: 重启 Start() 异常: {0}" -f $_.Exception.Message)
                break
            }
            $r = Wait-PubStatus $pub 15
            if ($r -ne "Started") {
                Write-Host ("ERR: 重启失败 Status={0},退出" -f $r)
                break
            }
            Write-Host "OK: SoftAP 已重新启动"
        }
    }
} finally {
    try { $pub.Stop() } catch {}
    Write-Host "INFO: Legacy SoftAP 已停止,进程退出"
}
