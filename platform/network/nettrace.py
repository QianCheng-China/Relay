# -*- coding: utf-8 -*-
"""L9 NetTrace:一体机网络全量取证 + 抓包 + 自检 + 打包(纯标准库)。
目的:无人值守下自动区分 DIRECT 白屏的三种情形——
  A 平板 DNS → 本机地址(我们已接管)   :抓包目的=门户地址,或实例统计窗口内有增量
  B 厂商代理 pcap 层截流             :抓包 DNS 查询数 >> 实例收到数
  C 平板 DHCP 下发外部 DNS           :DHCP OFFER 选项 6 为外部地址
分层冗余(适应不同设备与权限,任一层失败不影响其余):
  ① 实例统计差分(无需权限)  ② raw 抓包(需管理员;失败记录原因并跳过)
  ③ 监听者/路由/注册表清单   ④ 自检(代理应答/HTTP/系统解析)
输出:platform_data/log/nettrace_<ts>/(report.txt + summary.json) 及同名 .zip。
触发:wfd 自动(DIRECT 网络出现,30s) / 管理页手动(60s)。
"""
import ctypes
import json
import os
import re
import shutil
import socket
import struct
import threading
import time
from ..config import DIR_LOG, _NOWIN
from ..logsetup import main as plog

SIO_RCVALL = 0x98000001
_STAT = {"running": False, "t": 0, "reason": "", "zip": "", "err": ""}
_lock = threading.Lock()
_VENDOR_DIR_KW = ("exceed", "seewo", "easi", "swifp", "softap")


def _admin():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _run(cmd, timeout=15):
    """subprocess.run 容错版:超时/异常返回空结果而非抛出,取证步骤互不拖累。"""
    import subprocess
    try:
        return subprocess.run(cmd, capture_output=True, timeout=timeout, creationflags=_NOWIN)
    except subprocess.TimeoutExpired as e:
        return subprocess.CompletedProcess(cmd, 124, e.stdout or b"", e.stderr or b"")
    except Exception as e:
        return subprocess.CompletedProcess(cmd, 1, b"", str(e).encode())


def _ps(cmd, timeout=30):
    r = _run(["powershell", "-NoProfile", "-NonInteractive", "-Command", cmd], timeout=timeout)
    raw = r.stdout or b""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("gbk", "ignore")


def _w(fp, title, text):
    with open(fp, "a", encoding="utf-8", errors="ignore") as f:
        f.write("\n===== %s =====\n" % title)
        f.write(text.rstrip() + "\n")


# ---------------- A. 清单 ----------------
def _vendor_config(fp):
    """厂商配置只读 grep(dhcp|dns|192.168|gateway|port):ProgramFiles/ProgramData 下厂商目录内两层。"""
    roots = [os.environ.get("ProgramFiles", ""), os.environ.get("ProgramFiles(x86)", ""),
             os.environ.get("ProgramData", "")]
    pat = re.compile(r"dhcp|dns|192\.168|gateway|port", re.I)
    hits = []
    for root in roots:
        if not root or not os.path.isdir(root):
            continue
        try:
            level1 = os.listdir(root)
        except Exception:
            continue
        for name in level1:
            if not any(k in name.lower() for k in _VENDOR_DIR_KW):
                continue
            l1 = os.path.join(root, name)
            if not os.path.isdir(l1):
                continue
            for dirpath, _dirs, files in os.walk(l1):
                if dirpath.count(os.sep) - l1.count(os.sep) > 2:
                    continue
                for fn in files:
                    if not fn.lower().endswith((".ini", ".json", ".xml", ".cfg", ".conf")):
                        continue
                    p = os.path.join(dirpath, fn)
                    try:
                        if os.path.getsize(p) > 2 * 1024 * 1024:
                            continue
                        with open(p, "r", encoding="utf-8", errors="ignore") as f:
                            for ln in f:
                                if pat.search(ln) and len(hits) < 200:
                                    hits.append("%s: %s" % (p, ln.strip()[:160]))
                    except Exception:
                        pass
    _w(fp, "厂商配置 grep(dhcp|dns|192.168|port)", "\n".join(hits) or "(无命中)")


