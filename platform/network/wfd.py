# -*- coding: utf-8 -*-
"""Relay DIRECT 链路管理(L2-L10 冗余 + 预防 + NetTrace 挂钩)。

门户地址集 P(L2,行为化,零名字依赖): Get-NetIPAddress 全部私网 IPv4;
排除"有默认路由"的上联接口;客户端侧接口满足任一信号入 P:
  192.168.137.1 在位 | 该地址有外来 53/67 监听 | 该接口"主地址"且有 ARP 邻居 |
  管理页强制。邻居信号只归属接口主地址;同接口其他地址落在 status()["extras"]。
L3 逐地址 DNS 实例(dns_server.sync_instances),所有权丢失自动重绑。
L4 应答排序:实例自身地址第一(dns_server 内实现)。
L5 weakhost:客户端侧接口(含热点适配器)按 ifIndex 开启,重建后自动重应用。
L6 防火墙:仅 per-address 53U/53T/80T;先删全部 Relay*(连带清掉旧版 LocalSubnet 80 规则)。
L7 主机 DNS(本版):教师机所有网卡的 DNS 一律不动。不再有机制A 接管与机制B 重设;
   启动/自愈时只清旧版残留(ps1 -RestoreDns、机制B 快照还原);发现网卡仍指向
   127.0.0.1 且无快照 → 告警交管理员。劫持策略按网络设置
   (dns_net_<ifIndex> = hijack/list/pass,管理页),只作用于持有门户地址实例的
   客户端侧网卡,由 dns_server 按实例读取;127.0.0.1 实例固定"只劫持名单"。
L8 按网络健康:networks 逐网判定 healthy(实例被接管且按策略工作;list/pass 网络
   返回真实 IP 属正常);heal 只对"活跃且不健康"返回 False。
L9 NetTrace:DIRECT 网络从无到有自动抓包(可关);管理页手动抓包。
L10 升级开关:防火墙阻断厂商 DNS 代理进程全部出站(默认关,管理页开)。

健壮性规则(慢机器/虚拟机/非管理员下同样成立):
 * 发现缓存"过期后台刷新、立即返回旧数据":页面与看门狗永不被 PowerShell 阻塞;
   只有 force=True(heal/start/预检)才同步等待。
 * 发现/同步/自愈每一步单独守卫:任一步超时只记日志,不让 /admin/dns 出 500。
 * 进程信息不经 PowerShell(Get-Process 的 Path 属性在部分进程上会卡 20s 以上):
   用 ctypes QueryFullProcessImageName,按需解析,仅 L10 用。
 * 承载服务状态用原生 sc query(毫秒级),仅默认名不存在时才退回 CIM。

对外契约(admin/watchdog/__init__,勿改):
 probe()["dns"] ∈ hijack-ok/forwarded/timeout/no-dhcp(逐网取最优);probe()["ok"] 全网健康
 heal() -> (ok, msg) 活跃网络不健康时 ok=False(触发看门狗退避)
 status()/start()/stop()/shutdown()/cleanup_if_disabled()/diag()
 _run_ps1(args, timeout)/portal_ips()/go_ip()(兼容保留)
 net_dev(idx)/set_net_dev(idx, dev)/net_dev_by_ip(ip)/adapters_info()(本版新增)
"""
import ctypes
import json
import os
import re
import subprocess
import sys
import threading
import time
from collections import deque
from ctypes import wintypes
from .. import config, db
from ..config import BASE_DIR, DIR_LOG, _NOWIN
from ..logsetup import main as plog

PS1 = os.path.join(BASE_DIR, "wfd_go.ps1")
DIAG_FILE = os.path.join(DIR_LOG, "net_diag.txt")
PY_DNS_SNAP = os.path.join(DIR_LOG, "wfd_dns_backup_py.json")   # 旧版机制B 快照(仅还原用)
PS1_BACKUP = os.path.join(DIR_LOG, "wfd_dns_backup.json")        # ps1 快照(仅判存在)
TOOL_TIMEOUT = 90
CHECK_HOST = "connectivitycheck.gstatic.com"
DEFAULT_GW = "192.168.137.1"
MAX_A = 4
CARRIER_EXACT = "ExceedShareSoftAPDaemon"
DISC_TTL = 10
DISC_TIMEOUT = 40
NET_DEVS = ("hijack", "list", "pass")

_LEGACY_FW = ("Relay DNS UDP", "Relay DNS TCP", "Relay HTTP")
_EXCLUDE_KW = ("hyper-v", "vethernet", "vmware", "virtualbox", "bluetooth", "docker",
               "wsl", "loopback", "tap-windows")
_lock = threading.RLock()
_dns_on = False
_mech = {"ps1": False, "direct": False, "fw": 0, "weak": [], "kill": False}
_disc = {"t": 0.0, "d": None, "busy": False}
_disc_lock = threading.Lock()
_refresh_lock = threading.Lock()
_disc_fail_log = [0.0]
_hs = {"t": 0.0, "v": False, "busy": False}
_hs_lock = threading.Lock()
_carrier = {"t": 0.0, "name": "", "running": False, "start": ""}
_PREF = {"t": 0.0, "rows": []}
_path_cache = {}
_restore_events = deque(maxlen=50)      # 残留/还原事件(取证;nettrace 读取)
_flap = {}
_release = {}
_nt_seen = {}
_last_fw = None
_health = {"fail": 0, "last": 0.0}
_threads = [False]
_dev_cache = {"t": 0.0, "map": {}}      # ip -> ifIndex(门户地址 → 所在网卡)
_dev_cache_lock = threading.Lock()


# ------------------------------------------------------------
# 子进程 / 开关
# ------------------------------------------------------------
def _run(cmd, timeout=8):
    return subprocess.run(cmd, capture_output=True, timeout=timeout, creationflags=_NOWIN)


def _ps(cmd, timeout=25):
    r = _run(["powershell", "-NoProfile", "-NonInteractive", "-Command", cmd],
             timeout=timeout)
    raw = r.stdout or b""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("gbk", "ignore")


def _run_ps1(args, timeout=TOOL_TIMEOUT):
    """调用 wfd_go.ps1,返回 (ok, stdout_text)。永不抛异常。本版只用于 -RestoreDns/-Diag。"""
    if not os.path.exists(PS1):
        return False, "缺少 wfd_go.ps1"
    cmd = ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
           "-File", PS1] + args
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout, creationflags=_NOWIN)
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


