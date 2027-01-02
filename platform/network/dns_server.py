# -*- coding: utf-8 -*-
"""Relay DNS 劫持服务(逐地址多实例冗余版,逐网络策略)。

结构:每个"门户地址"(wfd.portal_ips() 动态发现)加 127.0.0.1 各起一个独立实例(UDP+TCP 53),
绝不绑 0.0.0.0——厂商代理的通配绑定与特定地址绑定可并存,查询按"最具体地址匹配"投递给我们。

策略:
* 127.0.0.1 实例(_MAIN)固定"只劫持名单":管理页名单 ∪ 探测名单 ∪ 移动端门户探测域,
  再硬排除 Windows NCSI;其余转发。教师机网卡 DNS 不被改动。
* 门户地址实例按所在客户端侧网卡的管理页设置(wfd.net_dev_by_ip):
  hijack = 白名单外全部返回门户地址;list = 只劫持名单集;pass = 全部转发。
  取不到设置 → hijack(保守)。
* 白名单永不劫持;管理页名单在所有模式下恒劫持。
* 全局直通(dns_failopen=1):门户故障时所有实例、所有域名一律转发上游(管理页一键切换)。
* 多 A 应答:实例自身地址排第一;AAAA/HTTPS 空应答。

机制:
* 裸 socket 预检(不设 SO_REUSEADDR):被具体占用即跳过,RETRY_SKIP 秒后重试补位。
* SELFTEST:查询 relay.selftest,应答 A == 实例地址 即所有权成立。
* 实例计数 q/t 供 wfd.networks() 判活;域名/来源计数 stats_snapshot() 供管理页统计。

对外契约(wfd/admin/nettrace):
  instance_stats()/selftest(ip)/sync_instances(desired)/stop_instance(ip)
  start()/stop()/dns_log_snapshot()/stats_snapshot();dns_mode() 仅兼容保留。
"""
import socket
import threading
import time as _time
from collections import deque
from dnslib import A, DNSRecord, QTYPE, RR
from dnslib.server import BaseResolver, DNSServer, DNSLogger, TCPServer, UDPServer
from socketserver import ThreadingMixIn
from .. import db, config
from ..logsetup import main as plog

DNS_PORT = 53
MAX_A = 4
SELFTEST = "relay.selftest"
_MAIN = "127.0.0.1"
RETRY_SKIP = 30
_DEFAULT_WL = {
    "open.bigmodel.cn", "time.windows.com", "time.aliyun.com", "ntp.aliyun.com",
    "ntp.tencent.com", "cn.pool.ntp.org",
}
_NCSI = {"www.msftconnecttest.com", "dns.msftncs.com", "www.msftncsi.com"}
_MOBILE_CP = {
    "connectivitycheck.gstatic.com", "connectivitycheck.android.com",
    "connectivitycheck.platform.hicloud.com", "connectivitycheck.ipv6.samsung.com",
    "connectivitycheck.samsung.com", "connect.rom.miui.com", "captive.apple.com",
}
_instances = {}
_skipped = set()
_lock = threading.RLock()
_self_started = [False]
_log = deque(maxlen=120)
_log_lock = threading.Lock()
_domains = {}
_clients = {}
_stats_lock = threading.Lock()


def _whitelist():
    wl = set(_DEFAULT_WL)
    try:
        cw = getattr(config, "outbound_whitelist", None)
        if cw:
            wl |= set(cw)
    except Exception:
        pass
    return wl


def _hijack_list():
    raw = db.get_setting("hijack_domains", "") or ""
    return {ln.strip().lower() for ln in raw.splitlines() if ln.strip()}


def _probe_hosts():
    try:
        ph = getattr(config, "PROBE_HOSTS", None)
        if ph:
            return set(ph)
    except Exception:
        pass
    return set()


def _list_set():
    return _hijack_list() | _probe_hosts() | _MOBILE_CP


def _host_hijack():
    return _list_set() - _NCSI


def _failopen():
    """全局直通:门户故障时所有实例一律转发上游。"""
    try:
        return db.get_setting("dns_failopen", "0") == "1"
    except Exception:
        return False


def dev_of(local):
    if local == _MAIN:
        return "list"
    try:
        from . import wfd
        return wfd.net_dev_by_ip(local) or "hijack"
    except Exception:
        return "hijack"