def _inventory(outdir):
    fp = os.path.join(outdir, "report.txt")
    open(fp, "w", encoding="utf-8").close()

    def sec(title, ps=None, raw=None):
        try:
            txt = _run(raw, timeout=20).stdout.decode("gbk", "ignore") if raw else _ps(ps)
            _w(fp, title, txt)
        except Exception as e:
            _w(fp, title, "(失败:%s)" % str(e)[:80])

    sec("适配器", "Get-NetAdapter | Select-Object Name,InterfaceDescription,"
        "Status,MacAddress,ifIndex,InterfaceGuid | Format-List | Out-String -Width 220")
    sec("IPv4/IPv6 地址", "Get-NetIPAddress | Select-Object InterfaceIndex,"
        "InterfaceAlias,IPAddress,PrefixLength,PrefixOrigin,AddressState | "
        "Format-Table -AutoSize | Out-String -Width 220")
    sec("接口(weakhost/DHCP)", "Get-NetIPInterface | Select-Object "
        "InterfaceIndex,InterfaceAlias,AddressFamily,Dhcp,WeakHostSend,"
        "WeakHostReceive,InterfaceMetric | Format-Table -AutoSize | Out-String -Width 220")
    sec("路由", "Get-NetRoute -AddressFamily IPv4 | Select-Object "
        "DestinationPrefix,NextHop,InterfaceIndex,RouteMetric | "
        "Format-Table -AutoSize | Out-String -Width 220")
    sec("默认路由(含断开接口检查)",
        "Get-NetRoute -AddressFamily IPv4 -DestinationPrefix 0.0.0.0/0 | ForEach-Object { "
        "$a = Get-NetAdapter -InterfaceIndex $_.InterfaceIndex -ErrorAction SilentlyContinue; "
        "'{0} if={1} {2} [{3}]' -f $_.NextHop,$_.InterfaceIndex,$a.Name,$a.Status } | Out-String -Width 220")
    sec("DNS/DHCP 监听者(端口 53/67)",
        "Get-NetUDPEndpoint -LocalPort 53,67 -ErrorAction SilentlyContinue | ForEach-Object { "
        "$p = Get-Process -Id $_.OwningProcess -ErrorAction SilentlyContinue; "
        "'{0}:{1} pid={2} {3}' -f $_.LocalAddress,$_.LocalPort,$_.OwningProcess,$p.ProcessName } | "
        "Out-String -Width 220")
    sec("每网卡 DNS", "Get-DnsClientServerAddress | Select-Object "
        "InterfaceIndex,InterfaceAlias,AddressFamily,ServerAddresses | Format-List | Out-String -Width 220")
    sec("邻居表(客户端 IP/MAC)", "Get-NetNeighbor | Where-Object "
        "{$_.State -ne 'Unreachable' -and $_.State -ne 'Incomplete'} | "
        "Select-Object InterfaceIndex,IPAddress,State,LinkLayerAddress | "
        "Format-Table -AutoSize | Out-String -Width 220")
    sec("系统 DNS 缓存", "Get-DnsClientCache | Select-Object -First 200 Entry,Data,TimeToLive | "
        "Format-Table -AutoSize | Out-String -Width 220")
    sec("端口占用(netstat -ano)", None, raw=["netstat", "-ano"])
    sec("进程(厂商/DNS 相关)", "Get-Process | Where-Object "
        "{$_.ProcessName -match 'pcap|dns|softap|exceed|easi|swifp|udi'} | "
        "Select-Object Id,ProcessName,Path | Format-List | Out-String -Width 220")
    sec("服务(承载/厂商)", "Get-CimInstance Win32_Service | Where-Object "
        "{$_.Name -match 'SoftAP|Exceed|Easi|SwIfp|Udi' -or $_.PathName "
        "-match 'SoftAP|Exceed|Easi'} | Select-Object Name,State,StartMode,"
        "PathName | Format-List | Out-String -Width 220")
    sec("ICS 注册表", None, raw=["reg", "query", r"HKLM\SYSTEM\CurrentControlSet\Services\SharedAccess\Parameters", "/s"])
    sec("防火墙 Relay 规则", "Get-NetFirewallRule -DisplayName 'Relay*' | "
        "Select-Object DisplayName,Enabled,Direction,Action | Format-Table -AutoSize | Out-String -Width 220")
    sec("防火墙默认入站", "Get-NetFirewallProfile | Select-Object Name,"
        "DefaultInboundAction | Format-Table -AutoSize | Out-String -Width 220")
    _vendor_config(fp)
    for log, title in (("Microsoft-Windows-NetworkProfile/Operational", "事件 NetworkProfile"),
                       ("Microsoft-Windows-DNS-Client/Operational", "事件 DNS-Client")):
        sec(title, "Get-WinEvent -LogName '%s' -MaxEvents 25 2>$null | "
                   "Format-List TimeCreated,Message | Out-String -Width 200" % log)
    for fn in ("relay.log", "wfd_tool.log"):
        try:
            p = os.path.join(DIR_LOG, fn)
            if os.path.exists(p):
                with open(p, "r", encoding="utf-8", errors="ignore") as f:
                    _w(fp, "日志尾部 %s" % fn, "".join(f.readlines()[-200:]))
        except Exception:
            pass