def _opt(name, default):
    try:
        v = db.get_setting(name)
        if v in ("0", "1"):
            return v == "1"
    except Exception:
        pass
    return default


def _kill_on():
    return _opt("kill_dns_proxy", getattr(config, "KILL_DNS_PROXY", False))


def _auto_trace():
    return _opt("auto_nettrace", getattr(config, "AUTO_NETTRACE", True))


def _portal_forced():
    v = db.get_setting("relay_portal_ip", "").strip()
    return [v] if v and not v.startswith("169.254") else []


# ------------------------------------------------------------
# L7 逐网络策略(教师机网卡 DNS 一律不动)
# ------------------------------------------------------------
def net_dev(idx):
    """客户端侧网卡的"该网段设备解析"策略。未设置/非法 → hijack(保守)。"""
    try:
        v = db.get_setting("dns_net_%s" % idx, "")
    except Exception:
        v = ""
    return v if v in NET_DEVS else "hijack"


def _dev_targets():
    """ifIndex → 该网卡上属于门户地址集的地址(设置校验用;走发现缓存)。"""
    d = _discover()
    P = set(portal_set())
    out = {}
    for a in d["addrs"]:
        if a["ip"] in P:
            out.setdefault(a["idx"], []).append(a["ip"])
    return out


def set_net_dev(idx, dev):
    """管理页保存。dev ∈ hijack/list/pass;idx 必须是当前持有门户地址的网卡——
    接口已消失/不再是客户端侧 → 拒绝(不按 ifIndex 写死,换机/重装后旧设置自然失效)。
    保存即时生效(解析器逐查询读取,无需重启)。"""
    try:
        idx = int(idx)
    except (TypeError, ValueError):
        return False, "接口参数无效"
    if dev not in NET_DEVS:
        return False, "策略无效"
    tg = _dev_targets()
    if idx not in tg:
        return False, "该网卡当前没有门户地址(接口已变化,请刷新页面)"
    try:
        db.set_setting("dns_net_%d" % idx, dev)
    except Exception as e:
        return False, "保存失败:%s" % str(e)[:80]
    with _dev_cache_lock:
        _dev_cache["t"] = 0.0
    plog().info("网络策略已保存 ifIndex=%d(%s) → %s", idx, ",".join(tg[idx]), dev)
    return True, "已保存(%s)" % dev


def _dev_map_refresh():
    d = _discover()
    P = set(portal_set())
    m = {a["ip"]: a["idx"] for a in d["addrs"] if a["ip"] in P}
    with _dev_cache_lock:
        _dev_cache["map"], _dev_cache["t"] = m, time.time()
    return m


def net_dev_by_ip(ip):
    """门户地址 → 所在网卡 ifIndex → 策略;映射 10s 缓存;地址不在任何网卡 → ""。"""
    with _dev_cache_lock:
        fresh = time.time() - _dev_cache["t"] < 10
        m = dict(_dev_cache["map"])
    if not fresh:
        m = _dev_map_refresh()
    return net_dev(m[ip]) if ip in m else ""


def adapters_info():
    """管理页"网络"表:每块非回环、非 169.254 的有地址网卡一行(不按名字写死,
    角色全部运行时识别)。"""
    d = _discover()
    P = set(portal_set())
    cif = _client_ifs(d)
    hs = _hotspot_on()
    rows = []
    for a in d["addrs"]:
        if a["ip"].startswith(("127.", "169.254.")) or a["idx"] <= 0:
            continue
        idx = a["idx"]
        if idx in d["uplink"]:
            role = "uplink"
        elif idx in cif:
            role = "hotspot" if (a["ip"] == DEFAULT_GW and hs) else "client"
        else:
            role = "other"
        rows.append({"idx": idx, "alias": a["alias"], "ip": a["ip"],
                     "origin": a["origin"], "role": role, "portal": a["ip"] in P,
                     "dns": d["dns"].get(idx, []),
                     "dev": net_dev(idx) if a["ip"] in P else ""})
    return rows


# ------------------------------------------------------------
# 发现(L2 数据源:一次 PS 查询 + netstat;后台刷新;永不抛异常)
# ------------------------------------------------------------
_PS_DISCOVER = (
    "$ErrorActionPreference='SilentlyContinue';"
    "[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
    "$o=@{};"
    "$o.ip=@(Get-NetIPAddress -AddressFamily IPv4 | Where-Object "
    "{$_.IPAddress -notlike '127.*' -and $_.IPAddress -notlike '169.254.*'} | "
    "Select-Object InterfaceIndex,InterfaceAlias,IPAddress,PrefixOrigin);"
    "$o.nif=@(Get-NetIPInterface -AddressFamily IPv4 | Select-Object "
    "InterfaceIndex,InterfaceAlias,WeakHostSend,WeakHostReceive,Dhcp);"
    "$o.dr=@(Get-NetRoute -AddressFamily IPv4 -DestinationPrefix '0.0.0.0/0' | "
    "Select-Object InterfaceIndex,NextHop);"
    "$o.dns=@(Get-DnsClientServerAddress -AddressFamily IPv4 | Where-Object "
    "{$_.InterfaceAlias -notmatch 'Loopback'} | Select-Object "
    "InterfaceIndex,InterfaceAlias,ServerAddresses);"
    "$o.nb=@(Get-NetNeighbor -AddressFamily IPv4 | Where-Object "
    "{$_.State -in @('Reachable','Stale','Permanent','Delay','Probe')} | "
    "Select-Object InterfaceIndex,IPAddress,State);"
    "$o | ConvertTo-Json -Compress -Depth 5"
)


def _as_list(x):
    if x is None:
        return []
    return x if isinstance(x, list) else [x]


