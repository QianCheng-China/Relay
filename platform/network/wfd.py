# -*- coding: utf-8 -*-
"""Relay DIRECT 链路管理(接管模式:冗余 + 预防)。

DIRECT-xx 网络由本机常驻组件(承载服务,如 ExceedShareSoftAPDaemon)提供;
本模块管理其周围的"管道"。

冗余矩阵(多机制并行,验证只用于排序/展示,不作成败开关):
  R1 门户可达:DNS 劫持应答携带全部候选网关 A 记录(≤4,可达者优先)。
  R2 防火墙:全部候选 ∪ 默认网关 192.168.137.1 ∪ 管理页覆盖 建齐,
     另加 LocalSubnet 限定的 any 规则(53/80)。
  R3 DNS 接管:机制A ps1 -DnsTakeover(含 NRPT 绕行)与机制B Python 直设
     网卡 DNS=127.0.0.1 无条件同时应用;双灭才判失败。
  R4 DNS 监听:127.0.0.1:53 主监听 + 候选 GO IP:53 直接监听(ICS 代理
     在位时端口被占→不补位;缺席→补位);失去应答的冗余监听自动回收。

预防矩阵(针对"双机制同时失败 / 全部网关不可达"的共同根因):
  P1 启动预检 preflight():管理员权限 / ps1 纯ASCII且含入口 / 53,80 端口 /
     快照目录可写 / 承载服务运行——结果进日志与管理页 alerts。
  P2 无快照不接管:机制B 快照原子写 + .bak 副本;快照不可用拒绝修改网卡。
  P3 承载服务守护 _carrier_ensure():未运行则设自动启动并拉起。
  P4 快速健康检查 _fast_watch():30s 探测,连续 2 次异常立即 heal
     (与 watchdog 5min 退避互补:本线程管快速恢复,看门狗管持久重试)。
  P5 残留清理 cleanup_if_disabled():wfd 关闭时两套还原 + 防火墙清理。

候选网关判定:ipconfig /all 中无默认网关的私网 IPv4(排除已知虚拟网卡
  与 169.254/127);Wi-Fi Direct Virtual Adapter 不在排除词内,勿加 "virtual"。
机制B 按 InterfaceIndex 操作网卡(纯 ASCII,不受 PS 输出编码影响)。
热路径约定:portal_ips() 走 5s 缓存,过期后台刷新、调用方拿旧值,不阻塞解析。

对外契约(admin/watchdog/__init__ 依赖,勿改签名):
  probe(force=False)["dns"] ∈ hijack-ok/forwarded/timeout/no-dhcp
  heal() -> (ok, msg)  非 hijack-ok 时 ok=False(触发看门狗退避)
  status()/start()/stop()/shutdown()/cleanup_if_disabled()/diag()
  _run_ps1(args, timeout)  管理页"停止热点/重置 DNS"按钮使用
  portal_ips()  dns_server 劫持目标集合(R1)
"""
import json
import os
import re
import subprocess
import threading
import time

from .. import config, db
from ..config import BASE_DIR, DIR_LOG, _NOWIN, WFD_SSID_DEFAULT, WFD_PASS_DEFAULT
from ..logsetup import main as plog

PS1 = os.path.join(BASE_DIR, "wfd_go.ps1")
PS_LOG = os.path.join(DIR_LOG, "wfd_tool.log")
DIAG_FILE = os.path.join(DIR_LOG, "net_diag.txt")
PY_DNS_SNAP = os.path.join(DIR_LOG, "wfd_dns_backup_py.json")
TOOL_TIMEOUT = 90
CHECK_HOST = "connectivitycheck.gstatic.com"
DEFAULT_GW = "192.168.137.1"
MAX_A = 4
_IP_TTL = 5
CARRIER_EXACT = "ExceedShareSoftAPDaemon"      # 承载服务精确名(希沃)
_OLD_FW = ("Relay DNS UDP", "Relay DNS TCP", "Relay HTTP")   # 旧版固定规则名
_EXCLUDE_KW = ("hyper-v", "vethernet", "vmware", "virtualbox", "bluetooth",
               "docker", "wsl", "loopback", "tap-windows")

_lock = threading.RLock()       # 可重入:heal 持锁时转调 start
_dns_on = False
_mech = {"ps1": False, "direct": False, "fw": 0, "extra": []}
_cand = {"t": 0.0, "verified": [], "all": []}
_cand_lock = threading.Lock()
_hs_cache = {"t": 0.0, "v": False}
_carrier = {"t": 0.0, "name": "", "running": False, "start": ""}
_PREF = {"t": 0.0, "rows": []}
_fast = {"fail": 0, "last": 0.0, "started": False}