# ---------------- B. 抓包 ----------------
def _dns_name(pkt, off):
    labels = []
    while off < len(pkt):
        n = pkt[off]
        if n == 0 or n > 63:
            break
        labels.append(pkt[off + 1:off + 1 + n].decode("ascii", "ignore"))
        off += n + 1
    return ".".join(labels), off


def _dhcp_options(payload):
    if len(payload) < 240 or payload[236:240] != b"\x63\x82\x53\x63":
        return {}
    out, i = {}, 240
    while i < len(payload):
        code = payload[i]
        if code == 255:
            break
        if code == 0:
            i += 1
            continue
        if i + 1 >= len(payload):
            break
        ln = payload[i + 1]
        out[code] = payload[i + 2:i + 2 + ln]
        i += 2 + ln
    return out


def _tls_sni(payload):
    """从 TLS ClientHello 提取 SNI(尽力而为,失败返回空)。"""
    try:
        if len(payload) < 43 or payload[0] != 0x16:
            return ""
        p = 43
        ext_len = struct.unpack("!H", payload[p:p + 2])[0]
        p += 2
        end = min(p + ext_len, len(payload))
        while p + 4 <= end:
            et, el = struct.unpack("!HH", payload[p:p + 4])
            p += 4
            if et == 0 and el >= 5:
                sl = struct.unpack("!H", payload[p + 3:p + 5])[0]
                return payload[p + 5:p + 5 + sl].decode("ascii", "ignore")
            p += el
    except Exception:
        pass
    return ""


class _Sniff(threading.Thread):
    """绑定单个门户地址的 raw 抓包线程(SIO_RCVALL = 该接口全部收发副本)。"""

    def __init__(self, addr, secs, out):
        threading.Thread.__init__(self, daemon=True)
        self.addr, self.secs, self.out = addr, secs, out
        self.err = ""

    def run(self):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_IP)
            s.bind((self.addr, 0))
            s.ioctl(SIO_RCVALL, 1)
            s.settimeout(1.0)
        except OSError as e:
            # 10048 = 该地址被 ICS/厂商代理具体占用,属正常跳过;10013 = 权限不足
            if getattr(e, "winerror", None) == 10048 or e.errno == 10048:
                self.err = ""
            else:
                self.err = "%s: %s%s" % (self.addr, str(e)[:80],
                                         "(需管理员)" if getattr(e, "winerror", None) == 10013 else "")
            return
        o = self.out.setdefault(self.addr, {"dns_q": {}, "dhcp": [], "http": [], "sni": [], "pkts": 0})
        end = time.time() + self.secs
        try:
            while time.time() < end:
                try:
                    pkt = s.recvfrom(65535)[0]
                except socket.timeout:
                    continue
                except OSError:
                    break
                if len(pkt) < 24:
                    continue
                o["pkts"] += 1
                ihl = (pkt[0] & 15) * 4
                proto = pkt[9]
                src = socket.inet_ntoa(pkt[12:16])
                dst = socket.inet_ntoa(pkt[16:20])
                if proto == 17 and len(pkt) >= ihl + 8:
                    sp, dp = struct.unpack("!HH", pkt[ihl:ihl + 4])
                    pl = pkt[ihl + 8:]
                    if 53 in (sp, dp) and len(pl) >= 12:
                        qname, _ = _dns_name(pl, 12)
                        key = "%s>%s:%d" % (src, dst, dp)
                        ent = o["dns_q"].setdefault(key, {"n": 0, "names": []})
                        ent["n"] += 1
                        if dp == 53 and qname and len(ent["names"]) < 10:
                            ent["names"].append(qname)
                    if sp == 67:  # DHCP 服务器 → OFFER/ACK
                        opt = _dhcp_options(pl)
                        if 53 in opt and 6 in opt:
                            dnsips = [".".join(str(b) for b in opt[6][i:i + 4])
                                      for i in range(0, len(opt[6]) - 3, 4)]
                            gwips = [".".join(str(b) for b in opt[3][i:i + 4])
                                     for i in range(0, len(opt.get(3, b"")) - 3, 4)]
                            if len(o["dhcp"]) < 30:
                                o["dhcp"].append({"type": opt[53][0], "dns": dnsips, "gw": gwips})
                elif proto == 6 and len(pkt) >= ihl + 20:
                    sp, dp = struct.unpack("!HH", pkt[ihl:ihl + 4])
                    doff = ((pkt[ihl + 12] >> 4) & 15) * 4
                    pl = pkt[ihl + doff:]
                    if dp == 80 and pl[:4] in (b"GET ", b"POST", b"HEAD") and len(o["http"]) < 30:
                        m = re.search(rb"Host:\s*([^\r\n]+)", pl, re.I)
                        if m:
                            o["http"].append("%s %s" % (src, m.group(1).decode("ascii", "ignore")[:60]))
                    if dp == 443 and len(o["sni"]) < 30:
                        sni = _tls_sni(pl)
                        if sni:
                            o["sni"].append("%s %s" % (src, sni[:60]))
        finally:
            try:
                s.ioctl(SIO_RCVALL, 0)
            except Exception:
                pass
            s.close()