def _port_owners():
    """netstat -ano → {"53": {ip: pid}, "67": {...}, "80": {...}, "wild53": [pid]}"""
    out = {"53": {}, "67": {}, "80": {}, "wild53": []}
    try:
        txt = _run(["netstat", "-ano"], timeout=10).stdout.decode("gbk", "ignore")
    except Exception:
        return out
    for ln in txt.splitlines():
        parts = ln.split()
        if len(parts) < 4 or parts[0] not in ("TCP", "UDP"):
            continue
        if parts[0] == "TCP" and "LISTENING" not in parts:
            continue
        try:
            addr, port = parts[1].rsplit(":", 1)
            port = int(port)
        except ValueError:
            continue
        if port not in (53, 67, 80):
            continue
        pid = parts[-1]
        if not pid.isdigit():
            continue
        if addr in ("0.0.0.0", "[::]", "::"):
            if port == 53:
                out["wild53"].append(pid)
        else:
            out[str(port)][addr] = pid
    return out


def _proc_path(pid):
    """进程映像完整路径:ctypes QueryFullProcessImageName。无权限 → ""。缓存 10 分钟。"""
    pid = str(pid or "")
    if not pid.isdigit():
        return ""
    hit = _path_cache.get(pid)
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    path = ""
    try:
        k32 = ctypes.windll.kernel32
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        k32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD)]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        h = k32.OpenProcess(0x1000, False, int(pid))
        if h:
            try:
                buf = ctypes.create_unicode_buffer(1024)
                n = wintypes.DWORD(1024)
                if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
                    path = buf.value
            finally:
                k32.CloseHandle(h)
    except Exception:
        path = ""
    if len(_path_cache) > 256:
        _path_cache.clear()
    _path_cache[pid] = (time.time(), path)
    return path


def _empty_disc():
    return {"addrs": [], "uplink": set(), "dns": {}, "neighbors": {}, "weak": {},
            "port": {"53": {}, "67": {}, "80": {}, "wild53": []}, "t": 0.0}


def _raw_discover():
    """单次发现。全步骤守卫:永不抛异常、永不返回 None。"""
    d = _empty_disc()
    try:
        raw = _ps(_PS_DISCOVER, timeout=DISC_TIMEOUT)
        j = json.loads(raw) if raw.strip() else {}
        if not isinstance(j, dict):
            j = {}
    except Exception as e:
        if time.time() - _disc_fail_log[0] > 300:
            _disc_fail_log[0] = time.time()
            plog().warning("发现查询失败(%s),5 分钟内不再重复记录", str(e)[:60])
        j = {}
    for it in _as_list(j.get("ip")):
        try:
            d["addrs"].append({"idx": int(it.get("InterfaceIndex") or 0),
                               "alias": str(it.get("InterfaceAlias") or ""),
                               "ip": str(it.get("IPAddress") or ""),
                               "origin": str(it.get("PrefixOrigin") or "")})
        except Exception:
            pass
    for it in _as_list(j.get("dr")):
        try:
            if it.get("InterfaceIndex") is not None:
                d["uplink"].add(int(it.get("InterfaceIndex")))
        except Exception:
            pass
    for it in _as_list(j.get("dns")):
        try:
            srv = it.get("ServerAddresses") or []
            if isinstance(srv, str):
                srv = [srv]
            d["dns"][int(it.get("InterfaceIndex") or 0)] = [str(x) for x in srv]
        except Exception:
            pass
    for it in _as_list(j.get("nb")):
        try:
            d["neighbors"].setdefault(int(it.get("InterfaceIndex") or 0),
                                      []).append(str(it.get("IPAddress") or ""))
        except Exception:
            pass
    for it in _as_list(j.get("nif")):
        try:
            d["weak"][int(it.get("InterfaceIndex") or 0)] = (
                "Enabled" in str(it.get("WeakHostSend")),
                "Enabled" in str(it.get("WeakHostReceive")))
        except Exception:
            pass
    d["port"] = _port_owners()
    d["t"] = time.time()
    return d


def _refresh():
    """单飞刷新:失败沿用旧数据,时间戳照样前移。"""
    with _refresh_lock:
        with _disc_lock:
            if _disc["d"] is not None and time.time() - _disc["t"] < DISC_TTL:
                return
            _disc["busy"] = True
        d = None
        try:
            d = _raw_discover()
        except Exception:
            plog().exception("网络发现异常,沿用上次结果")
        finally:
            with _disc_lock:
                _disc["busy"] = False
                if d is not None:
                    _disc["d"] = d
                elif _disc["d"] is None:
                    _disc["d"] = _empty_disc()
                _disc["t"] = time.time()


def _wait_refresh(timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        with _disc_lock:
            if not _disc["busy"]:
                return
        time.sleep(0.2)


def _discover(force=False):
    """发现缓存:新鲜直接返回;过期 → 后台刷新并立即返回旧数据;
    force=True 或尚无数据 → 同步刷新(heal/start/预检使用)。"""
    with _disc_lock:
        d, age, busy = _disc["d"], time.time() - _disc["t"], _disc["busy"]
    if d is not None and not force and age < DISC_TTL:
        return d
    if force or d is None:
        if busy:
            _wait_refresh()
        _refresh()
        with _disc_lock:
            return _disc["d"]
    if not busy:
        threading.Thread(target=_refresh, daemon=True).start()
    return d


def _client_ifs(d):
    """客户端侧接口 idx 集合 = 非上联、非回环、非已知虚拟网卡。"""
    out = set()
    for a in d["addrs"]:
        idx = a["idx"]
        if idx in d["uplink"] or idx <= 0:
            continue
        if any(k in a["alias"].lower() for k in _EXCLUDE_KW):
            continue
        out.add(idx)
    return out


def portal_set(force=False):
    """L2 门户地址集(有序,≤MAX_A)。活跃网络优先,其次 137.1,再其余。"""
    d = _discover(force=force)
    cif = _client_ifs(d)
    stats = {s["ip"]: s for s in _inst_stats()}
    forced = _portal_forced()
    primary = {}
    for a in d["addrs"]:
        if a["idx"] in cif and a["ip"] == DEFAULT_GW:
            primary[a["idx"]] = a["ip"]
    for a in d["addrs"]:
        if a["idx"] in cif and a["idx"] not in primary:
            primary[a["idx"]] = a["ip"]
    pool = []
    for a in d["addrs"]:
        ip, idx = a["ip"], a["idx"]
        if not ip or ip.startswith(("127.", "169.254.")):
            continue
        if idx not in cif and ip not in forced:
            continue
        sig = (ip == DEFAULT_GW or ip in forced or ip in d["port"]["53"]
               or ip in d["port"]["67"]
               or (primary.get(idx) == ip and len(d["neighbors"].get(idx, [])) > 0))
        if sig and ip not in [p for p, _ in pool]:
            pool.append((ip, idx))
    if any(a["ip"] == DEFAULT_GW for a in d["addrs"]) and \
            all(ip != DEFAULT_GW for ip, _ in pool):
        pool.append((DEFAULT_GW, 0))
    def sort_key(item):
        ip, idx = item
        s = stats.get(ip) or {}
        act = len(d["neighbors"].get(idx, [])) + (1 if time.time() - s.get("t", 0) < 300 else 0)
        return (-act, 0 if ip == DEFAULT_GW else 1)
    pool.sort(key=sort_key)
    ips = [ip for ip, _ in pool]
    for ip in forced:
        if ip not in ips and len(ips) < MAX_A:
            ips.append(ip)
    return ips[:MAX_A]


def portal_ips():
    try:
        return portal_set()
    except Exception:
        forced = _portal_forced()
        return (forced + ([DEFAULT_GW] if DEFAULT_GW not in forced else []))[:MAX_A]


def go_ip():
    v = portal_set()
    return v[0] if v else None


# ------------------------------------------------------------
# 探测 / 逐网健康(L8)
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
            out[ip] = _dns_probe(ip, timeout)
    return out


def _selftest_many(ips):
    out = {}
    if not ips:
        return out
    try:
        from . import dns_server
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=6) as ex:
            futs = {ip: ex.submit(dns_server.selftest, ip) for ip in ips}
            for ip, f in futs.items():
                try:
                    out[ip] = f.result(timeout=2.5)
                except Exception:
                    out[ip] = False
    except Exception:
        for ip in ips:
            out[ip] = False
    return out


