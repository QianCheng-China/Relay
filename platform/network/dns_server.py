# -*- coding: utf-8 -*-
"""Relay DNS 劫持服务(冗余应答 + 冗余监听 + 自检)。

与 admin.py(/admin/dns) 的接口约定(必须一致):
    dns_mode() -> "probe"|"hijack"|"pass";dns_log_snapshot();
    start()/stop();新增 bind_extra(ip)/unbind_extra(ip)/stop_extra()(wfd R4 调用)。

R1 多 A 应答:劫持时返回 ≤4 条 A 记录(wfd.portal_ips():已验证候选优先),
    客户端按序尝试——不再依赖"探测出唯一正确 IP"。AAAA/HTTPS 空应答,堵旁路。
R4 冗余监听:127.0.0.1:53 主监听 + 候选 GO IP:53 直接监听;绑定前用
    不带 SO_REUSEADDR 的裸 socket 预检,端口被占(ICS 代理在位)即返回 False。
自检线程:30s 向 127.0.0.1:53 发 relay.selftest 探针(解析器本地即时应答、
    不记日志、不受模式影响),无应答则重启主监听。
    注意:dnslib stop() 不保证立刻释放端口,重启期间新旧线程可能短暂并存,
    仅在自愈路径触发,可接受。

域名优先级(实时读库):出站白名单永远转发 → 管理页劫持名单永远劫持
→ 其余按 dns_mode。接管后教师机自身解析也走本模块,AI/NTP 必须在白名单。
"""
import socket
import threading
import time as _time
from collections import deque

from dnslib import A, DNSRecord, QTYPE, RR
from dnslib.server import BaseResolver, DNSServer, DNSLogger, TCPServer, UDPServer
from socketserver import ThreadingMixIn

from .. import db
from .. import config
from ..logsetup import main as plog

DNS_BIND = "127.0.0.1"     # 主监听(ICS 代理转发目标);勿改 0.0.0.0
DNS_PORT = 53
DNS_UPSTREAM = "223.5.5.5"
PORTAL_IP_DEFAULT = "192.168.137.1"
MAX_A = 4
SELFTEST = "relay.selftest"  # 自检探针域名(永劫持、不记日志)

_DEFAULT_WL = {
    "open.bigmodel.cn", "time.windows.com", "time.aliyun.com",
    "ntp.aliyun.com", "ntp.tencent.com", "cn.pool.ntp.org",
}

_servers = []       # 主监听 [{"ip","tcp","srv"}]
_extra = []         # R4 冗余监听 [{"ip","tcp","srv"}]
_start_lock = threading.Lock()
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
    """R1 劫持目标集合:wfd 候选集(缓存,非阻塞)∪ 管理页覆盖 ∪ 默认网关。"""
    ips = []
    try:
        from . import wfd
        for ip in wfd.portal_ips():
            if ip and ip not in ips:
                ips.append(ip)
    except Exception:
        pass
    try:
        v = db.get_setting("relay_portal_ip", "").strip()
        if v and not v.startswith("169.254") and v not in ips:
            ips.append(v)
    except Exception:
        pass
    if PORTAL_IP_DEFAULT not in ips:
        ips.append(PORTAL_IP_DEFAULT)
    return ips[:MAX_A]


def _portal_ip():
    """兼容旧接口:集合首选。"""
    return _portal_ips()[0]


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
        s.sendto(data, (DNS_UPSTREAM, 53))
        return s.recvfrom(4096)[0]
    finally:
        s.close()


class _Resolver(BaseResolver):
    def resolve(self, request, handler):
        name = str(request.q.qname).lower().rstrip(".")
        if name == SELFTEST:                 # 自检探针:本地即时应答,不记日志
            reply = request.reply()
            if request.q.qtype == QTYPE.A:
                reply.add_answer(RR(request.q.qname, QTYPE.A, rdata=A("127.0.0.1"), ttl=0))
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
            for ip in _portal_ips():          # R1:多 A 冗余应答
                reply.add_answer(RR(request.q.qname, QTYPE.A, rdata=A(ip), ttl=10))
        return reply                           # 非 A(AAAA/HTTPS)空应答


