# -*- coding: utf-8 -*-
"""DNS 劫持服务(0.0.0.0:53,UDP+TCP)。
劫持范围:仅 Relay 直连网络网段内的客户端;教师机与其他网络一律转发。"""
import socket
import socketserver
import struct
import threading
import time

try:
    import dnslib
    from dnslib import DNSRecord, RR, QTYPE, A
except ImportError:
    dnslib = None

from ..config import DNS_BIND, DNS_UPSTREAM, PROBE_HOSTS
from .. import db
from . import wfd        # 修复:wfd 是 platform.network.wfd,只能从本包导入
from ..logsetup import main as plog

_dns_log = []
_dns_log_lock = threading.Lock()
_mode_cache = {"v": "probe", "ts": 0.0}
_hijack_cache = {"ts": 0.0, "exact": set(), "suffix": []}


def available():
    return dnslib is not None


def _log_dns(ip, host, hij):
    with _dns_log_lock:
        _dns_log.append((time.time(), ip, host, hij))
        del _dns_log[:-200]


def dns_log_snapshot(n=60):
    with _dns_log_lock:
        return list(_dns_log[-n:])


def dns_mode():
    now = time.time()
    if now - _mode_cache["ts"] > 30:
        _mode_cache["v"] = db.get_setting("dns_mode", "probe")
        _mode_cache["ts"] = now
    return _mode_cache["v"]


def custom_hijacks():
    now = time.time()
    if now - _hijack_cache["ts"] > 60:
        ex, su = set(), []
        for line in db.get_setting("hijack_domains", "").splitlines():
            d = line.strip().lower().lstrip(".")
            if not d:
                continue
            if d.startswith("*."):
                su.append("." + d[2:])
            else:
                ex.add(d)
        _hijack_cache["ts"] = now
        _hijack_cache["exact"] = ex
        _hijack_cache["suffix"] = su
    return _hijack_cache["exact"], _hijack_cache["suffix"]


def _answer_ip(client_ip):
    gip = wfd.go_ip()
    if gip:
        return gip
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect((client_ip or "192.168.173.2", 9))
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
        finally:
            s.close()
    except Exception:
        pass
    return "192.168.173.1"


def _same_subnet(a, b):
    try:
        return ".".join(a.split(".")[:3]) == ".".join(b.split(".")[:3])
    except Exception:
        return False


def should_hijack(client_ip, host):
    if not host or dnslib is None:
        return False
    gip = wfd.go_ip()
    if not gip or not _same_subnet(client_ip, gip):
        return False
    h = host.lower().rstrip(".")
    mode = dns_mode()
    if mode == "pass":
        return False
    if mode == "hijack":
        return True
    if h in PROBE_HOSTS:
        return True
    ex, su = custom_hijacks()
    if h in ex:
        return True
    for s in su:
        if h.endswith(s):
            return True
    return False


def _mk_reply(q, hij, ip):
    r = q.reply()
    if hij and q.q.qtype == QTYPE.A:
        r.add_answer(RR(q.q.qname, QTYPE.A, rdata=A(ip), ttl=10))
    return r


def _forward_udp(data):
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(4)
        s.sendto(data, (DNS_UPSTREAM, 53))
        payload, _a = s.recvfrom(65535)
        s.close()
        return payload
    except Exception:
        return None


def _forward_tcp(data):
    try:
        s = socket.create_connection((DNS_UPSTREAM, 53), timeout=4)
        s.sendall(struct.pack(">H", len(data)) + data)
        hdr = b""
        while len(hdr) < 2:
            c = s.recv(2 - len(hdr))
            if not c:
                return None
            hdr += c
        ln = struct.unpack(">H", hdr)[0]
        buf = b""
        while len(buf) < ln:
            c = s.recv(min(65535, ln - len(buf)))
            if not c:
                break
            buf += c
        s.close()
        return buf if len(buf) == ln else None
    except Exception:
        return None


class _TUDP(socketserver.ThreadingUDPServer):
    allow_reuse_address = True


class _TTCP(socketserver.ThreadingTCPServer):
    allow_reuse_address = True


class UDPH(socketserver.BaseRequestHandler):
    def handle(self):
        if not dnslib:
            return
        data, sock = self.request
        try:
            q = DNSRecord.parse(data)
        except Exception:
            return
        host = str(q.q.qname).rstrip(".").lower() if q.questions else ""
        hij = should_hijack(self.client_address[0], host)
        _log_dns(self.client_address[0], host, hij)
        if hij:
            payload = _mk_reply(q, True, _answer_ip(self.client_address[0])).pack()
        else:
            payload = _forward_udp(data)
        if not payload:
            payload = _mk_reply(q, False, "").pack()
        try:
            sock.sendto(payload, self.client_address)
        except Exception:
            pass


class TCPH(socketserver.BaseRequestHandler):
    def handle(self):
        if not dnslib:
            return
        try:
            hdr = b""
            while len(hdr) < 2:
                c = self.request.recv(2 - len(hdr))
                if not c:
                    return
                hdr += c
            ln = struct.unpack(">H", hdr)[0]
            data = b""
            while len(data) < ln:
                c = self.request.recv(min(65535, ln - len(data)))
                if not c:
                    return
                data += c
        except Exception:
            return
        try:
            q = DNSRecord.parse(data)
        except Exception:
            return
        host = str(q.q.qname).rstrip(".").lower() if q.questions else ""
        hij = should_hijack(self.client_address[0], host)
        _log_dns(self.client_address[0], host, hij)
        if hij:
            payload = _mk_reply(q, True, _answer_ip(self.client_address[0])).pack()
        else:
            payload = _forward_tcp(data)
        if not payload:
            payload = _mk_reply(q, False, "").pack()
        try:
            self.request.sendall(struct.pack(">H", len(payload)) + payload)
        except Exception:
            pass


def start():
    if not dnslib:
        plog().error("dnslib 未安装,DNS 服务未启动")
        return
    for cls, h, tag in ((_TUDP, UDPH, "UDP"), (_TTCP, TCPH, "TCP")):
        try:
            srv = cls((DNS_BIND, 53), h)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            plog().info("DNS(%s) %s:53 已启动", tag, DNS_BIND)
        except OSError as e:
            plog().error("DNS(%s) 启动失败:%s", tag, e)