# ------------------------------------------------------------
# 子进程
# ------------------------------------------------------------

def _run(cmd, timeout=8):
    return subprocess.run(cmd, capture_output=True, timeout=timeout,
                          creationflags=_NOWIN)


def _ps(cmd, timeout=25):
    r = _run(["powershell", "-NoProfile", "-NonInteractive", "-Command", cmd],
             timeout=timeout)
    return (r.stdout or b"").decode("gbk", "ignore")


def _run_ps1(args, timeout=TOOL_TIMEOUT):
    """调用 wfd_go.ps1 工具,返回 (ok, stdout_text)。"""
    if not os.path.exists(PS1):
        return False, "缺少 wfd_go.ps1"
    cmd = ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy",
           "Bypass", "-File", PS1] + args
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout,
                           creationflags=_NOWIN)
    except subprocess.TimeoutExpired:
        return False, "超时(%ds)" % timeout
    except Exception as e:
        return False, str(e)[:120]
    raw = r.stdout or b""
    try:
        out = raw.decode("utf-8")
    except UnicodeDecodeError:
        out = raw.decode("gbk", "ignore")
    return (r.returncode == 0), out


# ------------------------------------------------------------
# 设置
# ------------------------------------------------------------

def ssid():
    v = db.get_setting("relay_go_ssid", WFD_SSID_DEFAULT) or WFD_SSID_DEFAULT
    v = v if v.lower().startswith("direct-") else "DIRECT-" + v
    return v[:32]


def password():
    return db.get_setting("relay_go_pass", WFD_PASS_DEFAULT) or WFD_PASS_DEFAULT


def _bind_ics():
    return db.get_setting("relay_bind_ics", "0") == "1"


def _keep_hotspot():
    return db.get_setting("relay_keep_hotspot", "0") == "1"


def _portal_overrides():
    """管理页覆盖值(可空)+默认网关,恒在集合内。"""
    v = db.get_setting("relay_portal_ip", "").strip()
    return [v, DEFAULT_GW] if v and not v.startswith("169.254") else [DEFAULT_GW]


# ------------------------------------------------------------
# 探测
# ------------------------------------------------------------

def _dns_probe(ip, timeout=1.2):
    """向 ip:53 发真实查询,返回应答首条 A 记录;无应答回 None。"""
    try:
        from dnslib import DNSRecord, QTYPE
        import socket
        q = DNSRecord.question(CHECK_HOST, "A")
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(timeout)
        try:
            s.sendto(q.pack(), (ip, 53))
            resp, _ = s.recvfrom(4096)
        finally:
            s.close()
        for rr in DNSRecord.parse(resp).rr:
            if rr.rtype == QTYPE.A:
                return str(rr.rdata)
    except Exception:
        pass
    return None


def _probe_many(ips, timeout=1.2):
    """并行探测多个候选(避免串行 N×超时)。"""
    out = {}
    try:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=6) as ex:
            futs = {ip: ex.submit(_dns_probe, ip, timeout) for ip in ips}
            for ip, f in futs.items():
                try:
                    out[ip] = f.result(timeout=timeout + 1.5)
                except Exception:
                    out[ip] = None
    except Exception:
        for ip in ips:
            out.setdefault(ip, _dns_probe(ip, timeout))
    return out


