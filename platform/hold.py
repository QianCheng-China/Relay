# -*- coding: utf-8 -*-
import threading
import time
from flask import request, g
from . import db, loader
from .session import current_user

_last_url_mem = {}
_last_url_lock = threading.Lock()


def _init_locs():
    db.dbq(db.COMMON_DB, "CREATE TABLE IF NOT EXISTS locs("
                         "user TEXT NOT NULL, pkey TEXT NOT NULL, "
                         "loc TEXT DEFAULT '0', ts REAL, PRIMARY KEY(user,pkey))")


def register(app):
    _init_locs()

    @app.route("/hold/loc", methods=["GET", "POST"])
    def hold_loc():
        u = current_user()
        if not u:
            return ("", 204)
        if request.method == "GET":
            pk = (request.args.get("p") or "").strip()[:150]
            try:
                rows = db.dbq(db.COMMON_DB,
                              "SELECT loc FROM locs WHERE user=? AND pkey=?", (u, pk))
                if not rows and "?" in pk:
                    rows = db.dbq(db.COMMON_DB,
                                  "SELECT loc FROM locs WHERE user=? AND pkey=?",
                                  (u, pk.split("?")[0]))
                return ((rows[0][0] or "0") if rows else "0",
                        200, {"Content-Type": "text/plain"})
            except Exception:
                return ("0", 200, {"Content-Type": "text/plain"})
        loc = (request.form.get("loc") or "0")[:60]
        pk = (request.form.get("p") or "").strip()[:150]
        if not pk:
            return ("", 204)
        try:
            db.dbq(db.COMMON_DB,
                   "INSERT INTO locs(user,pkey,loc,ts) VALUES(?,?,?,?) "
                   "ON CONFLICT(user,pkey) DO UPDATE SET loc=excluded.loc, ts=excluded.ts",
                   (u, pk, loc, time.time()))
        except Exception:
            pass
        return ("", 204)

    @app.after_request
    def track_module_url(resp):
        try:
            if request.method != "GET":
                return resp
            ct = resp.content_type or ""
            if "text/html" not in ct:
                return resp
            if resp.status_code != 200:
                return resp
            if getattr(g, "schedule_blocked", False):
                return resp
            p = request.path
            if p.startswith("/hold") or p in ("/health", "/favicon.ico", "/login",
                                              "/logout", "/unbind", "/password",
                                              "/admin"):
                return resp
            prefixes = loader.hold_prefixes()
            if not any(p == pf or p.startswith(pf + "?") or p.startswith(pf + "/")
                       for pf in prefixes):
                return resp
            u = current_user()
            if not u:
                return resp
            qs = request.query_string.decode("utf-8", "ignore")
            url = p + (("?" + qs) if qs else "")
            if len(url) > 300:
                return resp
            with _last_url_lock:
                if _last_url_mem.get(u) == url:
                    return resp
                _last_url_mem[u] = url
            db.dbq(db.COMMON_DB, "UPDATE accounts SET last_url=?, last_loc_ts=? WHERE username=?",
                   (url, time.time(), u))
        except Exception:
            pass
        return resp