def _inst_stats():
    try:
        from . import dns_server
        return dns_server.instance_stats()
    except Exception:
        return []


def _http_code(ip, timeout=2):
    """门户 HTTP 自检:对本机地址 80 发 GET /,返回状态码(0=不通)。"""
    import http.client
    try:
        c = http.client.HTTPConnection(ip, 80, timeout=timeout)
        try:
            c.request("GET", "/", headers={"Host": ip})
            r = c.getresponse()
            r.read(200)
            return r.status
        finally:
            c.close()
    except Exception:
        return 0


def _http_many(ips):
    out = {}
    if not ips:
        return out
    try:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=6) as ex:
            futs = {ip: ex.submit(_http_code, ip) for ip in ips}
            for ip, f in futs.items():
                try:
                    out[ip] = f.result(timeout=3)
                except Exception:
                    out[ip] = 0
    except Exception:
        for ip in ips:
            out[ip] = _http_code(ip)
    return out


def networks(force=False):
    """L8 逐网健康。healthy:被我们接管且按策略工作;ICS 代理持有的热点地址
    (热点开启时的 192.168.137.1)按设计"正常上网",视为健康、不触发自愈。"""
    d = _discover(force=force)
    P = portal_set()
    probes = _probe_many(P)
    owned = _selftest_many(P)
    https = _http_many(P)
    hs = _hotspot_on()
    stats = {s["ip"]: s for s in _inst_stats()}
    out = []
    for ip in P:
        idx = next((a["idx"] for a in d["addrs"] if a["ip"] == ip), 0)
        alias = next((a["alias"] for a in d["addrs"] if a["ip"] == ip), "")
        clients = len(d["neighbors"].get(idx, []))
        st = stats.get(ip) or {}
        active_q = bool(st) and time.time() - st.get("t", 0) < 300
        dev = net_dev(idx)
        mine = bool(owned.get(ip))
        ics = (ip == DEFAULT_GW and hs and not mine)   # ICS 持有:正常上网为设计
        ans = probes.get(ip)
        if mine:
            dns, via = ("hijack-ok" if ans in P else "forwarded"), "instance"
        elif ans:
            dns, via = ("hijack-ok" if ans in P else "forwarded"), \
                       ("ics" if ics else "proxy")
        elif ip in d["port"]["53"] or d["port"]["wild53"]:
            dns, via = "timeout", ("ics" if ics else "proxy")
        else:
            dns, via = "no-dns", "none"
        healthy = ics or (dns == "hijack-ok") or (mine and dev in ("list", "pass"))
        out.append({"ip": ip, "if": idx, "alias": alias, "clients": clients,
                    "active": clients > 0 or active_q, "dns": dns, "via": via,
                    "proxy_pid": d["port"]["53"].get(ip, ""),
                    "http": https.get(ip, 0), "q": st.get("q", 0), "ans": ans or "",
                    "dev": dev, "healthy": healthy})
    return out



_RANK = {"hijack-ok": 3, "forwarded": 2, "timeout": 1, "no-dns": 1}


def probe(force=False):
    """聚合探测(看门狗契约:逐网取最优;无网时 vacuous-ok)。
    ok = 无网且链路开启,或所有网络 healthy。"""
    nets = networks(force=force)
    best = None
    for n in nets:
        if best is None or _RANK.get(n["dns"], 0) > _RANK.get(best["dns"], 0):
            best = n
    if not nets:
        dns, ans = ("hijack-ok" if _dns_on else "no-dhcp"), ""
    else:
        dns = best["dns"]
        if dns == "no-dns":
            dns = "timeout"
        ans = best["ans"]
    ok = (not nets and _dns_on) or all(n["healthy"] for n in nets)
    return {"go_ip": best["ip"] if best else None, "hotspot": _hotspot_on(),
            "dns": dns, "dns_ans": ans, "ok": ok,
            "portal_ip": (portal_ips() or [DEFAULT_GW])[0],
            "portal_ips": portal_ips(), "networks": nets, "mech": dict(_mech)}


def running():
    p = probe()
    return _dns_on and (p.get("ok") or p["dns"] == "hijack-ok")


_PS_HOTSPOT = ("try{$p=[Windows.Networking.Connectivity.NetworkInformation,"
               "Windows.Networking.Connectivity,ContentType=WindowsRuntime]::"
               "GetInternetConnectionProfile();if($p){$m=[Windows.Networking."
               "NetworkOperators.NetworkOperatorTetheringManager,Windows."
               "Networking.NetworkOperators,ContentType=WindowsRuntime]::"
               "CreateFromConnectionProfile($p);$m.TetheringOperationalState."
               "ToString()}}catch{}")