def _scan():
    """扫描候选网关:无默认网关的私网 IPv4 全部入候选。"""
    try:
        txt = _run(["ipconfig", "/all"]).stdout.decode("gbk", "ignore")
    except Exception:
        return [], []
    blocks, title, lines = [], None, []
    for line in txt.splitlines():
        if line and not line.startswith((" ", "\t")):
            if title is not None:
                blocks.append((title, lines))
            title, lines = line, []
        elif title is not None:
            lines.append(line)
    if title is not None:
        blocks.append((title, lines))
    pool = []
    for title, lines in blocks:
        blob = (title + "\n" + "\n".join(lines)).lower()
        if any(k in blob for k in _EXCLUDE_KW):
            continue
        # 有默认网关 = 上联适配器(教师机有线),排除
        if re.search(r"(?:默认网关|Default Gateway)[^：:\n]*[：:]\s*\d+\.\d+\.\d+\.\d+",
                     "\n".join(lines)):
            continue
        for ln in lines:
            m = re.search(r"(?:IPv4 地址|IPv4 Address)[.。:：\s]*(\d+\.\d+\.\d+\.\d+)", ln)
            if not m:
                continue
            ip = m.group(1)
            if ip.startswith(("169.254.", "127.")):
                continue
            if not (ip.startswith(("192.168.", "10.")) or
                    re.match(r"^172\.(1[6-9]|2\d|3[01])\.", ip)):
                continue
            if ip not in pool:
                pool.append(ip)
    pool.sort(key=lambda x: 0 if x.startswith("192.168.137.") else 1)
    probes = _probe_many(pool) if pool else {}
    verified = [ip for ip in pool if probes.get(ip)]
    allc = verified + [ip for ip in pool if ip not in verified]
    for ip in _portal_overrides():
        if ip not in allc:
            allc.append(ip)
    return verified, allc


def _refresh():
    with _cand_lock:
        if time.time() - _cand["t"] < _IP_TTL:
            return
        try:
            _cand["verified"], _cand["all"] = _scan()
        except Exception:
            plog().exception("候选网关扫描异常")
        _cand["t"] = time.time()


def _candidates(force=False):
    """返回 (verified, all)。force 同步刷新;过期时后台刷新、调用方拿旧值。"""
    if force or _cand["t"] == 0:
        _refresh()
    elif time.time() - _cand["t"] > _IP_TTL:
        threading.Thread(target=_refresh, daemon=True).start()
    return _cand["verified"], _cand["all"]


def go_ip():
    """首个已验证网关(兼容旧接口)。"""
    v, _ = _candidates()
    return v[0] if v else None


def portal_ips():
    """R1:劫持目标集合(有序去重,≤MAX_A)。已验证 → 其余候选 → 覆盖/默认。"""
    v, a = _candidates()
    ips = []
    for ip in v + a + _portal_overrides():
        if ip and ip not in ips and not ip.startswith("169.254"):
            ips.append(ip)
    return ips[:MAX_A]


def _dns_check(force=False):
    """R4 验证:对候选并行探测取最优。返回 (status, ans, best_ip)。"""
    v, a = _candidates(force=force)
    targets = set(portal_ips())
    cands = (v or [ip for ip in a if ip in targets])[:MAX_A] or [DEFAULT_GW]
    res = _probe_many(cands)
    answered = None
    for ip in cands:
        ans = res.get(ip)
        if not ans:
            continue
        if answered is None:
            answered = ans
        if ans in targets:
            return "hijack-ok", ans, ip
    if answered:
        return "forwarded", answered, None
    return ("timeout" if v else "no-dhcp"), "", None


def _hotspot_on():
    if time.time() - _hs_cache["t"] < 5:
        return _hs_cache["v"]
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
        v = b"On" in out
    except Exception:
        return _hs_cache["v"]
    _hs_cache["t"], _hs_cache["v"] = time.time(), v
    return v


def probe(force=False):
    """完整链路探测(只读)。"""
    st, ans, best = _dns_check(force=force)
    v, _ = _candidates()
    return {"go_ip": best or (v[0] if v else None), "hotspot": _hotspot_on(),
            "dns": st, "dns_ans": ans, "portal_ip": portal_ips()[0],
            "portal_ips": portal_ips(), "mech": dict(_mech)}


def running():
    if not _dns_on:
        return False
    return probe()["dns"] == "hijack-ok"


# ------------------------------------------------------------
# R2 防火墙
# ------------------------------------------------------------

def _fw_clear():
    try:
        _ps("Get-NetFirewallRule -DisplayName 'Relay-*' -ErrorAction "
            "SilentlyContinue | Remove-NetFirewallRule", timeout=20)
    except Exception:
        pass
    for name in _OLD_FW:                       # 清理旧版固定名规则
        try:
            _run(["netsh", "advfirewall", "firewall", "delete", "rule",
                  "name=" + name], timeout=10)
        except Exception:
            pass
    _mech["fw"] = 0