def _capture(addrs, secs, outdir):
    """raw 抓包层。非管理员 → 记录原因并跳过(判定改用实例统计差分)。"""
    out, threads, errs = {}, [], []
    if not _admin():
        _w(os.path.join(outdir, "report.txt"), "抓包 %ds" % secs,
           "跳过:未以管理员运行 raw 抓包不可用;判定改用实例统计差分。")
        return out, ["需管理员"]
    for a in dict.fromkeys(addrs):
        t = _Sniff(a, secs, out)
        t.start()
        threads.append(t)
    time.sleep(secs + 2)
    for t in threads:
        t.join(timeout=3)
        if t.err:
            errs.append(t.err)
    lines = []
    for a, o in out.items():
        lines.append("[%s] 累计包 %d" % (a, o["pkts"]))
        for k, v in sorted(o["dns_q"].items(), key=lambda x: -x[1]["n"]):
            lines.append(" DNS %s ×%d %s" % (k, v["n"], ",".join(v["names"][:5])))
        for r in o["dhcp"]:
            lines.append(" DHCP type=%s dns=%s gw=%s" % (
                "OFFER" if r["type"] == 2 else "ACK" if r["type"] == 5 else r["type"],
                ",".join(r["dns"]), ",".join(r["gw"])))
        for h in o["http"]:
            lines.append(" HTTP %s" % h)
        for h in o["sni"]:
            lines.append(" TLS-SNI %s" % h)
    if errs:
        lines.append("抓包错误:" + ";".join(errs))
    _w(os.path.join(outdir, "report.txt"), "抓包 %ds" % secs, "\n".join(lines) or "(无数据)")
    return out, errs


# ---------------- C. 自检 ----------------
def _selfcheck(outdir, portal):
    from . import wfd, dns_server
    lines = ["管理员=%s npcap=%s" % (
        "是" if _admin() else "否",
        "有" if os.path.exists(os.path.join(os.environ.get("WINDIND", r"C:\Windows"),
                                            "System32", "Npcap")) else "无")]
    for ip in portal:
        owned = dns_server.selftest(ip)
        ans = wfd._dns_probe(ip)
        http = wfd._http_code(ip)
        st = next((s for s in dns_server.instance_stats() if s["ip"] == ip), {})
        lines.append("%s 实例=%s 应答=%s HTTP=%s 实例查询=%s" % (
            ip, owned, ans, http, st.get("q", 0)))
    try:
        _ps("Clear-DnsClientCache", timeout=8)
    except Exception:
        pass
    try:
        sys_ip = socket.gethostbyname("connectivitycheck.gstatic.com")
    except Exception:
        sys_ip = "(解析失败)"
    lines.append("清缓存后系统解析 connectivitycheck=%s" % sys_ip)
    lines.append("外部 DNS 还原事件(近 %d):" % len(wfd._restore_events))
    for ts, idx, srv in list(wfd._restore_events):
        lines.append(" %s ifIndex=%s → %s" % (time.strftime("%H:%M:%S", time.localtime(ts)), idx, srv))
    _w(os.path.join(outdir, "report.txt"), "自检", "\n".join(lines))
    return lines