def _hs_update():
    v = _hs["v"]
    try:
        out = _run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                    _PS_HOTSPOT], timeout=10).stdout
        v = b"On" in out
    except Exception:
        pass
    with _hs_lock:
        _hs["t"], _hs["v"], _hs["busy"] = time.time(), v, False


def _hotspot_on():
    """移动热点状态:5s 缓存;过期只触发后台刷新、立即返回旧值。"""
    with _hs_lock:
        fresh = time.time() - _hs["t"] < 5
        v, busy = _hs["v"], _hs["busy"]
        start = (not fresh) and (not busy)
        if start:
            _hs["busy"] = True
    if start:
        threading.Thread(target=_hs_update, daemon=True).start()
    return v


# ------------------------------------------------------------
# L5 weakhost / L6 防火墙 / L10
# ------------------------------------------------------------
def _weak_sync():
    """客户端侧接口逐个开 weakhost(幂等;热点重建复位后自动重应用)。"""
    d = _discover()
    if not d["weak"]:
        return
    cif = _client_ifs(d) | {a["idx"] for a in d["addrs"] if a["ip"] == DEFAULT_GW}
    for idx in cif:
        if d["weak"].get(idx) == (True, True):
            continue
        alias = next((a["alias"] for a in d["addrs"] if a["idx"] == idx), "")
        try:
            _ps("$ErrorActionPreference='Stop'; Set-NetIPInterface "
                "-InterfaceIndex %d -WeakHostReceive Enabled -WeakHostSend "
                "Enabled" % idx, timeout=20)
        except Exception:
            try:
                _run(["netsh", "interface", "ipv4", "set", "interface", alias,
                      "weakhostreceive=enabled", "weakhostsend=enabled"], timeout=15)
            except Exception:
                continue
        if idx not in _mech["weak"]:
            _mech["weak"].append(idx)
            plog().info("weakhost 已启用 ifIndex=%d(%s)", idx, alias)


def _weak_clear():
    for idx in list(_mech["weak"]):
        try:
            _ps("$ErrorActionPreference='SilentlyContinue'; Set-NetIPInterface "
                "-InterfaceIndex %d -WeakHostReceive Disabled -WeakHostSend "
                "Disabled" % idx, timeout=15)
        except Exception:
            pass
    _mech["weak"] = []


def _fw_clear():
    global _last_fw
    try:
        _ps("Get-NetFirewallRule -DisplayName 'Relay*' -ErrorAction "
            "SilentlyContinue | Remove-NetFirewallRule", timeout=20)
    except Exception:
        pass
    for name in _LEGACY_FW:
        try:
            _run(["netsh", "advfirewall", "firewall", "delete", "rule", "name=" + name],
                 timeout=10)
        except Exception:
            pass
    _mech["fw"] = 0
    _last_fw = None


def _fw_sync(ips=None):
    """仅 per-address 规则;地址集未变则跳过(指纹含 L10 开关状态)。"""
    global _last_fw
    ips = ips if ips is not None else portal_set()
    key = tuple(sorted(ips)) + (("K",) if _kill_on() else ())
    if key == _last_fw:
        return
    _fw_clear()
    for ip in ips:
        for proto, port in (("UDP", 53), ("TCP", 53), ("TCP", 80)):
            try:
                _run(["netsh", "advfirewall", "firewall", "add", "rule",
                      "name=Relay %s %s %d" % (proto, ip, port), "dir=in",
                      "action=allow", "protocol=" + proto, "localport=%d" % port,
                      "localip=" + ip], timeout=10)
            except Exception:
                pass
    if _kill_on():
        _kill_apply()
    _last_fw = key
    _mech["fw"] = len(ips) * 3


def _proxy_path():
    """厂商 DNS 代理进程映像路径(L10 阻断规则用);未识别返回 ""。
    排除:Relay 自身 PID 与自身解释器目录下的 python*.exe;
    Windows\\System32\\ 下的系统进程。"""
    d = _discover()
    me = str(os.getpid())
    own_dir = os.path.normcase(os.path.dirname(sys.executable or ""))
    cands = []
    for ip in portal_set():
        pid = d["port"]["53"].get(ip)
        if pid and pid != me:
            cands.append(pid)
    cands += [p for p in d["port"]["wild53"] if p != me]
    for pid in dict.fromkeys(cands):
        path = _proc_path(pid)
        if not path:
            continue
        low = os.path.normcase(path)
        if "\\windows\\system32\\" in low:
            continue
        if low.startswith(own_dir) and os.path.basename(low).startswith("python"):
            continue
        return path
    return ""


def _kill_apply():
    """L10:阻断厂商 DNS 代理进程全部出站(可逆,stop/shutdown 清除)。"""
    path = _proxy_path()
    if not path:
        plog().warning("L10:未识别厂商 DNS 代理进程路径,跳过阻断")
        _mech["kill"] = False
        return False
    ok = True
    try:
        _run(["netsh", "advfirewall", "firewall", "delete", "rule",
              "name=Relay BlockProxy"], timeout=10)
        _run(["netsh", "advfirewall", "firewall", "add", "rule",
              "name=Relay BlockProxy", "dir=out", "action=block",
              "program=" + path, "enable=yes"], timeout=10)
    except Exception:
        ok = False
    _mech["kill"] = ok
    plog().info("L10 已应用:阻断厂商 DNS 代理 %s", path)
    return ok


# ------------------------------------------------------------
# L7 主机 DNS:一律不动;只清旧版残留(机制B 快照 / ps1 NRPT)
# ------------------------------------------------------------
def _ensure_dns_server():
    try:
        from . import dns_server
        if not dns_server.instance_stats():
            dns_server.start()
            time.sleep(0.5)
    except Exception:
        plog().exception("DNS 服务预启动失败")


def _snapshot_ok():
    try:
        with open(PY_DNS_SNAP, "r", encoding="utf-8") as f:
            d = json.load(f)
        return isinstance(d, list) and len(d) > 0
    except Exception:
        return False


