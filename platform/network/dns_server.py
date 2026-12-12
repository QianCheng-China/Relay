# -*- coding: utf-8 -*-
"""Relay DNS 劫持服务。

位置: relay/platform/network/dns_server.py

与 admin.py(/admin/dns) 的接口约定(必须一致,否则管理页报错):
    dns_mode()          -> str  "probe" | "hijack" | "pass"
    dns_log_snapshot()  -> [(ts, src_ip, qname, hijacked_bool), ...]
    start() / stop()

三种模式(db 设置 "dns_mode",管理页可切换):
    hijack 封闭(默认): 出站白名单之外全部劫持到门户。正式封闭网络用这个。
    probe  观察: 劫持 config.PROBE_HOSTS(各厂商门户探测域名,保证弹认证页)
                 + 管理页"劫持名单";其余域名真实转发并记录,
                 用于观察平板都在访问什么,再决定把谁加进劫持名单。
    pass   放行: 全部转发,不做任何劫持。

域名优先级(每次查询实时读库,管理页改动即时生效):
    1) 出站白名单(config.outbound_whitelist + 内置 NTP 等) 永远转发
    2) db "hijack_domains"(管理页"自定义劫持域名")          永远劫持
    3) 其余域名按 dns_mode 默认行为

绑定 127.0.0.1:53,与 ICS 占用的 192.168.137.1:53 不冲突;
网卡 DNS 接管/恢复/守护由 wfd_go.ps1 完成(-Portal 默认开启)。

注意: 接管后服务器自身解析也经过本模块(网卡 DNS=127.0.0.1),
AI/NTP 必须在白名单内,否则平台自身出站会断。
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

DNS_BIND = "127.0.0.1"        # 本机回环(不要改成 0.0.0.0,会与 ICS 的 53 冲突)
DNS_PORT = 53
DNS_UPSTREAM = "223.5.5.5"    # 转发流量的真实上游
PORTAL_IP_DEFAULT = "192.168.137.1"   # 热点网关(Windows 移动热点默认)

# 内置出站白名单:AI + NTP(时间同步)。config.outbound_whitelist 会与之合并。
_DEFAULT_WL = {
    "open.bigmodel.cn",
    "time.windows.com",
    "time.aliyun.com",
    "ntp.aliyun.com",
    "ntp.tencent.com",
    "cn.pool.ntp.org",
}

_servers = []
_start_lock = threading.Lock()

_log = deque(maxlen=120)
_log_lock = threading.Lock()


# ------------------------------------------------------------
# 名单/模式(实时读库,管理页改动即时生效)
# ------------------------------------------------------------
def _whitelist():
    """出站白名单 = config.outbound_whitelist ∪ 内置(AI/NTP)。"""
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
    out = set()
    for ln in raw.splitlines():
        ln = ln.strip().lower()
        if ln:
            out.add(ln)
    return out


def _probe_hosts():
    """门户探测域名(config.PROBE_HOSTS)。probe 模式下必须劫持,否则不弹窗。"""
    try:
        ph = getattr(config, "PROBE_HOSTS", None)
        if ph:
            return set(ph)
    except Exception:
        pass
    return set()


def dns_mode():
    """默认 hijack:本产品是封闭认证网络,不开劫持就没有门户。"""
    m = db.get_setting("dns_mode", "hijack") or "hijack"
    return m if m in ("probe", "hijack", "pass") else "hijack"


def _portal_ip():
    """优先取管理页手动覆盖,失败用默认值。"""
    try:
        from .. import db as _db
        v = _db.get_setting("relay_portal_ip", "").strip()
        if v and not v.startswith("169.254"):
            return v
    except Exception:
        pass
    try:
        from . import wfd
        ip = wfd.go_ip()
        if ip and not ip.startswith("169.254"):
            return ip
    except Exception:
        pass
    return PORTAL_IP_DEFAULT


def _match(name, names):
    for w in names:
        if name == w or name.endswith("." + w):
            return True
    return False


# ------------------------------------------------------------
# 查询日志(供 /admin/dns 表格展示)
# ------------------------------------------------------------
def _log_append(src, name, hij):
    with _log_lock:
        _log.append((_time.time(), src, name, hij))


def dns_log_snapshot():
    with _log_lock:
        return list(_log)


# ------------------------------------------------------------
# 上游转发
# ------------------------------------------------------------
def _upstream(data):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(5)
    try:
        s.sendto(data, (DNS_UPSTREAM, 53))
        return s.recvfrom(4096)[0]
    finally:
        s.close()


# ------------------------------------------------------------
# 解析器
# ------------------------------------------------------------
class _Resolver(BaseResolver):
    def resolve(self, request, handler):
        name = str(request.q.qname).lower().rstrip(".")
        try:
            src = handler.client_address[0]
        except Exception:
            src = ""

        wl = _whitelist()
        hj = _hijack_list()
        mode = dns_mode()

        if _match(name, wl):
            hij = False                       # 出站白名单:永远转发
        elif _match(name, hj):
            hij = True                        # 管理页劫持名单:永远劫持
        elif mode == "hijack":
            hij = True                        # 封闭:其余全部劫持
        elif mode == "probe":
            hij = _match(name, _probe_hosts())  # 观察:探测域名必劫持(弹窗)
        else:
            hij = False                       # pass:全部转发

        _log_append(src, name, hij)

        if not hij:
            try:
                return DNSRecord.parse(_upstream(request.pack()))
            except Exception:
                return request.reply()

        # 劫持:A 记录 -> 门户网关
        reply = request.reply()
        if request.q.qtype == QTYPE.A:
            reply.add_answer(RR(request.q.qname, QTYPE.A,
                                rdata=A(_portal_ip()), ttl=10))
        # 非 A(AAAA/HTTPS)一律空应答,堵 IPv6/DoH 旁路
        return reply


# ------------------------------------------------------------
# 服务生命周期
# ------------------------------------------------------------
def _pick(cls):
    """兼容新旧 dnslib:新版内置 ThreadingMixIn,旧版动态包一层。"""
    if issubclass(cls, ThreadingMixIn):
        return cls
    return type("Threaded" + cls.__name__, (ThreadingMixIn, cls),
                {"daemon_threads": True})


def start():
    """启动 UDP+TCP 两个监听(线程化,幂等)。"""
    with _start_lock:
        if _servers:
            return 2
        quiet = DNSLogger("-request,-reply,-truncated")
        n = 0
        try:
            d = DNSServer(_Resolver(), address=DNS_BIND, port=DNS_PORT,
                          server=_pick(UDPServer), logger=quiet)
            threading.Thread(target=d.start, daemon=True).start()
            _servers.append(d)
            n += 1
            plog().info("DNS(UDP) %s:%d 已启动,模式=%s,劫持目标=%s",
                        DNS_BIND, DNS_PORT, dns_mode(), _portal_ip())
        except Exception as e:
            plog().error("DNS(UDP) 启动失败:%s(检查 53 端口占用)", str(e)[:120])
        try:
            d2 = DNSServer(_Resolver(), address=DNS_BIND, port=DNS_PORT,
                           tcp=True, server=_pick(TCPServer), logger=quiet)
            threading.Thread(target=d2.start, daemon=True).start()
            _servers.append(d2)
            n += 1
            plog().info("DNS(TCP) %s:%d 已启动", DNS_BIND, DNS_PORT)
        except Exception as e:
            plog().error("DNS(TCP) 启动失败:%s", str(e)[:120])
        return n


def stop():
    with _start_lock:
        while _servers:
            s = _servers.pop()
            try:
                s.stop()
            except Exception:
                pass


# 兼容不同调用名
start_dns = start
stop_dns = stop
main = start