def _fw_sync():
    """先清后建(幂等):候选集逐 IP 规则 + LocalSubnet 限定 any 规则。"""
    _fw_clear()
    n = 0
    for ip in portal_ips():
        for proto, port in (("UDP", 53), ("TCP", 53), ("TCP", 80)):
            try:
                _run(["netsh", "advfirewall", "firewall", "add", "rule",
                      "name=Relay %s %s %d" % (proto, ip, port), "dir=in",
                      "action=allow", "protocol=" + proto, "localport=%d" % port,
                      "localip=" + ip], timeout=10)
                n += 1
            except Exception:
                pass
    for proto, port in (("UDP", 53), ("TCP", 53), ("TCP", 80)):
        try:
            _run(["netsh", "advfirewall", "firewall", "add", "rule",
                  "name=Relay any %s %d" % (proto, port), "dir=in",
                  "action=allow", "protocol=" + proto, "localport=%d" % port,
                  "remoteip=LocalSubnet"], timeout=10)
            n += 1
        except Exception:
            pass
    _mech["fw"] = n
    return n


# ------------------------------------------------------------
# R4 DNS 冗余监听
# ------------------------------------------------------------

def _ensure_dns_server():
    """127.0.0.1:53 是机制A/B 共同的上游,先确认在听。"""
    try:
        from . import dns_server
        if not getattr(dns_server, "_servers", None):
            dns_server.start()
            time.sleep(1)
    except Exception:
        plog().exception("DNS 服务预启动失败")


def _dns_extra_sync():
    """候选 GO IP 直接监听 53:ICS 代理路径正常则不补位;已绑定的失去应答则回收。"""
    try:
        from . import dns_server
    except Exception:
        return
    targets = set(portal_ips())
    for ip in list(_mech["extra"]):
        if _dns_probe(ip) in targets:
            continue
        try:
            dns_server.unbind_extra(ip)
        except Exception:
            pass
        _mech["extra"].remove(ip)
        plog().info("DNS 冗余监听已回收 %s:53(无应答)", ip)
    for ip in portal_ips():
        if ip in _mech["extra"] or ip.startswith("127."):
            continue
        if _dns_probe(ip) in targets:
            continue                # ICS 代理路径正常,无需直接监听
        try:
            if dns_server.bind_extra(ip):
                _mech["extra"].append(ip)
                plog().info("DNS 冗余监听已就位 %s:53", ip)
        except Exception:
            pass


# ------------------------------------------------------------
# R3 机制B:Python 直设网卡 DNS(按 InterfaceIndex,独立快照)
# ------------------------------------------------------------

def _load_snapshot():
    for p in (PY_DNS_SNAP, PY_DNS_SNAP + ".bak"):
        try:
            with open(p, "r", encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, list) and d:
                return d
        except Exception:
            continue
    return []


def _snapshot_ok():
    return bool(_load_snapshot())


def _direct_dns_snapshot():
    """记录各网卡原始 DNS 与 DHCP 模式(只记一次;原子写 + .bak)。
    记录到 127.0.0.1 的项视为污染标记,还原时改用 Reset。"""
    if _snapshot_ok():
        return
    try:
        raw = _ps("Get-DnsClientServerAddress -AddressFamily IPv4 | Where-Object "
                  "{$_.InterfaceAlias -notmatch 'Loopback'} | Select-Object "
                  "InterfaceIndex,InterfaceAlias,ServerAddresses | "
                  "ConvertTo-Json -Compress")
        data = json.loads(raw) if raw.strip() else []
        if isinstance(data, dict):
            data = [data]
        dhcp = {}
        try:
            d = json.loads(_ps("Get-NetIPInterface -AddressFamily IPv4 | Select-Object "
                               "InterfaceIndex,Dhcp | ConvertTo-Json -Compress") or "[]")
            if isinstance(d, dict):
                d = [d]
            for it in d:
                dhcp[str(it.get("InterfaceIndex", ""))] = str(it.get("Dhcp", ""))
        except Exception:
            pass
        entries = []
        for it in data:
            srv = it.get("ServerAddresses") or []
            if isinstance(srv, str):
                srv = [srv]
            entries.append({"idx": int(it.get("InterfaceIndex", 0)),
                            "alias": str(it.get("InterfaceAlias", "")),
                            "servers": list(srv),
                            "dhcp": "Enabled" in dhcp.get(str(it.get("InterfaceIndex", "")), "")})
        tmp = PY_DNS_SNAP + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(entries, f, ensure_ascii=False)
        os.replace(tmp, PY_DNS_SNAP)         # 原子替换,防止半写损坏
        try:
            with open(PY_DNS_SNAP + ".bak", "w", encoding="utf-8") as f:
                json.dump(entries, f, ensure_ascii=False)
        except Exception:
            pass
        polluted = sum(1 for e in entries if e["servers"] == ["127.0.0.1"])
        plog().info("机制B:网卡 DNS 快照已保存(%d 项,污染标记 %d)", len(entries), polluted)
        if entries and polluted == len(entries):
            plog().warning("机制B:快照时所有网卡已指向 127.0.0.1(上次残留?),"
                           "DHCP 网卡将按 Reset 还原")
    except Exception:
        plog().exception("机制B:DNS 快照失败(不影响机制A)")