def _direct_dns_restore():
    """旧版机制B 快照还原(本版唯一的 DNS 改动路径,且只在存在旧快照时执行):
    DHCP 网卡/污染项 → Reset;静态网卡 → 回写原服务器。无快照 → 不动。"""
    if not _snapshot_ok():
        _mech["direct"] = False
        return
    try:
        with open(PY_DNS_SNAP, "r", encoding="utf-8") as f:
            entries = json.load(f)
    except Exception:
        entries = []
    for it in entries:
        idx = int(it.get("idx") or 0)
        srv = it.get("servers") or []
        if idx <= 0:
            continue
        try:
            if it.get("dhcp") or not srv or srv == ["127.0.0.1"]:
                _ps("Set-DnsClientServerAddress -InterfaceIndex %d "
                    "-ResetServerAddresses -ErrorAction SilentlyContinue" % idx)
            else:
                _ps("Set-DnsClientServerAddress -InterfaceIndex %d "
                    "-ServerAddresses %s -ErrorAction SilentlyContinue"
                    % (idx, ",".join("'%s'" % s for s in srv)))
        except Exception:
            pass
    for p in (PY_DNS_SNAP, PY_DNS_SNAP + ".tmp"):
        try:
            os.remove(p)
        except Exception:
            pass
    _mech["direct"] = False
    plog().info("旧版机制B:网卡 DNS 已按快照还原")


def _host_dns_guard():
    """教师机所有网卡 DNS 一律不动。仅两种残留处理:
    (1) 有旧版机制B 快照 → 按快照还原一次;
    (2) 网卡仍指向 127.0.0.1 且无快照(如静态配置/旧快照已删)→ 只记录取证并告警,
        交管理员在系统里改回(wfd 不猜原始服务器)。
    返回仍指向本机的 ifIndex 列表。"""
    d = _discover()
    bad = [idx for idx, srv in d["dns"].items()
           if idx > 0 and "127.0.0.1" in (srv or [])]
    if bad and _snapshot_ok():
        plog().warning("教师机网卡 %s DNS 仍指向本机(旧版劫持残留),按快照还原", bad)
        _direct_dns_restore()
        d = _discover(force=True)
        bad = [idx for idx, srv in d["dns"].items()
               if idx > 0 and "127.0.0.1" in (srv or [])]
    for idx in bad:
        _restore_events.append((time.time(), idx, ["127.0.0.1"]))
    return bad


# ------------------------------------------------------------
# L9 挂钩 / flap 处置 / 同步循环
# ------------------------------------------------------------
def _nettrace_trigger():
    """DIRECT 网络从无到有 → 自动抓包 30s(每地址每小时至多一次)。"""
    if not _auto_trace():
        return
    d = _discover()
    for ip in portal_set():
        if ip == DEFAULT_GW:
            continue
        active = (ip in d["port"]["53"] or
                  any(len(d["neighbors"].get(a["idx"], [])) > 0
                      for a in d["addrs"] if a["ip"] == ip))
        if not active or time.time() - _nt_seen.get(ip, 0) < 3600:
            continue
        _nt_seen[ip] = time.time()
        plog().info("DIRECT 网络 %s 出现,自动抓包 30s", ip)
        threading.Thread(target=lambda: _trace(30, "auto"), daemon=True).start()
        break


def _trace(secs, reason):
    try:
        from . import nettrace
        return nettrace.run(secs, reason)
    except Exception:
        plog().exception("NetTrace 执行失败")


def _flap_check():
    """厂商代理在 10min 内换 PID ≥3 次 → 释放该地址 60s 再收回。"""
    global _last_fw
    d = _discover()
    now = time.time()
    for ip in portal_set():
        pid = d["port"]["53"].get(ip, "")
        hist = _flap.setdefault(ip, deque(maxlen=10))
        if not hist or hist[-1][1] != pid:
            hist.append((now, pid))
        changes = sum(1 for i in range(1, len(hist))
                      if hist[i][1] != hist[i - 1][1] and now - hist[i - 1][0] < 600)
        if changes >= 3 and now >= _release.get(ip, 0):
            _release[ip] = now + 60
            plog().warning("厂商 DNS 代理在 %s 上频繁重启(%d 次/10min),"
                           "释放该地址 60s 后重新接管", ip, changes)
            try:
                from . import dns_server
                dns_server.stop_instance(ip)
            except Exception:
                pass
            _last_fw = None


def _desired_instances():
    now = time.time()
    return [ip for ip in portal_set() if now >= _release.get(ip, 0)]


def _sync_all(force=False, init=False):
    """L3/L5/L6/L7/L10 统一同步。整体守卫:任一步异常只记日志,下一轮重试。
    L7 在此仅为残留守卫,不改教师机网卡 DNS。"""
    if not _dns_on:
        return
    try:
        if force:
            _discover(force=True)
        _ensure_dns_server()
        desired = _desired_instances()
        from . import dns_server
        for s in dns_server.sync_instances(desired):
            if s["err"]:
                plog().warning("DNS 实例 %s 错误:%s", s["ip"], s["err"])
        live = {s["ip"] for s in dns_server.instance_stats() if s["udp"] or s["tcp"]}
        for ip in desired:
            if ip in live and not dns_server.selftest(ip):
                plog().warning("DNS 实例 %s 所有权丢失,重绑", ip)
                dns_server.stop_instance(ip)
                dns_server.sync_instances(desired)
        _weak_sync()
        _fw_sync(desired)
        _host_dns_guard()
        _flap_check()
        _nettrace_trigger()
    except Exception:
        plog().exception("同步流程异常(下一轮重试)")


def _sync_loop():
    """10s 同步 + 快速健康检查(活跃网络连续 3 轮不健康 → 限速 heal)。"""
    while True:
        time.sleep(10)
        try:
            _sync_all()
            bad = [n for n in networks() if n["active"] and not n["healthy"]]
            _health["fail"] = _health["fail"] + 1 if bad else 0
            if _health["fail"] >= 3 and time.time() - _health["last"] >= 60:
                _health["last"] = time.time()
                plog().warning("快速检查:%d 个活跃网络不健康,自愈", len(bad))
                heal()
        except Exception:
            plog().exception("同步循环异常")


def _ensure_threads():
    if not _threads[0]:
        _threads[0] = True
        threading.Thread(target=_sync_loop, daemon=True).start()


