# -*- coding: utf-8 -*-
import threading
import time
from html import escape as esc
from flask import make_response, redirect, request
from .config import PROBE_MARKS
from . import db, loader, schedule
from .session import current_user, _device_bind_value, session_key
from . import ui

_probe_seen = {}
_probe_lock = threading.Lock()


def _restore_target(u):
    last = ""
    try:
        rows = db.dbq(db.COMMON_DB, "SELECT last_url FROM accounts WHERE username=?", (u,))
        last = (rows[0][0] or "").strip() if rows else ""
    except Exception:
        last = ""
    prefixes = loader.hold_prefixes()
    if last and any(last == p or last.startswith(p + "?") or last.startswith(p + "/")
                    for p in prefixes):
        key = schedule.match_app(last)
        if key is None or schedule.is_open(key):
            return last
    return "/home"   # 目标 App 时段外 → 落回首页(灰按钮提示)


def _continue_name(hkey, last):
    if hkey:
        for m in loader.ok_apps():
            if m["key"] == hkey:
                return m["name"]
    low = (last or "").lower()
    for m in loader.ok_apps():
        cands = ["/" + m["key"], m["home"]] + list(m.get("hold_extras") or [])
        if any(low == c or low.startswith(c + "?") or low.startswith(c + "/")
               for c in cands):
            return m["name"]
    return "上次页面"


def register(app):
    @app.route("/health")
    def health():
        return "ok"

    @app.route("/favicon.ico")
    def favicon():
        return ("", 204)

    @app.route("/")
    def root():
        u = current_user()
        if u:
            return redirect(_restore_target(u), 302)
        return ui.login_page()

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "GET":
            return ui.login_page()
        u = request.form.get("u", "").strip()
        p = request.form.get("p", "")
        rows = db.dbq(db.COMMON_DB, "SELECT password FROM accounts WHERE username=?", (u,))
        if not rows or rows[0][0] != p:
            return ui.login_page("账号或密码错误")
        dev, tok = _device_bind_value()
        # 同设备踢旧账号绑定:一设备↔一账号,避免旧 Cookie 交替命中
        try:
            db.dbq(db.COMMON_DB, "UPDATE accounts SET device_id='' WHERE device_id=? AND username<>?",
                   (dev, u))
        except Exception:
            pass
        db.dbq(db.COMMON_DB, "UPDATE accounts SET device_id=? WHERE username=?", (dev, u))
        resp = make_response(redirect(_restore_target(u), 302))
        resp.set_cookie("relay_u", u, max_age=90 * 24 * 3600)
        if tok:
            resp.set_cookie("relay_d", tok, max_age=365 * 24 * 3600)
        db.ip_session_set(session_key(), u)
        from .logsetup import main as plog
        plog().info("登录 %s ip=%s", u, request.remote_addr)
        return resp

    @app.route("/logout")
    def logout():
        db.ip_session_clear(session_key())
        resp = make_response(redirect("/", 302))
        resp.delete_cookie("relay_u")
        return resp

    @app.route("/unbind")
    def unbind():
        u = current_user()
        if u:
            try:
                db.dbq(db.COMMON_DB, "UPDATE accounts SET device_id='' WHERE username=?", (u,))
            except Exception:
                pass
        db.ip_session_clear(session_key())
        resp = make_response(redirect("/", 302))
        resp.delete_cookie("relay_u")
        resp.delete_cookie("relay_d")
        return resp

    @app.route("/password", methods=["GET", "POST"])
    def password():
        u = current_user()
        if not u:
            return ui.login_page()
        msg = ""
        if request.method == "POST":
            old = request.form.get("old", "")
            new = request.form.get("new", "")
            confirm = request.form.get("confirm", "")
            try:
                rows = db.dbq(db.COMMON_DB,
                              "SELECT password FROM accounts WHERE username=?", (u,))
            except Exception:
                rows = []
            if not rows or rows[0][0] != old:
                msg = "旧密码错误"
            elif not new:
                msg = "新密码不能为空"
            elif new != confirm:
                msg = "两次输入不一致"
            else:
                db.dbq(db.COMMON_DB, "UPDATE accounts SET password=? WHERE username=?",
                       (new, u))
                return redirect("/password?ok=1", 302)
        tip = ("<p><span class='chip green'>已修改</span></p>"
               if request.args.get("ok") == "1" else "")
        err = "<p class='err'>%s</p>" % esc(msg) if msg else ""
        body = (ui.back_btn("/home") + "<h3>修改密码</h3>" + tip + err +
                "<form method='post' action='/password'>"
                "<input name='old' type='password' placeholder='旧密码'>"
                "<input name='new' type='password' placeholder='新密码'>"
                "<input name='confirm' type='password' placeholder='确认新密码'>"
                "<button>保存</button></form>")
        return ui.shell("修改密码", body)

    @app.route("/home")
    def home():
        u = current_user()
        if not u:
            return ui.login_page()
        cards = ""
        for m in loader.ok_apps():
            if schedule.is_open(m["key"]):
                cards += ("<a class='mcard' href='%s'><div><span class='mn'>%s</span>%s</div></a>"
                          % (m["home"], m["name"],
                             ("<div class='tip' style='margin-top:2px'>%s</div>" % m["desc"])
                             if m["desc"] else ""))
            else:
                nx = schedule.next_open(m["key"])
                tip = "时段外" + ((" · 下次开放 " + nx) if nx else "")
                cards += ("<div class='mcard' style='opacity:.55;background:#e8ecf1'>"
                          "<div><span class='mn'>%s</span>"
                          "<div class='tip' style='margin-top:2px'>%s</div></div></div>"
                          % (m["name"], tip))
        try:
            rows = db.dbq(db.COMMON_DB,
                          "SELECT last_url, hold_key FROM accounts WHERE username=?", (u,))
            last = (rows[0][0] or "").strip() if rows else ""
            hkey = (rows[0][1] or "") if rows else ""
        except Exception:
            last, hkey = "", ""
        prefixes = loader.hold_prefixes()
        cont = ""
        if last and any(last == pp or last.startswith(pp + "?") or last.startswith(pp + "/")
                        for pp in prefixes):
            name = esc(_continue_name(hkey, last))
            key = schedule.match_app(last)
            if key is None or schedule.is_open(key):
                cont = "<a class='btn' href='%s'>继续：%s</a>" % (last, name)
            else:
                cont = ("<a class='btn' style='opacity:.45'>继续：%s（时段外）</a>" % name)
        btnrow = ("<div class='btrow'>"
                  "<a class='btn' href='/unbind'>解绑</a>"
                  "<a class='btn' href='/password'>改密码</a>"
                  + (cont or "<a class='btn' style='opacity:.45'>继续</a>")
                  + "</div>")
        return ui.shell("Relay Domestic", "<h3>Relay Domestic</h3>" + btnrow + cards)

    @app.route("/<path:rest>")
    def anypath(rest):
        low = rest.lower()
        if any(mk in low for mk in PROBE_MARKS):
            key = (request.remote_addr, low)
            now = time.time()
            with _probe_lock:
                if now - _probe_seen.get(key, 0) > 300:
                    _probe_seen[key] = now
                    if len(_probe_seen) > 512:
                        _probe_seen.clear()
                    need = True
                else:
                    need = False
            if need:
                from .logsetup import main as plog
                plog().info("网络探测 ip=%s path=/%s", request.remote_addr, rest[:80])
            u = current_user()
            return redirect(_restore_target(u) if u else "/", 302)
        u = current_user()
        if u:
            return redirect(_restore_target(u), 302)
        return ui.login_page()
