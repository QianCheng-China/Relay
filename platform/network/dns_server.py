# -*- coding: utf-8 -*-
"""Relay DNS 劫持服务(逐地址多实例冗余版)。

结构:每个"门户地址"(wfd.portal_ips() 动态发现,如 192.168.153.254、
192.168.137.1)加 127.0.0.1 各起一个独立实例(UDP+TCP 53),绝不绑 0.0.0.0——
厂商代理的通配绑定与特定地址绑定可并存,查询按"最具体地址匹配"投递给我们。

关键机制:
  * 裸 socket 预检(不设 SO_REUSEADDR):被具体占用即跳过,30s 后重试补位
    (ICS 代理/厂商代理退出后自动接管)。
  * SELFTEST:向实例地址查询 relay.selftest,应答 A 记录 == 实例自身地址
    即"所有权成立";wfd 每 10s 验证,被抢回即重绑。
  * 实例计数:解析器在构造时注入自己的 entry 引用(与实例同生命周期),
    q/t 供 wfd.networks() 的"活跃"判定与 NetTrace 对比使用。
  * 多 A 应答:实例自身地址排第一(与查询方同网段,天然可达),其余为冗余。
  * AAAA/HTTPS 类型空应答,堵 IPv6/ECH 旁路。

对外契约(admin/status/wfd):
  dns_mode()/dns_log_snapshot()/start()/stop()
  sync_instances(desired) -> stats   selftest(ip) -> bool
  instance_stats() -> list           stop_instance(ip)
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
SELFTEST = "relay.selftest"      # 永本地应答:A 记录 = 实例自身地址(所有权证明)
_MAIN = "127.0.0.1"              # 主监听(ICS 代理与厂商代理的转发目标)
RETRY_SKIP = 30                   # 端口被占跳过的实例,重试间隔(秒)

_DEFAULT_WL = {
    "open.bigmodel.cn", "time.windows.com", "time.aliyun.com",
    "ntp.aliyun.com", "ntp.tencent.com", "cn.pool.ntp.org",
}

_instances = {}                     # ip -> entry
_skipped = set()                     # 已记录"跳过"的地址(避免日志刷屏)
_lock = threading.RLock()
_self_started = [False]
_log = deque(maxlen=120)
_log_lock = threading.Lock()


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


def dns_mode():
    m = db.get_setting("dns_mode", "hijack") or "hijack"
    return m if m in ("probe", "hijack", "pass") else "hijack"


def _portal_ips():
    """劫持目标集合:wfd.portal_ips()(缓存非阻塞)∪ 默认网关。"""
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
    """每个实例一个解析器。local=实例地址;entry=该实例的计数条目,
    构造时注入、与实例同生命周期(事后替换无效:DNSServer 只认构造时的对象)。"""

    def __init__(self, local, entry):
        BaseResolver.__init__(self)
        self.local = local
        self.entry = entry

    def resolve(self, request, handler):
        name = str(request.q.qname).lower().rstrip(".")
        self.entry["q"] += 1
        self.entry["t"] = _time.time()
        if name == SELFTEST:                       # 所有权探针:本地即时应答
            reply = request.reply()
            if request.q.qtype == QTYPE.A:
                reply.add_answer(RR(request.q.qname, QTYPE.A,
                                   rdata=A(self.local), ttl=0))
            return reply
        try:
            src = handler.client_address[0]
        except Exception:
            src = ""
        if _match(name, _whitelist()):
            hij = False
        elif _match(name, _hijack_list()):
            hij = True
        elif dns_mode() == "hijack":
            hij = True
        elif dns_mode() == "probe":
            hij = _match(name, _probe_hosts())
        else:
            hij = False
        _log_append(src, name, hij)
        if not hij:
            try:
                return DNSRecord.parse(_upstream(request.pack()))
            except Exception:
                return request.reply()
        reply = request.reply()
        if request.q.qtype == QTYPE.A:
            # L4:实例自身地址排第一(与查询方同网段同接口,天然可达)
            ips = _portal_ips()
            if self.local != _MAIN and self.local not in ips:
                ips = [self.local] + ips
            elif self.local != _MAIN:
                ips = [self.local] + [ip for ip in ips if ip != self.local]
            for ip in ips[:MAX_A]:
                reply.add_answer(RR(request.q.qname, QTYPE.A, rdata=A(ip), ttl=10))
        return reply                                 # 非 A(AAAA/HTTPS)空应答


def _pick(cls):
    if issubclass(cls, ThreadingMixIn):
        return cls
    return type("Threaded" + cls.__name__, (ThreadingMixIn, cls),
                {"daemon_threads": True})


def _can_bind(address, tcp):
    """裸 socket 预检,不设 SO_REUSEADDR:被具体占用即 False。"""
    s = socket.socket(socket.AF_INET,
                      socket.SOCK_STREAM if tcp else socket.SOCK_DGRAM)
    try:
        s.bind((address, DNS_PORT))
        return True
    except OSError:
        return False
    finally:
        s.close()


def _make(address, tcp, entry):
    """在 address 上建一个监听(UDP 或 TCP)。解析器直接持有 entry。"""
    if not _can_bind(address, tcp):
        return None, "port busy"
    try:
        d = DNSServer(_Resolver(address, entry), address=address, port=DNS_PORT,
                      tcp=tcp, server=_pick(TCPServer if tcp else UDPServer),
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
    """按期望地址集增删实例(幂等)。调用方应传入完整期望集(本函数只追加
    127.0.0.1,不会移除期望集内的地址)。被具体占用的条目每 RETRY_SKIP 秒重试。"""
    desired = [ip for ip in dict.fromkeys(list(desired) + [_MAIN])
               if ip and not ip.startswith("169.254")]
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
                del _instances[ip]                # 上次被占,到期重试
        for ip in desired:
            if ip in _instances:
                continue
            e = {"ip": ip, "udp": None, "tcp": None, "q": 0, "t": 0.0,
                 "born": now, "err": "", "self": None}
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
                plog().info("DNS 实例跳过 %s:53(被 ICS/厂商代理具体占用,每 %ds 重试)",
                            ip, RETRY_SKIP)
        return instance_stats()


def stop_instance(ip):
    with _lock:
        e = _instances.pop(ip, None)
        if e:
            _stop_entry(e)
            plog().info("DNS 实例已停止 %s:53", ip)
    _skipped.discard(ip)


def selftest(ip):
    """向 ip:53 发 SELFTEST,应答 A == ip 即所有权成立。"""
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
        return [{"ip": e["ip"], "q": e["q"], "t": e["t"],
                 "udp": bool(e["udp"]), "tcp": bool(e["tcp"]),
                 "err": e["err"]} for e in _instances.values()]


def _self_watch():
    """30s 自检:各实例所有权;丢失只告警,重绑由 wfd 同步循环执行。"""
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
    """主监听 127.0.0.1:53(幂等)。bootstrap 在 wfd.autostart 之后调用:
    只补主监听,绝不收缩 wfd 已建的其他实例。"""
    _ensure_self_watch()
    with _lock:
        m = _instances.get(_MAIN)
        if m and (m["udp"] or m["tcp"]):
            return 2
    keep = [s["ip"] for s in instance_stats()]
    stats = sync_instances(keep + [_MAIN])
    n = sum(1 for s in stats if s["ip"] == _MAIN and (s["udp"] or s["tcp"]))
    plog().info("DNS %s:%d %s(模式=%s)", _MAIN, DNS_PORT,
                "已启动" if n else "启动失败(53 端口被占,将重试)", dns_mode())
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