# ------------------------------------------------------------
# 预检 / 承载服务
# ------------------------------------------------------------
def _sc_state(name):
    """原生 sc query → STATE 码;不存在/失败 → None。"""
    try:
        r = _run(["sc", "query", name], timeout=8)
        if r.returncode != 0:
            return None
        txt = r.stdout.decode("gbk", "ignore")
    except Exception:
        return None
    m = re.search(r"STATE\s*:\s*(\d+)", txt)
    return int(m.group(1)) if m else None


def _carrier_status(force=False):
    """承载服务状态:先 sc query 默认名;不存在且未显式配置时才退回 CIM 通配(慢)。"""
    if not force and time.time() - _carrier["t"] < 30:
        return _carrier
    svc = (getattr(config, "RELY_SERVICE", "") or "").strip()
    name = svc or CARRIER_EXACT
    state = _sc_state(name)
    if state is not None or svc:
        _carrier.update(t=time.time(), name=name, running=(state == 4), start="")
        return _carrier
    try:
        raw = _ps("Get-CimInstance Win32_Service | Where-Object "
                  "{Name -like '*SoftAP*' -or Name -like 'ExceedShare*'} | "
                  "Select-Object -First 1 Name,State,StartMode | "
                  "ConvertTo-Json -Compress", timeout=25)
        d = json.loads(raw) if raw.strip() else {}
        if not isinstance(d, dict):
            d = {}
        _carrier.update(t=time.time(), name=d.get("Name", ""),
                        running=str(d.get("State", "")) == "Running",
                        start=str(d.get("StartMode", "")))
    except Exception:
        _carrier["t"] = time.time()
    return _carrier


def preflight(force=False):
    """启动预检:隐性依赖显性化(60s 缓存,页面访问不触发慢查询)。"""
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
    rows.append(("管理员权限", admin,
                 "OK" if admin else "缺失:防火墙/weakhost/raw 抓包都会失败(自启请用 /RL HIGHEST)"))
    ok_ps = False
    if os.path.exists(PS1):
        try:
            b = open(PS1, "rb").read()
            ok_ps = all(x < 128 for x in b) and b"-RestoreDns" in b
        except Exception:
            pass
    rows.append(("wfd_go.ps1", ok_ps,
                 "OK(仅用于清旧版 NRPT 残留)" if ok_ps
                 else ("缺失(不影响本版,仅旧版残留需手动清理)" if not os.path.exists(PS1)
                       else "非纯ASCII/缺 -RestoreDns 入口")))
    d = _discover(force=force)
    me = str(os.getpid())
    for label in ("53", "67", "80"):
        foreign = [p for p in d["port"].get(label, {}).values() if p != me]
        if label == "53":
            foreign += [p for p in d["port"]["wild53"] if p != me]
        rows.append(("%s端口" % label, not foreign,
                     "OK" if not foreign else "外来监听 PID=%s" % ",".join(sorted(set(foreign)))))
    try:
        p = os.path.join(DIR_LOG, ".preflight")
        with open(p, "w") as f:
            f.write("ok")
        os.remove(p)
        rows.append(("快照目录可写", True, "OK"))
    except Exception as e:
        rows.append(("快照目录可写", False, str(e)[:60]))
    bad = [idx for idx, srv in d["dns"].items() if idx > 0 and "127.0.0.1" in (srv or [])]
    rows.append(("教师机网卡 DNS", not bad,
                 "OK(全部不动)" if not bad else
                 "ifIndex=%s 仍指向 127.0.0.1(旧版残留),启动后自动按快照还原或需手动改回" % bad))
    cs = _carrier_status(force=force)
    rows.append(("DIRECT 承载服务", cs["running"],
                 "%s 运行中" % cs["name"] if cs["running"]
                 else ("未运行:%s" % cs["name"] if cs["name"]
                       else "未识别(config.RELY_SERVICE 可指定)")))
    ips = portal_set()
    rows.append(("DIRECT 硬件", bool(ips),
                 "门户地址=%s" % ",".join(ips) if ips else "未发现客户端侧网络(仅热点路径可用)"))
    _PREF["rows"], _PREF["t"] = rows, time.time()
    return rows


def preflight_log():
    for n, ok, info in preflight():
        (plog().info if ok else plog().warning)("预检 %s:%s %s", n, "OK" if ok else "FAIL", info)


# ------------------------------------------------------------
# 启停 / 自愈
# ------------------------------------------------------------
def _apply_all(reason):
    """全量应用:DNS 预启动 → 清旧版残留(ps1 -RestoreDns、机制B 快照)→ 同步全量。
    不调用 -DnsTakeover,不改教师机任何网卡 DNS。任一失败只记录不中断。"""
    _ensure_dns_server()
    _mech["ps1"] = False
    if os.path.exists(PS1):
        _run_ps1(["-RestoreDns"], timeout=30)       # 只清旧版 NRPT/备份残留
    _direct_dns_restore()                            # 无旧快照 → 不动
    _sync_all(force=True, init=True)
    return True, ""


def _result(p, verb):
    if p.get("ok") or p["dns"] == "hijack-ok":
        devs = ",".join("%s=%s" % (n["ip"], n["dev"]) for n in p["networks"])
        plog().info("DIRECT 链路就绪 GO_IP=%s mech=%s 策略[%s]", p["go_ip"], _mech, devs)
        return True, "已运行"
    if p["dns"] == "forwarded":
        plog().warning("DIRECT 链路部分就绪:DNS 转发")
        return True, "部分就绪(DNS 转发)"
    plog().warning("DIRECT 链路%s后未就绪:DNS=%s(同步循环/看门狗自动重试)", verb, p["dns"])
    return True, "启动中(客户端网络尚未就绪)"


def start():
    global _dns_on
    with _lock:
        if _dns_on:
            p = probe(force=True)
            if p.get("ok") or p["dns"] == "hijack-ok":
                return True, "已运行"
            _sync_all(force=True)
            return _result(probe(force=True), "漂移重应用")
        preflight_log()
        _ensure_threads()
        _dns_on = True
        _apply_all("启动")
        p = probe(force=True)
        db.set_setting("relay_wfd_on", "1")
        return _result(p, "启动")


