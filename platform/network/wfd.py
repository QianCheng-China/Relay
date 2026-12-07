# -*- coding: utf-8 -*-
"""Relay 直连网络:Wi-Fi Direct 自主 GO(Legacy SoftAP)。

同一无线网卡同时只能承载一个 GO。DHCP/DNS 由 Windows 内置,无需 ICS/端口转发。
wfd_go.ps1 监视主进程 PID:主进程退出(任何方式)后 10 秒内自动关网;
其输出写入 platform_data/log/wfd_go.log(启动失败原因在此查看)。

为什么用 WiFiDirectLegacy(而不是 Mobile Hotspot):
    WiFiDirectLegacySettings.Ssid/Passphrase 在 Windows 上可以自定义,
    但 SSID 必须以 "DIRECT-" 开头(Wi-Fi Alliance P2P GO 规范硬约束,
    投屏软件显示的 DIRECT-73D7 / 密码 12345678 即此 API 成功配置的样子)。
    Windows 检测到不合规的 SSID 时不报错,会静默回退到默认
    "DIRECT-xx-<计算机名>" 格式并把密码也重置为随机。
    本模块强制 SSID 为 DIRECT- 前缀格式,密码校验至少 8 字符。

设备上限:WiFiDirectLegacy 不受 icssvc 的 WifiMaxPeers 限制,
    实际并发能力由无线网卡驱动关联表决定(消费级一般 16~32 台稳定)。

_find_wfd_ip:按"描述"行识别虚拟适配器(标题行不含 direct 字样),
    兜底 192.168.137.1。
"""
import os
import re
import subprocess
import threading
import time
from ..config import BASE_DIR, DIR_LOG, _NOWIN, WFD_SSID_DEFAULT, WFD_PASS_DEFAULT
from .. import db
from ..logsetup import main as plog

PS1 = os.path.join(BASE_DIR, "wfd_go.ps1")
PS_LOG = os.path.join(DIR_LOG, "wfd_go.log")
_FW_RULES = ("Relay DNS UDP", "Relay DNS TCP", "Relay HTTP")
_proc = None
_lock = threading.Lock()
_go_ip = None


def _run(cmd, timeout=8):
    return subprocess.run(cmd, capture_output=True, timeout=timeout,
                          creationflags=_NOWIN)


def running():
    with _lock:
        return bool(_proc and _proc.poll() is None)


def go_ip():
    return _go_ip


def ssid():
    """管理端设置的 SSID,强制 DIRECT- 前缀,并保证总长 ≤32 字节(SSID 上限)。"""
    v = db.get_setting("relay_go_ssid", WFD_SSID_DEFAULT) or WFD_SSID_DEFAULT
    v = v if v.lower().startswith("direct-") else "DIRECT-" + v
    return v[:32]


def password():
    return db.get_setting("relay_go_pass", WFD_PASS_DEFAULT) or WFD_PASS_DEFAULT


def _find_wfd_ip():
    """识别 Wi-Fi Direct 虚拟适配器的 IPv4(按"描述"行判定身份,兜底 192.168.137.1)。"""
    try:
        out = _run(["ipconfig", "/all"]).stdout
        txt = out.decode("gbk", "ignore")
    except Exception:
        return None
    is_wfd = False
    ip = None
    for line in txt.splitlines():
        if line and not line.startswith((" ", "\t")) and \
           ("适配器" in line or "adapter" in line.lower()):
            if is_wfd and ip:
                return ip
            is_wfd = False
            ip = None
            continue
        if ip is not None:
            continue
        low = line.lower()
        if "描述" in line or "description" in low:
            is_wfd = "direct" in low
            continue
        if is_wfd:
            m = re.search(
                r"(?:IPv4 地址|IPv4 Address)[.。:：\s]*(\d+\.\d+\.\d+\.\d+)",
                line)
            if m:
                ip = m.group(1)
    if is_wfd and ip:
        return ip
    if re.search(r"(?:IPv4 地址|IPv4 Address)[.。:：\s]*192\.168\.137\.1\b", txt):
        return "192.168.137.1"
    return None