def _direct_dns_apply():
    """所有非回环 IPv4 网卡 DNS 直设 127.0.0.1。无快照不接管。"""
    if not _snapshot_ok():
        _direct_dns_snapshot()
    if not _snapshot_ok():
        _mech["direct"] = False
        plog().error("机制B:快照不可用,拒绝接管(无快照不接管)")
        return False
    try:
        _ps("$ErrorActionPreference='SilentlyContinue'; Get-NetIPAddress -AddressFamily "
            "IPv4 | Where-Object {$_.IPAddress -notlike '127.*' -and $_.IPAddress "
            "-notlike '169.254.*'} | Select-Object -ExpandProperty InterfaceIndex "
            "-Unique | ForEach-Object { try { Set-DnsClientServerAddress "
            "-InterfaceIndex $_ -ServerAddresses '127.0.0.1' -ErrorAction Stop } "
            "catch {} }", timeout=30)
        _mech["direct"] = True
        plog().info("机制B:网卡 DNS 已直设 127.0.0.1")
        return True
    except Exception as e:
        _mech["direct"] = False
        plog().warning("机制B:直设 DNS 失败:%s", str(e)[:120])
        return False


def _direct_dns_restore():
    """按快照还原:DHCP 网卡/污染项 → Reset;静态网卡 → 回写原服务器。
    快照缺失则不动作(避免误 Reset 静态网卡)。"""
    if not _snapshot_ok():
        _mech["direct"] = False
        return
    for it in _load_snapshot():
        idx = int(it.get("idx", 0))
        srv = it.get("servers") or []
        if not idx:
            continue
        try:
            if it.get("dhcp") or not srv or srv == ["127.0.0.1"]:
                _ps("Set-DnsClientServerAddress -InterfaceIndex %d -ResetServerAddresses "
                    "-ErrorAction SilentlyContinue" % idx)
            else:
                _ps("Set-DnsClientServerAddress -InterfaceIndex %d -ServerAddresses %s "
                    "-ErrorAction SilentlyContinue" % (idx, ",".join("'%s'" % s for s in srv)))
        except Exception:
            pass
    for p in (PY_DNS_SNAP, PY_DNS_SNAP + ".bak", PY_DNS_SNAP + ".tmp"):
        try:
            os.remove(p)
        except Exception:
            pass
    _mech["direct"] = False
    plog().info("机制B:网卡 DNS 已按快照还原")


# ------------------------------------------------------------
# P3 承载服务守护
# ------------------------------------------------------------

def _carrier_status(force=False):
    if not force and time.time() - _carrier["t"] < 30:
        return _carrier
    svc = getattr(config, "RELY_SERVICE", "") or ""
    cond = "Name -eq '%s'" % (svc or CARRIER_EXACT)
    raw = ""
    try:
        raw = _ps("Get-CimInstance Win32_Service | Where-Object {%s} | Select-Object "
                  "-First 1 Name,State,StartMode | ConvertTo-Json -Compress" % cond)
        if not raw.strip() and not svc:
            cond = ("(Name -like '*SoftAP*' -or PathName -like '*SoftAP*' -or "
                    "Name -like 'ExceedShare*' -or DisplayName -like '*SoftAP*')")
            raw = _ps("Get-CimInstance Win32_Service | Where-Object {%s} | Select-Object "
                      "-First 1 Name,State,StartMode | ConvertTo-Json -Compress" % cond)
        d = json.loads(raw) if raw.strip() else {}
    except Exception:
        d = {}
    _carrier.update(t=time.time(), name=d.get("Name", ""),
                    running=str(d.get("State", "")) == "Running",
                    start=str(d.get("StartMode", "")))
    return _carrier