def stop():
    """停止链路:残留还原(无则不动)+ 实例回收(保留 127.0.0.1)+ 防火墙/weakhost 清理。"""
    global _dns_on
    with _lock:
        try:
            if os.path.exists(PS1):
                _run_ps1(["-RestoreDns"], timeout=30)
        except Exception:
            pass
        _direct_dns_restore()
        try:
            from . import dns_server
            if dns_server.instance_stats():
                dns_server.sync_instances([])
        except Exception:
            pass
        _fw_clear()
        _weak_clear()
        _mech.update(ps1=False, direct=False, kill=False, fw=0)
        _dns_on = False
        db.set_setting("relay_wfd_on", "0")
        plog().info("DIRECT 链路已停止(教师机网卡 DNS 未被改动;实例/防火墙/weakhost 已清理)")
        return True, "已停止"


def heal():
    """看门狗契约:活跃且不健康 → False;否则 True。list/pass 网络回真实 IP 属健康。"""
    global _dns_on
    with _lock:
        if not _dns_on:
            return start()
        _sync_all(force=True)
        bad = [n for n in networks() if n["active"] and not n["healthy"]]
        if not bad:
            return True, "自愈完成(各网络按策略工作)"
        plog().warning("自愈后仍有 %d 个活跃网络不健康:%s", len(bad),
                       ",".join("%s=%s/%s" % (n["ip"], n["dev"], n["dns"]) for n in bad))
        return False, "自愈后 %s DNS=%s(看门狗将按退避重试)" % (bad[0]["ip"], bad[0]["dns"])


def shutdown():
    global _dns_on
    with _lock:
        if _dns_on:
            try:
                if os.path.exists(PS1):
                    _run_ps1(["-RestoreDns"], timeout=20)
            except Exception:
                pass
            _direct_dns_restore()
            try:
                from . import dns_server
                if dns_server.instance_stats():
                    dns_server.sync_instances([])
            except Exception:
                pass
            _fw_clear()
            _weak_clear()
            _dns_on = False
            plog().info("退出:网络改动已清理(教师机网卡 DNS 未被改动)")


def cleanup_if_disabled():
    """启动清理(wfd 已关):清旧版残留 + 防火墙/weakhost 清理。"""
    if db.get_setting("relay_wfd_on", "0") == "1":
        return
    residue = os.path.exists(PS1_BACKUP) or _snapshot_ok()
    if residue:
        plog().info("检测到旧版 DNS 劫持残留(wfd 已关闭),自动还原")
        ok = False
        if os.path.exists(PS1):
            ok, _ = _run_ps1(["-RestoreDns"], timeout=30)
        if residue and not ok and os.path.exists(PS1):
            _run_ps1(["-ResetDns"], timeout=30)
        _direct_dns_restore()
    try:
        from . import dns_server
        if dns_server.instance_stats():
            dns_server.sync_instances([])
    except Exception:
        pass
    _fw_clear()
    _weak_clear()


def clean_address(ip, idx):
    """管理页"清理残留地址"(如早期实验的 192.168.0.1)。"""
    if not re.match(r"^(\d{1,3}\.){3}\d{1,3}$", ip or "") or \
            not str(idx).isdigit():
        return False, "参数无效"
    try:
        _ps("$ErrorActionPreference='Stop'; Remove-NetIPAddress -IPAddress "
            "'%s' -InterfaceIndex %d -Confirm:$false" % (ip, int(idx)), timeout=20)
        plog().info("已清理残留地址 %s(ifIndex=%s)", ip, idx)
        return True, "已清理 %s" % ip
    except Exception as e:
        return False, "清理失败:%s" % str(e)[:100]


def diag():
    _run_ps1(["-Diag"], timeout=120)
    try:
        with open(DIAG_FILE, "r", encoding="utf-8", errors="ignore") as f:
            return f.read()
    except Exception:
        return "(诊断文件读取失败)"


def _trace_list():
    try:
        from . import nettrace
        return {"last": nettrace.last(), "list": nettrace.zlist()}
    except Exception:
        return {"last": {}, "list": []}


def status():
    """管理页状态(键名与 admin.py 一致;本版新增 adapters)。整体不抛异常。"""
    p = probe()
    nets = p["networks"]
    if _dns_on and (p.get("ok") or p["dns"] == "hijack-ok"):
        st = "running"
    elif _dns_on and nets:
        st = "partial"
    else:
        st = "stopped"
    d = _discover()
    cif = _client_ifs(d)
    P = set(portal_set())
    extras = [{"ip": a["ip"], "if": a["idx"], "alias": a["alias"]} for a in d["addrs"]
              if a["idx"] in cif and a["ip"] not in P
              and not a["ip"].startswith(("127.", "169.254."))]
    adapters = adapters_info()
    alerts = ["%s:%s" % (n, info) for n, ok, info in preflight()
              if not ok and n in ("管理员权限", "80端口", "快照目录可写", "教师机网卡 DNS")]
    for a in adapters:
        if "127.0.0.1" in a["dns"]:
            alerts.append("教师机网卡 %s(ifIndex=%d) DNS 指向本机:请在系统里改回自动获取"
                          % (a["alias"], a["idx"]))
    for n in nets:
        if n["active"] and not n["healthy"]:
            alerts.append("网络 %s[%s] DNS=%s(路径 %s)" % (n["ip"], n["dev"], n["dns"], n["via"]))
            if n["via"] == "proxy" and n["dns"] != "hijack-ok":
                alerts.append("%s 由厂商代理应答,可尝试 L10" % n["ip"])
    return {"run": st == "running", "state": st, "go_ip": p["go_ip"],
            "hotspot": p["hotspot"], "dns": p["dns"], "dns_ans": p["dns_ans"],
            "ok": p.get("ok", False),
            "portal_ip": p["portal_ip"], "portal_ips": p["portal_ips"],
            "networks": nets, "adapters": adapters, "mech": p["mech"],
            "alerts": alerts, "extras": extras,
            "kill": _kill_on(), "auto_trace": _auto_trace(),
            "carrier": {"name": _carrier["name"], "running": _carrier["running"]},
            "nettrace": _trace_list()}


def autostart_if_enabled():
    try:
        preflight_log()
    except Exception:
        plog().exception("预检失败(不影响启动)")
    _ensure_threads()
    if db.get_setting("relay_wfd_on", "0") == "1":
        try:
            ok, msg = start()
            plog().info("DIRECT 链路自启:%s(%s)", msg, ok)
        except Exception:
            plog().exception("DIRECT 链路自启失败(同步循环将自动重试)")
