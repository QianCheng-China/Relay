# -*- coding: utf-8 -*-
"""Relay 直连网络管理(接管模式)。

Relay 3.2 CTU-61 不再自行创建 Wi-Fi Direct GO,也不再常驻承载进程。
DIRECT-xx 网络(如 DIRECT-73D7)由本机常驻组件(投屏/投影服务等)提供,
本模块只管理其周围的"管道":DNS 劫持、ICS 绑定(可选)、防火墙规则、
链路自检。

wfd_go.ps1 是无状态工具脚本(不再常驻),接口约定:
    -DnsTakeover   快照 + 有线 DNS->127.0.0.1 + NRPT(host 绕行)
    -RestoreDns    还原快照 + 移除 NRPT
    -ResetDns      DHCP 重置(快照脏/缺失时的兜底)
    -StopHotspot   停止 Windows 移动热点(释放 GO 槽位/ICS)
    -BindIcs       ICS 绑定(GO 无 DHCP 时才需要)
    -UnbindIcs     解除 GO 上的 ICS
    -Diag          只读全链路取证 -> net_diag.txt
    stdout: TOOL_OK ... / TOOL_FAIL ...   exit 0/1

本模块强制 SSID 为 DIRECT- 前缀格式,密码校验至少 8 字符。
设备上限由无线网卡驱动关联表决定(消费级一般 16~32 台稳定)。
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
PS_LOG = os.path.join(DIR_LOG, "wfd_tool.log")
DIAG_FILE = os.path.join(DIR_LOG, "net_diag.txt")
TOOL_TIMEOUT = 90        # ps1 工具调用的总超时(含 nslookup 自检)

_FW_RULES = ("Relay DNS UDP", "Relay DNS TCP", "Relay HTTP")

_lock = threading.Lock()
_dns_on = False          # DNS 劫持是否已应用


def _run(cmd, timeout=8):
    return subprocess.run(cmd, capture_output=True, timeout=timeout,
                          creationflags=_NOWIN)


def _run_ps1(args, timeout=TOOL_TIMEOUT):
    """调用 wfd_go.ps1 工具,返回 (ok, stdout_text)。"""
    if not os.path.exists(PS1):
        return False, "缺少 wfd_go.ps1"
    cmd = ["powershell", "-NoProfile", "-NonInteractive",
           "-ExecutionPolicy", "Bypass", "-File", PS1] + args
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout,
                           creationflags=_NOWIN)
        out = r.stdout.decode("utf-8", "ignore") if r.stdout else ""
        return (r.returncode == 0), out
    except subprocess.TimeoutExpired:
        return False, "超时"
    except Exception as e:
        return False, str(e)[:120]


def ssid():
    """管理端设置的 SSID(仅显示用,实际 SSID 由承载组件管理)。"""
    v = db.get_setting("relay_go_ssid", WFD_SSID_DEFAULT) or WFD_SSID_DEFAULT
    v = v if v.lower().startswith("direct-") else "DIRECT-" + v
    return v[:32]


def password():
    return db.get_setting("relay_go_pass", WFD_PASS_DEFAULT) or WFD_PASS_DEFAULT


def _bind_ics():
    return db.get_setting("relay_bind_ics", "0") == "1"


def _keep_hotspot():
    return db.get_setting("relay_keep_hotspot", "0") == "1"


def _portal_ip():
    v = db.get_setting("relay_portal_ip", "").strip()
    return v if v else "192.168.137.1"


def _find_wfd_ip():
    """识别 Wi-Fi Direct 虚拟适配器的 IPv4(排除 169.254 链路本地)。

    按适配器分块解析 ipconfig /all:标题行顶格,内容行有缩进。
    判定身份:块内(含标题)出现 "direct" 或 "hosted network"。
    兜底:192.168.137.1(ICS 默认网关)。
    """
    try:
        out = _run(["ipconfig", "/all"]).stdout
        txt = out.decode("gbk", "ignore")
    except Exception:
        return None

    blocks = []
    title, lines = None, []
    for line in txt.splitlines():
        if line and not line.startswith((" ", "\t")):
            if title is not None:
                blocks.append((title, lines))
            title, lines = line, []
        elif title is not None:
            lines.append(line)
    if title is not None:
        blocks.append((title, lines))

    for title, lines in blocks:
        blob = (title + "\n" + "\n".join(lines)).lower()
        if "direct" not in blob and "hosted network" not in blob:
            continue
        for ln in lines:
            m = re.search(
                r"(?:IPv4 地址|IPv4 Address)[.。:：\s]*(\d+\.\d+\.\d+\.\d+)", ln)
            if m:
                ip = m.group(1)
                if not ip.startswith("169.254"):
                    return ip

    m = re.search(
        r"(?:IPv4 地址|IPv4 Address)[.。:：\s]*(192\.168\.137\.1)\b", txt)
    if m:
        return m.group(1)
    return None


def _hotspot_on():
    """探测 Windows 移动热点是否在运行(WinRT,只读)。"""
    try:
        out = _run(
            ["powershell", "-NoProfile", "-Command",
             "try{$p=[Windows.Networking.Connectivity.NetworkInformation,"
             "Windows.Networking.Connectivity,ContentType=WindowsRuntime]::"
             "GetInternetConnectionProfile();if($p){$m=[Windows.Networking."
             "NetworkOperators.NetworkOperatorTetheringManager,Windows."
             "Networking.NetworkOperators,ContentType=WindowsRuntime]::"
             "CreateFromConnectionProfile($p);$m.TetheringOperationalState."
             "ToString()}}catch{}"],
            timeout=10).stdout
        return b"On" in out
    except Exception:
        return False


def _dns_check(go_ip, timeout=3):
    """向 GO_IP:53 发真实 DNS 查询,判定劫持链路状态。

    返回: ("hijack-ok"|"forwarded"|"timeout"|"no-dhcp", ans_ip)
    """
    if not go_ip:
        return "no-dhcp", ""
    try:
        from dnslib import DNSRecord, QTYPE
        q = DNSRecord.question("connectivitycheck.gstatic.com", "A")
        import socket
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(timeout)
        s.sendto(q.pack(), (go_ip, 53))
        resp, _ = s.recvfrom(4096)
        s.close()
        r = DNSRecord.parse(resp)
        for rr in r.rr:
            if rr.rtype == QTYPE.A:
                ip = str(rr.rdata)
                return ("hijack-ok" if ip == _portal_ip() else "forwarded"), ip
        return "forwarded", ""
    except Exception:
        return "timeout", ""


def probe():
    """完整链路探测(只读,不修改任何状态),返回详情字典。"""
    go_ip = _find_wfd_ip()
    hotspot = _hotspot_on()
    dns_st, dns_ans = _dns_check(go_ip)
    return {
        "go_ip": go_ip,
        "hotspot": hotspot,
        "dns": dns_st,
        "dns_ans": dns_ans,
        "portal_ip": _portal_ip(),
    }


def running():
    """DIRECT 网络是否"在运行"(= DNS 劫持已应用 且 GO 适配器在线)。"""
    with _lock:
        if not _dns_on:
            return False
    p = probe()
    return bool(p["go_ip"]) and p["dns"] == "hijack-ok"


def go_ip():
    return _find_wfd_ip()


def _firewall_add(ip):
    for c in (
        ["netsh", "advfirewall", "firewall", "add", "rule", "name=Relay DNS UDP",
         "dir=in", "action=allow", "protocol=UDP", "localport=53", "localip=" + ip],
        ["netsh", "advfirewall", "firewall", "add", "rule", "name=Relay DNS TCP",
         "dir=in", "action=allow", "protocol=TCP", "localport=53", "localip=" + ip],
        ["netsh", "advfirewall", "firewall", "add", "rule", "name=Relay HTTP",
         "dir=in", "action=allow", "protocol=TCP", "localport=80", "localip=" + ip],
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


def start():
    """启用 DIRECT 网络门户链路(不创建 GO,只接管 DNS/防火墙)。

    流程:可选停热点 → 可选绑 ICS → DNS 接管 → 防火墙 → 自检
    """
    global _dns_on
    with _lock:
        if _dns_on:
            return True, "已运行"
        if not os.path.exists(PS1):
            return False, "缺少 wfd_go.ps1"

        if not _keep_hotspot():
            ok, out = _run_ps1(["-StopHotspot"], timeout=30)
            if ok:
                plog().info("移动热点已停止(释放 GO 槽位)")
            else:
                plog().warning("停止移动热点失败:%s", out.strip()[-120:])
            time.sleep(3)

        if _bind_ics():
            ok, out = _run_ps1(["-BindIcs"], timeout=60)
            if ok:
                plog().info("ICS 已绑定到 GO 适配器")
            else:
                plog().warning("ICS 绑定失败:%s", out.strip()[-120:])
            time.sleep(3)

        ok, out = _run_ps1(["-DnsTakeover"], timeout=TOOL_TIMEOUT)
        if not ok:
            plog().warning("DNS 接管失败:%s", out.strip()[-200:])
            return False, "DNS 接管失败(详见 wfd_tool.log)"
        if "host-also-hijacked" in out:
            plog().warning("NRPT 未生效,教师机也被劫持(建议改用 probe 模式)")
        plog().info("DNS 接管完成")

        ip = _find_wfd_ip() or _portal_ip()
        _firewall_add(ip)

        time.sleep(2)
        p = probe()
        st = p["dns"]
        _dns_on = True
        db.set_setting("relay_wfd_on", "1")
        if st == "hijack-ok":
            plog().info("DIRECT 链路就绪 GO_IP=%s DNS=hijack-ok", p["go_ip"])
            return True, "已运行"
        elif st == "forwarded":
            plog().warning("DIRECT 链路部分就绪:DNS 转发,门户可能不自动弹出")
            return True, "部分就绪(DNS 转发)"
        else:
            plog().warning("DIRECT 链路未就绪:DNS=%s GO_IP=%s(看门狗会自动重试)",
                           st, p["go_ip"])
            return True, "启动中(GO 尚未组网)"


def stop():
    """停止门户链路(还原 DNS/防火墙,GO 本身不动)。"""
    global _dns_on
    with _lock:
        if not _dns_on:
            return True, "已停止"
        _run_ps1(["-RestoreDns"], timeout=30)
        _firewall_del()
        _dns_on = False
        db.set_setting("relay_wfd_on", "0")
        plog().info("DIRECT 链路已停止(DNS 已还原)")
        return True, "已停止"


def heal():
    """链路自愈:重新应用 DNS 接管(看门狗/管理页手动触发)。"""
    global _dns_on
    plog().info("DIRECT 链路自愈开始")
    _run_ps1(["-RestoreDns"], timeout=30)
    time.sleep(1)
    ok, out = _run_ps1(["-DnsTakeover"], timeout=TOOL_TIMEOUT)
    if ok:
        _dns_on = True
        ip = _find_wfd_ip() or _portal_ip()
        _firewall_add(ip)
        p = probe()
        plog().info("DIRECT 链路自愈完成 DNS=%s GO_IP=%s", p["dns"], p["go_ip"])
        return True, "自愈完成(DNS=%s)" % p["dns"]
    plog().warning("DIRECT 链路自愈失败:%s", out.strip()[-200:])
    return False, "自愈失败(详见日志)"


def shutdown():
    """主进程退出时调用(atexit):还原 DNS。"""
    with _lock:
        if _dns_on:
            _run_ps1(["-RestoreDns"], timeout=20)
            _firewall_del()
            _dns_on = False


def cleanup_if_disabled():
    """启动时清理:如果 wfd 已关闭但 DNS 劫持仍残留(上次崩溃),还原之。"""
    if db.get_setting("relay_wfd_on", "0") != "1":
        backup = os.path.join(DIR_LOG, "wfd_dns_backup.json")
        if os.path.exists(backup):
            plog().info("检测到残留 DNS 劫持(wfd 已关闭),自动还原")
            _run_ps1(["-RestoreDns"], timeout=20)


def diag():
    """运行 -Diag 并返回输出文本。"""
    _run_ps1(["-Diag"], timeout=120)
    try:
        with open(DIAG_FILE, "r", encoding="utf-8", errors="ignore") as f:
            return f.read()
    except Exception:
        return "(诊断文件读取失败)"


def status():
    """管理页状态:三态 + 详情。"""
    p = probe()
    with _lock:
        dns_on = _dns_on
    if dns_on and p["dns"] == "hijack-ok":
        st = "running"
    elif dns_on or p["go_ip"]:
        st = "partial"
    else:
        st = "stopped"
    return {
        "run": st == "running",
        "state": st,
        "ssid": ssid(),
        "go_ip": p["go_ip"],
        "hotspot": p["hotspot"],
        "dns": p["dns"],
        "dns_ans": p["dns_ans"],
        "portal_ip": p["portal_ip"],
        "bind_ics": _bind_ics(),
        "keep_hotspot": _keep_hotspot(),
    }


def autostart_if_enabled():
    if db.get_setting("relay_wfd_on", "0") == "1":
        ok, msg = start()
        plog().info("DIRECT 链路自启:%s(%s)", msg, ok)