def _carrier_ensure(reason=""):
    """承载服务未运行 → 设自动启动并拉起(GO 消失的根因预防)。"""
    st = _carrier_status(force=True)
    name = st["name"] or getattr(config, "RELY_SERVICE", "")
    if not name:
        plog().warning("承载服务未识别(可在 config.RELY_SERVICE 指定服务名),跳过守护")
        return False
    if st["running"]:
        if st["start"] != "Auto":
            try:
                _ps("Set-Service -Name '%s' -StartupType Automatic -ErrorAction "
                    "SilentlyContinue" % name, timeout=20)
            except Exception:
                pass
        return True
    plog().warning("承载服务 %s 未运行(%s),尝试启动", name, reason)
    try:
        _ps("Set-Service -Name '%s' -StartupType Automatic -ErrorAction SilentlyContinue; "
            "Start-Service -Name '%s' -ErrorAction Stop" % (name, name), timeout=30)
        time.sleep(5)
        _carrier["t"] = 0
        ok = _carrier_status(force=True)["running"]
        plog().info("承载服务 %s 启动%s", name, "成功" if ok else "未确认(见系统日志)")
        return ok
    except Exception as e:
        plog().warning("承载服务启动异常:%s", str(e)[:100])
        return False


# ------------------------------------------------------------
# P1 启动预检
# ------------------------------------------------------------

def _port_owners():
    """一次 netstat,返回 {port: [pid...]}(UDP/TCP 均计)。"""
    try:
        txt = _run(["netstat", "-ano"], timeout=10).stdout.decode("gbk", "ignore")
    except Exception:
        return {}
    out = {}
    for ln in txt.splitlines():
        parts = ln.split()
        if len(parts) >= 5 and parts[0] in ("TCP", "UDP"):
            try:
                port = int(parts[1].rsplit(":", 1)[1])
            except ValueError:
                continue
            pid = parts[-1]
            if pid.isdigit() and pid not in out.setdefault(port, []):
                out[port].append(pid)
    return out


def preflight(force=False):
    """启动预检:把双机制的共同根因显性化(结果缓存 60s)。返回 [(项, ok, 说明)]。"""
    if not force and _PREF["rows"] and time.time() - _PREF["t"] < 60:
        return _PREF["rows"]
    rows = []
    try:
        admin = _ps("$p=New-Object Security.Principal.WindowsPrincipal("
                    "[Security.Principal.WindowsIdentity]::GetCurrent());"
                    "$p.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)",
                    timeout=10).strip().lower() == "true"
    except Exception:
        admin = False
    rows.append(("管理员权限", admin, "OK" if admin else
                 "缺失:机制B/防火墙/服务守护都会失败(自启请用 /RL HIGHEST 计划任务)"))
    ps_ok = ps_ascii = ps_mark = False
    if os.path.exists(PS1):
        ps_ok = True
        try:
            b = open(PS1, "rb").read()
            ps_ascii = all(x < 128 for x in b)
            ps_mark = b"-DnsTakeover" in b
        except Exception:
            pass
    ok_ps = ps_ok and ps_ascii and ps_mark
    rows.append(("wfd_go.ps1", ok_ps, "OK" if ok_ps else
                 ("缺失(机制A不可用)" if not ps_ok else
                  ("非纯ASCII(PS5.1 GBK 坑)" if not ps_ascii else "缺 -DnsTakeover 入口"))))
    me = str(os.getpid())
    owners = _port_owners()
    for label, port in (("53端口", 53), ("80端口", 80)):
        foreign = [p for p in owners.get(port, []) if p != me]
        rows.append((label, not foreign, "OK" if not foreign else
                     "被其他进程占用 PID=%s" % ",".join(foreign)))
    try:
        p = os.path.join(DIR_LOG, ".preflight")
        with open(p, "w") as f:
            f.write("ok")
        os.remove(p)
        rows.append(("快照目录可写", True, "OK"))
    except Exception as e:
        rows.append(("快照目录可写", False, str(e)[:60]))
    cs = _carrier_status(force=True)
    rows.append(("DIRECT 承载服务", cs["running"],
                 "%s 运行中(%s)" % (cs["name"], cs["start"]) if cs["running"] else
                 ("未运行:%s" % cs["name"] if cs["name"] else
                  "未识别(可在 config.RELY_SERVICE 指定服务名)")))
    _PREF["rows"], _PREF["t"] = rows, time.time()
    return rows


def preflight_log():
    for n, ok, info in preflight():
        (plog().info if ok else plog().warning)("预检 %s:%s %s",
                                               n, "OK" if ok else "FAIL", info)


# ------------------------------------------------------------
# P4 快速健康检查
# ------------------------------------------------------------