def _firewall_add(ip):
    for c in (
        ["netsh", "advfirewall", "firewall", "add", "rule",
         "name=Relay DNS UDP", "dir=in", "action=allow",
         "protocol=UDP", "localport=53", "localip=" + ip],
        ["netsh", "advfirewall", "firewall", "add", "rule",
         "name=Relay DNS TCP", "dir=in", "action=allow",
         "protocol=TCP", "localport=53", "localip=" + ip],
        ["netsh", "advfirewall", "firewall", "add", "rule",
         "name=Relay HTTP", "dir=in", "action=allow",
         "protocol=TCP", "localport=80", "localip=" + ip],
    ):
        try:
            _run(c, timeout=10)
        except Exception:
            pass


def _firewall_del():
    for name in _FW_RULES:
        try:
            _run(["netsh", "advfirewall", "firewall", "delete", "rule",
                  "name=" + name], timeout=10)
        except Exception:
            pass


def _kill_orphans():
    """清理上次异常退出残留的 wfd_go.ps1 进程。"""
    try:
        _run(["powershell", "-NoProfile", "-Command",
              "Get-CimInstance Win32_Process -Filter \"Name='powershell.exe'\" | "
              "Where-Object {$_.CommandLine -like '*wfd_go.ps1*'} | "
              "ForEach-Object { Stop-Process -Id $_.ProcessId -Force "
              "-ErrorAction SilentlyContinue }"], timeout=15)
    except Exception:
        pass


def _wait_ready():
    global _go_ip
    for _ in range(15):                 # 3s × 15 = 45s
        time.sleep(3)
        if not running():
            with _lock:
                stopped, rc = (_proc is None), (_proc.returncode if _proc else None)
            if not stopped:
                plog().warning("直连网络承载进程已退出 code=%s,原因见 %s", rc, PS_LOG)
            return
        ip = _find_wfd_ip()
        if ip and not ip.startswith("169.254"):
            _go_ip = ip
            _firewall_add(ip)
            plog().info("直连网络 GO IP=%s,防火墙规则已添加", ip)
            return
    plog().warning("直连网络组网超时,未获得 GO IP(详见 %s)" % PS_LOG)


def start():
    global _proc, _go_ip
    with _lock:
        if _proc and _proc.poll() is None:
            db.set_setting("relay_wfd_on", "1")
            return True, "运行中"
        if not os.path.exists(PS1):
            return False, "缺少 wfd_go.ps1"
        pw = password()
        if not (8 <= len(pw) <= 63):
            return False, "密码长度需 8-63 字符(WPA2 要求,<8 字符会导致" \
                          "Advertisement aborted)"
        _kill_orphans()
        try:
            # ps1 输出落盘(启动失败原因/状态变化均在 wfd_go.log)
            with open(PS_LOG, "a", encoding="utf-8", errors="ignore") as lf:
                _proc = subprocess.Popen(
                    ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                     "-File", PS1, "-Ssid", ssid(), "-Passphrase", pw,
                     "-ParentPid", str(os.getpid())],
                    stdout=lf, stderr=subprocess.STDOUT,
                    creationflags=_NOWIN)
        except Exception as e:
            _proc = None
            return False, str(e)[:120]
        db.set_setting("relay_wfd_on", "1")
        _go_ip = None
        threading.Thread(target=_wait_ready, daemon=True).start()
        plog().info("直连网络启动 SSID=%s", ssid())
        return True, "已启动,组网需 10~40 秒"


def stop():
    global _proc, _go_ip
    with _lock:
        if _proc and _proc.poll() is None:
            try:
                _proc.terminate()
            except Exception:
                pass
        _proc = None
        _go_ip = None
        db.set_setting("relay_wfd_on", "0")
        _firewall_del()
        plog().info("直连网络已停止")
        return True, "已停止"


def shutdown():
    """主进程退出时调用(atexit):终止承载进程,关闭直连网络。"""
    with _lock:
        p = _proc
        _proc = None
        if p and p.poll() is None:
            try:
                p.terminate()
            except Exception:
                pass
        _firewall_del()


def status():
    return {"run": running(), "ssid": ssid(),
            "ip": _go_ip if running() else None}


def autostart_if_enabled():
    if db.get_setting("relay_wfd_on", "0") == "1":
        ok, msg = start()
        plog().info("直连网络自启:%s(%s)", msg, ok)