def _pick(cls):
    if issubclass(cls, ThreadingMixIn):
        return cls
    return type("Threaded" + cls.__name__, (ThreadingMixIn, cls),
                {"daemon_threads": True})


def _can_bind(address, tcp):
    """裸 socket 预检(不设 SO_REUSEADDR):被占即 False。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM if tcp else socket.SOCK_DGRAM)
    try:
        s.bind((address, DNS_PORT))
        return True
    except OSError:
        return False
    finally:
        s.close()


def _make(address, tcp, precheck=True):
    """在 address 上建一个监听(UDP 或 TCP),返回 server 或 None。"""
    if precheck and not _can_bind(address, tcp):
        return None
    try:
        d = DNSServer(_Resolver(), address=address, port=DNS_PORT, tcp=tcp,
                      server=_pick(TCPServer if tcp else UDPServer),
                      logger=DNSLogger("-request,-reply,-truncated"))
        threading.Thread(target=d.start, daemon=True).start()
        return d
    except Exception as e:
        plog().warning("DNS 监听 %s/%s 创建失败:%s", address,
                       "TCP" if tcp else "UDP", str(e)[:100])
        return None


def _restart_main():
    """重启主监听(stop 旧 → 不预检直接重建:旧 socket 可能尚未释放)。"""
    with _start_lock:
        while _servers:
            e = _servers.pop()
            try:
                e["srv"].stop()
            except Exception:
                pass
        _time.sleep(0.3)
        for tcp in (False, True):
            d = _make(DNS_BIND, tcp, precheck=False)
            if d:
                _servers.append({"ip": DNS_BIND, "tcp": tcp, "srv": d})
        if _servers:
            plog().info("DNS 主监听已重启(%d 路)", len(_servers))


def _self_watch():
    """30s 自检:127.0.0.1:53 对探针无应答 → 重启主监听。"""
    while True:
        _time.sleep(30)
        try:
            if not _servers:
                continue
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(2)
            try:
                s.sendto(DNSRecord.question(SELFTEST, "A").pack(), (DNS_BIND, DNS_PORT))
                s.recvfrom(4096)
            finally:
                s.close()
        except Exception:
            plog().warning("DNS 自检无应答,重启主监听")
            try:
                _restart_main()
            except Exception:
                plog().exception("DNS 主监听重启失败")


def _ensure_self_watch():
    if not _self_started[0]:
        _self_started[0] = True
        threading.Thread(target=_self_watch, daemon=True).start()


def start():
    """主监听 127.0.0.1:53(幂等)。"""
    _ensure_self_watch()
    with _start_lock:
        if _servers:
            return 2
        for tcp in (False, True):
            d = _make(DNS_BIND, tcp)
            if d:
                _servers.append({"ip": DNS_BIND, "tcp": tcp, "srv": d})
        if _servers:
            plog().info("DNS %s:%d 已启动(%d 路),模式=%s,劫持目标=%s",
                        DNS_BIND, DNS_PORT, len(_servers), dns_mode(), _portal_ips())
        else:
            plog().error("DNS 启动失败(53 端口被占?)")
        return len(_servers)


def bind_extra(ip):
    """R4:在候选 GO IP 上直接监听 53。成功 True;端口被占(ICS 代理在位)False。"""
    with _start_lock:
        if any(e["ip"] == ip for e in _extra):
            return True
        made = False
        for tcp in (False, True):
            d = _make(ip, tcp)
            if d:
                _extra.append({"ip": ip, "tcp": tcp, "srv": d})
                made = True
        return made


def unbind_extra(ip):
    with _start_lock:
        rest = []
        for e in _extra:
            if e["ip"] == ip:
                try:
                    e["srv"].stop()
                except Exception:
                    pass
            else:
                rest.append(e)
        _extra[:] = rest


def stop_extra():
    with _start_lock:
        while _extra:
            e = _extra.pop()
            try:
                e["srv"].stop()
            except Exception:
                pass


def stop():
    with _start_lock:
        for lst in (_servers, _extra):
            while lst:
                e = lst.pop()
                try:
                    e["srv"].stop()
                except Exception:
                    pass


start_dns = start
stop_dns = stop
main = start