def dns_mode():
    return "pernet"


def _portal_ips():
    ips = []
    try:
        from . import wfd
        for ip in wfd.portal_ips():
            if ip and ip not in ips and not ip.startswith("169.254"):
                ips.append(ip)
    except Exception:
        pass
    if not ips:
        ips.append("192.168.137.1")
    return ips[:MAX_A]


def _match(name, names):
    for w in names:
        if name == w or name.endswith("." + w):
            return True
    return False


def _log_append(src, name, hij):
    with _log_lock:
        _log.append((_time.time(), src, name, hij))


def _stat_bump(src, name, hij):
    """域名/来源计数;定容,超限时裁掉最低频的一半。"""
    with _stats_lock:
        d = _domains.setdefault(name, [0, 0])
        d[0] += 1
        d[1] += 1 if hij else 0
        c = _clients.setdefault(src or "?", [0, 0])
        c[0] += 1
        c[1] += 1 if hij else 0
        if len(_domains) > 1000:
            for k, _v in sorted(_domains.items(), key=lambda x: x[1][0])[:500]:
                del _domains[k]
        if len(_clients) > 500:
            for k, _v in sorted(_clients.items(), key=lambda x: x[1][0])[:250]:
                del _clients[k]


def stats_snapshot():
    """管理页统计:域名/来源各按查询数降序前 15 → [(名称, 查询, 劫持)]。"""
    with _stats_lock:
        dom = sorted(_domains.items(), key=lambda x: -x[1][0])[:15]
        cli = sorted(_clients.items(), key=lambda x: -x[1][0])[:15]
    return {"domains": [(k, v[0], v[1]) for k, v in dom],
            "clients": [(k, v[0], v[1]) for k, v in cli]}


def dns_log_snapshot():
    with _log_lock:
        return list(_log)


def _upstream(data):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(5)
    try:
        s.sendto(data, (getattr(config, "DNS_UPSTREAM", "223.5.5.5"), DNS_PORT))
        return s.recvfrom(4096)[0]
    finally:
        s.close()


class _Resolver(BaseResolver):
    def __init__(self, local, entry):
        BaseResolver.__init__(self)
        self.local = local
        self.entry = entry

    def resolve(self, request, handler):
        name = str(request.q.qname).lower().rstrip(".")
        self.entry["q"] += 1
        self.entry["t"] = _time.time()
        if name == SELFTEST:
            reply = request.reply()
            if request.q.qtype == QTYPE.A:
                reply.add_answer(RR(request.q.qname, QTYPE.A, rdata=A(self.local), ttl=0))
            return reply
        try:
            src = handler.client_address[0]
        except Exception:
            src = ""
        if _match(name, _whitelist()):
            hij = False
        elif self.local == _MAIN:
            hij = _match(name, _host_hijack())
        else:
            dev = dev_of(self.local)
            if _match(name, _hijack_list()):
                hij = True
            elif dev == "hijack":
                hij = True
            elif dev == "list":
                hij = _match(name, _list_set())
            else:
                hij = False
        if hij and _failopen():
            hij = False
        _log_append(src, name, hij)
        _stat_bump(src, name, hij)
        if not hij:
            try:
                return DNSRecord.parse(_upstream(request.pack()))
            except Exception:
                return request.reply()
        reply = request.reply()
        if request.q.qtype == QTYPE.A:
            ips = _portal_ips()
            if self.local != _MAIN and self.local not in ips:
                ips = [self.local] + ips
            elif self.local != _MAIN:
                ips = [self.local] + [ip for ip in ips if ip != self.local]
            for ip in ips[:MAX_A]:
                reply.add_answer(RR(request.q.qname, QTYPE.A, rdata=A(ip), ttl=10))
        return reply


def _pick(cls):
    if issubclass(cls, ThreadingMixIn):
        return cls
    return type("Threaded" + cls.__name__, (ThreadingMixIn, cls), {"daemon_threads": True})


def _can_bind(address, tcp):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM if tcp else socket.SOCK_DGRAM)
    try:
        s.bind((address, DNS_PORT))
        return True
    except OSError:
        return False
    finally:
        s.close()


