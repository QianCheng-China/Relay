# -*- coding: utf-8 -*-
import hashlib
import re
import secrets
import subprocess
import threading
import time
from flask import g, request
from .config import COOKIE_USER, COOKIE_DEV, COMMON_DB, ADMIN_PASSWORD, _NOWIN
from .db import dbq, ip_session_get, ip_session_set

_mac_cache = {}
_mac_lock = threading.Lock()
_MAC_RE = re.compile(r"([0-9a-fA-F]{2}[-:]){5}[0-9a-fA-F]{2}")


def _arp_lookup(ip):
    """ARP 全表逐行精确匹配客户端 IP。
    不可用 `arp -a <ip>`(该参数是网卡选择器,会抓到表内第一条 MAC)。
    CREATE_NO_WINDOW:pythonw 下子进程不带此标志会弹出黑色控制台窗口。"""
    try:
        out = subprocess.run(["arp", "-a"], capture_output=True, timeout=6,
                             creationflags=_NOWIN).stdout
        txt = out.decode("gbk", "ignore") + "\n" + out.decode("utf-8", "ignore")
    except Exception:
        return None
    tgt = ip.lower()
    for line in txt.splitlines():
        s = line.strip()
        if not s or s.lower().startswith("interface"):
            continue
        parts = s.split()
        if parts and parts[0].lower() == tgt:
            m = _MAC_RE.search(s)
            if m:
                mac = m.group(0).replace("-", ":").lower()
                if mac != "00:00:00:00:00:00":
                    return mac
    return None


def get_mac(ip):
    # 回环地址没有 MAC,直接跳过(VM/本机访问 127.0.0.1 必经此处)
    if not ip or ip.startswith("127.") or ip == "::1":
        return None
    with _mac_lock:
        v = _mac_cache.get(ip)
        if v and time.time() - v[1] < 60:
            return v[0]
    # 修复:ARP 查询必须在锁外执行。
    # 原写法在持锁状态下再次 with _mac_lock(非重入锁)→ 同线程自我死锁,
    # 登录等首次绑定设备的请求永久挂起。
    mac = _arp_lookup(ip)
    with _mac_lock:
        _mac_cache[ip] = (mac, time.time())
        if len(_mac_cache) > 512:
            _mac_cache.clear()
    return mac


def device_id():
    tok = request.cookies.get(COOKIE_DEV)
    if tok:
        return "c:" + tok
    ip = request.remote_addr or ""
    if re.match(r"^\d+\.\d+\.\d+\.\d+$", ip):
        mac = get_mac(ip)
        if mac:
            return mac
    if not hasattr(g, "new_dev"):
        g.new_dev = secrets.token_hex(16)
    return "c:" + g.new_dev


def session_key():
    """免 Cookie 兜底会话的键:MAC 优先(跨 DHCP 稳定),IP 回退。

    MAC 优于裸 IP 的原因:教室 DHCP 会把同一 IP 复用到不同平板,
    按 IP 查会话会导致账号串号(平板 A 登录后,平板 B 拿到同 IP
    就被当作 A)。MAC 是设备级标识,不受 DHCP 影响。
    """
    ip = request.remote_addr or ""
    if not ip or ip.startswith("127.") or ip == "::1":
        return ip
    mac = get_mac(ip)
    if mac:
        return mac
    return ip


def current_user():
    ip = request.remote_addr or ""
    u = request.cookies.get(COOKIE_USER)
    if u:
        try:
            rows = dbq(COMMON_DB, "SELECT device_id FROM accounts WHERE username=?", (u,))
            if rows and rows[0][0] == device_id():
                return u
        except Exception:
            pass
    sk = session_key()
    su = ip_session_get(sk)
    if su:
        try:
            if dbq(COMMON_DB, "SELECT 1 FROM accounts WHERE username=?", (su,)):
                return su
        except Exception:
            pass
    return None


def _device_bind_value():
    tok = request.cookies.get(COOKIE_DEV)
    if tok:
        return "c:" + tok, tok
    ip = request.remote_addr or ""
    mac = get_mac(ip) if re.match(r"^\d+\.\d+\.\d+\.\d+$", ip) else None
    if mac:
        return mac, None
    tok = secrets.token_hex(16)
    return "c:" + tok, tok


def hold_page(key):
    u = current_user()
    if not u:
        return
    try:
        dbq(COMMON_DB, "UPDATE accounts SET hold_key=? WHERE username=?", (key, u))
    except Exception:
        pass


def admin_token():
    return hashlib.sha256(("relay-admin:" + ADMIN_PASSWORD).encode()).hexdigest()


def admin_ok():
    return request.cookies.get("relay_admin", "") == admin_token()
