# -*- coding: utf-8 -*-
import os
import shutil
import sqlite3
import time
from .config import COMMON_DB, BASE_DIR, PLATFORM_DATA, DIR_LOG, IPS_TTL
from .logsetup import main as plog


def dbq(path, sql, args=()):
    conn = sqlite3.connect(path, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    try:
        cur = conn.execute(sql, args)
        if sql.strip().upper().startswith(("SELECT", "PRAGMA")):
            return cur.fetchall()
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def init_common_db():
    dbq(COMMON_DB, """CREATE TABLE IF NOT EXISTS accounts(
        username TEXT PRIMARY KEY, password TEXT NOT NULL,
        device_id TEXT DEFAULT '', last_url TEXT DEFAULT '',
        last_loc TEXT DEFAULT '', last_loc_ts REAL DEFAULT 0,
        hold_key TEXT DEFAULT '', created_at TEXT DEFAULT '',
        last_seen TEXT DEFAULT '', last_query TEXT DEFAULT '',
        tokens_total INTEGER DEFAULT 0)""")
    for _col, _typ in (("last_seen", "TEXT DEFAULT ''"),
                       ("last_query", "TEXT DEFAULT ''"),
                       ("tokens_total", "INTEGER DEFAULT 0"),
                       ("hold_key", "TEXT DEFAULT ''")):
        try:
            dbq(COMMON_DB, "ALTER TABLE accounts ADD COLUMN %s %s" % (_col, _typ))
        except Exception:
            pass
    dbq(COMMON_DB, "CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT DEFAULT '')")
    dbq(COMMON_DB, "CREATE TABLE IF NOT EXISTS ip_sessions("
                   "ip TEXT PRIMARY KEY, username TEXT NOT NULL, ts REAL)")
    _migrate_old_ip_sessions()
    if not dbq(COMMON_DB, "SELECT v FROM settings WHERE k='hijack_domains'"):
        dbq(COMMON_DB, "INSERT INTO settings(k,v) VALUES('hijack_domains','')")


def get_setting(key, default=""):
    try:
        rows = dbq(COMMON_DB, "SELECT v FROM settings WHERE k=?", (key,))
        return rows[0][0] if rows else default
    except Exception:
        return default


def set_setting(key, value):
    dbq(COMMON_DB, "INSERT INTO settings(k,v) VALUES(?,?) "
                   "ON CONFLICT(k) DO UPDATE SET v=excluded.v", (key, value))


# ---- IP 会话(认证 WebView 不持久化 Cookie 时的登录兜底) ----
_ips_refresh = {}


def _migrate_old_ip_sessions():
    """清理旧版按裸 IPv4 存的会话行。

    旧版 ip_sessions 键是纯 IP(如 "192.168.137.50"),新版用 MAC
    (如 "aa:bb:cc:dd:ee:ff")。启动时删除不含 ":" 的旧行,强制各端
    重新登录一次,避免 DHCP 复用导致的账号串号。
    """
    try:
        rows = dbq(COMMON_DB, "SELECT ip FROM ip_sessions", ())
        old_keys = [r[0] for r in rows if ":" not in (r[0] or "")]
        for k in old_keys:
            dbq(COMMON_DB, "DELETE FROM ip_sessions WHERE ip=?", (k,))
        if old_keys:
            plog().info("已清理 %d 条旧版 IP 会话(强制重新登录)", len(old_keys))
    except Exception:
        pass


def ip_session_set(ip, user):
    if ip:
        try:
            dbq(COMMON_DB, "INSERT OR REPLACE INTO ip_sessions VALUES(?,?,?)",
                (ip[:45], user, time.time()))
        except Exception:
            pass


def ip_session_get(ip):
    if not ip:
        return None
    try:
        rows = dbq(COMMON_DB, "SELECT username, ts FROM ip_sessions WHERE ip=?", (ip[:45],))
        if not rows:
            return None
        user, ts = rows[0][0], float(rows[0][1] or 0)
        now = time.time()
        if now - ts > IPS_TTL:
            return None
        if now - ts > 3600 and _ips_refresh.get(ip, 0) < now - 3600:
            _ips_refresh[ip] = now
            dbq(COMMON_DB, "UPDATE ip_sessions SET ts=? WHERE ip=?", (now, ip[:45]))
        return user
    except Exception:
        return None


def ip_session_clear(ip=None):
    try:
        if ip:
            dbq(COMMON_DB, "DELETE FROM ip_sessions WHERE ip=?", (ip[:45],))
        else:
            dbq(COMMON_DB, "DELETE FROM ip_sessions")
    except Exception:
        pass


# ---- 旧版数据迁移:旧 data/common → platform_data ----
def migrate_legacy():
    old = os.path.join(BASE_DIR, "data", "common")
    if not os.path.isdir(old) or os.path.exists(COMMON_DB):
        return
    try:
        for fn in os.listdir(old):
            src = os.path.join(old, fn)
            if fn == "relay.log":
                shutil.move(src, os.path.join(DIR_LOG, "relay.log"))
            else:
                shutil.move(src, os.path.join(PLATFORM_DATA, fn))
        os.rmdir(old)
        plog().info("旧数据已迁移 data/common → platform_data")
    except Exception:
        plog().exception("旧数据迁移失败")
