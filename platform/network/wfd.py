# -*- coding: utf-8 -*-
"""Relay 直连网络:Wi-Fi Direct 自主 GO(Legacy SoftAP)。
同一无线网卡同时只能承载一个 GO。DHCP/DNS 由 Windows 内置,无需 ICS/端口转发。
wfd_go.ps1 监视主进程 PID:主进程退出(任何方式)后 10 秒内自动关网。"""
import os
import re
import subprocess
import threading
import time
from ..config import BASE_DIR, _NOWIN, WFD_SSID_DEFAULT, WFD_PASS_DEFAULT
from .. import db
from ..logsetup import main as plog

PS1 = os.path.join(BASE_DIR, "wfd_go.ps1")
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
    return db.get_setting("relay_go_ssid", WFD_SSID_DEFAULT) or WFD_SSID_DEFAULT


def _find_wfd_ip():
    try:
        out = _run(["ipconfig", "/all"]).stdout
        txt = out.decode("gbk", "ignore")
    except Exception:
        return None
    cur, is_wfd, ip = None, False, None
    for line in txt.splitlines():
        if line and not line.startswith((" ", "\t")) and \
                ("适配器" in line or "adapter" in line.lower()):
            if is_wfd and ip:
                return ip
            cur = line
            low = line.lower()
            is_wfd = ("wi-fi direct" in low) or ("wlan direct" in low) or \
                     ("direct" in low and "virtual" in low)
            ip = None
        elif is_wfd and cur and ip is None:
            m = re.search(r"(?:IPv4 地址|IPv4 Address)[.。:：\s]*(\d+\.\d+\.\d+\.\d+)", line)
            if m:
                ip = m.group(1)
    return ip if is_wfd else None


def _firewall_add(ip):
    for c in (["netsh", "advfirewall", "firewall", "add", "rule", "name=Relay DNS UDP",
               "dir=in", "action=allow", "protocol=UDP", "localport=53", "localip=" + ip],
              ["netsh", "advfirewall", "firewall", "add", "rule", "name=Relay DNS TCP",
               "dir=in", "action=allow", "protocol=TCP", "localport=53", "localip=" + ip],
              ["netsh", "advfirewall", "firewall", "add", "rule", "name=Relay HTTP",
               "dir=in", "action=allow", "protocol=TCP", "localport=80", "localip=" + ip]):
        try:
            _run(c, timeout=10)
        except Exception:
            pass


def _firewall_del():
    for name in _FW_RULES:
        try:
            _run(["netsh", "advfirewall", "firewall", "delete", "rule", "name=" + name],
                 timeout=10)
        except Exception:
            pass


def _kill_orphans():
    """清理上次异常退出残留的 wfd_go.ps1 进程(黑窗循环的根源之一)。"""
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
    for _ in range(15):          # 3s × 15 = 45s,降低轮询频率
        time.sleep(3)
        if not running():
            return
        ip = _find_wfd_ip()
        if ip and not ip.startswith("169.254"):
            _go_ip = ip
            _firewall_add(ip)
            plog().info("直连网络 GO IP=%s,防火墙规则已添加", ip)
            return
    plog().warning("直连网络组网超时,未获得 GO IP")


def start():
    global _proc, _go_ip
    with _lock:
        if _proc and _proc.poll() is None:
            db.set_setting("relay_wfd_on", "1")
            return True, "运行中"
        if not os.path.exists(PS1):
            return False, "缺少 wfd_go.ps1"
        _kill_orphans()
        pw = db.get_setting("relay_go_pass", WFD_PASS_DEFAULT) or WFD_PASS_DEFAULT
        try:
            _proc = subprocess.Popen(
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", PS1,
                 "-Ssid", ssid(), "-Passphrase", pw,
                 "-ParentPid", str(os.getpid())],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=_NOWIN)
        except Exception as e:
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