def _qsnap(dns_server):
    try:
        return {s["ip"]: s.get("q", 0) for s in dns_server.instance_stats()}
    except Exception:
        return {}


# ---------------- 入口 ----------------
def run(secs=60, reason="manual"):
    """执行完整取证并打包,返回 summary dict。线程安全(同时只跑一个)。"""
    with _lock:
        if _STAT["running"]:
            return {"err": "已有取证在运行"}
        _STAT.update(running=True, t=time.time(), reason=reason, zip="", err="")
        try:
            from . import wfd, dns_server
            secs = max(10, min(int(secs), 60))
            ts = time.strftime("%Y%m%d_%H%M%S")
            outdir = os.path.join(DIR_LOG, "nettrace_%s" % ts)
            os.makedirs(outdir, exist_ok=True)
            _inventory(outdir)
            portal = wfd.portal_ips()
            q0 = _qsnap(dns_server)                       # 统计差分:抓包不可用时的判定依据
            cap, errs = _capture(portal, secs, outdir)
            q1 = _qsnap(dns_server)
            delta = {ip: q1.get(ip, 0) - q0.get(ip, 0) for ip in set(q0) | set(q1)
                     if q1.get(ip, 0) != q0.get(ip, 0)}
            _selfcheck(outdir, portal)
            dhcp_dns = sorted({ip for o in cap.values() for r in o["dhcp"] for ip in r["dns"]})
            inst = {s["ip"] for s in dns_server.instance_stats() if s["udp"] or s["tcp"]}
            to_inst = to_other = 0
            for o in cap.values():
                for k, v in o["dns_q"].items():
                    dst = k.split(">", 1)[1].rsplit(":", 1)[0]
                    if dst in inst:
                        to_inst += v["n"]
                    else:
                        to_other += v["n"]
            external = [ip for ip in dhcp_dns if not ip.startswith(("192.168.", "10.", "172.16."))]
            delta_portal = sum(v for ip, v in delta.items() if ip in portal and v > 0)
            if external:
                hint = "C:DHCP 下发外部 DNS %s(本机无法介入,见 report.txt)" % ",".join(external)
            elif to_other > to_inst and to_other > 5:
                hint = "B:存在绕过实例的 DNS(%d→其他 vs %d→实例),疑似截流" % (to_other, to_inst)
            elif to_inst:
                hint = "A:DNS 指向本机实例(抓包 %d)" % to_inst
            elif delta_portal:
                hint = "A:实例统计窗口内 +%d(抓包不可用,按统计判定)" % delta_portal
            else:
                hint = "窗口内无客户端 DNS(抓包与统计均无增量)"
            summary = {"ts": ts, "reason": reason, "secs": secs, "portal": portal,
                       "dhcp_dns": dhcp_dns, "dns_to_instances": to_inst, "dns_to_other": to_other,
                       "instance_q": {s["ip"]: s["q"] for s in dns_server.instance_stats()},
                       "instance_delta": delta, "verdict_hint": hint, "errors": errs}
            with open(os.path.join(outdir, "summary.json"), "w", encoding="utf-8") as f:
                json.dump(summary, f, ensure_ascii=False, indent=1)
            zp = shutil.make_archive(outdir, "zip", DIR_LOG, base_dir=os.path.basename(outdir))
            _STAT.update(running=False, zip=os.path.basename(zp), err="")
            plog().info("NetTrace 完成(%s,%ds):%s", reason, secs, hint)
            return summary
        except Exception as e:
            _STAT.update(running=False, err=str(e)[:150])
            plog().exception("NetTrace 失败")
            return {"err": str(e)[:150]}


def last():
    return dict(_STAT)


def zlist():
    try:
        fs = [f for f in os.listdir(DIR_LOG) if f.startswith("nettrace_") and f.endswith(".zip")]
        return sorted(fs, reverse=True)[:10]
    except Exception:
        return []