def _fast_watch():
    """30s 轻量检查:已启用且连续 2 次非 hijack-ok → 立即 heal(间隔≥60s)。"""
    while True:
        time.sleep(30)
        try:
            if not _dns_on or db.get_setting("relay_wfd_on", "0") != "1":
                _fast["fail"] = 0
                continue
            if _dns_check()["dns"] == "hijack-ok":
                _fast["fail"] = 0
                continue
            _fast["fail"] += 1
            if _fast["fail"] >= 2 and time.time() - _fast["last"] >= 60:
                _fast["last"] = time.time()
                plog().warning("快速检查发现链路异常,立即自愈")
                heal()
        except Exception:
            plog().exception("快速健康检查异常")


def _ensure_threads():
    if not _fast["started"]:
        _fast["started"] = True
        threading.Thread(target=_fast_watch, daemon=True).start()


# ------------------------------------------------------------
# 全量应用 / 启停 / 自愈
# ------------------------------------------------------------

def _apply_all(reason):
    """全量应用:DNS 服务兜底 → 承载服务守护 → ps1 还原 → 机制B 快照 →
    机制A 接管 → 机制B 直设 → 防火墙 → 冗余监听。任一失败只记录,不中断。"""
    _ensure_dns_server()
    _carrier_ensure(reason)
    if os.path.exists(PS1):
        _run_ps1(["-RestoreDns"], timeout=30)     # 先还原,取得尽可能干净的原始态
    _direct_dns_snapshot()                        # 再快照(文件已存在则跳过)
    okA = False
    if os.path.exists(PS1):
        okA, out = _run_ps1(["-DnsTakeover"], timeout=TOOL_TIMEOUT)
        _mech["ps1"] = okA
        if not okA:
            plog().warning("机制A(ps1 接管)失败:%s", out.strip()[-150:])
        elif "host-also-hijacked" in out:
            plog().warning("NRPT 未生效,教师机也被劫持(建议 probe 模式)")
    else:
        plog().warning("机制A 缺少 wfd_go.ps1(机制B 独立继续)")
    okB = _direct_dns_apply()
    if not (okA or okB):
        plog().error("DNS 接管双机制均失败(%s)", reason)
        return False, "DNS 接管失败(双机制均失败,详见日志)"
    _fw_sync()
    _dns_extra_sync()
    time.sleep(2)
    return True, ""


def _result(p, verb):
    st = p["dns"]
    if st == "hijack-ok":
        plog().info("DIRECT 链路就绪 GO_IP=%s DNS=hijack-ok 机制=%s", p["go_ip"], _mech)
        return True, "已运行"
    if st == "forwarded":
        plog().warning("DIRECT 链路部分就绪:DNS 转发(门户可能不自动弹出)")
        return True, "部分就绪(DNS 转发)"
    plog().warning("DIRECT 链路%s后未就绪:DNS=%s GO_IP=%s(快速检查/看门狗将自动重试)",
                   verb, st, p["go_ip"])
    return True, "启动中(GO 尚未组网)"


def _reapply(reason):
    plog().info("DIRECT 链路%s,双机制重新应用", reason)
    ok, msg = _apply_all(reason)
    if not ok:
        return False, msg
    p = probe(force=True)
    if p["dns"] == "hijack-ok":
        plog().info("DIRECT 链路已恢复 GO_IP=%s", p["go_ip"])
        return True, "已运行" if reason == "漂移" else "自愈完成(DNS=hijack-ok)"
    return True, "部分就绪(DNS=%s)" % p["dns"]


def start():
    """启用 DIRECT 链路。幂等且自愈:已启用但漂移 → 重新应用。"""
    global _dns_on
    with _lock:
        if _dns_on:
            p = probe(force=True)
            if p["go_ip"] and p["dns"] == "hijack-ok":
                return True, "已运行"
            return _reapply("漂移")
        if not _keep_hotspot():
            ok, out = _run_ps1(["-StopHotspot"], timeout=30)
            if ok:
                plog().info("移动热点已停止(释放 GO 槽位)")
            else:
                plog().warning("停止移动热点失败:%s", out.strip()[-120:])
            time.sleep(3)
        if _bind_ics() and os.path.exists(PS1):
            ok, out = _run_ps1(["-BindIcs"], timeout=60)
            (plog().info if ok else plog().warning)(
                "ICS 绑定%s", "完成" if ok else "失败:%s" % out.strip()[-120:])
            time.sleep(3)
        ok, msg = _apply_all("启动")
        if not ok:
            return False, msg
        p = probe(force=True)
        _dns_on = True
        db.set_setting("relay_wfd_on", "1")
        return _result(p, "启动")