def _make(address, tcp, entry):
    if not _can_bind(address, tcp):
        return None, "port busy"
    try:
        d = DNSServer(_Resolver(address, entry), address=address, port=DNS_PORT, tcp=tcp,
                      server=_pick(TCPServer if tcp else UDPServer),
                      logger=DNSLogger("-request,-reply,-truncated"))
        threading.Thread(target=d.start, daemon=True).start()
        return d, ""
    except Exception as e:
        return None, str(e)[:80]


def _stop_entry(e):
    for k in ("udp", "tcp"):
        try:
            (e.get(k) or {}).stop()
        except Exception:
            pass


def sync_instances(desired):
    desired = [ip for ip in dict.fromkeys(list(desired) + [_MAIN]) if ip and not ip.startswith("169.254")]
    now = _time.time()
    with _lock:
        for ip in list(_instances):
            e = _instances[ip]
            if ip not in desired:
                _stop_entry(e)
                del _instances[ip]
                _skipped.discard(ip)
                plog().info("DNS 实例已回收 %s:53", ip)
            elif not (e["udp"] or e["tcp"]) and now - e["born"] >= RETRY_SKIP:
                del _instances[ip]
        for ip in desired:
            if ip in _instances:
                continue
            e = {"ip": ip, "udp": None, "tcp": None, "q": 0, "t": 0.0, "born": now, "err": "", "self": None}
            for tcp in (False, True):
                srv, err = _make(ip, tcp, e)
                if srv:
                    e["tcp" if tcp else "udp"] = srv
                elif err and err != "port busy":
                    e["err"] = err
            _instances[ip] = e
            if e["udp"] or e["tcp"]:
                plog().info("DNS 实例%s %s:53(UDP%s TCP%s)",
                            "补位成功" if ip in _skipped else "已就位", ip,
                            "+" if e["udp"] else "-", "+" if e["tcp"] else "-")
                _skipped.discard(ip)
            elif ip not in _skipped:
                _skipped.add(ip)
                plog().info("DNS 实例跳过 %s:53(被 ICS/厂商代理具体占用,每 %ds 重试)", ip, RETRY_SKIP)
    return instance_stats()


def stop_instance(ip):
    with _lock:
        e = _instances.pop(ip, None)
        if e:
            _stop_entry(e)
            plog().info("DNS 实例已停止 %s:53", ip)
        _skipped.discard(ip)


def selftest(ip):
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(1.0)
        try:
            s.sendto(DNSRecord.question(SELFTEST, "A").pack(), (ip, DNS_PORT))
            resp, _ = s.recvfrom(4096)
        finally:
            s.close()
        r = DNSRecord.parse(resp)
        for rr in r.rr:
            if rr.rtype == QTYPE.A and str(rr.rdata) == ip:
                return True
    except Exception:
        pass
    return False


def instance_stats():
    with _lock:
        return [{"ip": e["ip"], "q": e["q"], "t": e["t"], "udp": bool(e["udp"]),
                 "tcp": bool(e["tcp"]), "err": e["err"]} for e in _instances.values()]


def _self_watch():
    while True:
        _time.sleep(30)
        try:
            for e in list(_instances.values()):
                if not (e["udp"] or e["tcp"]):
                    continue
                e["self"] = selftest(e["ip"])
                if not e["self"]:
                    plog().warning("DNS 实例所有权异常 %s:53(可能被抢回)", e["ip"])
        except Exception:
            plog().exception("DNS 自检异常")


def _ensure_self_watch():
    if not _self_started[0]:
        _self_started[0] = True
        threading.Thread(target=_self_watch, daemon=True).start()


def start():
    """主监听 127.0.0.1:53(幂等);不收缩 wfd 已建的其他实例。"""
    _ensure_self_watch()
    with _lock:
        m = _instances.get(_MAIN)
        if m and (m["udp"] or m["tcp"]):
            return 2
    keep = [s["ip"] for s in instance_stats()]
    stats = sync_instances(keep + [_MAIN])
    n = sum(1 for s in stats if s["ip"] == _MAIN and (s["udp"] or s["tcp"]))
    plog().info("DNS %s:%d %s(策略=只劫持名单)", _MAIN, DNS_PORT,
                "已启动" if n else "启动失败(53 端口被占,将重试)")
    return n


def stop():
    with _lock:
        for ip in list(_instances):
            e = _instances.pop(ip)
            _stop_entry(e)
        _skipped.clear()


start_dns = start
stop_dns = stop
main = start