def stop():
    """停止链路:双机制还原 + 防火墙清理 + 冗余监听回收,全部无条件执行。"""
    global _dns_on
    with _lock:
        if os.path.exists(PS1):
            _run_ps1(["-RestoreDns"], timeout=30)
        _direct_dns_restore()
        _fw_clear()
        try:
            from . import dns_server
            dns_server.stop_extra()
        except Exception:
            pass
        _mech["extra"] = []
        _mech["ps1"] = _mech["direct"] = False
        _dns_on = False
        db.set_setting("relay_wfd_on", "0")
        plog().info("DIRECT 链路已停止(DNS 双机制均已还原)")
        return True, "已停止"


def heal():
    """看门狗/管理页自愈。未启用转 start();非 hijack-ok 返回 False 触发退避。"""
    global _dns_on
    with _lock:
        if not _dns_on:
            plog().info("DIRECT 链路未启用,自愈转为启动")
            return start()
        try:
            if db.get_setting("dns_mode", "hijack") == "pass":
                return True, "pass 模式不劫持,无需自愈"
        except Exception:
            pass
        ok, msg = _reapply("自愈")
        if not ok:
            return False, msg
        if "hijack-ok" not in msg:
            return False, "自愈后 DNS=%s(看门狗将按退避重试)" % probe()["dns"]
        return True, msg


def shutdown():
    """主进程退出:双机制还原 + 清防火墙 + 回收冗余监听。"""
    global _dns_on
    with _lock:
        if _dns_on:
            if os.path.exists(PS1):
                _run_ps1(["-RestoreDns"], timeout=20)
            _direct_dns_restore()
            _fw_clear()
            try:
                from . import dns_server
                dns_server.stop_extra()
            except Exception:
                pass
            _mech["extra"] = []
            _dns_on = False
            plog().info("退出:DNS 双机制已还原")


def cleanup_if_disabled():
    """P5 启动清理(wfd 已关):两套还原都做,谁有残留谁生效;再清防火墙。"""
    if db.get_setting("relay_wfd_on", "0") == "1":
        return
    residue = os.path.exists(os.path.join(DIR_LOG, "wfd_dns_backup.json")) or _snapshot_ok()
    if residue:
        plog().info("检测到残留 DNS 劫持(wfd 已关闭),自动还原")
    if os.path.exists(PS1):
        ok, _ = _run_ps1(["-RestoreDns"], timeout=30)
        if residue and not ok:
            _run_ps1(["-ResetDns"], timeout=30)
    _direct_dns_restore()
    _fw_clear()


def diag():
    _run_ps1(["-Diag"], timeout=120)
    try:
        with open(DIAG_FILE, "r", encoding="utf-8", errors="ignore") as f:
            return f.read()
    except Exception:
        return "(诊断文件读取失败)"


def status():
    """管理页状态(键名与 admin.py 一致;portal_ips/mech/alerts/carrier 为新增)。"""
    p = probe()
    dns_on = _dns_on
    if dns_on and p["dns"] == "hijack-ok":
        st = "running"
    elif dns_on or p["go_ip"]:
        st = "partial"
    else:
        st = "stopped"
    alerts = ["%s:%s" % (n, info) for n, ok, info in preflight()
              if not ok and n in ("管理员权限", "wfd_go.ps1", "53端口", "80端口", "快照目录可写")]
    cs = _carrier_status()
    return {"run": st == "running", "state": st, "ssid": ssid(),
            "go_ip": p["go_ip"], "hotspot": p["hotspot"], "dns": p["dns"],
            "dns_ans": p["dns_ans"], "portal_ip": p["portal_ip"],
            "portal_ips": p["portal_ips"], "mech": p["mech"], "alerts": alerts,
            "carrier": {"name": cs["name"], "running": cs["running"]},
            "bind_ics": _bind_ics(), "keep_hotspot": _keep_hotspot()}


def autostart_if_enabled():
    preflight_log()                 # 启动时把隐性依赖一次性打进日志
    _ensure_threads()
    if db.get_setting("relay_wfd_on", "0") == "1":
        ok, msg = start()
        plog().info("DIRECT 链路自启:%s(%s)", msg, ok)
